from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import re
import secrets
import shlex
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import Response

from app import metrics
from app.access import (
    is_allowed,
    is_topic_chat,
    should_respond_in_group,
    strip_bot_mention,
)
from app.admin import _sanitize_update_output, drain_tasks, register_admin_route
from app.clients import _BOT_TOKEN_RE, _BOT_TOKEN_STUB, _scrub_bot_token
from app.commands import handle_command, preamble_for_platform
from app.config import Settings, get_settings
from app.crawlers import CRAWLER_NAMES, crawl_text
from app.devin import MAX_ACU_LIMIT, DevinClient, Playbook, SessionState
from app.doctor import register_doctor_route
from app.formatting import (
    chunk,
    extract_large_code_blocks,
    markdown_to_telegram_markdown_v2,
    rich_paragraph,
    split_long_text,
)
from app.ghwatch import GhWatcher, gh_watch_available
from app.local import (
    ACP_SESSION_MODES,
    APPROVAL_SKIPPING_MODES,
    MODEL_TIER_ICONS,
    LocalClient,
    is_local,
    sort_models,
)
from app.notify import register_notify_route
from app.polling import run_polling
from app.set_webhook import chat_commands, configure_bot
from app.store import (
    PLACEHOLDER_TITLE_PREFIX,
    Conversation,
    Store,
)
from app.telegram import TelegramClient
from app.transcription import (
    docker_cleanup_command,
    docker_transcription_command,
    transcribe_command,
    transcribe_local,
    transcribe_whispercpp,
)
from app.watcher import ACTIVE_STATUSES, SessionWatcher

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s:%(name)s %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)


# the bot token is part of the API URL, so any failed Telegram call's
# httpx message — and any traceback embedding it — logs the credential.
# clients.py scrubs raised errors at the boundary; this filter is the
# backstop for anything logged through the root handlers everything
# propagates to.


class _BotTokenScrub(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "uvicorn.access" and isinstance(record.args, tuple):
            # the access formatter re-renders the request line by
            # unpacking record.args itself — zeroing them made every
            # request line a "not enough values to unpack" logging error
            record.args = tuple(
                _BOT_TOKEN_RE.sub(_BOT_TOKEN_STUB, arg)
                if isinstance(arg, str)
                else arg
                for arg in record.args
            )
            record.msg = _BOT_TOKEN_RE.sub(_BOT_TOKEN_STUB, str(record.msg))
        else:
            record.msg = _BOT_TOKEN_RE.sub(_BOT_TOKEN_STUB, record.getMessage())
            record.args = ()
        if record.exc_info is not None:
            _scrub_bot_token(record.exc_info[1])
            # a handler that formatted the record first cached the raw
            # traceback — force re-render from the scrubbed exception
            record.exc_text = None
        return True


for _handler in logging.getLogger().handlers:
    _handler.addFilter(_BotTokenScrub())

logger = logging.getLogger(__name__)


def _stamp_uvicorn_loggers() -> None:
    """Prefix uvicorn's handler formatters with %(asctime)s. Config installs
    them before app.main is even imported, so only the app lifespan can
    restamp them — call before startup work begins. Uvicorn's own handlers
    also get the token scrub: a startup failure logged straight to them
    never reaches the root filter."""
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        for handler in logging.getLogger(name).handlers:
            handler.addFilter(_BotTokenScrub())
            old = handler.formatter
            fmt = getattr(old, "_fmt", "")
            if not fmt or fmt.startswith("%(asctime)s"):
                continue
            try:
                stamped = type(old)(
                    f"%(asctime)s {fmt}",
                    use_colors=getattr(old, "use_colors", None),
                )
            except TypeError:
                stamped = type(old)(f"%(asctime)s {fmt}")
            handler.setFormatter(stamped)


_REPO_ROOT = Path(__file__).resolve().parent.parent
_ANNOUNCE_MAX_ATTEMPTS = 3
_ANNOUNCE_RETRY_DELAYS = (30.0, 120.0)
_UPDATE_CONCURRENCY = 8
_UPDATE_QUEUE_SIZE = 256
_MAX_PENDING_FRAGMENTS = 20
_MAX_QUEUED_TURNS = 20
_MAX_TRANSIENT_IDS = 100
_MAX_IMPLICIT_TOPICS = 512
_JANITOR_INTERVAL_SECONDS = 600


async def _run_command(
    argv: list[str],
    cwd: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        # deploy/self-update.sh signals this pid for a supervisor respawn
        env={**os.environ, **(env or {}), "BRIDGE_PID": str(os.getpid())},
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), 300)
    except TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass  # exited in the same instant the timeout fired
        await process.wait()
        return 124, "timed out after 300s"
    return process.returncode or 0, stdout.decode(errors="replace")


_CHANNEL_CHARS = re.compile(r"[^\s~^:?*[\]\\]+")


def _valid_channel(token: str) -> bool:
    return (
        bool(_CHANNEL_CHARS.fullmatch(token))
        and ".." not in token
        and "@{" not in token
        and not token.startswith(("-", ".", "/"))
        and not token.endswith(("/", ".lock"))
    )


Attachment = tuple[str, bytes, str]
# fragments and queued turns carry their Telegram update_ids so the durable
# pending_updates row survives until the turn actually reaches Devin
TurnFragment = tuple[Mapping[str, object], str, Attachment | None, list[int]]
QueuedTurn = tuple[Mapping[str, object], str, Attachment | None, list[int]]


class Bridge:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        devin: DevinClient,
        telegram: TelegramClient,
    ) -> None:
        self.settings = settings
        self.store = store
        self.devin = devin
        self.local = LocalClient(
            cli_command=settings.devin_local_cli,
            cwd=settings.devin_local_cwd,
            api_key=settings.devin_service_user_api_key,
            pr_fetcher=self.devin.fetch_github_pr,
            event_store=store,
        )
        self.local.on_emit = self._on_local_emit
        self.local.on_permission = self._on_local_permission
        self.local.on_prompt_state = self._on_local_prompt_state
        self.local.resume_config = self._local_resume_config
        self.local.on_mode_change = self._on_local_mode_change
        self.local.rate_limit_policy = self._local_rate_limit_policy
        self.telegram = telegram
        self.ghwatch = GhWatcher(
            settings, store, self.local, telegram,
            lock_for_conversation=self._lock,
        )
        self.bot_username = settings.bot_username or ""
        self.bot_topics_enabled = False
        self.implicit_topics: dict[tuple[int, int], float] = {}
        self.watchers: dict[str, asyncio.Task[None]] = {}
        self.active_watchers: dict[str, SessionWatcher] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.lock_refs: dict[str, int] = {}
        self.background_tasks: set[asyncio.Task[None]] = set()
        self._janitor_task: asyncio.Task[None] | None = None
        self._gh_watch_task: asyncio.Task[None] | None = None
        self.denied_notices: dict[tuple[int, int], float] = {}
        self._update_queue: asyncio.Queue[Mapping[str, object]] = asyncio.Queue(
            maxsize=_UPDATE_QUEUE_SIZE
        )
        self._worker_tasks: list[asyncio.Task[None]] = []
        self._transcription_client: httpx.AsyncClient | None = None
        self._crawl_client: httpx.AsyncClient | None = None
        self._run_command = _run_command
        self.access_prompted: dict[int, float] = {}
        self._menu_pushed: set[int] = set()
        self._menu_lock = asyncio.Lock()
        self.transient_messages: dict[str, list[int]] = {}
        self._replay_tasks: set[str] = set()
        self.pending_turns: dict[str, list[TurnFragment]] = {}
        self.debounce_tasks: dict[str, asyncio.Task[None]] = {}
        self.queued_turns: dict[str, list[QueuedTurn]] = {}
        # update_id -> conv_key for updates still staged in pending_turns or
        # queued_turns: their durable pending_updates row must survive until
        # the turn actually reaches Devin
        self._update_conv: dict[int, str] = {}
        # update_id -> message_id: lets a finished turn mark every user
        # message that fed it, not only the trigger
        self._update_msg: dict[int, int] = {}
        self.draining: set[str] = set()
        # sid -> session updated_at last seen by the janitor's cloud
        # backlog probe: an unchanged stamp means no new devin_messages,
        # so the sweep skips the messages fetch entirely
        self._cloud_probe_stamps: dict[str, str] = {}
        self.rate_windows: dict[int, deque[float]] = {}
        self.rate_warnings: dict[int, float] = {}
        self.shutting_down = False
        self.approved_users: set[int] = set()

    def _session_client(self, session_id: str):
        return self.local if is_local(session_id) else self.devin

    async def startup(self) -> None:
        profile = await self.telegram.get_me()
        username = _text(profile.get("username"))
        if not self.bot_username and username is not None:
            self.bot_username = username
        self.bot_topics_enabled = bool(profile.get("has_topics_enabled"))
        placeholder_fields = (
            ("TELEGRAM_BOT_TOKEN", "telegram_bot_token"),
            ("DEVIN_API_KEY", "devin_api_key"),
            ("NOTIFY_SECRET", "notify_secret"),
            ("DOCTOR_SECRET", "doctor_secret"),
            ("ADMIN_SECRET", "admin_secret"),
        )
        placeholder_names = [
            env_name
            for env_name, attr in placeholder_fields
            if "replace-with" in (getattr(self.settings, attr) or "")
        ]
        if placeholder_names:
            logger.warning(
                "placeholder secret values still configured: %s — "
                "replace them before production use",
                ", ".join(placeholder_names),
            )
        logger.info(
            "bridge ready: mode=%s bot=%s topics=%s db=%s allowed_users=%d "
            "admins=%d allow_all=%s",
            self.settings.telegram_mode,
            self.bot_username or "?",
            self.bot_topics_enabled,
            self.settings.database_path,
            len(self.settings.allowed_users),
            len(self.settings.admin_user_ids),
            self.settings.telegram_allow_all_users,
        )
        self.store.cleanup_long_texts()
        self.store.cleanup_reports()
        self.store.cleanup_message_index()
        self.approved_users = {
            request.user_id
            for request in self.store.list_access_requests("approved")
        }
        self._janitor_task = asyncio.create_task(self._janitor())
        if not self._worker_tasks:
            self._worker_tasks = [
                asyncio.create_task(self._update_worker())
                for _ in range(_UPDATE_CONCURRENCY)
            ]
        # updates persisted but never dispatched before the last shutdown
        # are dispatched in update_id order — the dedupe marker already
        # covers Telegram redelivering them. Concurrent dispatch through
        # the workers could interleave a message→edit pair or scramble
        # turn order inside one conversation.
        for pending in self.store.list_pending_updates():
            await self._dispatch_update(pending, replayed=True)
            update_id = pending.get("update_id")
            if isinstance(update_id, int) and update_id not in self._update_conv:
                self.store.delete_pending_update(update_id)
        # replayed turns stage in pending_turns rather than flushing
        # inline, so a following edit update still lands on the staged
        # fragment before anything reaches Devin
        for conv_key in list(self.pending_turns):
            await self._flush_pending(conv_key)
        # owed prompts go first: every resumed watcher spawns an acp
        # process on its first poll, and replays racing that herd were
        # burning their session/load deadline
        await self._replay_interrupted_turns()
        await self._resume_watchers()
        # Owed user prompts must win the resume race: a github-watch prompt
        # before this point would replace their durable replay marker
        if gh_watch_available(self.settings):
            self._gh_watch_task = asyncio.create_task(self.ghwatch.run())
        self._sync_bridge_busy_marker()
        if not await self._announce_update():
            task = asyncio.create_task(self._retry_announce_update())
            self.background_tasks.add(task)
            task.add_done_callback(self.background_tasks.discard)

    async def _resume_watchers(self) -> None:
        # Active sessions can outlive the short timeout now, so recover over
        # the wider window too — each resumed watcher self-selects on first
        # poll (non-active sessions close within the settle window).
        since = time.time() - max(
            self.settings.devin_active_watch_timeout_seconds,
            self.settings.devin_watch_timeout_seconds,
        )
        for conversation in self.store.list_recent_conversations(since):
            session_id = conversation.session_id
            if (
                is_local(session_id)
                and not conversation.pending_prompt
                and session_id not in self.local.sessions
            ):
                has_undelivered_events = (
                    bool(self.store.local_events(session_id))
                    if conversation.last_event_id is None
                    else (
                        self.store.count_local_events_since(
                            session_id, conversation.last_event_id
                        )
                        > 0
                    )
                )
                if not has_undelivered_events:
                    continue
            raw_mids = (
                self.store.get_setting(f"turn_mids:{conversation.conv_key}")
                or ""
            )
            turn_mids = [
                int(part) for part in raw_mids.split(",") if part.isdigit()
            ]
            await self.start_watcher(
                conversation,
                resume_from=conversation.created_at,
                trigger_message_id=conversation.last_user_message_id,
                trigger_at=conversation.updated_at,
                turn_message_ids=turn_mids or None,
            )

    async def _replay_interrupted_turns(self) -> None:
        # a turn in flight when the bridge last stopped keeps its prompt in
        # the conversation row — replay it so a self-update restart doesn't
        # silently eat the user's question
        for conv in self.store.list_conversations():
            if conv.pending_prompt and is_local(conv.session_id):
                await self._replay_pending_prompt(conv)

    async def _replay_pending_prompt(self, conv: Conversation) -> None:
        # one recovery per conversation at a time — the startup sweep and
        # the park-triggered retry share this guard so a slow load can't
        # stack duplicate replays of the same owed prompt
        if conv.conv_key in self._replay_tasks:
            return
        self._replay_tasks.add(conv.conv_key)
        try:
            await self._replay_pending_prompt_inner(conv)
        finally:
            self._replay_tasks.discard(conv.conv_key)

    async def _replay_pending_prompt_inner(self, conv: Conversation) -> None:
        # re-read the row — the park-triggered path passes a snapshot that
        # a settle may already have cleared, and replaying a consumed
        # prompt would double-send it
        fresh = self.store.get_conversation(conv.conv_key)
        if fresh is None or fresh.session_id != conv.session_id:
            return
        conv = fresh
        prompt = conv.pending_prompt
        if not prompt:
            return
        try:
            await self.local.send_message(conv.session_id, prompt)
        except Exception as exc:
            # a shutdown landing mid-replay is not a failed replay: keep
            # the prompt for the next boot and skip the "resend" notice
            if self.shutting_down:
                logger.info(
                    "replay of pending prompt for %s aborted by shutdown",
                    conv.conv_key,
                )
                return
            # one unresumable session must not eat the rest of the
            # replay (or abort startup); drop its prompt like a "gone"
            # session does instead of retrying it on every boot — but
            # tell the user, or their question vanishes silently
            logger.exception(
                "failed to replay pending prompt for conversation %s",
                conv.conv_key,
            )
            try:
                await self.telegram.send_message(
                    conv.chat_id,
                    "⚠ the interrupted turn couldn't be resumed — "
                    "please resend your last message",
                    thread_id=conv.thread_id,
                )
            except Exception:
                # an undeliverable notice leaves the user unaware —
                # keep the marker so the next boot can still deliver
                # the prompt itself
                logger.exception(
                    "replay-failure notice failed for %s", conv.conv_key
                )
                return
            # a timed-out resume is "not yet", not "gone" — keep
            # the prompt so the next boot (or the next parked message)
            # retries it; a resend overwrites the row before then
            if isinstance(exc, TimeoutError):
                return
            self.store.set_pending_prompt(
                conv.conv_key, conv.session_id, None
            )
            if self.queued_turns.get(conv.conv_key):
                # the marker was the only thing the backlog waited on —
                # terminal failure ends the wait, so flush now instead of
                # parking the user's messages behind nothing
                try:
                    drain = asyncio.create_task(
                        self._drain_queue(conv.conv_key)
                    )
                except RuntimeError:
                    return
                self.background_tasks.add(drain)
                drain.add_done_callback(self.background_tasks.discard)

    def _on_local_prompt_state(
        self, session_id: str, prompt: str | None
    ) -> None:
        conv = self.store.get_conversation_for_session(session_id)
        if conv is not None:
            self.store.set_pending_prompt(conv.conv_key, conv.session_id, prompt)
            if prompt is None and self.queued_turns.get(conv.conv_key):
                # a local turn that outlived its watcher still queues —
                # the turn-settle hook is the only drain trigger left
                try:
                    drain = asyncio.create_task(
                        self._drain_queue(conv.conv_key)
                    )
                except RuntimeError:
                    return
                self.background_tasks.add(drain)
                drain.add_done_callback(self.background_tasks.discard)
        self._sync_bridge_busy_marker()

    def _sync_bridge_busy_marker(self) -> None:
        marker = _REPO_ROOT / ".bridge-busy"
        try:
            busy = any(
                session.pending_prompt is not None
                for session in self.local.sessions.values()
            )
            if busy:
                if not marker.exists():
                    marker.touch()
            else:
                marker.unlink(missing_ok=True)
        except Exception:
            logger.exception("failed to sync bridge busy marker")

    def _on_local_mode_change(self, session_id: str, mode: str) -> None:
        conv = self.store.get_conversation_for_session(session_id)
        if conv is None:
            return
        # skip only when both views already agree: a legacy per-topic
        # override equal to `mode` masks a stale chat default in the merged
        # view (and vice versa). update_chat_settings writes chat-wide like
        # /mode and clears the topic row's field.
        if (
            self.store.get_settings(conv.conv_key).devin_mode == mode
            and self.store.get_settings(Store.settings_key(conv.conv_key)).devin_mode
            == mode
        ):
            return
        self.store.update_chat_settings(conv.conv_key, devin_mode=mode)

    def _local_resume_config(self, session_id: str) -> dict | None:
        conv = self.store.get_conversation_for_session(session_id)
        if conv is None:
            return None
        settings = self.store.get_settings(conv.conv_key)
        return {
            "mode": settings.devin_mode,
            "model": settings.local_model,
            "thought_level": settings.thought_level,
        }

    def _local_rate_limit_policy(
        self, session_id: str
    ) -> tuple[str | None, str | None] | None:
        conv = self.store.get_conversation_for_session(session_id)
        if conv is None:
            return None
        settings = self.store.get_settings(conv.conv_key)
        return (
            settings.rate_limit_policy or "ask",
            settings.fallback_model,
        )

    def _steers_local(self, conv_key: str) -> bool:
        """True when a config write reaches a local host session — the
        chat's forward-looking platform, or the session running right
        now (the platform can flip away while a local session lives,
        and writes apply to the live one either way)."""
        if self.store.get_settings(conv_key).platform == "local":
            return True
        conversation = self.store.get_conversation(conv_key)
        return conversation is not None and is_local(conversation.session_id)

    async def _retry_announce_update(self) -> None:
        for delay in _ANNOUNCE_RETRY_DELAYS:
            await asyncio.sleep(delay)
            if await self._announce_update():
                return
        await self._announce_update()

    async def _announce_update(self) -> bool:
        """Return True once the pending marker is consumed (sent or given up)."""
        try:
            marker = _REPO_ROOT / ".self-update-pending"
            if not marker.exists():
                return True
            lines = marker.read_text(encoding="utf-8").splitlines()
            old = lines[0].strip() if len(lines) > 0 else "?"
            new = lines[1].strip() if len(lines) > 1 else "?"
            target = lines[2].strip() if len(lines) > 2 else ""
            attempts = int(lines[3]) if len(lines) > 3 and lines[3].strip() else 0
            if attempts >= _ANNOUNCE_MAX_ATTEMPTS:
                marker.unlink()
                logger.warning("giving up on self-update announcement")
                return True
            marker.write_text(
                f"{old}\n{new}\n{target}\n{attempts + 1}\n", encoding="utf-8"
            )
            text = f"Bridge updated {old[:7]} → {new[:7]} and back online."
            try:
                _, log = await self._run_command(
                    ["git", "log", "--oneline", f"{old}..{new}"], _REPO_ROOT
                )
                log_lines = _sanitize_update_output(log.strip()).splitlines()[:10]
                if log_lines:
                    text += "\n```\n" + "\n".join(log_lines) + "\n```"
            except Exception:
                logger.warning("failed to build update changelog", exc_info=True)
            if target:
                chat_part, _, thread_part = target.partition(":")
                await self.telegram.send_markdown(
                    int(chat_part),
                    text,
                    thread_id=int(thread_part) if thread_part else None,
                )
            else:
                try:
                    await self.notify(
                        text,
                        chat_id=None,
                        thread_id=None,
                        silent=True,
                        markdown=True,
                    )
                except ValueError:
                    logger.info("update installed but no home chat configured")
            marker.unlink()
            return True
        except Exception:
            logger.warning("failed to announce self-update", exc_info=True)
            return False

    async def shutdown(self) -> None:
        self.shutting_down = True
        for task in self.debounce_tasks.values():
            task.cancel()
        if self.debounce_tasks:
            await asyncio.gather(*self.debounce_tasks.values(), return_exceptions=True)
        conv_keys = set(self.queued_turns) | set(self.pending_turns)
        for conv_key in conv_keys:
            queued = self.queued_turns.pop(conv_key, [])
            pending = self.pending_turns.pop(conv_key, [])
            for message, text, attachment, uids in self._coalesce_turns(
                [*queued, *pending]
            ):
                try:
                    await self.handle_user_turn(
                        message,
                        text,
                        attachment=attachment,
                        message_ids=self._turn_message_ids(uids),
                    )
                    self._consume_pending_turns(uids)
                except Exception as exc:
                    retryable = not _terminal(exc)
                    # read the marks before a terminal consume drops the
                    # update→message index they are resolved from
                    turn_mids = self._turn_message_ids(uids)
                    if not retryable:
                        # a dead turn must not replay at boot either
                        self._consume_pending_turns(uids)
                    logger.exception(
                        "Failed to deliver queued Telegram turn for %s",
                        conv_key,
                    )
                    # unconsumed pending_update rows replay at next boot —
                    # the failure is terminal only when they were dropped
                    await self._report_processing_failure(
                        {"message": message},
                        exc,
                        retryable=retryable,
                        message_ids=turn_mids,
                    )
        for task in self.watchers.values():
            task.cancel()
        if self.watchers:
            await asyncio.gather(*self.watchers.values(), return_exceptions=True)
        if self._janitor_task is not None:
            self._janitor_task.cancel()
            await asyncio.gather(self._janitor_task, return_exceptions=True)
            self._janitor_task = None
        if self._gh_watch_task is not None:
            self._gh_watch_task.cancel()
            await asyncio.gather(self._gh_watch_task, return_exceptions=True)
            self._gh_watch_task = None
        for task in self._worker_tasks:
            task.cancel()
        if self._worker_tasks:
            await asyncio.gather(*self._worker_tasks, return_exceptions=True)
            self._worker_tasks = []
        for task in self.background_tasks:
            task.cancel()
        if self.background_tasks:
            await asyncio.gather(*self.background_tasks, return_exceptions=True)
        await self.local.aclose()
        await self.devin.close()
        await self.telegram.close()
        if self._transcription_client is not None:
            await self._transcription_client.aclose()
        if self._crawl_client is not None:
            await self._crawl_client.aclose()
        self.store.close()

    async def handle_update(self, update: Mapping[str, object]) -> None:
        update_id = update.get("update_id")
        if not isinstance(update_id, int):
            return
        # dedupe marker + durable payload in one transaction — a restart
        # between here and dispatch replays the row at startup instead of
        # losing an update Telegram already thinks was accepted
        if not self.store.mark_update_seen(
            update_id, json.dumps(update, default=str)
        ):
            return
        if not self._worker_tasks and not self.shutting_down:
            self._worker_tasks = [
                asyncio.create_task(self._update_worker())
                for _ in range(_UPDATE_CONCURRENCY)
            ]
        # Blocks when the bounded queue is full: webhook callers get
        # backpressure instead of an unbounded pile of pending tasks.
        try:
            await self._update_queue.put(update)
        except asyncio.CancelledError:
            # Cancelled while suspended on a full queue: the update was never
            # enqueued, so release the dedup marker or Telegram's retry is
            # silently dropped.
            self.store.unmark_update_seen(update_id)
            raise

    async def _update_worker(self) -> None:
        while True:
            update = await self._update_queue.get()
            try:
                await self._dispatch_update(update)
            except Exception:
                logger.exception("Telegram update worker dispatch failed")
            finally:
                update_id = update.get("update_id")
                # rows still staged for delivery keep their durable entry so
                # a restart replays them; cleared by _consume_pending_turns
                if isinstance(update_id, int) and update_id not in self._update_conv:
                    self.store.delete_pending_update(update_id)
                self._update_queue.task_done()

    async def _dispatch_update(
        self, update: Mapping[str, object], *, replayed: bool = False
    ) -> None:
        metrics.incr("updates")
        try:
            callback = _mapping(update.get("callback_query"))
            if callback:
                await self.handle_callback(callback)
                return
            reaction = _mapping(update.get("message_reaction"))
            if reaction:
                await self.handle_reaction(reaction)
                return
            edited = _mapping(update.get("edited_message"))
            if edited:
                update_id = update.get("update_id")
                await self.handle_edited_message(
                    edited,
                    update_id=update_id if isinstance(update_id, int) else None,
                )
                return
            message = _mapping(update.get("message")) or _mapping(
                update.get("channel_post")
            )
            if message:
                update_id = update.get("update_id")
                await self.handle_message(
                    message,
                    update_id=update_id if isinstance(update_id, int) else None,
                    replayed=replayed,
                )
        except Exception as exc:
            metrics.incr("errors")
            logger.exception("Failed to process Telegram update")
            await self._report_processing_failure(update, exc)

    async def handle_message(
        self,
        message: Mapping[str, object],
        *,
        update_id: int | None = None,
        replayed: bool = False,
    ) -> None:
        sender = _mapping(message.get("from"))
        chat = _mapping(message.get("chat"))
        user_id = _int(sender.get("id"))
        chat_id = _int(chat.get("id"))
        topic_created = _mapping(message.get("forum_topic_created"))
        if topic_created:
            thread_id = _thread_id(message)
            if thread_id is not None:
                key = (chat_id, thread_id)
                if bool(topic_created.get("is_name_implicit")):
                    if len(self.implicit_topics) < _MAX_IMPLICIT_TOPICS:
                        self.implicit_topics[key] = time.time()
                else:
                    self.implicit_topics.pop(key, None)
        if any(
            message.get(field) is not None
            for field in (
                "forum_topic_created",
                "forum_topic_edited",
                "forum_topic_closed",
                "forum_topic_reopened",
            )
        ):
            return
        if not is_allowed(message, self.settings, self.approved_users):
            key = (user_id, chat_id)
            if (
                chat.get("type") == "private"
                and self.settings.admin_user_ids
            ):
                prompted_at = self.access_prompted.get(user_id)
                if (
                    prompted_at is None
                    or time.time() - prompted_at >= 86400
                ):
                    self.access_prompted[user_id] = time.time()
                    await self.send_markup(
                        message,
                        "You're not authorized.",
                        {
                            "inline_keyboard": [[
                                {
                                    "text": "Request access",
                                    "callback_data": "acc:req",
                                }
                            ]]
                        },
                    )
            elif key not in self.denied_notices:
                self.denied_notices[key] = time.time()
                await self._send_to_ids(
                    chat_id,
                    f"This bot is private. Your user id is {user_id}.",
                )
            logger.warning("Rejected Telegram message user=%s chat=%s", user_id, chat_id)
            return
        if not replayed:
            # a live message — text, media, or command — proves the
            # conversation's telegram target still exists, so clear a
            # stale gone mark and watchers may arm again; queued or
            # startup replays must not resurrect delivery to a
            # deleted topic
            self.store.delete_setting(
                f"tg_gone:{self._conversation_key(message)}"
            )
        self.store.bump_user_stats(user_id, messages=1)
        # mark pushed only on success — a failed push retries on the
        # next message instead of leaving the stale shared menu
        if (
            chat.get("type") == "private"
            and chat_id not in self._menu_pushed
            and await self.push_chat_menu(chat_id)
        ):
            self._menu_pushed.add(chat_id)
        if not should_respond_in_group(
            message,
            self.bot_username,
            self.settings.free_response_chats,
        ):
            return
        text = _expand_text_links(message, "text")
        if not text:
            text = _expand_text_links(message, "caption") or ""
        if chat.get("type") in {"group", "supergroup"}:
            text = strip_bot_mention(text, self.bot_username)
        if not text.startswith("/"):
            text = self._contextualize_message(message, text)
        if text.startswith("/"):
            command = _command_name(text)
            if command in {
                "new",
                "resume",
                "retry",
                "steer",
                "stop",
                "cancel",
                "playbook",
                "close",
                "rename",
                "settings",
                "repos",
                "platform",
                "mode",
                "acu",
                "tags",
                "secrets",
                "knowledge",
                "snapshot",
                "crawl",
                "usage",
                "users",
                "revoke",
            }:
                async with self._lock(self._conversation_key(message)):
                    await handle_command(self, message, text)
            else:
                # unknown slash command — /goal, /fast, skills: forwarded
                # to a local session as a plain prompt, and on a local
                # chat with no session it creates one. Serialize on the
                # conversation lock like /new: two racing forwards would
                # both see no conversation and spawn orphan ACP processes
                cmd_key = self._conversation_key(message)
                conv = self.store.get_conversation(cmd_key)
                if (
                    conv is not None and is_local(conv.session_id)
                ) or (
                    conv is None
                    and self.store.get_settings(cmd_key).platform == "local"
                ):
                    async with self._lock(cmd_key):
                        await handle_command(self, message, text)
                else:
                    await handle_command(self, message, text)
            return
        if self._rate_limited(user_id):
            now = time.monotonic()
            if now - self.rate_warnings.get(user_id, 0) >= 60:
                self.rate_warnings[user_id] = now
                await self.telegram.send_message(
                    chat_id,
                    "⏳ Slow down — try again in a moment.",
                    thread_id=_thread_id(message),
                )
            return
        attachment = await self._attachment(message)
        if attachment is not None and self.settings.transcription_enabled:
            transcript = await self._transcribe(message, attachment)
            if transcript is not None:
                text = (
                    f"Voice note transcript:\n{transcript}"
                    + (f"\n\n{text}" if text else "")
                )
                if not self.settings.telegram_attach_voice:
                    attachment = None
        if not text and attachment is None:
            await self.telegram.send_message(
                chat_id,
                "ℹ Unsupported message type — send text, a photo, a document, or a voice note.",
                thread_id=_thread_id(message),
            )
            return
        await self._queue_turn(
            message, text, attachment, update_id=update_id, replayed=replayed
        )

    async def _queue_turn(
        self,
        message: Mapping[str, object],
        text: str,
        attachment: Attachment | None,
        *,
        update_id: int | None = None,
        replayed: bool = False,
    ) -> None:
        conv_key = self._conversation_key(message)
        uids = [update_id] if update_id is not None else []
        message_id = _int(message.get("message_id"))
        if update_id is not None:
            self._update_conv[update_id] = conv_key
            if message_id:
                self._update_msg[update_id] = message_id
        # replayed update for a turn Devin already received — message_ids
        # are monotone per chat so anything at or below the marker was
        # already delivered. Only safe during replay: live dispatch runs
        # on concurrent workers, so a slow message can legitimately arrive
        # at the queue behind a newer one
        raw_marker = self.store.get_setting(f"sent_turn:{conv_key}")
        sent_marker = int(raw_marker) if raw_marker and raw_marker.isdigit() else 0
        if replayed and message_id and sent_marker and message_id <= sent_marker:
            self._consume_pending_turns(uids)
            return
        pending = self.pending_turns.setdefault(conv_key, [])
        if attachment is not None and any(
            fragment_attachment is not None
            for _, _, fragment_attachment, _ in pending
        ):
            await self._flush_pending(conv_key)
            pending = self.pending_turns.setdefault(conv_key, [])
        if len(pending) >= _MAX_PENDING_FRAGMENTS:
            # Install the new list with this fragment first so a concurrent
            # fragment cannot overtake it while the overflow batch flushes.
            overflow = pending
            self.pending_turns[conv_key] = [(message, text, attachment, uids)]
            pending = self.pending_turns[conv_key]
            await self._flush_fragments(conv_key, overflow)
        else:
            pending.append((message, text, attachment, uids))
        # receipt mark — the second-checkmark stand-in. The fragment is
        # staged first so a stalled reaction cannot let a later update
        # overtake this one in the turn order. No checkmark emoji exists
        # in Telegram's reaction whitelist, so 🫡 carries the meaning.
        if message_id:
            await self._react(
                _int(_mapping(message.get("chat")).get("id")),
                message_id,
                "🫡",
            )
        # replayed turns wait for the startup flush so a following edit
        # update still lands on the staged fragment before anything sends
        if replayed:
            return
        if self.settings.telegram_debounce_seconds <= 0:
            await self._flush_pending(conv_key)
            return
        existing = self.debounce_tasks.get(conv_key)
        if existing is not None and not existing.done():
            existing.cancel()
        task = asyncio.create_task(self._debounce_flush(conv_key))
        self.debounce_tasks[conv_key] = task

    async def _debounce_flush(self, conv_key: str) -> None:
        try:
            await asyncio.sleep(self.settings.telegram_debounce_seconds)
            await self._flush_pending(conv_key)
        except asyncio.CancelledError:
            return
        finally:
            current = self.debounce_tasks.get(conv_key)
            if current is asyncio.current_task():
                self.debounce_tasks.pop(conv_key, None)

    async def _flush_pending(self, conv_key: str) -> None:
        await self._flush_fragments(
            conv_key, self.pending_turns.pop(conv_key, [])
        )

    async def _flush_fragments(
        self, conv_key: str, fragments: list[TurnFragment]
    ) -> None:
        if not fragments:
            return
        for fragment_message, *_ in fragments:
            chat_id = _int(_mapping(fragment_message.get("chat")).get("id"))
            message_id = _int(fragment_message.get("message_id"))
            if message_id:
                self.store.index_message(chat_id, message_id, conv_key)
        message = fragments[-1][0]
        try:
            text = "\n\n".join(value for _, value, *_ in fragments if value)
            attachment = next(
                (value for _, _, value, _ in fragments if value is not None),
                None,
            )
            turn = (
                message,
                text,
                attachment,
                [uid for *_, uid_list in fragments for uid in uid_list],
            )
            conversation = self.store.get_conversation(conv_key)
            if (
                self.settings.telegram_queue_while_busy
                and not self.shutting_down
                # local slash commands still steer — queueing them
                # would lock /goal pause|resume|clear out for the whole
                # run. Ordinary text queues like cloud sessions: users
                # reported mid-turn messages injected as steers they
                # never intended
                and not (
                    conversation is not None
                    and is_local(conversation.session_id)
                    and text.startswith("/")
                )
                and self._conversation_busy(conv_key)
            ):
                queue = self.queued_turns.setdefault(conv_key, [])
                if len(queue) >= _MAX_QUEUED_TURNS:
                    await self.telegram.send_message(
                        _int(_mapping(message.get("chat")).get("id")),
                        "⚠ Too many queued messages — please wait for the "
                        "current turn to finish.",
                        thread_id=_thread_id(message),
                    )
                else:
                    queue.append(turn)
                    for mid in self._turn_message_ids(turn[3]) or [
                        _int(message.get("message_id"))
                    ]:
                        if mid:
                            await self.telegram.react(
                                _int(_mapping(message.get("chat")).get("id")),
                                mid,
                                "🤔",
                            )
                    if (
                        conversation is not None
                        and is_local(conversation.session_id)
                        and conversation.pending_prompt is not None
                    ):
                        sess = self.local.sessions.get(
                            conversation.session_id
                        )
                        if sess is None or not sess.running:
                            # the owed prompt has no active recovery —
                            # the session object is gone (restart,
                            # eviction) or idle — so parking here would
                            # deadlock the chat behind a marker nothing
                            # consumes. Replaying it owns the resend; the
                            # settle hook drains the backlog after
                            try:
                                recovery = asyncio.create_task(
                                    self._replay_pending_prompt(conversation)
                                )
                            except RuntimeError:
                                pass
                            else:
                                self.background_tasks.add(recovery)
                                recovery.add_done_callback(
                                    self.background_tasks.discard
                                )
                return
            queued = self.queued_turns.pop(conv_key, [])
            batches = self._coalesce_turns([*queued, turn])
            while batches:
                batch = batches[0]
                batch_message, batch_text, batch_attachment, batch_uids = batch
                if (
                    self.settings.telegram_queue_while_busy
                    and not self.shutting_down
                    and conversation is not None
                    # /-commands still steer mid-flush — parking them
                    # would lock /goal controls out for the whole run
                    and not (
                        is_local(conversation.session_id)
                        and batch_text.startswith("/")
                    )
                    and self._conversation_busy(conv_key)
                ):
                    # a batch sent this flush made the session busy
                    # (e.g. a local prompt now writing to ACP) — park the
                    # rest behind it instead of chaining them invisibly
                    self.queued_turns[conv_key] = [
                        *batches,
                        *self.queued_turns.get(conv_key, []),
                    ]
                    chat = _int(_mapping(message.get("chat")).get("id"))
                    for parked in batches:
                        for mid in self._turn_message_ids(parked[3]):
                            if mid:
                                await self.telegram.react(chat, mid, "🤔")
                    return
                batches.pop(0)
                if batches:
                    self.queued_turns[conv_key] = batches
                else:
                    self.queued_turns.pop(conv_key, None)
                try:
                    await self.handle_user_turn(
                        batch_message,
                        batch_text,
                        attachment=batch_attachment,
                        message_ids=self._turn_message_ids(batch_uids),
                    )
                    self._consume_pending_turns(batch_uids)
                except Exception as exc:
                    retryable = not _terminal(exc)
                    # read the marks before a terminal consume drops the
                    # update→message index they are resolved from
                    turn_mids = self._turn_message_ids(batch_uids)
                    if retryable:
                        self.queued_turns[conv_key] = [
                            batch,
                            *self.queued_turns.get(conv_key, []),
                        ]
                    else:
                        # a dead turn must not replay at boot either
                        self._consume_pending_turns(batch_uids)
                    logger.exception(
                        "Failed to flush queued Telegram turn for %s",
                        conv_key,
                    )
                    await self._report_processing_failure(
                        {"message": batch_message},
                        exc,
                        retryable=retryable,
                        message_ids=turn_mids,
                    )
                    return
                batches = self._coalesce_turns(self.queued_turns.pop(conv_key, []))
        except Exception as exc:
            retryable = not _terminal(exc)
            uids = [uid for *_, uid_list in fragments for uid in uid_list]
            turn_mids = self._turn_message_ids(uids)
            if not retryable:
                # a dead turn must not replay at boot either
                self._consume_pending_turns(uids)
            logger.exception("Failed to flush Telegram turn for %s", conv_key)
            await self._report_processing_failure(
                {"message": message},
                exc,
                retryable=retryable,
                message_ids=turn_mids,
            )

    def _schedule_rate_limit_retry(
        self, session_id: str, prompt: str, reset_at: float | None
    ) -> None:
        async def retry() -> None:
            await asyncio.sleep(
                max(0.0, (reset_at or time.time() + 60) - time.time())
            )
            try:
                await self.local.send_message(session_id, prompt)
            except Exception:
                logger.exception("rate-limit retry failed for %s", session_id)

        task = asyncio.create_task(retry())
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)

    def _conversation_busy(self, conv_key: str) -> bool:
        conversation = self.store.get_conversation(conv_key)
        if conversation is None:
            return False
        if is_local(conversation.session_id):
            # the durable restart-replay marker first: a turn is still
            # owed when the live session object is gone — process crash,
            # bridge restart, eviction, or the session/load window at
            # startup. Without it a message landing in that window reads
            # as "not busy" and steers into the replayed turn (or races
            # it as a fresh prompt), cancelling in-flight work
            if conversation.pending_prompt is not None:
                return True
            # a CLI turn can outlive its watcher — without this check a
            # long-running goal stops queueing and follow-ups steer into
            # it uninvited. `running` (not just `inflight`) also covers a
            # turn still chained behind tail: it clears its inflight and
            # pending markers when the owner settles, before it writes
            sess = self.local.sessions.get(conversation.session_id)
            if sess is not None and (
                sess.running or sess.pending_prompt is not None
            ):
                return True
        task = self.watchers.get(conversation.session_id)
        watcher = self.active_watchers.get(conversation.session_id)
        return (
            task is not None
            and not task.done()
            and watcher is not None
            and (
                watcher.last_status is None
                or watcher.last_status in ACTIVE_STATUSES
            )
        )

    def _consume_pending_turns(self, uids: list[int]) -> None:
        # the turn reached Devin — drop its durable rows so a restart does
        # not replay updates that were already delivered
        for uid in uids:
            self.store.delete_pending_update(uid)
            self._update_conv.pop(uid, None)
            self._update_msg.pop(uid, None)

    def _turn_message_ids(self, uids: list[int]) -> list[int]:
        # every user message that fed the turn gets the finish mark, not
        # just the one that triggered it
        return list(
            dict.fromkeys(
                self._update_msg[uid] for uid in uids if uid in self._update_msg
            )
        )

    def _coalesce_turns(self, turns: list[QueuedTurn]) -> list[QueuedTurn]:
        groups: list[list[QueuedTurn]] = []
        for turn in turns:
            group = groups[-1] if groups else []
            if group and turn[2] is not None and any(
                item[2] is not None for item in group
            ):
                group = []
            if group and any(
                _int(_mapping(item[0].get("from")).get("id"))
                != _int(_mapping(turn[0].get("from")).get("id"))
                for item in group
            ):
                # a merged batch carries the last fragment's sender — mixing
                # senders would deliver one user's text under another's
                # identity, and the local operator gate trusts that identity
                group = []
            if not group:
                groups.append(group)
            group.append(turn)
        batches: list[QueuedTurn] = []
        for group in groups:
            for merged_message, *_ in group[:-1]:
                merged_chat_id = _int(
                    _mapping(merged_message.get("chat")).get("id")
                )
                merged_message_id = _int(merged_message.get("message_id"))
                if merged_message_id:
                    self.store.index_message(
                        merged_chat_id,
                        merged_message_id,
                        self._conversation_key(merged_message),
                    )
            batches.append((
                group[-1][0],
                "\n\n".join(text for _, text, *_ in group if text),
                next(
                    (value for _, _, value, _ in group if value is not None),
                    None,
                ),
                [uid for *_, uid_list in group for uid in uid_list],
            ))
        return batches

    async def _drain_queue(self, conv_key: str) -> None:
        try:
            if conv_key in self.draining or self._conversation_busy(conv_key):
                return
            self.draining.add(conv_key)
            queued = self.queued_turns.pop(conv_key, [])
            if not queued or self._conversation_busy(conv_key):
                if queued:
                    self.queued_turns[conv_key] = queued
                return
            batches = self._coalesce_turns(queued)
            while batches:
                batch = batches.pop(0)
                if batches:
                    self.queued_turns[conv_key] = batches
                else:
                    self.queued_turns.pop(conv_key, None)
                message, text, attachment, uids = batch
                if self._conversation_busy(conv_key):
                    self.queued_turns[conv_key] = [
                        batch,
                        *self.queued_turns.get(conv_key, []),
                    ]
                    return
                try:
                    await self.handle_user_turn(
                        message,
                        text,
                        attachment=attachment,
                        message_ids=self._turn_message_ids(uids),
                    )
                    self._consume_pending_turns(uids)
                except Exception as exc:
                    retryable = not _terminal(exc)
                    turn_mids = self._turn_message_ids(uids)
                    if retryable:
                        self.queued_turns[conv_key] = [
                            batch,
                            *self.queued_turns.get(conv_key, []),
                        ]
                    else:
                        # a dead turn must not replay at boot either
                        self._consume_pending_turns(uids)
                    logger.exception(
                        "Failed to drain Telegram turn for %s",
                        conv_key,
                    )
                    await self._report_processing_failure(
                        {"message": message},
                        exc,
                        retryable=retryable,
                        message_ids=turn_mids,
                    )
                    return
                batches = self._coalesce_turns(self.queued_turns.pop(conv_key, []))
        finally:
            self.draining.discard(conv_key)

    def clear_queued_turns(self, conv_key: str) -> None:
        dropped = [
            uid
            for *_, uid_list in (
                *self.queued_turns.pop(conv_key, []),
                *self.pending_turns.pop(conv_key, []),
            )
            for uid in uid_list
        ]
        if dropped:
            self._consume_pending_turns(dropped)
        task = self.debounce_tasks.pop(conv_key, None)
        if task is not None and not task.done():
            task.cancel()

    def queued_count(self, conv_key: str) -> int:
        return len(self.queued_turns.get(conv_key, [])) + len(
            self.pending_turns.get(conv_key, [])
        )

    async def _janitor(self) -> None:
        while True:
            await asyncio.sleep(_JANITOR_INTERVAL_SECONDS)
            try:
                self._sync_bridge_busy_marker()
                now_monotonic = time.monotonic()
                for user_id, window in list(self.rate_windows.items()):
                    while window and window[0] <= now_monotonic - 60:
                        window.popleft()
                    if not window:
                        self.rate_windows.pop(user_id, None)
                for user_id, warned_at in list(self.rate_warnings.items()):
                    if now_monotonic - warned_at >= 300:
                        self.rate_warnings.pop(user_id, None)
                now_wall = time.time()
                for user_id, prompted_at in list(self.access_prompted.items()):
                    if now_wall - prompted_at >= 86400:
                        self.access_prompted.pop(user_id, None)
                for key, noticed_at in list(self.denied_notices.items()):
                    if now_wall - noticed_at >= 86400:
                        self.denied_notices.pop(key, None)
                for key, created_at in list(self.implicit_topics.items()):
                    if now_wall - created_at >= 86400:
                        self.implicit_topics.pop(key, None)
                self.store.cleanup_message_index()
                self.store.cleanup_long_texts()
                self.store.cleanup_reports()
                self.store.cleanup_local_events()
                await self._redeliver_backlog()
            except Exception:
                logger.exception("Janitor sweep failed")

    def _on_local_emit(self, session_id: str) -> None:
        # a live local turn keeps emitting after its watcher exits — restart
        # delivery on the next event instead of waiting for the janitor
        if self.shutting_down:
            return
        sess = self.local.sessions.get(session_id)
        if (
            sess is None
            or sess.dead
            or sess.replaying
            or sess.suppressed_inflight
        ):
            return
        watcher = self.watchers.get(session_id)
        if watcher is not None and not watcher.done():
            return
        conv = self.store.get_conversation_for_session(session_id)
        if conv is None:
            return
        task = asyncio.create_task(
            self.start_watcher(
                conv,
                resume_from=conv.created_at,
                trigger_message_id=conv.last_user_message_id,
                trigger_at=conv.updated_at,
            )
        )
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)

    def _on_local_permission(self, session_id: str, msg: dict) -> None:
        if self.shutting_down:
            self.local.reject_permission(session_id, msg.get("id"))
            return
        task = asyncio.create_task(self._send_permission_prompt(session_id, msg))
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)

    async def _send_permission_prompt(self, session_id: str, msg: dict) -> None:
        """Surface an ACP session/request_permission as approve/reject
        buttons; fails closed (reject/cancel) when no conversation is
        mapped or the prompt can't be delivered — an unreviewable host
        action must never be auto-allowed."""
        # ACP request ids may be UUID strings, not ints — echo verbatim
        req_id = msg.get("id")
        conv = self.store.get_conversation_for_session(session_id)
        options = self.local.permission_options(msg)
        if conv is None or not options:
            self.local.reject_permission(session_id, req_id)
            return
        tool = _mapping(_mapping(msg.get("params")).get("toolCall"))
        what = str(tool.get("title") or tool.get("kind") or "an action")
        choice_ids = [self.new_choice_id() for _ in options]
        markup = {
            "inline_keyboard": [
                [{"text": label[:60], "callback_data": cid}]
                for (_, label), cid in zip(options, choice_ids)
            ]
        }
        who = " — local operators decide" if self.settings.local_operator_ids else ""
        try:
            results = await self.telegram.send_markdown(
                conv.chat_id,
                f"🔐 Permission requested: {what}{who}",
                thread_id=conv.thread_id,
                reply_markup=markup,
            )
        except (httpx.HTTPError, RuntimeError):
            self.local.reject_permission(session_id, req_id)
            return
        message_id = _sent_message_id(results)
        # b64url(JSON) keeps any JSON id type verbatim through callback_data
        # — a raw `id:option` string loses types (digit strings) and breaks
        # on ids containing colons
        enc = base64.urlsafe_b64encode(json.dumps(req_id).encode()).decode()
        for (option_id, _label), cid in zip(options, choice_ids):
            self.store.add_choice(
                cid,
                conv.conv_key,
                session_id,
                conv.chat_id,
                f"__cmd:perm:{enc}:{option_id}",
                message_id,
            )

    async def _redeliver_backlog(self) -> None:
        # a local session can keep accumulating emitted events with no
        # watcher alive to deliver them (watchers close on settle and
        # never restart themselves) — restart delivery when the
        # conversation's persisted cursor fell behind the session's
        # events. Driven by the persisted event rows too, not only the
        # live-process map, so a session unloaded since the restart isn't
        # skipped; resume_from conv.created_at keeps pre-trigger events
        # deliverable (and digested, not flooded). Cloud conversations
        # can't be checked in memory — probe every conversation with no
        # live watcher (recency can't tell whether a remote session kept
        # running); since_event_id filters client-side so any post-cursor
        # devin_message means the cursor fell behind. The probe is gated
        # on the session's updated_at: an unchanged stamp can't hide new
        # devin_messages, so only the one metadata GET runs per sweep per
        # session; probes fan out under a small semaphore instead of
        # running strictly in sequence.
        cloud: list[Conversation] = []
        live_sids: set[str] = set()
        for conv in self.store.list_conversations():
            sid = conv.session_id or ""
            if not sid or self.store.get_setting(f"tg_gone:{conv.conv_key}"):
                continue
            live_sids.add(sid)
            watcher = self.watchers.get(sid)
            if watcher is not None and not watcher.done():
                continue
            if is_local(sid):
                last = conv.last_event_id or "0"
                if not last.isdigit():
                    continue
                live = self.local.sessions.get(sid)
                latest = (
                    live.events[-1].event_id
                    if live is not None and live.events
                    else None
                )
                ahead = bool(
                    latest and latest.isdigit() and int(latest) > int(last)
                )
                if (
                    not ahead
                    and self.store.count_local_events_since(sid, last) == 0
                ):
                    continue
                logger.warning(
                    "undelivered local events on %s — restarting watcher",
                    conv.conv_key,
                )
                await self.start_watcher(
                    conv,
                    resume_from=conv.created_at,
                    trigger_message_id=conv.last_user_message_id,
                    trigger_at=conv.updated_at,
                )
                continue
            cloud.append(conv)
        for stale in set(self._cloud_probe_stamps) - live_sids:
            del self._cloud_probe_stamps[stale]
        probe_sem = asyncio.Semaphore(4)

        async def _probe(conv: Conversation) -> Conversation | None:
            sid = conv.session_id or ""
            async with probe_sem:
                try:
                    meta = await self.devin.get_session(
                        sid,
                        since_event_id=conv.last_event_id,
                        fetch_messages=False,
                    )
                except (
                    RuntimeError,
                    httpx.HTTPError,
                    TypeError,
                    ValueError,
                ) as exc:
                    logger.debug(
                        "cloud backlog probe failed for %s: %s", sid, exc
                    )
                    return None
                stamp = meta.updated_at
                if (
                    stamp is not None
                    and self._cloud_probe_stamps.get(sid) == stamp
                ):
                    return None
                state = meta
                if not state.messages:
                    try:
                        state = await self.devin.get_session(
                            sid, since_event_id=conv.last_event_id
                        )
                    except (
                        RuntimeError,
                        httpx.HTTPError,
                        TypeError,
                        ValueError,
                    ) as exc:
                        logger.debug(
                            "cloud backlog probe failed for %s: %s", sid, exc
                        )
                        return None
            # a post-cursor user_message alone must not restart delivery —
            # the watcher can't advance the cursor on it, so the probe
            # would fire again every sweep
            if not any(
                m.message_type == "devin_message" for m in state.messages
            ):
                if stamp is not None:
                    self._cloud_probe_stamps[sid] = (
                        state.updated_at or stamp
                    )
                return None
            # no stamp while a detected reply is still undelivered: the
            # recovery watcher can die without advancing the cursor, and a
            # recorded stamp would suppress every later re-probe
            return conv

        for conv in await asyncio.gather(*(_probe(c) for c in cloud)):
            if conv is None:
                continue
            logger.warning(
                "undelivered cloud events on %s — restarting watcher",
                conv.conv_key,
            )
            await self.start_watcher(
                conv,
                resume_from=conv.created_at,
                trigger_message_id=conv.last_user_message_id,
                trigger_at=conv.updated_at,
            )

    def rate_limited(self, user_id: int) -> bool:
        return self._rate_limited(user_id)

    async def push_chat_menu(self, chat_id: int) -> bool:
        # private chats get a per-chat autocomplete menu tuned to their
        # settings: local commands appear once /platform local is set,
        # admin commands only for admins; groups keep the shared menu (a
        # chat scope would hand one member's menu to everyone). Pushes are
        # serialized and re-read settings inside the lock, so a /platform
        # change racing a first-contact push always lands last.
        if chat_id <= 0:
            return False
        async with self._menu_lock:
            chat_settings = self.store.get_settings(str(chat_id))
            try:
                await self.telegram.set_my_commands(
                    chat_commands(
                        local=chat_settings.platform == "local",
                        admin=chat_id in self.settings.admin_user_ids,
                    ),
                    {"type": "chat", "chat_id": chat_id},
                )
            except (RuntimeError, httpx.HTTPError) as exc:
                logger.warning("Could not set chat command menu: %s", exc)
                return False
            return True

    def _rate_limited(self, user_id: int) -> bool:
        limit = self.settings.telegram_rate_limit_per_minute
        if limit <= 0 or user_id <= 0:
            return False
        now = time.monotonic()
        window = self.rate_windows.setdefault(user_id, deque())
        while window and window[0] <= now - 60:
            window.popleft()
        if len(window) >= limit:
            return True
        window.append(now)
        return False

    def _contextualize_message(
        self,
        message: Mapping[str, object],
        text: str,
    ) -> str:
        pieces: list[str] = []
        reply = _mapping(message.get("reply_to_message"))
        if reply and not any(
            reply.get(field) is not None
            for field in (
                "forum_topic_created",
                "forum_topic_edited",
                "forum_topic_closed",
                "forum_topic_reopened",
            )
        ):
            reply_sender = _mapping(reply.get("from"))
            is_bot_reply = bool(reply_sender.get("is_bot"))
            same_bot = (
                is_bot_reply
                and _text(reply_sender.get("username")) == self.bot_username
            )
            if not is_bot_reply or same_bot:
                quote = _mapping(message.get("quote"))
                quoted = _text(quote.get("text"))
                if quoted is None:
                    quoted = _expand_text_links(reply, "text")
                if not quoted:
                    quoted = _expand_text_links(reply, "caption")
                if quoted:
                    pieces.append(f'> Re: "{quoted[:300]}"')
        forward = _mapping(message.get("forward_origin"))
        if forward:
            forwarded_text = (
                _expand_text_links(forward, "text")
                or _expand_text_links(forward, "caption")
                or text
            )
            pieces.append(f"Forwarded message:\n{forwarded_text}")
            return "\n\n".join(pieces)
        if pieces:
            pieces.append(text)
            return "\n\n".join(pieces)
        return text

    async def handle_user_turn(
        self,
        message: Mapping[str, object],
        text: str,
        *,
        attachment: tuple[str, bytes, str] | None = None,
        message_ids: list[int] | None = None,
    ) -> None:
        conv_key = self._conversation_key(message)
        async with self._lock(conv_key):
            await self._handle_user_turn_locked(
                message, text, attachment, message_ids=message_ids
            )

    async def _handle_user_turn_locked(
        self,
        message: Mapping[str, object],
        text: str,
        attachment: tuple[str, bytes, str] | None,
        *,
        message_ids: list[int] | None = None,
    ) -> None:
        chat = _mapping(message.get("chat"))
        chat_id = _int(chat.get("id"))
        thread_id = _thread_id(message)
        conv_key = self._conversation_key(message)
        metrics.incr("turns")
        message_id = _int(message.get("message_id"))
        if message_id:
            self.store.index_message(chat_id, message_id, conv_key)
        turn_mids = list(
            dict.fromkeys(
                mid for mid in [*(message_ids or []), message_id] if mid
            )
        )
        conversation = self.store.get_conversation(conv_key)
        if conversation is not None:
            self.store.update_conversation(
                conv_key,
                conversation.session_id,
                last_user_text=text,
                last_user_message_id=message_id,
            )
        await self.telegram.send_chat_action(chat_id, thread_id=thread_id)
        enabled_crawls = self.crawl_sites()
        if enabled_crawls:
            text = await self._append_crawled_content(text, enabled_crawls)
        # decide the receiving backend only after expiry clears the
        # conversation — an expired local session + a /platform flip to
        # cloud must upload, not save a host path the cloud can't read
        if conversation is not None and await self._is_finished(conversation.session_id):
            conversation = None
        if (
            conversation is not None
            and is_local(conversation.session_id)
            and _int(_mapping(message.get("from")).get("id"))
            not in self.settings.local_operator_ids
        ):
            # a local session executes agent turns on the bridge host —
            # only operators may drive one, whoever owns the chat
            await self.send_text(
                message,
                "⛔ This chat's session runs on the bridge host — local operators only.",
                silent=True,
            )
            return
        if attachment is not None:
            filename, content, content_type = attachment
            # sender-controlled filenames go straight into the prompt —
            # strip anything that could smuggle instructions
            display_name = re.sub(r"[^\w .-]", "_", filename)[:80]
            # route by the session's backend, not the current setting — a
            # /platform flip must not misroute files for an existing session
            local_dest = (
                is_local(conversation.session_id)
                if conversation is not None
                else self.store.get_settings(conv_key).platform == "local"
            )
            if local_dest:
                # ACP has no file transfer, but the session runs on this
                # host — save the file and hand it the path instead of
                # uploading to cloud storage (which would defeat local)
                try:
                    dest = self.local.save_attachment(filename, content)
                except OSError:
                    logger.warning("couldn't save local attachment", exc_info=True)
                    text = f"{text}\n\nAttached file: {display_name} (not sent — couldn't save it on the host)".strip()
                else:
                    text = f"{text}\n\nAttached file: {dest} ({display_name} — saved on the bridge host)".strip()
            else:
                url = await self.devin.upload_attachment(filename, content, content_type)
                text = f"{text}\n\nAttached file: {url} ({display_name})".strip()
        if not text:
            text = "Please inspect the attached file."
        sent_at: float | None = None
        if conversation is not None:
            self.store.update_conversation(
                conv_key,
                conversation.session_id,
                last_user_text=text,
                last_user_message_id=message_id,
            )
            try:
                sent_at = time.time()
                await self.send_session_message(conversation.session_id, text)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in {404, 410}:
                    raise
                logger.warning(
                    "Session %s is gone (%s); starting a new one",
                    conversation.session_id,
                    exc.response.status_code,
                )
                conversation = None
            else:
                conversation = self.store.get_conversation(conv_key) or conversation
        if conversation is None:
            title = self.store.get_setting(f"pending_title:{conv_key}")
            conversation = await self.create_session_for_message(
                message,
                preamble_for_platform(
                    self.store.get_settings(conv_key).platform,
                    gh_watch_enabled=self.gh_watch_running(),
                )
                + text,
                title,
                playbook_id=self.store.get_settings(conv_key).default_playbook,
                last_user_text=text,
                start_watcher=False,
                keep_queued=True,
            )
            if conversation is None:
                return
            if thread_id is not None and (chat_id, thread_id) in self.implicit_topics:
                # a pending generated title renames the topic itself once
                # it arrives — naming it from the first prompt line would
                # clobber that with unrelated prompt text
                topic_name = (
                    None
                    if conversation.title_pending
                    else conversation.title
                )
                try:
                    if topic_name:
                        await self.telegram.edit_forum_topic(
                            chat_id,
                            thread_id,
                            topic_name[:128],
                        )
                except RuntimeError:
                    logger.warning(
                        "Failed to rename implicit topic chat=%s thread=%s",
                        chat_id,
                        thread_id,
                    )
                finally:
                    self.implicit_topics.pop((chat_id, thread_id), None)
        # the turn reached Devin (send or session create) — record the
        # highest delivered message_id so a replayed update can be dropped
        # instead of sent twice
        if message_id:
            self.store.set_setting(f"sent_turn:{conv_key}", str(message_id))
        # the agent actually has the text now — eyes per message
        for mid in turn_mids:
            await self._react(chat_id, mid, "👀")
        await self.start_watcher(
            conversation,
            trigger_message_id=message_id,
            trigger_at=sent_at,
            turn_message_ids=turn_mids,
        )

    async def _append_crawled_content(
        self,
        text: str,
        enabled: set[str],
    ) -> str:
        """Crawl enabled URLs in a message and append extracted content."""
        if self._crawl_client is None:
            self._crawl_client = httpx.AsyncClient(
                timeout=15.0,
                limits=httpx.Limits(max_connections=10),
            )
        results = await crawl_text(text, enabled, self._crawl_client)
        blocks: list[str] = []
        for result in results:
            lines = [f"[Crawled {result.site}: {result.url}]", result.text]
            for filename, content, content_type in result.images:
                try:
                    url = await self.devin.upload_attachment(
                        filename, content, content_type
                    )
                except (httpx.HTTPError, TypeError, RuntimeError):
                    continue
                lines.append(f"Attached file: {url} ({filename})")
            blocks.append("\n".join(lines))
        if not blocks:
            return text
        return f"{text}\n\n" + "\n\n".join(blocks) if text else "\n\n".join(blocks)

    async def create_session_for_message(
        self,
        message: Mapping[str, object],
        prompt: str,
        title: str | None,
        *,
        playbook_id: str | None = None,
        last_user_text: str | None = None,
        start_watcher: bool = True,
        keep_queued: bool = False,
        suppress_prompt: bool = False,
    ) -> Conversation | None:
        chat = _mapping(message.get("chat"))
        chat_id = _int(chat.get("id"))
        thread_id = _thread_id(message)
        conv_key = Store.conv_key(
            chat_id,
            thread_id,
            is_forum=is_topic_chat(message),
        )
        extra = self.settings.devin_session_instructions.strip()
        if extra:
            prompt = f"{extra}\n\n{prompt}"
        conv_settings = self.store.get_settings(conv_key)
        if conv_settings.platform == "local":
            sender_id = _int(_mapping(message.get("from")).get("id"))
            if sender_id not in self.settings.local_operator_ids:
                # the local backend runs devin acp on the bridge host —
                # operator-only, regardless of who configured the chat
                await self.send_text(
                    message,
                    "⛔ Local sessions run on the bridge host — local operators only.",
                    silent=True,
                )
                return None
            # local CLI sessions don't take the cloud session options
            ignored = [
                name
                for name, value in [
                    ("playbook", playbook_id),
                    ("repos", conv_settings.repo_list),
                    ("acu", conv_settings.acu_limit),
                    ("tags", conv_settings.tag_list),
                    ("secrets", conv_settings.secret_id_list),
                    ("knowledge", conv_settings.knowledge_id_list),
                    ("snapshot", conv_settings.snapshot_id),
                    ("unlisted", conv_settings.unlisted),
                    ("idempotent", conv_settings.idempotent),
                ]
                # explicit off is still an option the backend ignores
                if value is not None
            ]
            if ignored:
                await self.send_text(
                    message,
                    "⚠ local sessions ignore cloud options: "
                    + ", ".join(ignored),
                    silent=True,
                )
            session_id, session_url = await self.local.create_session(
                prompt,
                title,
                mode=conv_settings.devin_mode,
                model=conv_settings.local_model,
                thought_level=conv_settings.thought_level,
                suppress_first=suppress_prompt,
            )
        else:
            devin_mode = conv_settings.devin_mode
            if self.devin.v3_enabled and devin_mode:
                modes = await self.devin.devin_modes()
                # an empty probe (transient failure) is not an
                # authoritative mode list — it can't veto org-specific
                # modes. It still vetoes ACP session modes: a mode like
                # 'bypass' can only ever come from /platform local and
                # 422s the cloud create
                if (modes and devin_mode not in modes) or (
                    not modes and devin_mode in ACP_SESSION_MODES
                ):
                    try:
                        await self.send_text(
                            message,
                            f"⚠ mode {devin_mode} isn't available for cloud "
                            "sessions — using the org default",
                            silent=True,
                        )
                    except Exception:
                        logger.warning(
                            "Failed to send warning for unsupported cloud mode %s",
                            devin_mode,
                            exc_info=True,
                        )
                    devin_mode = None
            session_id, session_url = await self.devin.create_session(
                prompt,
                title,
                playbook_id,
                devin_mode=devin_mode,
                repos=conv_settings.repo_list,
                platform=conv_settings.platform,
                acu_limit=conv_settings.acu_limit,
                tags=conv_settings.tag_list,
                secret_ids=conv_settings.secret_id_list,
                knowledge_ids=conv_settings.knowledge_id_list,
                snapshot_id=conv_settings.snapshot_id,
                unlisted=conv_settings.unlisted,
                idempotent=conv_settings.idempotent,
            )
        metrics.incr(
            "sessions_local" if is_local(session_id) else "sessions_cloud"
        )
        self.store.delete_setting(f"pending_title:{conv_key}")
        stored_title = (
            title
            if title is not None
            else f"{PLACEHOLDER_TITLE_PREFIX}{(last_user_text or prompt)[:60]}"
        )
        conversation = await self.replace_conversation(
            conv_key=conv_key,
            chat_id=chat_id,
            thread_id=thread_id,
            session_id=session_id,
            session_url=session_url,
            title=stored_title,
            title_pending=title is None,
            last_user_text=last_user_text or prompt,
            last_user_message_id=(
                _int(message.get("message_id"))
                if last_user_text is not None
                else None
            ),
            keep_queued=keep_queued,
        )
        self.store.add_history(
            conv_key=conv_key,
            session_id=session_id,
            session_url=session_url,
            title=stored_title,
            title_pending=title is None,
        )
        sender_id = _int(_mapping(message.get("from")).get("id"))
        if sender_id:
            self.store.bump_user_stats(sender_id, sessions=1)
        started_id = await self.send_text(
            message,
            f"◆ Started session\n{session_url}",
            silent=True,
        )
        if started_id is not None:
            transient = self.transient_messages.setdefault(conv_key, [])
            if len(transient) < _MAX_TRANSIENT_IDS:
                transient.append(started_id)
        if start_watcher:
            await self.start_watcher(
                conversation,
                trigger_message_id=_int(message.get("message_id")),
            )
        return conversation

    async def replace_conversation(
        self,
        *,
        conv_key: str,
        chat_id: int,
        thread_id: int | None,
        session_id: str,
        session_url: str,
        title: str,
        title_pending: bool = False,
        last_event_id: str | None = None,
        last_user_text: str | None = None,
        last_user_message_id: int | None = None,
        last_pr_url: str | None = None,
        keep_queued: bool = False,
    ) -> Conversation:
        previous = self.store.get_conversation(conv_key)
        if previous is not None and previous.session_id != session_id:
            if not keep_queued:
                self.clear_queued_turns(conv_key)
            task = self.watchers.pop(previous.session_id, None)
            self.active_watchers.pop(previous.session_id, None)
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.store.save_conversation(
            conv_key=conv_key,
            chat_id=chat_id,
            thread_id=thread_id,
            session_id=session_id,
            session_url=session_url,
            title=title,
            title_pending=title_pending,
            last_event_id=last_event_id,
            last_user_text=last_user_text,
            last_user_message_id=last_user_message_id,
            last_pr_url=last_pr_url,
        )
        conversation = self.store.get_conversation(conv_key)
        if conversation is None:
            raise RuntimeError("Conversation was not saved")
        return conversation

    async def start_watcher(
        self,
        conversation: Conversation,
        *,
        trigger_message_id: int | None = None,
        poll_seconds: float | None = None,
        resume_from: float | None = None,
        trigger_at: float | None = None,
        turn_message_ids: list[int] | None = None,
    ) -> None:
        if self.store.get_setting(f"tg_gone:{conversation.conv_key}"):
            logger.debug(
                "skipping watcher for %s: telegram target gone",
                conversation.conv_key,
            )
            return
        if trigger_message_id is not None:
            # keep the persisted trigger current so a recovery watcher
            # (emit hook / janitor / restart resume) threads replies onto
            # the message that actually prompted the turn — /steer and
            # forwarded local commands set one without persisting it
            self.store.update_conversation(
                conversation.conv_key,
                conversation.session_id,
                last_user_message_id=trigger_message_id,
            )
        existing = self.watchers.get(conversation.session_id)
        if existing is not None and not existing.done():
            watcher = self.active_watchers.get(conversation.session_id)
            if watcher is not None and trigger_message_id is not None:
                watcher.set_trigger(
                    trigger_message_id,
                    at=trigger_at,
                    message_ids=turn_message_ids,
                )
            return
        conv_settings = self._conversation_settings(conversation.conv_key)
        watcher = SessionWatcher(
            conversation,
            self.store,
            self._session_client(conversation.session_id),
            self.telegram,
            self.settings,
            poll_seconds=poll_seconds,
            trigger_message_id=trigger_message_id,
            turn_message_ids=turn_message_ids,
            transient_message_ids=self.transient_messages.pop(
                conversation.conv_key,
                [],
            ),
            drafts_enabled=(
                self.settings.telegram_drafts
                if conv_settings.drafts is None
                else conv_settings.drafts
            ),
            status_after_seconds=(
                self.settings.devin_status_after_seconds
                if conv_settings.status_timer is not False
                else float("inf")
            ),
            silent=conv_settings.silent,
            has_queued=lambda: self.queued_count(conversation.conv_key) > 0,
            resume_from=resume_from,
            trigger_at=trigger_at,
        )
        task = asyncio.create_task(watcher.run())
        self.watchers[conversation.session_id] = task
        self.active_watchers[conversation.session_id] = watcher

        def watcher_done(_: asyncio.Task[None]) -> None:
            current = self.watchers.get(conversation.session_id) is task
            if current:
                self.watchers.pop(conversation.session_id, None)
                if self.active_watchers.get(conversation.session_id) is watcher:
                    self.active_watchers.pop(conversation.session_id, None)
            if not current or self.shutting_down:
                return
            drain = asyncio.create_task(self._drain_queue(conversation.conv_key))
            self.background_tasks.add(drain)
            drain.add_done_callback(self.background_tasks.discard)

        task.add_done_callback(watcher_done)

    async def handle_callback(self, callback: Mapping[str, object]) -> None:
        callback_id = _text(callback.get("id")) or ""
        sender = _mapping(callback.get("from"))
        user_id = _int(sender.get("id"))
        callback_message = _mapping(callback.get("message"))
        if any(
            callback_message.get(field) is not None
            for field in (
                "forward_origin",
                "forward_from",
                "forward_from_chat",
                "forward_date",
            )
        ):
            await self.telegram.answer_callback_query(
                callback_id,
                "Not available on forwarded messages",
            )
            return
        authorization_message = {
            "from": sender,
            "chat": callback_message.get("chat", {}),
        }
        data = _text(callback.get("data")) or ""
        if data.startswith("acc:"):
            await self._handle_access_callback(callback, data)
            return
        if not is_allowed(
            authorization_message,
            self.settings,
            self.approved_users,
        ):
            await self.telegram.answer_callback_query(callback_id, "This bot is private.")
            return
        chat = _mapping(callback_message.get("chat"))
        chat_id = _int(chat.get("id"))
        callback_message_id = _int(callback_message.get("message_id"))
        conv_key = self._conversation_key(callback_message)
        async with self._lock(conv_key):
            data = _text(callback.get("data")) or ""
            if data.startswith("cfg:"):
                await self._handle_settings_callback(
                    callback_id,
                    callback_message,
                    conv_key,
                    data,
                    user_id=user_id,
                )
                return
            if data.startswith("cmd:"):
                await self._handle_commands_callback(
                    callback_id,
                    callback_message,
                    conv_key,
                    data,
                    user_id=user_id,
                )
                return
            if data.startswith("more:"):
                await self._handle_long_text_callback(
                    callback_id,
                    callback_message,
                    conv_key,
                    data.removeprefix("more:"),
                )
                return
            choice = self.store.get_choice(data)
            if choice is None:
                await self.telegram.answer_callback_query(callback_id, "This choice expired")
                return
            stored_conv_key, session_id, stored_chat_id, option = choice
            active = self.store.get_conversation(conv_key)
            if (
                stored_conv_key != conv_key
                or stored_chat_id != chat_id
                or active is None
                or active.session_id != session_id
            ):
                await self.telegram.answer_callback_query(callback_id, "This choice expired")
                return
            if (
                (
                    not option.startswith("__cmd:")
                    or option == "__cmd:multi:done"
                )
                and self._rate_limited(user_id)
            ):
                await self.telegram.answer_callback_query(
                    callback_id, "⏳ Slow down — try again in a moment."
                )
                return
            choices = self.store.list_choices(conv_key, callback_message_id)
            plain_option = not option.startswith("__cmd:")
            model_menu = False
            multi_submit = False
            checked: set[object] = set()
            if option == "__cmd:multi:done":
                # a multi keyboard's Done submits the ✅-toggled set as
                # one answer; the live markup holds the toggle state
                checked = {
                    button.get("callback_data")
                    for row in _keyboard_rows(callback_message)
                    for button in row
                    if isinstance(button.get("text"), str)
                    and button["text"].startswith("✅ ")
                }
                selected = [
                    stored
                    for cid, stored in choices
                    if cid in checked and not stored.startswith("__cmd:")
                ]
                if not selected:
                    await self.telegram.answer_callback_query(
                        callback_id, "Tap options first, then Done."
                    )
                    return
                option = ", ".join(selected)
                plain_option = True
                multi_submit = True
            elif plain_option and any(
                stored == "__cmd:multi:done" for _, stored in choices
            ):
                if (
                    is_local(session_id)
                    and user_id not in self.settings.local_operator_ids
                ):
                    # toggles steer the shared selection an operator later
                    # submits — same host-access gate as option sends
                    await self.telegram.answer_callback_query(
                        callback_id,
                        "Local operators only — this session runs on the bridge host.",
                    )
                    return
                # a tap on a multi keyboard flips the option's ✅ in
                # place — nothing is sent until Done
                rows = _keyboard_rows(callback_message)
                if rows:
                    buttons: list[list[dict[str, object]]] = []
                    for row in rows:
                        new_row: list[dict[str, object]] = []
                        for button in row:
                            if button.get("callback_data") == data:
                                label = str(button.get("text") or "")
                                button = {
                                    **button,
                                    "text": (
                                        f"☐ {label.removeprefix('✅ ')}"
                                        if label.startswith("✅ ")
                                        else f"✅ {label.removeprefix('☐ ')}"
                                    ),
                                }
                            new_row.append(button)
                        buttons.append(new_row)
                else:
                    # markup-less callback — rebuild live rows; earlier
                    # toggles can't be recovered without the markup
                    buttons = [
                        [{
                            "text": (
                                "Done"
                                if stored.startswith("__cmd:")
                                else f"✅ {stored}" if cid == data else f"☐ {stored}"
                            ),
                            "callback_data": cid,
                        }]
                        for cid, stored in choices
                    ]
                try:
                    await self.telegram.edit_message_reply_markup(
                        chat_id,
                        callback_message_id,
                        {"inline_keyboard": buttons},
                    )
                except (httpx.HTTPError, RuntimeError):
                    logger.warning("multi-select toggle edit failed")
                await self.telegram.answer_callback_query(callback_id)
                return
            if option.startswith("__cmd:terminate:"):
                await self.stop_conversation(active)
                updated = "Session terminated."
                active = None
            elif option == "__cmd:cancel":
                updated = "Cancelled."
            elif option.startswith("__cmd:perm:"):
                # host actions are local-operator decisions — another group
                # member must not approve what the requester meant to reject
                if user_id not in self.settings.local_operator_ids:
                    await self.telegram.answer_callback_query(
                        callback_id,
                        "Local operators only — permission decisions are restricted.",
                    )
                    return
                enc, _, option_id = option[len("__cmd:perm:"):].partition(":")
                label: str | None = None
                try:
                    req_id = json.loads(base64.urlsafe_b64decode(enc))
                    label = self.local.answer_permission(
                        session_id, req_id, option_id or None
                    )
                except ValueError:
                    label = None
                updated = (
                    f"✅ {label}"
                    if label
                    else "This permission request already expired."
                )
            elif option.startswith("__cmd:allow:"):
                if (
                    self.settings.admin_user_ids
                    and user_id not in self.settings.admin_user_ids
                ):
                    await self.telegram.answer_callback_query(
                        callback_id, "Admins only — network access is restricted."
                    )
                    return
                hosts = option.removeprefix("__cmd:allow:").split(",")
                try:
                    await self.devin.allow_hosts(session_id, hosts)
                except ValueError as exc:
                    await self.telegram.answer_callback_query(
                        callback_id, f"Couldn't allow: {exc}. Approve it in the Devin app."
                    )
                    return
                except (httpx.HTTPError, RuntimeError, TypeError) as exc:
                    logger.warning("allow_hosts failed session=%s: %s", session_id, exc)
                    forbidden = (
                        isinstance(exc, httpx.HTTPStatusError)
                        and exc.response.status_code == 403
                    )
                    await self.telegram.answer_callback_query(
                        callback_id,
                        "Couldn't allow: the bridge's Devin key lacks ManageOrgAutomations."
                        if forbidden
                        else "Couldn't allow: the Devin API call failed — try again.",
                    )
                    return
                try:
                    await self.devin.send_message(
                        session_id,
                        f"Network access granted from Telegram for {', '.join(hosts)} "
                        "(added to this automation's allowlist). Retry what was blocked.",
                    )
                except (httpx.HTTPError, RuntimeError):
                    # the allowlist is already widened; keep going so the button clears
                    logger.warning("allow_hosts notice failed session=%s", session_id)
                # one disabled ✅ row replaces this message's keyboard
                option = updated = f"Allowed {', '.join(hosts)}"
                choices = []
                plain_option = True
            else:
                if (
                    is_local(session_id)
                    and user_id not in self.settings.local_operator_ids
                ):
                    # option taps drive the session like a typed turn —
                    # same host-access gate as messages
                    await self.telegram.answer_callback_query(
                        callback_id,
                        "Local operators only — this session runs on the bridge host.",
                    )
                    return
                recovery = self.local.rate_limit_choice(session_id, option)
                if recovery is not None and recovery[0] == "wait":
                    _, failed, reset_at = recovery
                    self._schedule_rate_limit_retry(
                        session_id, failed, reset_at
                    )
                    updated = f"✅ {option}"
                elif recovery is not None:
                    # "switch" keeps the stash — cfg:model:<x> retries the
                    # prompt once the user picks; show the model keyboard
                    updated = (
                        "Pick a model — the failed prompt retries on its own."
                    )
                    model_menu = True
                else:
                    self.store.update_conversation(
                        conv_key,
                        session_id,
                        last_user_text=option,
                        last_user_message_id=None,
                    )
                    await self._session_client(session_id).send_message(
                        session_id, option
                    )
                    updated = f"✅ {option}"
            # only this keyboard's rows, and only now — an unrelated
            # prompt (another permission request, a confirm) stays
            # answerable, and deleting above the operator gate would let
            # an outside tap expire the prompt for the operators
            if callback_message_id is not None:
                self.store.delete_choices_for_message(conv_key, callback_message_id)
            else:
                self.store.delete_choices(conv_key)
            if callback_message_id:
                try:
                    if plain_option:
                        if multi_submit:
                            # the spent keyboard echoes the submitted
                            # ✅ set; the Done row drops off
                            markup = {
                                "inline_keyboard": [
                                    [{
                                        "text": (
                                            f"✅ {choice_option}"
                                            if cid in checked
                                            else choice_option
                                        ),
                                        "disabled": {},
                                    }]
                                    for cid, choice_option in choices
                                    if not choice_option.startswith("__cmd:")
                                ]
                            }
                        else:
                            markup = {
                                "inline_keyboard": [
                                    [
                                        {
                                            "text": (
                                                f"✅ {choice_option}"
                                                if choice_id == data
                                                else choice_option
                                            ),
                                            "disabled": {},
                                        }
                                    ]
                                    for choice_id, choice_option in choices
                                ]
                            }
                        if not choices:
                            markup = {
                                "inline_keyboard": [[
                                    {
                                        "text": f"✅ {option}",
                                        "disabled": {},
                                    }
                                ]]
                            }
                        await self.telegram.edit_message_reply_markup(
                            chat_id,
                            callback_message_id,
                            markup,
                        )
                    else:
                        await self.telegram.edit_message_text(
                            chat_id,
                            callback_message_id,
                            updated,
                        )
                except (httpx.HTTPError, RuntimeError):
                    await self.telegram.edit_message_reply_markup(
                        chat_id,
                        callback_message_id,
                    )
            await self.telegram.answer_callback_query(callback_id)
            if model_menu:
                await self._handle_settings_callback(
                    callback_id,
                    callback_message,
                    conv_key,
                    "cfg:model:menu",
                    user_id=user_id,
                )
            if active is not None:
                await self.start_watcher(active)

    async def handle_reaction(self, reaction: Mapping[str, object]) -> None:
        user = _mapping(reaction.get("user"))
        if not user:
            return
        authorization = {
            "from": user,
            "chat": reaction.get("chat", {}),
        }
        if not is_allowed(authorization, self.settings, self.approved_users):
            return
        chat = _mapping(reaction.get("chat"))
        chat_id = _int(chat.get("id"))
        message_id = _int(reaction.get("message_id"))
        old_emojis = _reaction_emojis(reaction.get("old_reaction"))
        new_emojis = _reaction_emojis(reaction.get("new_reaction"))
        added = new_emojis - old_emojis
        conv_key = self.store.conv_key_for_message(chat_id, message_id)
        if conv_key is None:
            if (
                chat.get("is_forum")
                or self.store.count_conversations_for_chat(chat_id) > 1
            ):
                return
            conversation = self.store.get_conversation_for_chat(chat_id)
        else:
            conversation = self.store.get_conversation(conv_key)
        if conversation is None:
            return
        async with self._lock(conversation.conv_key):
            if "🔁" in added and conversation.last_user_text:
                user_id = _int(user.get("id"))
                if (
                    is_local(conversation.session_id)
                    and user_id not in self.settings.local_operator_ids
                ):
                    return
                if self._rate_limited(user_id):
                    return
                await self._react(chat_id, message_id, "👀")
                await self.retry_conversation(
                    conversation,
                    trigger_message_id=message_id,
                )
            elif "🛑" in added:
                await self.stop_conversation(conversation)
                target = {"chat": chat, "from": user}
                if conversation.thread_id is not None:
                    target["message_thread_id"] = conversation.thread_id
                    target["is_topic_message"] = True
                await self.send_text(
                    target,
                    "🛑 Stopped session.",
                    silent=True,
                )

    async def handle_edited_message(
        self,
        message: Mapping[str, object],
        *,
        update_id: int | None = None,
    ) -> None:
        if not is_allowed(message, self.settings, self.approved_users):
            return
        if not should_respond_in_group(
            message,
            self.bot_username,
            self.settings.free_response_chats,
        ):
            return
        text = _expand_text_links(message, "text")
        if text is None:
            text = _expand_text_links(message, "caption")
        if text is None:
            return
        if _mapping(message.get("chat")).get("type") in {"group", "supergroup"}:
            text = strip_bot_mention(text, self.bot_username)
        conv_key = self._conversation_key(message)
        message_id = _int(message.get("message_id"))
        if text.startswith("/"):
            return
        pending = self.pending_turns.get(conv_key, [])
        for index, (pending_message, _, attachment, uids) in enumerate(pending):
            if _int(pending_message.get("message_id")) != message_id:
                continue
            # keep the edit's durable row alive with the fragment it rewrote:
            # a restart replays the original then the edit, so the corrected
            # text is what Devin receives
            if update_id is not None:
                uids = [*uids, update_id]
                self._update_conv[update_id] = conv_key
                self._update_msg[update_id] = message_id
            pending[index] = (
                message,
                self._contextualize_message(message, text),
                attachment,
                uids,
            )
            await self._react(
                _int(_mapping(message.get("chat")).get("id")),
                message_id,
                "✏️",
            )
            return
        conversation = self.store.get_conversation(conv_key)
        if conversation is None:
            return
        if conversation.last_user_message_id != message_id:
            return
        if (
            is_local(conversation.session_id)
            and _int(_mapping(message.get("from")).get("id"))
            not in self.settings.local_operator_ids
        ):
            # same gate as fresh messages: a rejected non-operator text still
            # recorded its message id on the conversation, and Telegram
            # lets its author edit it — without this check the edit turns
            # into a prompt for a session that executes on the bridge host
            return
        async with self._lock(conv_key):
            conversation = self.store.get_conversation(conv_key)
            if conversation is None:
                return
            if conversation.last_user_message_id != message_id:
                return
            if conversation.last_user_text == text:
                return
            if self._rate_limited(_int(_mapping(message.get("from")).get("id"))):
                return
            self.store.update_conversation(
                conv_key,
                conversation.session_id,
                last_user_text=text,
                last_user_message_id=message_id,
            )
            sent_at = time.time()
            await self._session_client(conversation.session_id).send_message(
                conversation.session_id,
                f"Correction to my previous message: {text}",
            )
            message_id = _int(message.get("message_id"))
            await self._react(conversation.chat_id, message_id, "✏️")
            updated = self.store.get_conversation(conv_key) or conversation
            await self.start_watcher(
                updated,
                trigger_message_id=message_id,
                trigger_at=sent_at,
            )

    async def retry_conversation(
        self,
        conversation: Conversation,
        *,
        trigger_message_id: int | None = None,
    ) -> None:
        if not conversation.last_user_text:
            return
        existing = self.watchers.pop(conversation.session_id, None)
        self.active_watchers.pop(conversation.session_id, None)
        if existing is not None and not existing.done():
            existing.cancel()
            await asyncio.gather(existing, return_exceptions=True)
        self.store.update_conversation(
            conversation.conv_key,
            conversation.session_id,
            last_user_text=conversation.last_user_text,
        )
        try:
            sent_at = time.time()
            await self._session_client(conversation.session_id).send_message(
                conversation.session_id,
                conversation.last_user_text,
            )
        except Exception:
            current = self.store.get_conversation(conversation.conv_key) or conversation
            await self.start_watcher(current)
            raise
        await self.start_watcher(
            conversation,
            trigger_message_id=trigger_message_id,
            trigger_at=sent_at,
        )

    async def detach_conversation(self, conversation: Conversation) -> None:
        task = self.watchers.pop(conversation.session_id, None)
        self.active_watchers.pop(conversation.session_id, None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.clear_queued_turns(conversation.conv_key)
        if is_local(conversation.session_id):
            # a detached local session must not keep acting on the host —
            # suspend kills the process but keeps the CLI-persisted
            # session so /resume can still load it
            try:
                await self.local.suspend(conversation.session_id)
            except Exception:
                logger.exception(
                    "local suspend on detach failed for %s",
                    conversation.session_id,
                )
        self.store.clear_conversation(
            conversation.conv_key,
            conversation.session_id,
        )

    async def _unbind_conversation(self, conversation: Conversation) -> None:
        # detach minus the local suspend — releasing a binding during a
        # move must not kill an in-flight local turn
        task = self.watchers.pop(conversation.session_id, None)
        self.active_watchers.pop(conversation.session_id, None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.clear_queued_turns(conversation.conv_key)
        self.store.clear_conversation(
            conversation.conv_key,
            conversation.session_id,
        )

    def gh_watch_running(self) -> bool:
        return self._gh_watch_task is not None and not self._gh_watch_task.done()

    async def stop_conversation(self, conversation: Conversation) -> None:
        task = self.watchers.pop(conversation.session_id, None)
        self.active_watchers.pop(conversation.session_id, None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        try:
            await self._session_client(conversation.session_id).terminate(conversation.session_id)
        except Exception:
            current = self.store.get_conversation(conversation.conv_key) or conversation
            await self.start_watcher(current)
            raise
        self.clear_queued_turns(conversation.conv_key)
        self.store.clear_conversation(
            conversation.conv_key,
            conversation.session_id,
        )

    async def _handle_long_text_callback(
        self,
        callback_id: str,
        callback_message: Mapping[str, object],
        conv_key: str,
        token: str,
    ) -> None:
        stored = self.store.get_long_text(token)
        chat = _mapping(callback_message.get("chat"))
        chat_id = _int(chat.get("id"))
        if stored is None or stored[0] != conv_key or stored[1] != chat_id:
            await self.telegram.answer_callback_query(callback_id, "This page expired")
            return
        _, _, remaining, _ = stored
        limit = max(1, self.settings.telegram_long_reply_chars)
        if len(remaining) > 4 * limit:
            document = await self.telegram.send_document(
                chat_id,
                "reply.md",
                remaining.encode(),
                thread_id=_thread_id(callback_message),
                reply_to=_int(callback_message.get("message_id")) or None,
            )
            self._index_outbound(chat_id, conv_key, document)
            results = await self.telegram.send_markdown(
                chat_id,
                remaining[:500],
                thread_id=_thread_id(callback_message),
                reply_to_message_id=_int(callback_message.get("message_id")) or None,
            )
            self._index_outbound_many(chat_id, conv_key, results)
            try:
                await self.telegram.edit_message_reply_markup(
                    chat_id,
                    _int(callback_message.get("message_id")),
                )
            except (RuntimeError, httpx.HTTPError):
                logger.debug("Failed to clear long-text keyboard", exc_info=True)
            finally:
                await self.telegram.answer_callback_query(callback_id)
                self.store.delete_long_text(token)
            return
        body, documents = extract_large_code_blocks(remaining)
        for filename, content in documents:
            document = await self.telegram.send_document(
                chat_id,
                filename,
                content,
                thread_id=_thread_id(callback_message),
            )
            self._index_outbound(chat_id, conv_key, document)
        if len(body) > limit:
            page, rest = split_long_text(body, limit)
        else:
            page, rest = body, ""
        markup: dict[str, object] | None = None
        if rest:
            next_token = secrets.token_urlsafe(12)
            self.store.add_long_text(next_token, conv_key, chat_id, rest)
            markup = {
                "inline_keyboard": [[
                    {"text": "Show more ▾", "callback_data": f"more:{next_token}"}
                ]]
            }
        results = await self.telegram.send_markdown(
            chat_id,
            page,
            thread_id=_thread_id(callback_message),
            reply_markup=markup,
            reply_to_message_id=_int(callback_message.get("message_id")) or None,
        )
        self._index_outbound_many(chat_id, conv_key, results)
        # keep URL rows (an approval deep-link survives the expansion);
        # only the consumed Show more callback button goes away
        original = callback_message.get("reply_markup") or {}
        url_rows = [
            [btn for btn in row if "url" in btn]
            for row in original.get("inline_keyboard", [])  # type: ignore[union-attr]
        ]
        url_rows = [row for row in url_rows if row]
        try:
            await self.telegram.edit_message_reply_markup(
                chat_id,
                _int(callback_message.get("message_id")),
                {"inline_keyboard": url_rows} if url_rows else None,
            )
        except (RuntimeError, httpx.HTTPError):
            logger.debug("Failed to clear long-text keyboard", exc_info=True)
        finally:
            await self.telegram.answer_callback_query(callback_id)
            self.store.delete_long_text(token)

    async def _send_parts(
        self,
        chat_id: int,
        text: str,
        *,
        thread_id: int | None,
        disable_notification: bool,
        receiver_user_id: int | None,
        html: bool,
        rich: list[dict[str, object]] | None,
    ) -> list[dict[str, object]]:
        if rich is not None and self.telegram.rich_enabled:
            try:
                result = await self.telegram.send_rich_message(
                    chat_id,
                    blocks=rich,
                    thread_id=thread_id,
                    disable_notification=disable_notification,
                    receiver_user_id=receiver_user_id,
                )
                return [result]
            except RuntimeError as exc:
                reason = str(exc).casefold()
                if (
                    "method not found" in reason
                    or ("method" in reason and "not found" in reason)
                    or "unknown method" in reason
                ):
                    self.telegram.rich_enabled = False
                else:
                    logger.warning(
                        "send_rich_message blocks failed, falling back: %s",
                        exc,
                    )
        if html:
            result = await self.telegram.send_message(
                chat_id,
                text,
                thread_id=thread_id,
                parse_mode="HTML",
                disable_notification=disable_notification,
                receiver_user_id=receiver_user_id,
            )
            return [result]
        return await self.telegram.send_markdown(
            chat_id,
            text,
            thread_id=thread_id,
            disable_notification=disable_notification,
            receiver_user_id=receiver_user_id,
        )

    async def send_text(
        self,
        message: Mapping[str, object],
        text: str,
        *,
        silent: bool = False,
        ephemeral: bool = False,
        html: bool = False,
        rich: list[dict[str, object]] | None = None,
    ) -> int | None:
        chat = _mapping(message.get("chat"))
        chat_id = _int(chat.get("id"))
        sender = _mapping(message.get("from"))
        receiver_user_id = (
            _int(sender.get("id"))
            if ephemeral and chat.get("type") in {"group", "supergroup"}
            else None
        )
        try:
            results = await self._send_parts(
                chat_id,
                text,
                thread_id=_thread_id(message),
                disable_notification=(
                    silent or self._conversation_silent(self._conversation_key(message))
                ),
                receiver_user_id=receiver_user_id,
                html=html,
                rich=rich,
            )
            conv_key = self._conversation_key(message)
            for result in results:
                sent_id = result.get("message_id")
                if isinstance(sent_id, int):
                    self.store.index_message(chat_id, sent_id, conv_key)
            return _sent_message_id(results)
        except RuntimeError as exc:
            if receiver_user_id is None or "ephemeral" not in str(exc).casefold():
                raise
            results = await self._send_parts(
                chat_id,
                text,
                thread_id=_thread_id(message),
                disable_notification=(
                    silent or self._conversation_silent(self._conversation_key(message))
                ),
                receiver_user_id=None,
                html=html,
                rich=rich,
            )
            conv_key = self._conversation_key(message)
            for result in results:
                sent_id = result.get("message_id")
                if isinstance(sent_id, int):
                    self.store.index_message(chat_id, sent_id, conv_key)
            return _sent_message_id(results)

    def _index_outbound(
        self,
        chat_id: int,
        conv_key: str,
        result: Mapping[str, object],
    ) -> None:
        message_id = result.get("message_id")
        if isinstance(message_id, int):
            self.store.index_message(chat_id, message_id, conv_key)

    def _index_outbound_many(
        self,
        chat_id: int,
        conv_key: str,
        results: list[dict[str, object]],
    ) -> None:
        for result in results:
            self._index_outbound(chat_id, conv_key, result)

    async def send_markup(
        self,
        message: Mapping[str, object],
        text: str,
        markup: dict[str, object],
        *,
        ephemeral: bool = False,
    ) -> int | None:
        chat = _mapping(message.get("chat"))
        sender = _mapping(message.get("from"))
        receiver_user_id = (
            _int(sender.get("id"))
            if ephemeral and chat.get("type") in {"group", "supergroup"}
            else None
        )
        try:
            results = await self.telegram.send_markdown(
                _int(chat.get("id")),
                text,
                thread_id=_thread_id(message),
                reply_markup=markup,
                receiver_user_id=receiver_user_id,
            )
            return _sent_message_id(results)
        except RuntimeError as exc:
            if receiver_user_id is None or "ephemeral" not in str(exc).casefold():
                raise
            results = await self.telegram.send_markdown(
                _int(chat.get("id")),
                text,
                thread_id=_thread_id(message),
                reply_markup=markup,
            )
            return _sent_message_id(results)

    async def get_session_status(self, session_id: str) -> str:
        return (
            await self._session_client(session_id).get_session(session_id, fetch_messages=False)
        ).status_enum

    async def send_session_message(self, session_id: str, text: str) -> None:
        await self._session_client(session_id).send_message(session_id, text)

    async def _react(
        self, chat_id: int, message_id: int | None, emoji: str | None
    ) -> None:
        await self.telegram.react(chat_id, message_id, emoji)

    async def react(self, message: Mapping[str, object], emoji: str) -> None:
        try:
            await self.telegram.set_message_reaction(
                _int(_mapping(message.get("chat")).get("id")),
                _int(message.get("message_id")),
                emoji,
            )
        except (RuntimeError, httpx.HTTPError):
            logger.warning("Failed to set Telegram reaction %s", emoji, exc_info=True)

    async def get_state(
        self, session_id: str, fetch_messages: bool = True
    ) -> SessionState:
        return await self._session_client(session_id).get_session(
            session_id, fetch_messages=fetch_messages
        )

    async def create_forum_topic(self, chat_id: int, name: str) -> int:
        return await self.telegram.create_forum_topic(chat_id, name)

    async def edit_forum_topic(self, chat_id: int, thread_id: int, name: str) -> None:
        await self.telegram.edit_forum_topic(chat_id, thread_id, name)

    async def delete_forum_topic(self, chat_id: int, thread_id: int) -> None:
        await self.telegram.delete_forum_topic(chat_id, thread_id)

    async def list_playbooks(self) -> list[Playbook]:
        return await self.devin.list_playbooks()

    async def usage(self, message: Mapping[str, object]) -> None:
        if not self.settings.devin_org_id:
            await self.send_text(message, "DEVIN_ORG_ID is required for usage reporting.")
            return
        conversation = self.store.get_conversation(self._conversation_key(message))
        if conversation is None:
            await self.send_text(message, "No Devin session is active in this conversation.")
            return
        end = datetime.now(UTC)
        start = max(
            end - timedelta(days=30),
            datetime.fromtimestamp(
                conversation.created_at,
                UTC,
            ),
        )
        try:
            payload = await self.devin.session_consumption(
                self.settings.devin_org_id,
                conversation.session_id,
                start,
                end,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {401, 403}:
                await self.send_text(
                    message,
                    "The configured Devin key can't read consumption "
                    "(needs org consumption permission).",
                )
                return
            raise
        total = payload.get("total_acus")
        total_acus = float(total) if isinstance(total, (int, float)) else 0.0
        rows = payload.get("consumption_by_date", [])
        daily: list[tuple[str, float]] = []
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                date = row.get("date")
                amount = row.get("acus")
                if isinstance(date, str) and isinstance(amount, (int, float)):
                    daily.append((date, float(amount)))
        daily = daily[-7:]
        lines = [f"Session ACUs: {total_acus:.2f} (last 30 days)"]
        rich: list[dict[str, object]] = [rich_paragraph(lines[0])]
        if not daily and total_acus == 0:
            no_data = (
                "No consumption data returned — the Devin API reports consumption "
                "only for Enterprise-plan organizations (service user needs "
                "ViewOrgConsumption)."
            )
            lines.append(no_data)
            rich.append(rich_paragraph(no_data))
        if daily:
            lines.append(
                "<blockquote expandable>"
                + "\n".join(
                    f"{date} · {amount:.2f}" for date, amount in reversed(daily)
                )
                + "</blockquote>"
            )
            rich.append(
                {
                    "type": "table",
                    "is_compact": True,
                    "is_striped": True,
                    "cells": [
                        [
                            {"text": "Date", "is_header": True},
                            {"text": "ACUs", "is_header": True},
                        ],
                        *[
                            [{"text": date}, {"text": f"{amount:.2f}"}]
                            for date, amount in reversed(daily)
                        ],
                    ],
                }
            )
        lines.append(
            "Usage is aggregated daily and refreshed roughly hourly — not real-time."
        )
        rich.append(rich_paragraph(lines[-1]))
        await self.send_text(message, "\n".join(lines), html=True, rich=rich)

    async def list_users(self, message: Mapping[str, object]) -> None:
        sender_id = _int(_mapping(message.get("from")).get("id"))
        if sender_id not in self.settings.admin_user_ids:
            await self.send_text(message, "Admins only.", ephemeral=True)
            return
        entries = [
            (user_id, label or "allowed via .env")
            for user_id, label in sorted(self.settings.allowed_user_labels.items())
        ]
        entries.extend(
            (request.user_id, request.first_name or request.username or "user")
            for request in self.store.list_access_requests("approved")
            if request.user_id not in self.settings.allowed_users
        )
        lines = []
        for user_id, label in entries:
            stats = self.store.get_user_stats(user_id)
            lines.append(
                f"{user_id} · {label} · {stats.sessions} sessions · "
                f"{stats.messages} msgs · last seen {_ago(stats.last_seen_at)}"
            )
        await self.send_text(message, "\n".join(lines) or "No approved users.")

    async def self_update(self, message: Mapping[str, object], args: str) -> None:
        sender_id = _int(_mapping(message.get("from")).get("id"))
        if sender_id not in self.settings.admin_user_ids:
            await self.send_text(
                message,
                "Admins only. Add your Telegram user id (see /whoami) to "
                "TELEGRAM_ADMIN_USER_IDS (or TELEGRAM_ALLOWED_USERS) and restart "
                "the bridge.",
                ephemeral=True,
            )
            return
        argv = shlex.split(self.settings.self_update_command)
        script = next(
            (token for token in argv if (_REPO_ROOT / token).is_file()),
            None,
        )
        if (
            script is None
            or not (_REPO_ROOT / ".git").exists()
            or not (_REPO_ROOT / script).resolve().is_relative_to(_REPO_ROOT.resolve())
        ):
            await self.send_text(
                message,
                "Self-update is unavailable on this install (not a git checkout).",
            )
            return
        tokens = args.split()
        if "check" in tokens:
            argv.append("--check")
            tokens.remove("check")
        if len(tokens) > 1 or (tokens and not _valid_channel(tokens[0])):
            await self.send_text(
                message,
                "Usage: /update [check] [channel] — channel is a branch, "
                "stable, vN, vN.N, or vN.N.N.",
                ephemeral=True,
            )
            return
        if tokens:
            argv.append(tokens[0])
        await self.send_text(message, "→ Checking for updates…")
        chat_id = _int(_mapping(message.get("chat")).get("id"))
        notify_target = str(chat_id)
        thread_id = _thread_id(message)
        if thread_id is not None:
            notify_target = f"{notify_target}:{thread_id}"
        exit_code, output = await self._run_command(
            argv,
            _REPO_ROOT,
            env={
                "SELF_UPDATE_FORCE": "1",
                "SELF_UPDATE_NOTIFY": notify_target,
            },
        )
        tail = "\n".join(output.strip().splitlines()[-30:]) or "(no output)"
        if exit_code != 0:
            tail = f"exit {exit_code}\n{tail}"
        await self.send_text(
            message, f"```\n{_sanitize_update_output(tail)}\n```"
        )

    async def revoke_user(
        self,
        message: Mapping[str, object],
        user_id: int,
    ) -> None:
        sender_id = _int(_mapping(message.get("from")).get("id"))
        if sender_id not in self.settings.admin_user_ids:
            return
        self.store.decide_access_request(user_id, "denied", sender_id)
        self.approved_users.discard(user_id)
        await self.send_text(message, f"Revoked access for {user_id}.")

    def _conversation_settings(self, conv_key: str):
        return self.store.get_settings(conv_key)

    def _conversation_silent(self, conv_key: str) -> bool:
        return self._conversation_settings(conv_key).silent

    def _conversation_drafts(self, conv_key: str) -> bool:
        value = self._conversation_settings(conv_key).drafts
        return self.settings.telegram_drafts if value is None else value

    def _conversation_status_after(self, conv_key: str) -> float:
        value = self._conversation_settings(conv_key).status_timer
        return self.settings.devin_status_after_seconds if value is not False else float("inf")

    def crawl_sites(self) -> set[str]:
        raw = self.store.get_setting("crawl_sites")
        if raw is None:
            return set(self.settings.crawl_site_set)
        return {
            part.strip().casefold()
            for part in raw.split(",")
            if part.strip()
        } & set(CRAWLER_NAMES)

    async def settings_menu(
        self,
        message: Mapping[str, object],
        *,
        edit_message_id: int | None = None,
    ) -> None:
        conv_key = self._conversation_key(message)
        current = self.store.get_settings(conv_key)
        drafts = "inherit" if current.drafts is None else ("on" if current.drafts else "off")
        timer = "inherit" if current.status_timer is None else ("on" if current.status_timer else "off")
        unlisted = "inherit" if current.unlisted is None else ("on" if current.unlisted else "off")
        idempotent = "inherit" if current.idempotent is None else ("on" if current.idempotent else "off")
        secret_count = len(current.secret_id_list or [])
        rows = [
            [{"text": f"🔔 Notifications: {'silent' if current.silent else 'on'}", "callback_data": f"cfg:silent:{0 if current.silent else 1}"}],
            [{"text": f"✍️ Drafts: {drafts}", "callback_data": "cfg:drafts:menu"}],
            [{"text": f"⏱ Status timer: {timer}", "callback_data": "cfg:status_timer:menu"}],
            [{"text": f"📘 Default playbook: {current.default_playbook or 'none'}", "callback_data": "cfg:playbook:menu"}],
        ]
        if self.devin.v3_enabled or current.platform == "local":
            rows += [
                [{"text": f"🤖 Devin mode: {current.devin_mode or 'org default'}", "callback_data": "cfg:mode:menu"}],
            ] + ([
                [{"text": f"📂 Repos: {current.repos or 'all'}", "callback_data": "cfg:repos:menu"}],
                [{"text": f"⚡ ACU limit: {current.acu_limit if current.acu_limit is not None else 'default'}", "callback_data": "cfg:acu:menu"}],
                [{"text": f"🔑 Secrets: {secret_count or 'none'}", "callback_data": "cfg:secrets:menu"}],
                [{"text": f"👁 Unlisted: {unlisted}", "callback_data": "cfg:unlisted:menu"}],
                [{"text": f"🔁 Idempotent: {idempotent}", "callback_data": "cfg:idempotent:menu"}],
            ] if self.devin.v3_enabled else []) + [
                [{"text": f"🖥 Platform: {current.platform or 'default'}", "callback_data": "cfg:platform:menu"}],
            ] + ([
                [{
                    "text": f"🧠 Model: {current.local_model or 'cli default'}",
                    "callback_data": "cfg:model:menu",
                }],
                [{
                    "text": f"💭 Thinking: {current.thought_level or 'cli default'}",
                    "callback_data": "cfg:think:menu",
                }],
                [{
                    "text": f"🚦 Rate limit: {current.rate_limit_policy or 'ask'}",
                    "callback_data": "cfg:rl:menu",
                }],
                [{
                    "text": f"↪ Fallback model: {current.fallback_model or 'cli default'}",
                    "callback_data": "cfg:rlmodel:menu",
                }],
            ] if current.platform == "local" else [])
        crawl = ",".join(sorted(self.crawl_sites())) or "off"
        rows += [
            [{"text": f"🔎 Pre-crawl: {crawl}", "callback_data": "cfg:crawl:menu"}],
            [{"text": "Close", "callback_data": "cfg:close:1"}],
        ]
        markup = {"inline_keyboard": rows}
        if edit_message_id is not None:
            await self.telegram.edit_message_reply_markup(
                _int(_mapping(message.get("chat")).get("id")),
                edit_message_id,
                markup,
            )
        else:
            await self.send_markup(message, "Conversation settings", markup)

    _COMMAND_PAGE_SIZE = 20

    async def commands_menu(
        self,
        message: Mapping[str, object],
        *,
        edit_message_id: int | None = None,
    ) -> None:
        commands = await self.local.commands()
        markup = {"inline_keyboard": self._commands_root_rows(commands)}
        text = (
            "Local CLI commands — tap to run, or send /<name> to the session "
            "directly (it understands /fast, /compact, skills, …)."
            if commands
            else "No CLI commands known — the `devin acp` probe failed or "
            "returned none."
        )
        if edit_message_id is not None:
            await self.telegram.edit_message_reply_markup(
                _int(_mapping(message.get("chat")).get("id")),
                edit_message_id,
                markup,
            )
        else:
            await self.send_markup(message, text, markup)

    @staticmethod
    def _commands_by_category(commands: list[dict]) -> dict[str, list[dict]]:
        grouped: dict[str, list[dict]] = {}
        for command in commands:
            grouped.setdefault(str(command["category"] or "Other"), []).append(
                command
            )
        return grouped

    def _commands_root_rows(
        self, commands: list[dict]
    ) -> list[list[dict[str, str]]]:
        grouped = self._commands_by_category(commands)
        order = ["Session", "Skills", "System", "Account"]
        categories = [c for c in order if c in grouped] + sorted(
            c for c in grouped if c not in order
        )
        rows = [
            [{
                "text": f"{category} ({len(grouped[category])})",
                "callback_data": f"cmd:c:{category}",
            }]
            for category in categories
            if len(f"cmd:c:{category}".encode()) <= 64
        ]
        rows.append([{"text": "Close", "callback_data": "cmd:x"}])
        return rows

    def _command_category_rows(
        self, commands: list[dict], category: str, page: int
    ) -> list[list[dict[str, str]]]:
        items = []
        for command in self._commands_by_category(commands).get(category, []):
            label = f"/{command['name']}"
            if command["hint"]:
                label += f" {command['hint']}"
            if command["description"]:
                label += f" — {command['description']}"
            callback = f"cmd:r:{command['name']}"
            if len(callback.encode()) <= 64:
                items.append((label[:60], callback))
        start = page * self._COMMAND_PAGE_SIZE
        rows = [
            [{"text": text, "callback_data": callback}]
            for text, callback in items[start:start + self._COMMAND_PAGE_SIZE]
        ]
        nav = []
        if start:
            nav.append({
                "text": "‹ prev",
                "callback_data": f"cmd:p:{category}:{page - 1}",
            })
        if start + self._COMMAND_PAGE_SIZE < len(items):
            nav.append({
                "text": f"next › ({len(items) - start - self._COMMAND_PAGE_SIZE} more)",
                "callback_data": f"cmd:p:{category}:{page + 1}",
            })
        if nav:
            rows.append(nav)
        rows.append([{"text": "‹ categories", "callback_data": "cmd:b"}])
        return rows

    async def _handle_commands_callback(
        self,
        callback_id: str,
        callback_message: Mapping[str, object],
        conv_key: str,
        data: str,
        *,
        user_id: int,
    ) -> None:
        chat_id = _int(_mapping(callback_message.get("chat")).get("id"))
        message_id = _int(callback_message.get("message_id"))
        if data in {"cmd:b", "cmd:x"}:
            if data == "cmd:x":
                await self.telegram.edit_message_reply_markup(
                    chat_id, message_id
                )
            else:
                commands = await self.local.commands()
                await self.telegram.edit_message_reply_markup(
                    chat_id,
                    message_id,
                    {"inline_keyboard": self._commands_root_rows(commands)},
                )
            await self.telegram.answer_callback_query(callback_id)
            return
        pieces = data.split(":", 2)
        if len(pieces) != 3:
            await self.telegram.answer_callback_query(callback_id)
            return
        kind, rest = pieces[1], pieces[2]
        if kind == "r":
            conversation = self.store.get_conversation(conv_key)
            if conversation is None or not is_local(conversation.session_id):
                await self.telegram.answer_callback_query(
                    callback_id, "Needs a running local session"
                )
                return
            if user_id not in self.settings.local_operator_ids:
                await self.telegram.answer_callback_query(
                    callback_id,
                    "Local operators only — this session runs on the bridge host.",
                )
                return
            try:
                await self.send_session_message(
                    conversation.session_id, f"/{rest}"
                )
            except RuntimeError:
                await self.telegram.answer_callback_query(
                    callback_id, "Session is gone"
                )
                return
            await self.telegram.answer_callback_query(
                callback_id, f"Sent /{rest}"
            )
            await self.start_watcher(conversation)
            return
        if kind == "c":
            category, page = rest, 0
        elif kind == "p":
            category, _, page_text = rest.rpartition(":")
            page = int(page_text) if page_text.isdigit() else 0
        else:
            await self.telegram.answer_callback_query(callback_id)
            return
        commands = await self.local.commands()
        await self.telegram.edit_message_reply_markup(
            chat_id,
            message_id,
            {
                "inline_keyboard": self._command_category_rows(
                    commands, category, page
                )
            },
        )
        await self.telegram.answer_callback_query(callback_id)

    _OPTION_PAGE_SIZE = 30

    def _page_rows(
        self,
        items: list[tuple[str, str]],
        field: str,
        page: int,
    ) -> list[list[dict[str, str]]]:
        """Slice (text, callback_data) items into keyboard rows, adding
        ‹ prev / next › navigation when the list exceeds one page —
        Telegram rejects oversized inline keyboards."""
        start = page * self._OPTION_PAGE_SIZE
        rows = [
            [{"text": text, "callback_data": callback}]
            for text, callback in items[start:start + self._OPTION_PAGE_SIZE]
        ]
        nav = []
        if start:
            nav.append({
                "text": "‹ prev",
                "callback_data": f"cfg:{field}page:{page - 1}",
            })
        if start + self._OPTION_PAGE_SIZE < len(items):
            nav.append({
                "text": f"next › ({len(items) - start - self._OPTION_PAGE_SIZE} more)",
                "callback_data": f"cfg:{field}page:{page + 1}",
            })
        if nav:
            rows.append(nav)
        return rows

    async def _crawl_submenu(
        self,
        callback_message: Mapping[str, object],
        message_id: int,
    ) -> None:
        enabled = self.crawl_sites()
        rows = [[{
            "text": f"{'✓ ' if name in enabled else ''}{name}",
            "callback_data": f"cfg:crawl:{name}",
        }] for name in sorted(CRAWLER_NAMES)]
        rows.append([
            {"text": "all off", "callback_data": "cfg:crawl:off"},
            {"text": "↺ env default", "callback_data": "cfg:crawl:reset"},
        ])
        rows.append([{"text": "‹ back", "callback_data": "cfg:crawl:back"}])
        await self.telegram.edit_message_reply_markup(
            _int(_mapping(callback_message.get("chat")).get("id")),
            message_id,
            {"inline_keyboard": rows},
        )

    async def _handle_settings_callback(
        self,
        callback_id: str,
        callback_message: Mapping[str, object],
        conv_key: str,
        data: str,
        *,
        user_id: int | None = None,
    ) -> None:
        pieces = data.split(":", 2)
        chat_id = _int(_mapping(callback_message.get("chat")).get("id"))
        message_id = _int(callback_message.get("message_id"))
        if len(pieces) != 3:
            return
        field, value = pieces[1], pieces[2]
        toast: str | None = None
        if field == "close":
            await self.telegram.edit_message_reply_markup(chat_id, message_id)
        elif value == "menu" or (field.endswith("page") and value.isdigit()):
            # <field>page:<n> callbacks page long option lists; normalize so
            # every submenu branch just reads `page`
            page = int(value) if field.endswith("page") else 0
            if field.endswith("page"):
                field = field.removesuffix("page")
            if field == "playbook":
                rows = [[{"text": "None", "callback_data": "cfg:playbook:none"}]]
                for playbook in await self.devin.list_playbooks():
                    rows.append([{
                        "text": playbook.title,
                        "callback_data": f"cfg:playbook:{playbook.playbook_id}",
                    }])
                await self.telegram.edit_message_reply_markup(
                    chat_id,
                    message_id,
                    {"inline_keyboard": rows},
                )
            elif field == "mode":
                local = self.store.get_settings(conv_key).platform == "local"
                modes = (
                    await self.local.modes()
                    if local
                    else await self.devin.devin_modes()
                )
                details = await self.local.mode_details() if local else []
                labels = {}
                for detail in details:
                    label = (
                        f"{detail['name']} ({detail['id']})"
                        if detail.get("name") and detail["name"] != detail["id"]
                        else detail["id"]
                    )
                    if detail["description"]:
                        label += f" — {detail['description']}"
                    labels[detail["id"]] = label
                await self.telegram.edit_message_reply_markup(
                    chat_id,
                    message_id,
                    {"inline_keyboard": [[{
                        "text": (
                            ("cli default" if local else "org default")
                            if mode == "default"
                            else labels.get(mode, mode)
                        ),
                        "callback_data": f"cfg:mode:{mode}",
                    }] for mode in ("default", *modes)]},
                )
            elif field == "model":
                # the CLI can offer 100+ models — Telegram rejects oversized
                # keyboards, so long lists page through _page_rows
                models = await self.local.models()
                costs = await self.local.model_costs()
                current_model = self.store.get_settings(conv_key).local_model
                items = []
                rank = self.local.model_rank()
                for model in sort_models(models, costs, rank):
                    callback = f"cfg:model:{model}"
                    if len(callback) > 64:
                        continue
                    icon = MODEL_TIER_ICONS.get(costs.get(model, ""), "")
                    prefix = ("✓ " if model == current_model else "") + (
                        f"{icon} " if icon else ""
                    )
                    items.append((f"{prefix}{model}", callback))
                rows = [[{
                    "text": "cli default",
                    "callback_data": "cfg:model:default",
                }]] + self._page_rows(items, "model", page)
                await self.telegram.edit_message_reply_markup(
                    chat_id,
                    message_id,
                    {"inline_keyboard": rows},
                )
            elif field == "think":
                levels = await self.local.think_levels()
                current_level = self.store.get_settings(conv_key).thought_level
                rows = [[{
                    "text": "cli default",
                    "callback_data": "cfg:think:default",
                }]] + [[{
                    "text": f"{'✓ ' if level == current_level else ''}{level}",
                    "callback_data": f"cfg:think:{level}",
                }] for level in levels]
                await self.telegram.edit_message_reply_markup(
                    chat_id,
                    message_id,
                    {"inline_keyboard": rows},
                )
            elif field == "rl":
                current_policy = (
                    self.store.get_settings(conv_key).rate_limit_policy
                    or "ask"
                )
                rows = [[{
                    "text": (
                        f"{'✓ ' if policy == current_policy else ''}"
                        f"{policy}"
                    ),
                    "callback_data": f"cfg:rl:{policy}",
                }] for policy in ("ask", "wait", "fallback")]
                await self.telegram.edit_message_reply_markup(
                    chat_id,
                    message_id,
                    {"inline_keyboard": rows},
                )
            elif field == "rlmodel":
                # same list as the session model menu — the fallback is
                # the model a rate-limited session switches to
                models = await self.local.models()
                costs = await self.local.model_costs()
                current_fallback = (
                    self.store.get_settings(conv_key).fallback_model
                )
                items = []
                rank = self.local.model_rank()
                for model in sort_models(models, costs, rank):
                    callback = f"cfg:rlmodel:{model}"
                    # Telegram caps callback_data at 64 bytes, not chars
                    if len(callback.encode()) > 64:
                        continue
                    icon = MODEL_TIER_ICONS.get(costs.get(model, ""), "")
                    prefix = ("✓ " if model == current_fallback else "") + (
                        f"{icon} " if icon else ""
                    )
                    items.append((f"{prefix}{model}", callback))
                rows = [[{
                    "text": "cli default",
                    "callback_data": "cfg:rlmodel:default",
                }]] + self._page_rows(items, "rlmodel", page)
                await self.telegram.edit_message_reply_markup(
                    chat_id,
                    message_id,
                    {"inline_keyboard": rows},
                )
            elif field == "repos":
                selected = set(self.store.get_settings(conv_key).repo_list or [])
                # oversized names stay settable via /repos <list>
                items = [
                    (f"{'✓ ' if name in selected else ''}{name}", callback)
                    for name in await self.devin.repos()
                    if len(callback := f"cfg:repos:{name}") <= 64
                ]
                rows = self._page_rows(items, "repos", page) + [[{
                    "text": "all repos (default)",
                    "callback_data": "cfg:repos:all",
                }]]
                await self.telegram.edit_message_reply_markup(
                    chat_id,
                    message_id,
                    {"inline_keyboard": rows},
                )
            elif field == "platform":
                current = self.store.get_settings(conv_key).platform
                rows = [[{
                    "text": "org default",
                    "callback_data": "cfg:platform:default",
                }]]
                for name in [*await self.devin.platforms(), "local"]:
                    callback = f"cfg:platform:{name}"
                    # Telegram caps callback_data at 64 bytes; oversized
                    # pool names stay settable via /platform <name>.
                    if len(callback.encode()) > 64:
                        continue
                    label = "local (this host)" if name == "local" else name
                    rows.append([{
                        "text": f"{'✓ ' if name == current else ''}{label}",
                        "callback_data": callback,
                    }])
                await self.telegram.edit_message_reply_markup(
                    chat_id,
                    message_id,
                    {"inline_keyboard": rows},
                )
            elif field == "acu":
                await self.telegram.edit_message_reply_markup(
                    chat_id,
                    message_id,
                    {"inline_keyboard": [[{
                        "text": "default" if preset == "default" else str(preset),
                        "callback_data": f"cfg:acu:{preset}",
                    }] for preset in ("default", 1, 5, 10, 25, 50, 100)]},
                )
            elif field == "secrets":
                selected = set(
                    self.store.get_settings(conv_key).secret_id_list or []
                )
                items = [
                    (f"{'✓ ' if secret_id in selected else ''}{key}", callback)
                    for key, secret_id in await self.devin.secrets()
                    if len(callback := f"cfg:secrets:{secret_id}") <= 64
                ]
                rows = self._page_rows(items, "secrets", page) + [[{
                    "text": "no secrets (default)",
                    "callback_data": "cfg:secrets:clear",
                }]]
                await self.telegram.edit_message_reply_markup(
                    chat_id,
                    message_id,
                    {"inline_keyboard": rows},
                )
            elif field == "crawl":
                await self._crawl_submenu(callback_message, message_id)
            else:
                values = ["inherit", "on", "off"]
                await self.telegram.edit_message_reply_markup(
                    chat_id,
                    message_id,
                    {"inline_keyboard": [[{
                        "text": value,
                        "callback_data": f"cfg:{field}:{value}",
                    }] for value in values]},
                )
        else:
            if field == "silent":
                self.store.update_chat_settings(conv_key, silent=value == "1")
            elif field in {"drafts", "status_timer", "unlisted", "idempotent"}:
                parsed = None if value == "inherit" else value == "on"
                self.store.update_chat_settings(conv_key, **{field: parsed})
            elif field == "playbook":
                self.store.update_chat_settings(
                    conv_key,
                    default_playbook=None if value == "none" else value,
                )
            elif field == "mode":
                if (
                    value in APPROVAL_SKIPPING_MODES
                    and user_id not in self.settings.admin_user_ids
                ):
                    # approval-skipping modes stay full-admin even for local
                    # operators: they remove the human approval boundary
                    await self.telegram.answer_callback_query(
                        callback_id,
                        "Admins only — approval-skipping modes are restricted.",
                    )
                    return
                if (
                    self._steers_local(conv_key)
                    and user_id not in self.settings.local_operator_ids
                ):
                    await self.telegram.answer_callback_query(
                        callback_id,
                        "Local operators only — modes steer the local host session.",
                    )
                    return
                self.store.update_chat_settings(
                    conv_key,
                    devin_mode=None if value == "default" else value,
                )
                conversation = self.store.get_conversation(conv_key)
                if conversation and is_local(conversation.session_id):
                    try:
                        await self.local.set_mode(
                            conversation.session_id,
                            "accept-edits" if value == "default" else value,
                        )
                    except (KeyError, RuntimeError):
                        pass
            elif field == "model":
                if (
                    self._steers_local(conv_key)
                    and user_id not in self.settings.local_operator_ids
                ):
                    await self.telegram.answer_callback_query(
                        callback_id,
                        "Local operators only — models steer the local host session.",
                    )
                    return
                self.store.update_chat_settings(
                    conv_key,
                    local_model=None if value == "default" else value,
                )
                conversation = self.store.get_conversation(conv_key)
                if conversation and is_local(conversation.session_id):
                    try:
                        if value == "default":
                            await self.local.set_model_default(conversation.session_id)
                        else:
                            await self.local.set_model(conversation.session_id, value)
                    except (KeyError, RuntimeError):
                        pass
                    retry = self.local.pop_rate_limit_retry(
                        conversation.session_id
                    )
                    if retry is not None:
                        # picked from the rate-limit "switch model" option —
                        # the stash's prompt is owed a resend, not a wait
                        await self.local.send_message(
                            conversation.session_id, retry
                        )
            elif field == "rl":
                if value not in {"ask", "wait", "fallback"}:
                    await self.telegram.answer_callback_query(
                        callback_id, f"Unknown rate-limit policy '{value}'"
                    )
                    return
                if (
                    self._steers_local(conv_key)
                    and user_id not in self.settings.local_operator_ids
                ):
                    await self.telegram.answer_callback_query(
                        callback_id,
                        "Local operators only — this steers the local host session.",
                    )
                    return
                self.store.update_chat_settings(
                    conv_key,
                    rate_limit_policy=None if value == "ask" else value,
                )
            elif field == "rlmodel":
                if (
                    self._steers_local(conv_key)
                    and user_id not in self.settings.local_operator_ids
                ):
                    await self.telegram.answer_callback_query(
                        callback_id,
                        "Local operators only — models steer the local host session.",
                    )
                    return
                self.store.update_chat_settings(
                    conv_key,
                    fallback_model=None if value == "default" else value,
                )
            elif field == "think":
                if (
                    self._steers_local(conv_key)
                    and user_id not in self.settings.local_operator_ids
                ):
                    await self.telegram.answer_callback_query(
                        callback_id,
                        "Local operators only — thinking levels steer the local host session.",
                    )
                    return
                self.store.update_chat_settings(
                    conv_key,
                    thought_level=None if value == "default" else value,
                )
                conversation = self.store.get_conversation(conv_key)
                if conversation and is_local(conversation.session_id):
                    try:
                        if value == "default":
                            await self.local.set_thought_default(
                                conversation.session_id
                            )
                        else:
                            await self.local.set_thought_level(
                                conversation.session_id, value
                            )
                    except (KeyError, RuntimeError):
                        pass
            elif field == "repos":
                if value == "all":
                    self.store.update_chat_settings(conv_key, repos=None)
                else:
                    selected = set(
                        self.store.get_settings(conv_key).repo_list or []
                    )
                    selected ^= {value}
                    self.store.update_chat_settings(
                        conv_key,
                        repos=",".join(sorted(selected)) or None,
                    )
            elif field == "platform":
                if (
                    value == "local"
                    and user_id not in self.settings.local_operator_ids
                ):
                    await self.telegram.answer_callback_query(
                        callback_id,
                        "Local operators only — local runs on the bridge host.",
                    )
                    return
                self.store.update_chat_settings(
                    conv_key,
                    platform=None if value == "default" else value,
                )
                await self.push_chat_menu(chat_id)
            elif field == "acu":
                if value == "default":
                    acu_limit = None
                elif value.isdecimal() and 0 < int(value) <= MAX_ACU_LIMIT:
                    acu_limit = int(value)
                else:
                    await self.telegram.answer_callback_query(
                        callback_id, f"ACU limit must be 1-{MAX_ACU_LIMIT}"
                    )
                    return
                self.store.update_chat_settings(conv_key, acu_limit=acu_limit)
            elif field == "secrets":
                # Attaching org secrets exposes them to the session —
                # same admin gate as pre-crawl toggles.
                if user_id not in self.settings.admin_user_ids:
                    await self.telegram.answer_callback_query(
                        callback_id, "Admins only"
                    )
                    return
                if value == "clear":
                    self.store.update_chat_settings(conv_key, secret_ids=None)
                else:
                    selected = set(
                        self.store.get_settings(conv_key).secret_id_list or []
                    )
                    selected ^= {value}
                    self.store.update_chat_settings(
                        conv_key,
                        secret_ids=",".join(sorted(selected)) or None,
                    )
            elif field == "crawl":
                if (
                    value not in {"back", "menu"}
                    and user_id not in self.settings.admin_user_ids
                ):
                    await self.telegram.answer_callback_query(
                        callback_id, "Admins only"
                    )
                    return
                if value == "reset":
                    self.store.delete_setting("crawl_sites")
                elif value == "off":
                    self.store.set_setting("crawl_sites", "")
                elif value in CRAWLER_NAMES:
                    enabled = self.crawl_sites()
                    enabled ^= {value}
                    self.store.set_setting(
                        "crawl_sites", ",".join(sorted(enabled))
                    )
                await self.telegram.answer_callback_query(callback_id, toast)
                if value == "back":
                    await self.settings_menu(
                        callback_message, edit_message_id=message_id
                    )
                else:
                    await self._crawl_submenu(callback_message, message_id)
                return
            await self.settings_menu(callback_message, edit_message_id=message_id)
        await self.telegram.answer_callback_query(callback_id, toast)

    async def _handle_access_callback(
        self,
        callback: Mapping[str, object],
        data: str,
    ) -> None:
        sender = _mapping(callback.get("from"))
        sender_id = _int(sender.get("id"))
        if data == "acc:req":
            callback_chat_id = _int(
                _mapping(_mapping(callback.get("message")).get("chat")).get("id")
            )
            if callback_chat_id != sender_id:
                callback_id = _text(callback.get("id"))
                if callback_id:
                    await self.telegram.answer_callback_query(
                        callback_id,
                        "Not allowed",
                    )
                return
            user_id = sender_id
            callback_id = _text(callback.get("id"))
            if self._rate_limited(sender_id):
                if callback_id:
                    await self.telegram.answer_callback_query(
                        callback_id,
                        "Slow down",
                    )
                return
            request = self.store.get_access_request(user_id)
            if request is not None and request.status in {"requested", "approved"}:
                if callback_id:
                    await self.telegram.answer_callback_query(
                        callback_id,
                        "Request already pending"
                        if request.status == "requested"
                        else "Already approved",
                    )
                return
            self.store.save_access_request(
                user_id,
                _text(sender.get("username")),
                _text(sender.get("first_name")),
            )
            for admin_id in self.settings.admin_user_ids:
                await self.telegram.send_message(
                    admin_id,
                    f"Access request from {_text(sender.get('first_name')) or 'user'} "
                    f"(@{_text(sender.get('username')) or 'unknown'}, id {user_id})",
                    reply_markup={"inline_keyboard": [[
                        {"text": "Approve", "callback_data": f"acc:ok:{user_id}"},
                        {"text": "Deny", "callback_data": f"acc:no:{user_id}"},
                    ]]},
                )
            if callback_id:
                await self.telegram.answer_callback_query(callback_id, "Request sent")
            return
        if sender_id not in self.settings.admin_user_ids:
            return
        parts = data.split(":")
        if len(parts) != 3 or parts[1] not in {"ok", "no"}:
            return
        try:
            user_id = int(parts[2])
        except ValueError:
            return
        approved = parts[1] == "ok"
        self.store.decide_access_request(user_id, "approved" if approved else "denied", sender_id)
        if approved:
            self.approved_users.add(user_id)
            await self.telegram.send_message(user_id, "Access approved.")
        else:
            await self.telegram.send_message(user_id, "Access request denied.")
        callback_id = _text(callback.get("id"))
        if callback_id:
            await self.telegram.answer_callback_query(callback_id)

    def new_choice_id(self) -> str:
        return secrets.token_urlsafe(8)

    async def notify(
        self,
        text: str,
        *,
        chat_id: int | None,
        thread_id: int | None,
        silent: bool,
        markdown: bool,
        html: str | None = None,
        html_name: str = "report.html",
        topic: str | None = None,
        session_id: str | None = None,
        session_url: str | None = None,
    ) -> dict[str, object]:
        target_chat = chat_id
        target_thread = thread_id
        if target_chat is None:
            stored_chat = self.store.get_setting("home_chat_id")
            target_chat = (
                int(stored_chat)
                if stored_chat is not None
                else self.settings.telegram_home_channel
            )
            stored_thread = self.store.get_setting("home_thread_id")
            if target_thread is None and stored_thread:
                target_thread = int(stored_thread)
        if target_chat is None:
            raise ValueError("No notification target configured")
        created_thread: int | None = None
        if topic:
            try:
                created_thread = await self.telegram.create_forum_topic(
                    target_chat, topic
                )
                target_thread = created_thread
            except (RuntimeError, httpx.HTTPError) as exc:
                logger.warning(
                    "notify: create_forum_topic(%r) failed: %s", topic, exc
                )
        if html is not None and not text.strip():
            text, markdown = f"Report: {html_name}", False
        rendered = markdown_to_telegram_markdown_v2(text) if markdown else text
        markup: dict[str, object] | None = None
        if html is not None and self.settings.public_base_url:
            token = secrets.token_urlsafe(16)
            self.store.add_report(
                token,
                f"notify:{target_chat}",
                target_chat,
                html.encode("utf-8"),
                "text/html; charset=utf-8",
            )
            url = f"{self.settings.public_base_url.rstrip('/')}/r/{token}"
            markup = {"inline_keyboard": [[{"text": f"Open {html_name}", "url": url}]]}
        parts = chunk(rendered)
        sent = 0
        for index, part in enumerate(parts):
            await self.telegram.send_message(
                target_chat,
                part,
                thread_id=target_thread,
                parse_mode="MarkdownV2" if markdown else None,
                disable_notification=silent,
                reply_markup=markup if index == len(parts) - 1 else None,
            )
            sent += 1
        if html is not None and markup is None:
            await self.telegram.send_document(
                target_chat,
                html_name,
                html.encode("utf-8"),
                thread_id=target_thread,
                content_type="text/html",
                disable_notification=silent,
            )
        bound = False
        # bind replies to the reporting session only inside a thread —
        # rebinding the main stream would hijack the chat's conversation,
        # and a failed topic creation must not steal the fallback thread
        bind_thread = created_thread if topic else target_thread
        conv_key = (
            f"{target_chat}:{bind_thread}" if bind_thread is not None else None
        )
        if session_id and conv_key is not None:
            previous = self.store.get_conversation_for_session(session_id)
            moving = previous is not None and previous.conv_key != conv_key
            if previous is None or moving:
                self.store.add_history(
                    conv_key=conv_key,
                    session_id=session_id,
                    session_url=session_url
                    or f"https://app.devin.ai/sessions/{session_id.removeprefix('devin-')}",
                    title=topic or session_id,
                )
            conversation = await self.replace_conversation(
                conv_key=conv_key,
                chat_id=target_chat,
                thread_id=bind_thread,
                session_id=session_id,
                session_url=session_url
                or f"https://app.devin.ai/sessions/{session_id.removeprefix('devin-')}",
                title=topic or session_id,
                # carry the cursor so the moved watcher resumes where the
                # old topic left off instead of replaying session history
                last_event_id=previous.last_event_id if previous else None,
            )
            if moving:
                if previous.pending_prompt:
                    # an in-flight local turn's restart-replay marker moves
                    # with the session — written before the old row goes
                    self.store.set_pending_prompt(
                        conv_key, session_id, previous.pending_prompt
                    )
                # one session owns one conversation — move it wholly so
                # replies stop routing to the previous chat/topic; a move
                # unbinds without detaching so an in-flight local turn
                # keeps running under the new topic
                await self._unbind_conversation(previous)
            await self.start_watcher(conversation)
            bound = True
        return {"sent": sent, "thread_id": target_thread, "bound": bound}

    async def _is_finished(self, session_id: str) -> bool:
        # "finished" (idle, awaiting input) and suspended sessions resume when
        # messaged, keeping the conversation's context; only expired ones don't.
        try:
            return (
                await self._session_client(session_id).get_session(session_id, fetch_messages=False)
            ).status_enum == "expired"
        except (OSError, TimeoutError):
            # unreachable ≠ finished — the send path retries the resume
            # and classifies the failure retryable, not terminal
            return False

    @asynccontextmanager
    async def _lock(self, conv_key: str) -> AsyncIterator[None]:
        lock = self.locks.get(conv_key)
        if lock is None:
            lock = asyncio.Lock()
            self.locks[conv_key] = lock
            self.lock_refs[conv_key] = 0
        self.lock_refs[conv_key] += 1
        await lock.acquire()
        try:
            yield
        finally:
            lock.release()
            self.lock_refs[conv_key] -= 1
            if self.lock_refs[conv_key] == 0:
                self.lock_refs.pop(conv_key, None)
                self.locks.pop(conv_key, None)

    def _conversation_key(self, message: Mapping[str, object]) -> str:
        chat = _mapping(message.get("chat"))
        return Store.conv_key(
            _int(chat.get("id")),
            _thread_id(message),
            is_forum=is_topic_chat(message),
        )

    async def _report_processing_failure(
        self,
        update: Mapping[str, object],
        exc: Exception,
        *,
        retryable: bool = False,
        message_ids: list[int] | None = None,
    ) -> None:
        callback = _mapping(update.get("callback_query"))
        message = _mapping(update.get("message")) or _mapping(
            update.get("channel_post")
        )
        if not message and callback:
            message = _mapping(callback.get("message"))
        chat = _mapping(message.get("chat"))
        chat_id = _int(chat.get("id"))
        if not chat_id:
            return
        reason = _short_reason(exc)
        suffix = (
            "The turn will be retried with the next message or status change."
            if retryable
            else "Use /retry."
        )
        try:
            await self.telegram.send_message(
                chat_id,
                f"⚠ Couldn't process that message: {reason}. {suffix}",
                thread_id=_thread_id(message),
            )
            mids = message_ids or [
                _int(message.get("message_id"))
            ]
            # 👎 is the terminal mark — a retryable failure keeps the
            # queued turn (and its 🫡), so stamping 👎 on a message that
            # may still be delivered would lie about its fate
            if not retryable:
                for mid in mids:
                    if mid:
                        # best-effort per message — one rejection must not
                        # strand the rest of the batch unmarked
                        await self.telegram.react(chat_id, mid, "👎")
        except Exception:
            logger.exception("Failed to report update processing error")

    async def _attachment(
        self,
        message: Mapping[str, object],
    ) -> tuple[str, bytes, str] | None:
        photos = message.get("photo")
        file_id: str | None = None
        filename = "photo.jpg"
        content_type = "image/jpeg"
        if isinstance(photos, list) and photos:
            largest = _mapping(photos[-1])
            size = largest.get("file_size")
            if isinstance(size, int) and size > 20 * 1024 * 1024:
                raise ValueError("Telegram attachments are limited to 20 MB")
            file_id = _text(largest.get("file_id"))
        attachment_fields = (
            ("document", "document", "application/octet-stream"),
            ("voice", "voice.ogg", "audio/ogg"),
            ("audio", "audio.mp3", "audio/mpeg"),
            ("video", "video.mp4", "video/mp4"),
            ("video_note", "video_note.mp4", "video/mp4"),
        )
        for field, default_name, default_type in attachment_fields:
            candidate = _mapping(message.get(field))
            if not candidate:
                continue
            size = candidate.get("file_size")
            if isinstance(size, int) and size > 20 * 1024 * 1024:
                raise ValueError("Telegram attachments are limited to 20 MB")
            file_id = _text(candidate.get("file_id"))
            filename = _text(candidate.get("file_name")) or default_name
            content_type = _text(candidate.get("mime_type")) or default_type
            break
        if file_id is None:
            return None
        file_path = await self.telegram.get_file(file_id)
        return filename, await self.telegram.download_file(file_path), content_type

    async def _transcribe(
        self,
        message: Mapping[str, object],
        attachment: Attachment,
    ) -> str | None:
        filename, content, content_type = attachment
        if not any(message.get(field) is not None for field in (
            "voice",
            "audio",
            "video_note",
        )):
            return None
        # the 🫡 receipt only lands once the turn is staged, which waits
        # on this transcript — mark the note as transcribing up front so
        # a slow backend doesn't leave the chat looking dropped
        await self._react(
            _int(_mapping(message.get("chat")).get("id")),
            _int(message.get("message_id")),
            "✍",
        )
        user_id = _int(_mapping(message.get("from")).get("id"))
        language = (
            (self.store.get_setting(f"lang:{user_id}") if user_id else None)
            or self.settings.transcription_language
            or None
        )
        if language == "auto":
            language = None
        if self.settings.transcription_backend == "whispercpp":
            return await transcribe_whispercpp(
                content,
                filename,
                self.settings.whisper_cpp_bin,
                self.settings.whisper_cpp_model,
                language,
                fast=self.settings.whisper_cpp_fast,
                extra_args=self.settings.whisper_cpp_extra_argv,
                allowed_languages=self.settings.transcription_allowed_language_set,
            )
        if self.settings.transcription_backend == "command":
            return await transcribe_command(
                content,
                filename,
                shlex.split(self.settings.transcription_command),
                language,
            )
        if self.settings.transcription_backend == "docker":
            name = f"transcribe-{uuid.uuid4().hex}"
            return await transcribe_command(
                content,
                filename,
                docker_transcription_command(
                    self.settings.transcription_docker_image,
                    self.settings.transcription_docker_memory,
                    name,
                ),
                language,
                cleanup=docker_cleanup_command(name),
            )
        if self.settings.transcription_backend == "local":
            model_name = (
                "base"
                if self.settings.transcription_model == "whisper-1"
                else self.settings.transcription_model
            )
            return await transcribe_local(
                content,
                filename,
                model_name,
                language,
            )
        try:
            data = {"model": self.settings.transcription_model}
            if language is not None:
                data["language"] = language
            if self._transcription_client is None:
                self._transcription_client = httpx.AsyncClient(
                    base_url=self.settings.transcription_base_url.rstrip("/"),
                    headers={
                        "Authorization": (
                            f"Bearer {self.settings.transcription_api_key}"
                        )
                    },
                    timeout=30,
                )
            response = await self._transcription_client.post(
                "/audio/transcriptions",
                data=data,
                files={"file": (filename, content, content_type)},
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            logger.warning("Voice transcription failed", exc_info=True)
            return None
        value = payload.get("text") if isinstance(payload, dict) else None
        return value.strip() if isinstance(value, str) and value.strip() else None

    async def _send_to_ids(self, chat_id: int, text: str) -> None:
        for part in chunk(text):
            await self.telegram.send_message(chat_id, part)


def create_app(
    settings: Settings | None = None,
    *,
    store: Store | None = None,
    devin: DevinClient | None = None,
    telegram: TelegramClient | None = None,
) -> FastAPI:
    actual_settings = settings or get_settings()
    runtime = Bridge(
        actual_settings,
        store or Store(actual_settings.database_path),
        devin
        or DevinClient(
            actual_settings.devin_api_key,
            actual_settings.devin_api_base_url,
            actual_settings.devin_max_acu_limit,
            service_user_api_key=actual_settings.devin_service_user_api_key,
            org_id=actual_settings.devin_org_id,
        ),
        telegram
        or TelegramClient(
            actual_settings.telegram_bot_token,
            rich_enabled=actual_settings.telegram_rich_messages,
        ),
    )

    admin_tasks: set[asyncio.Task[None]] = set()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        _stamp_uvicorn_loggers()
        await runtime.startup()
        if actual_settings.telegram_mode != "polling":
            await configure_bot(runtime.telegram)
        polling_task: asyncio.Task[None] | None = None
        if actual_settings.telegram_mode == "polling":
            polling_task = asyncio.create_task(
                run_polling(runtime.telegram, runtime.handle_update)
            )
        yield
        if polling_task is not None:
            polling_task.cancel()
            await asyncio.gather(polling_task, return_exceptions=True)
        # Deliver in-flight admin outcome notices before shutdown closes the
        # Telegram client (a restart self-SIGTERMs ~1s after the response).
        await drain_tasks(admin_tasks, timeout=5)
        await runtime.shutdown()

    application = FastAPI(title="Telegram–Devin Bridge", lifespan=lifespan)

    @application.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/r/{token}")
    async def report(token: str) -> Response:
        stored = runtime.store.get_report(token)
        if stored is None:
            raise HTTPException(status_code=404, detail="Not found")
        content, content_type = stored
        return Response(
            content,
            media_type=content_type,
            headers={"Content-Security-Policy": "sandbox allow-scripts"},
        )

    @application.post("/telegram/webhook")
    async def telegram_webhook(
        request: Request,
        x_telegram_bot_api_secret_token: str | None = Header(default=None),
    ) -> dict[str, bool]:
        if actual_settings.telegram_mode == "polling":
            raise HTTPException(status_code=404, detail="Polling mode is active")
        if not hmac.compare_digest(
            x_telegram_bot_api_secret_token or "",
            actual_settings.telegram_webhook_secret or "",
        ):
            raise HTTPException(status_code=403, detail="Invalid webhook secret")
        payload = await request.json()
        if isinstance(payload, dict):
            await runtime.handle_update(cast(Mapping[str, object], payload))
        return {"accepted": True}

    register_notify_route(application, runtime, actual_settings)
    register_doctor_route(application, actual_settings)
    register_admin_route(
        application,
        runtime,
        actual_settings,
        port=8000,
        run_shell=_run_command,
        background_tasks=admin_tasks,
    )
    application.state.bridge = runtime
    return application


app = create_app()
bridge = cast(Bridge, app.state.bridge)


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _sent_message_id(results: list[dict[str, object]]) -> int | None:
    if not results:
        return None
    message_id = results[-1].get("message_id")
    return message_id if isinstance(message_id, int) else None


def _keyboard_rows(
    message: Mapping[str, object],
) -> list[list[dict[str, object]]]:
    """Inline-keyboard rows from a callback's message ([] when absent)."""
    rows = _mapping(message.get("reply_markup")).get("inline_keyboard")
    if not isinstance(rows, list):
        return []
    return [
        [button for button in row if isinstance(button, dict)]
        for row in rows
        if isinstance(row, list)
    ]


def _expand_text_links(
    message: Mapping[str, object],
    field: str,
) -> str | None:
    text = _text(message.get(field))
    if text is None:
        return None
    entities = message.get("entities" if field == "text" else "caption_entities")
    if not isinstance(entities, list):
        return text
    raw_text = text.encode("utf-16-le")
    candidates: list[tuple[int, int, str]] = []
    for entity_value in entities:
        entity = _mapping(entity_value)
        if entity.get("type") != "text_link":
            continue
        url = _text(entity.get("url"))
        offset = entity.get("offset")
        length = entity.get("length")
        if (
            url is None
            or not isinstance(offset, int)
            or not isinstance(length, int)
            or offset < 0
            or length <= 0
        ):
            continue
        end = offset + length
        if end * 2 > len(raw_text):
            continue
        candidates.append((offset, end, url))
    links: list[tuple[int, int, str]] = []
    index = 0  # python index corresponding to unit_cursor
    unit_cursor = 0  # utf-16 units already decoded
    for offset, end, url in sorted(candidates):
        try:
            if offset >= unit_cursor:
                index += len(
                    raw_text[unit_cursor * 2 : offset * 2].decode("utf-16-le")
                )
                start_index = index
            else:
                start_index = len(raw_text[: offset * 2].decode("utf-16-le"))
            end_index = start_index + len(
                raw_text[offset * 2 : end * 2].decode("utf-16-le")
            )
        except UnicodeDecodeError:
            continue
        if end > unit_cursor:
            unit_cursor = end
            index = end_index
        links.append((start_index, end_index, url))
    expanded = text
    for start, end, url in sorted(links, reverse=True):
        expanded = f"{expanded[:end]} ({url}){expanded[end:]}"
    return expanded


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _ago(timestamp: float | None) -> str:
    if timestamp is None:
        return "never"
    seconds = max(0, int(time.time() - timestamp))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return "just now"


def _thread_id(message: Mapping[str, object]) -> int | None:
    value = message.get("message_thread_id")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _reaction_emojis(value: object) -> set[str]:
    if not isinstance(value, list):
        return set()
    result: set[str] = set()
    for item in value:
        reaction = _mapping(item)
        if reaction.get("type") == "emoji":
            emoji = _text(reaction.get("emoji"))
            if emoji is not None:
                result.add(emoji)
    return result


def _command_name(text: str) -> str:
    first = text.split(maxsplit=1)[0]
    return first[1:].split("@", 1)[0].casefold().replace("_", "-")


def _terminal(exc: Exception) -> bool:
    # a client-side 4xx fails the same way on every retry — the turn is
    # dead, not delayed; requeueing it would re-report the same failure
    # on every later flush. Auth/config and transient 4xx stay retryable:
    # 401/403 clear once credentials are fixed, 408 is a timeout, 425 asks
    # for a retry, 429 is a rate limit — none are caused by the turn's input.
    return (
        isinstance(exc, httpx.HTTPStatusError)
        and 400 <= exc.response.status_code < 500
        and exc.response.status_code not in {401, 403, 408, 425, 429}
    )


def _short_reason(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        text = f"{response.status_code} {response.reason_phrase}"
        try:
            body = response.json()
        except ValueError:
            body = None
        detail = body.get("detail") if isinstance(body, dict) else None
        if isinstance(detail, str):
            text += f": {detail}"
        elif isinstance(detail, list):
            messages = [
                item["msg"]
                for item in detail
                if isinstance(item, dict) and isinstance(item.get("msg"), str)
            ]
            if messages:
                text += f": {'; '.join(messages)}"
    else:
        text = str(exc).strip()
    text = text.replace("\n", " ")
    return text[:120] or "temporary error"
