"""Bridge-side GitHub PR watcher for local sessions.

Local agents report PR links in their replies ("PR opened: <url>"). The
bridge scrapes each emitted event for pull URLs, records (session, PR)
watches, and polls `gh` on an interval. When a watched PR's checks, state,
reviews or comments change, the delta is posted to the session's topic and
injected into the session as a prompt — so an agent can end its turn while
waiting on GitHub instead of burning model calls on sleep+poll loops.

Transport is deliberately dumb (poll + diff) so a real GitHub webhook later
can feed the same registry, diff and delivery path unchanged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import sqlite3
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from app.clients import TelegramClient
    from app.config import Settings
    from app.local import LocalClient
    from app.store import Store

logger = logging.getLogger(__name__)

_PR_RE = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)"
)
_GH_TIMEOUT_SECONDS = 60.0
# settled PR states that end a watch after one last delivery
_TERMINAL_STATES = {"MERGED", "CLOSED"}
_TERMINAL_BUCKETS = {"fail", "cancel"}
_NO_CHECKS_ERROR = "no checks reported on the '"

# gh pr checks buckets are already coarse (pass/fail/pending/skipping/cancel);
# state churn inside "pending" (queued -> in_progress) is not an event
@dataclass(frozen=True)
class GhWatch:
    repo: str
    pr: int
    session_id: str
    state_json: str

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/pull/{self.pr}"


def extract_pr_refs(text: str) -> list[tuple[str, int]]:
    """(repo, pr) pairs in first-seen order — deduped."""
    out: list[tuple[str, int]] = []
    for repo, num in _PR_RE.findall(text):
        ref = (repo, int(num))
        if ref not in out:
            out.append(ref)
    return out


def _summarize_checks(checks: dict[str, str]) -> str:
    fails = sum(1 for b in checks.values() if b == "fail")
    cancels = sum(1 for b in checks.values() if b == "cancel")
    passes = sum(1 for b in checks.values() if b == "pass")
    skips = sum(1 for b in checks.values() if b == "skipping")
    summary = f"all checks done — {passes} pass, {skips} skipped"
    if fails:
        summary += f", {fails} failing"
    if cancels:
        summary += f", {cancels} cancelled"
    return summary


def diff_pr_state(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Event lines for meaningful transitions only; [] on baseline (old={})."""
    if not old:
        return []
    events: list[str] = []
    if old.get("state") != new.get("state"):
        events.append(
            {
                "MERGED": "PR merged",
                "CLOSED": "PR closed",
                "OPEN": "PR reopened",
            }.get(str(new.get("state")), f"PR state: {new.get('state')}")
        )
    new_checks: dict[str, str] = new.get("checks") or {}
    old_checks: dict[str, str] = old.get("checks") or {}
    failed = sum(
        1
        for name, bucket in new_checks.items()
        if bucket == "fail" and old_checks.get(name) != bucket
    )
    cancelled = sum(
        1
        for name, bucket in new_checks.items()
        if bucket == "cancel" and old_checks.get(name) != bucket
    )
    # Check names are attacker-controlled text fed to a host agent; counts
    # carry the wake-up signal without making them part of the prompt.
    if failed:
        events.append(f"{failed} check(s) failed")
    if cancelled:
        events.append(f"{cancelled} check(s) cancelled")
    pend_old = sum(1 for b in old_checks.values() if b == "pending")
    pend_new = sum(1 for b in new_checks.values() if b == "pending")
    if pend_old > 0 and pend_new == 0 and new_checks:
        events.append(_summarize_checks(new_checks))
    new_reviews = new.get("reviews") or []
    old_reviews = old.get("reviews") or []
    for review in new_reviews[len(old_reviews) :]:
        events.append(f"new review from @{review['a']}: {review['s']}")
    comments_new = int(new.get("comments") or 0)
    comments_old = int(old.get("comments") or 0)
    if comments_new > comments_old:
        events.append(f"{comments_new - comments_old} new PR comment(s)")
    rc_new = new.get("rc_id")
    if rc_new and rc_new != old.get("rc_id"):
        events.append("new inline review comment")
    return events


def gh_watch_available(settings: Settings) -> bool:
    """True when polling is configured and the configured executable exists."""
    return bool(settings.gh_watch_enabled) and shutil.which(
        settings.gh_watch_bin
    ) is not None


class GhWatcher:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        local: LocalClient,
        telegram: TelegramClient,
        lock_for_conversation: Callable[[str], object] | None = None,
    ) -> None:
        self.store = store
        self.local = local
        self.telegram = telegram
        self.lock_for_conversation = lock_for_conversation
        self.interval = max(30.0, float(settings.gh_watch_interval_seconds))
        self.bin = settings.gh_watch_bin
        # events older than this timestamp were already registered — the
        # first scan intentionally starts at 0 so PRs reported while the
        # bridge was down still get watched
        self._last_scan = 0.0

    async def run(self) -> None:
        await asyncio.sleep(10)
        while True:
            try:
                await self._cycle()
            except Exception:
                logger.exception("gh-watch cycle failed")
            await asyncio.sleep(self.interval)

    async def _cycle(self) -> None:
        self._register_new()
        for row in self.store.list_gh_watches():
            watch = GhWatch(
                repo=str(row["repo"]),
                pr=int(row["pr"]),
                session_id=str(row["session_id"]),
                state_json=str(row["state_json"]),
            )
            if self.store.get_conversation_for_session(watch.session_id) is None:
                self.store.deactivate_gh_watch(
                    watch.repo, watch.pr, watch.session_id
                )
                continue
            try:
                await self._poll_watch(watch)
            except (RuntimeError, ValueError, OSError, sqlite3.Error) as exc:
                logger.warning(
                    "gh-watch poll failed for %s#%s: %s", watch.repo, watch.pr, exc
                )

    def _register_new(self) -> None:
        scan_end = time.time()
        rows = self.store.list_local_events_since(self._last_scan, scan_end)
        for session_id, message in rows:
            if "github.com" not in message:
                continue
            for repo, pr in extract_pr_refs(message):
                self.store.upsert_gh_watch(repo, pr, session_id)
        self._last_scan = scan_end

    async def _poll_watch(self, watch: GhWatch) -> None:
        try:
            checks = await self._gh(
                "pr", "checks", str(watch.pr),
                "--repo", watch.repo, "--json", "name,state,bucket",
            )
        except RuntimeError as exc:
            # gh exits 1 instead of emitting [] when a PR has no check contexts;
            # that is metadata, while any other nonzero exit is transport/auth
            if _NO_CHECKS_ERROR not in str(exc):
                raise
            checks = []
        view = await self._gh(
            "pr", "view", str(watch.pr),
            "--repo", watch.repo, "--json", "state,reviews,comments",
        )
        review_comments = await self._gh(
            "api",
            f"repos/{watch.repo}/pulls/{watch.pr}/comments"
            "?sort=created&direction=desc&per_page=1",
        )
        new_state = {
            "state": view.get("state"),
            "checks": {c["name"]: c.get("bucket") for c in checks or []},
            "reviews": [
                {"a": (r.get("author") or {}).get("login", "?"),
                 "s": r.get("state", "?")}
                for r in view.get("reviews") or []
            ],
            "comments": len(view.get("comments") or []),
            "rc_id": (review_comments or [{}])[0].get("id"),
        }
        old_state: dict[str, Any] = json.loads(watch.state_json or "{}")
        events = diff_pr_state(old_state, new_state)
        if events and not await self._deliver(watch, events):
            return
        settled = new_state["state"] in _TERMINAL_STATES
        self.store.update_gh_watch(
            watch.repo,
            watch.pr,
            watch.session_id,
            json.dumps(new_state),
            active=not settled,
        )

    async def _deliver(self, watch: GhWatch, events: list[str]) -> bool:
        body = "\n".join(f"- {event}" for event in events)
        text = (
            f"[github-watch] {watch.repo}#{watch.pr}\n{body}\n{watch.url}"
        )
        conv = self.store.get_conversation_for_session(watch.session_id)
        if conv is None:
            self.store.deactivate_gh_watch(watch.repo, watch.pr, watch.session_id)
            return False
        lock_factory = self.lock_for_conversation
        lock = (
            nullcontext()
            if lock_factory is None
            else lock_factory(conv.conv_key)
        )
        async with lock:
            # /new and /stop take the same conversation lock while detaching;
            # re-read inside it so a poll that raced them cannot resume the
            # dormant host session they just suspended
            conv = self.store.get_conversation_for_session(watch.session_id)
            if conv is None:
                self.store.deactivate_gh_watch(
                    watch.repo, watch.pr, watch.session_id
                )
                return False
            try:
                await self.local.send_message(watch.session_id, text)
            except (RuntimeError, OSError) as exc:
                logger.warning(
                    "gh-watch inject failed for %s: %s", watch.session_id, exc
                )
                return False
        # the Telegram round-trip must not hold the conversation lock: once
        # the injection was accepted a later detach legitimately lost the race,
        # and a slow API must not block /new or /stop
        try:
            await self.telegram.send_message(
                conv.chat_id, text, thread_id=conv.thread_id
            )
        except (httpx.HTTPError, RuntimeError, OSError) as exc:
            logger.warning(
                "gh-watch topic post failed for %s: %s",
                watch.session_id, exc,
            )
        return True

    async def _gh(self, *args: str) -> Any:
        proc = await asyncio.create_subprocess_exec(
            self.bin, *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(), timeout=_GH_TIMEOUT_SECONDS
            )
        except TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass  # exited in the same instant the timeout fired
            await proc.wait()
            raise RuntimeError(f"gh {' '.join(args[:3])} timed out")
        if proc.returncode != 0:
            raise RuntimeError(
                f"gh {' '.join(args[:3])}: {err.decode(errors='replace')[:200]}"
            )
        return json.loads(out)
