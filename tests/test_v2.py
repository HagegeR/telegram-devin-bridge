from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import sqlite3
import sys
import time
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Self, cast

import httpx
import pytest
from PIL import Image
from uvicorn.logging import AccessFormatter

import app.main as main_module
from app.access import is_allowed, is_topic_chat, should_respond_in_group
from app.clients import (
    DEVIN_MODES,
    MAX_ACU_LIMIT,
    DevinClient,
    DevinMessage,
    Playbook,
    SessionState,
    TelegramClient,
    TelegramTargetGone,
)
from app.commands import LOCAL_SYSTEM_PREAMBLE, SYSTEM_PREAMBLE, handle_command
from app.config import Settings
from app.formatting import (
    chunk,
    extract_attachments,
    extract_controls,
    extract_options,
    has_expandable_quote,
    markdown_to_telegram_markdown_v2,
    normalize_rich_linebreaks,
    parse_rich_segments,
)
from app.local import LocalClient
from app.main import Bridge, create_app
from app.store import Store
from app.watcher import SessionWatcher


def settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "telegram_bot_token": "token-placeholder",
        "telegram_webhook_secret": "secret-placeholder",
        "devin_api_key": "key-placeholder",
        "public_base_url": "http://localhost",
        "database_path": str(tmp_path / "bridge.sqlite3"),
        "telegram_allowed_users": "111",
        "bot_username": "testbot",
        "notify_secret": "notify-placeholder",
        "devin_poll_seconds": 0,
        "devin_watch_timeout_seconds": 1,
        "devin_settle_seconds": 30,
        "telegram_debounce_seconds": 0,
        "telegram_queue_while_busy": False,
        # a forgotten unstubbed local backend must never reach the host CLI
        # or the production session workspace
        "devin_local_cli": str(tmp_path / "missing-devin"),
        "devin_local_cwd": str(tmp_path / "local-cwd"),
        # host CI images may or may not ship gh; tests opt in explicitly
        "gh_watch_bin": str(tmp_path / "missing-gh"),
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def _png(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def message(
    text: str,
    *,
    chat_id: int = 222,
    user_id: int = 111,
    message_id: int = 7,
) -> dict[str, object]:
    return {
        "message_id": message_id,
        "from": {"id": user_id, "is_bot": False},
        "chat": {"id": chat_id, "type": "private"},
        "text": text,
    }


def test_formatting_and_options() -> None:
    rendered = markdown_to_telegram_markdown_v2(
        "**bold** *em* `code` [link](https://example.test/a) # heading"
    )
    assert r"\*bold\*" not in rendered
    assert "*bold*" in rendered
    assert "_em_" in rendered
    assert "`code`" in rendered
    assert r"\# heading" in rendered
    body, options, multi = extract_options("Choose:\nOPTIONS: Yes | No")
    assert body == "Choose:"
    assert options == ["Yes", "No"]
    assert not multi
    body, options, multi = extract_options("Pick several:\nOPTIONS+: A | B | C")
    assert body == "Pick several:"
    assert options == ["A", "B", "C"]
    assert multi
    assert extract_options("OPTIONS: " + " | ".join(str(i) for i in range(9)))[1] == []
    assert extract_options("OPTIONS+: " + " | ".join(str(i) for i in range(9)))[1] == []
    # labels past the old 60-char cap still render as buttons
    long_label = "Pick the " + "very " * 12 + "long option"
    assert extract_options(f"OPTIONS: {long_label} | Skip")[1] == [
        long_label,
        "Skip",
    ]


def test_extract_attachments() -> None:
    url = "https://app.devin.ai/attachments/dfae59c0-7722-4087-aa5f-e031dc73205b/bridge_test.txt"
    body, urls = extract_attachments(
        "...text...\n"
        "OPTIONS: All good | Markdown broken | Attachment missing | Buttons missing\n"
        f'ATTACHMENT:{{"url":"{url}","fileSize":56}}'
    )
    assert body.endswith(
        "OPTIONS: All good | Markdown broken | Attachment missing | Buttons missing"
    )
    assert urls == [url]
    assert extract_attachments('before\nATTACHMENT:{"url":}\nafter') == (
        "before\nafter",
        [],
    )
    unchanged = "text without attachment lines\n"
    assert extract_attachments(unchanged) == (unchanged, [])
    # marker-looking lines inside fences or DETAILS:/SUGGEST: bodies are
    # quoted content, not commands — quoting a log must not attach files
    fenced = '```\nATTACHMENT:{"url":"file:///etc/passwd"}\n```'
    assert extract_attachments(fenced) == (fenced, [])
    details = (
        "DETAILS: quoted log\n"
        'ATTACHMENT:{"url":"file:///etc/passwd"}\n'
        "END DETAILS"
    )
    assert extract_attachments(details) == (details, [])
    suggest = (
        "SUGGEST: x — y\n"
        'ATTACHMENT:{"url":"file:///etc/passwd"}\n'
        "END SUGGEST"
    )
    assert extract_attachments(suggest) == (suggest, [])
    # a real marker after the closed section still attaches
    after = details + '\nATTACHMENT:{"url":"file:///tmp/x.txt"}'
    body, urls = extract_attachments(after)
    assert urls == ["file:///tmp/x.txt"]
    assert 'ATTACHMENT:{"url":"file:///tmp/x.txt"}' not in body
    # a shorter ``` opener inside a longer example fence is content, not
    # the close — the marker after the real close must still extract
    nested = (
        "````markdown\n"
        "```python\n"
        "code\n"
        "```\n"
        "````\n"
        'ATTACHMENT:{"url":"file:///tmp/y.txt"}'
    )
    body, urls = extract_attachments(nested)
    assert urls == ["file:///tmp/y.txt"]
    assert 'ATTACHMENT:{"url":"file:///tmp/y.txt"}' not in body
    # and the inner example content is preserved verbatim
    assert "```python" in body
    # a tagged backtick line cannot close a fence — the quoted marker
    # inside the example stays literal while the real one extracts
    tagged = (
        "````markdown\n"
        "```python\n"
        "code\n"
        "````json\n"
        'ATTACHMENT:{"url":"file:///example.txt"}\n'
        "````\n"
        'ATTACHMENT:{"url":"file:///report.txt"}'
    )
    body, urls = extract_attachments(tagged)
    assert urls == ["file:///report.txt"]
    assert 'ATTACHMENT:{"url":"file:///example.txt"}' in body


def test_extract_file_markdown_links() -> None:
    linked = "before [spec file](file:///tmp/spec%20file.md) after"
    body, urls = extract_attachments(linked, include_file_links=True)
    assert body == "before spec file after"
    assert urls == ["file:///tmp/spec%20file.md"]
    assert extract_attachments(linked) == (linked, [])
    assert extract_attachments(
        "![chart](file:///tmp/chart.png)", include_file_links=True
    ) == ("chart", ["file:///tmp/chart.png"])

    for quoted in (
        "`[spec](file:///tmp/x.txt)`",
        "\\[spec](file:///tmp/x.txt)",
        "```\n[spec](file:///tmp/x.txt)\n```",
        "DETAILS: quoted log\n[spec](file:///tmp/x.txt)\nEND DETAILS",
        "SUGGEST: x — y\n[spec](file:///tmp/x.txt)\nEND SUGGEST",
    ):
        assert extract_attachments(quoted, include_file_links=True) == (quoted, [])


def test_chunk_preserves_fence_and_suffix() -> None:
    parts = chunk("```python\n" + ("x" * 100) + "\n```\n" + ("y" * 100), 80)
    assert len(parts) > 1
    assert all(len(part) <= 80 for part in parts)
    assert all(part.count("```") % 2 == 0 for part in parts)
    assert all(f"({index}/{len(parts)})" in part for index, part in enumerate(parts, 1))


def test_access_rules() -> None:
    config = settings(Path("/tmp"), telegram_allowed_users="111")
    assert is_allowed(message("hi"), config)
    assert not is_allowed(message("hi", user_id=333), config)
    assert is_allowed(message("hi", user_id=222), config, {222})
    restricted_chat = settings(
        Path("/tmp"),
        telegram_allowed_users="",
        telegram_allowed_chat_ids="-100",
    )
    assert is_allowed(message("hi", user_id=222), restricted_chat, {222})
    group_config = settings(
        Path("/tmp"),
        telegram_allowed_users="",
        telegram_allowed_chat_ids="-777",
    )
    assert not is_allowed(
        {
            **message("hi", chat_id=-888, user_id=222),
            "chat": {"id": -888, "type": "supergroup"},
        },
        group_config,
        {222},
    )
    assert not is_allowed(message("hi", user_id=111), settings(Path("/tmp"), telegram_allowed_users=""))
    assert is_allowed(
        message("hi", user_id=333),
        settings(Path("/tmp"), telegram_allow_all_users=True, telegram_allowed_users=""),
    )
    group = {
        **message("hi"),
        "chat": {"id": -222, "type": "group"},
    }
    assert not should_respond_in_group(group, "testbot", frozenset())
    assert should_respond_in_group(
        {**group, "text": "hi @testbot"},
        "testbot",
        frozenset(),
    )


def test_store_topics_dedupe_and_history(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "store.sqlite3"))
    assert Store.conv_key(222) == "222"
    assert Store.conv_key(222, 9, is_forum=True) == "222:9"
    assert Store.conv_key(222, 9, is_forum=False) == "222"
    assert store.mark_update_seen(4)
    assert not store.mark_update_seen(4)
    store.save_conversation(
        conv_key="222:9",
        chat_id=222,
        thread_id=9,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="first",
    )
    store.add_history(
        conv_key="222:9",
        session_id="s1",
        session_url="https://devin.test/s1",
        title="first",
    )
    assert store.list_history("222:9")[0].session_id == "s1"
    store.update_conversation("222:9", "s1", title="renamed")
    assert store.list_history("222:9")[0].title == "renamed"
    store.close()


def test_private_topic_uses_thread_conversation_key() -> None:
    root = message("root")
    topic = {
        **root,
        "message_thread_id": 9,
        "is_topic_message": True,
    }
    assert not is_topic_chat(root)
    assert is_topic_chat(topic)
    assert Store.conv_key(222) != Store.conv_key(
        222,
        9,
        is_forum=is_topic_chat(topic),
    )


def test_store_migrates_legacy_sessions(tmp_path: Path) -> None:
    database_path = tmp_path / "legacy.sqlite3"
    connection = sqlite3.connect(database_path)
    connection.execute(
        """
        CREATE TABLE chat_sessions (
            chat_id INTEGER PRIMARY KEY,
            devin_session_id TEXT NOT NULL,
            last_message_id TEXT
        )
        """
    )
    connection.execute(
        "INSERT INTO chat_sessions VALUES (?, ?, ?)",
        (222, "devin-s-old", "event-old"),
    )
    connection.commit()
    connection.close()

    store = Store(str(database_path))
    conversation = store.get_conversation("222")
    assert conversation is not None
    assert conversation.session_id == "devin-s-old"
    assert conversation.session_url.endswith("/sessions/s-old")
    assert conversation.last_event_id == "event-old"
    assert store.list_history("222")[0].session_id == "devin-s-old"
    assert store.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'chat_sessions'"
    ).fetchone() is None
    store.close()


def test_local_event_after_store_close_is_dropped(tmp_path: Path) -> None:
    # a straggler emit can outlive aclose() during shutdown — it must not
    # crash on the closed connection
    store = Store(str(tmp_path / "closed.sqlite3"))
    store.close()
    store.append_local_event("local:late", "1", None, "late")


def test_text_link_expansion_handles_emoji_offsets() -> None:
    from app.main import _expand_text_links

    value = {
        "text": "😀See link",
        "entities": [
            {
                "type": "text_link",
                "offset": 6,
                "length": 4,
                "url": "https://example.test",
            }
        ],
    }
    assert _expand_text_links(value, "text") == (
        "😀See link (https://example.test)"
    )


def test_group_bot_mention_is_removed_from_turn_text() -> None:
    from app.access import strip_bot_mention

    assert strip_bot_mention("please ask @TestBot to inspect this", "testbot") == (
        "please ask  to inspect this"
    )


@pytest.mark.asyncio
async def test_clients_use_injected_mock_transports() -> None:
    devin_paths: list[str] = []
    devin_bodies: list[dict[str, object]] = []
    telegram_paths: list[str] = []

    async def devin_handler(request: httpx.Request) -> httpx.Response:
        devin_paths.append(request.url.path)
        if request.url.path == "/v1/sessions":
            devin_bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={"session_id": "s1", "url": "https://devin.test/s1"},
            )
        if request.url.path == "/v1/sessions/s1":
            return httpx.Response(
                200,
                json={
                    "status_enum": "finished",
                    "title": "one",
                    "pull_request": None,
                    "messages": [],
                },
            )
        return httpx.Response(200, json={})

    async def telegram_handler(request: httpx.Request) -> httpx.Response:
        telegram_paths.append(request.url.path)
        if request.url.path.endswith("/createForumTopic"):
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_thread_id": 19}},
            )
        return httpx.Response(200, json={"ok": True, "result": {}})

    devin = DevinClient(
        "fake-key",
        "https://devin.test",
        3,
        transport=httpx.MockTransport(devin_handler),
    )
    telegram = TelegramClient(
        "fake-token",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(telegram_handler),
    )
    assert await devin.create_session("prompt", "title") == (
        "s1",
        "https://devin.test/s1",
    )
    assert "title" in devin_bodies[-1]
    assert await devin.create_session("prompt", None) == (
        "s1",
        "https://devin.test/s1",
    )
    assert "title" not in devin_bodies[-1]
    assert (await devin.get_session("s1")).status_enum == "finished"
    await telegram.send_message(222, "hello")
    assert await telegram.create_forum_topic(222, "New topic") == 19
    assert "/v1/sessions" in devin_paths
    assert any(path.endswith("/sendMessage") for path in telegram_paths)
    await devin.close()
    await telegram.close()


@pytest.mark.asyncio
async def test_telegram_edit_topic_deleted_raises_target_gone() -> None:
    """editForumTopic reports TOPIC_ID_INVALID for a deleted topic — the
    rename path must classify that as a gone target, not a retryable error."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: TOPIC_ID_INVALID",
            },
        )

    telegram = TelegramClient(
        "fake-token",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(TelegramTargetGone):
        await telegram.edit_forum_topic(222, 19, "title")
    await telegram.close()


@pytest.mark.asyncio
async def test_devin_client_uses_v3_when_service_key_configured() -> None:
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append(f"{request.method} {path}")
        if path == "/v3/organizations/o1/sessions" and request.method == "POST":
            body = json.loads(request.content)
            assert request.headers["authorization"] == "Bearer svc-key"
            assert body["devin_mode"] == "fast"
            assert body["repos"] == ["a/b", "c/d"]
            assert body["platform"] == "mypool"
            return httpx.Response(
                200, json={"session_id": "devin-s1", "url": "https://x/s1"}
            )
        if path == "/v3/organizations/o1/sessions/devin-s1":
            return httpx.Response(
                200,
                json={
                    "status": "running",
                    "status_detail": "working",
                    "title": "t",
                    "pull_requests": [{"pr_url": "https://pr/1"}],
                    "updated_at": 1700000000,
                },
            )
        if path == "/v3/organizations/o1/sessions/devin-s1/messages":
            if "after" not in request.url.params:
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "event_id": "e1",
                                "source": "user",
                                "message": "hi",
                                "created_at": 1700000000,
                            }
                        ],
                        "has_next_page": True,
                        "end_cursor": "c1",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "event_id": "e2",
                            "source": "devin",
                            "message": "done",
                            "created_at": 1700000001,
                        }
                    ],
                    "has_next_page": False,
                },
            )
        return httpx.Response(200, json={})

    devin = DevinClient(
        "personal-key",
        "https://devin.test",
        3,
        service_user_api_key="svc-key",
        org_id="o1",
        transport=httpx.MockTransport(handler),
    )
    assert await devin.create_session(
        "prompt", "title", devin_mode="fast", repos=["a/b", "c/d"], platform="mypool"
    ) == ("devin-s1", "https://x/s1")
    await devin.send_message("s1", "hi")  # adds the devin- prefix
    state = await devin.get_session("s1", since_event_id="e1")
    assert state.status_enum == "working"
    assert state.pr_url == "https://pr/1"
    assert [m.message for m in state.messages] == ["done"]
    assert state.messages[0].message_type == "devin_message"
    assert not any(path.startswith("GET /v1/") for path in seen)
    assert "POST /v3/organizations/o1/sessions/devin-s1/messages" in seen
    await devin.terminate("devin-s1")
    assert "DELETE /v3/organizations/o1/sessions/devin-s1" in seen
    await devin.close()


@pytest.mark.asyncio
async def test_devin_client_v1_ignores_mode_and_repos() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.url.path == "/v1/sessions"
        assert "devin_mode" not in body
        assert "repos" not in body
        assert "platform" not in body
        return httpx.Response(200, json={"session_id": "s1", "url": "u"})

    devin = DevinClient(
        "key", "https://devin.test", 3, transport=httpx.MockTransport(handler)
    )
    await devin.create_session("p", None, devin_mode="fast", repos=["a/b"], platform="mypool")
    await devin.close()


@pytest.mark.asyncio
async def test_devin_client_platforms_parses_400() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v3/organizations/o1/sessions"
        return httpx.Response(
            400,
            json={
                "detail": "platform '_' is not configured for this org. "
                "Available platforms: ['linux', 'macos', 'windows']; "
                "available outpost pools: ['devin-bridge']"
            },
        )

    devin = DevinClient(
        "key",
        "https://devin.test",
        3,
        service_user_api_key="svc",
        org_id="o1",
        transport=httpx.MockTransport(handler),
    )
    assert await devin.platforms() == ["linux", "macos", "windows", "devin-bridge"]
    assert await devin.platforms() == ["linux", "macos", "windows", "devin-bridge"]
    await devin.close()


@pytest.mark.asyncio
async def test_platform_settings_submenu_lists_options(tmp_path: Path) -> None:
    store = Store(":memory:")
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    await runtime.handle_callback({
        "id": "cfg-1",
        "data": "cfg:platform:menu",
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
    })
    markup = telegram.markup_edits[-1]
    callbacks = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
    assert "cfg:platform:default" in callbacks
    assert "cfg:platform:mypool" in callbacks
    await runtime.handle_callback({
        "id": "cfg-2",
        "data": "cfg:platform:mypool",
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
    })
    assert store.get_settings("222").platform == "mypool"
    await runtime.shutdown()


def test_conversation_settings_mode_and_repos_round_trip() -> None:
    store = Store(":memory:")
    store.update_settings("222", devin_mode="ultra", repos="a/b,c/d", platform="mypool")
    current = store.get_settings("222")
    assert current.devin_mode == "ultra"
    assert current.repo_list == ["a/b", "c/d"]
    assert current.platform == "mypool"
    store.update_settings("222", devin_mode=None, repos=None, platform=None)
    current = store.get_settings("222")
    assert current.devin_mode is None
    assert current.repo_list is None
    assert current.platform is None


def test_topic_settings_inherit_chat_level() -> None:
    store = Store(":memory:")
    store.update_settings("222", platform="mypool", repos="a/b")
    topic = store.get_settings("222:99")
    assert topic.platform == "mypool"
    assert topic.repo_list == ["a/b"]
    # An explicit topic value still wins over the chat-level row.
    store.update_settings("222:99", platform="other")
    assert store.get_settings("222:99").platform == "other"
    assert store.get_settings("222:98").platform == "mypool"
    # A stale explicit-off on the topic still overrides for tri-state fields.
    store.update_settings("222:97", status_timer=False)
    store.update_settings("222", status_timer=True)
    assert store.get_settings("222:97").status_timer is False
    assert store.get_settings("222:96").status_timer is True


@pytest.mark.asyncio
async def test_topic_command_writes_chat_settings_and_clears_override(
    tmp_path: Path,
) -> None:
    telegram = _FakeTelegram()
    store = Store(":memory:")
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    topic = {
        **message("/platform mypool"),
        "message_thread_id": 9,
        "is_topic_message": True,
        "chat": {"id": 222, "type": "supergroup", "is_forum": True},
    }
    store.update_settings("222:9", platform="oldpool")
    await handle_command(runtime, topic, "/platform mypool")
    assert store.get_settings("222").platform == "mypool"
    # The stale per-topic override was cleared by the write.
    assert store.get_settings("222:9").platform == "mypool"


@pytest.mark.asyncio
async def test_mode_command_sets_shows_and_clears(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    store = Store(":memory:")
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    await handle_command(runtime, message("/mode fast"), "/mode fast")
    assert store.get_settings("222").devin_mode == "fast"
    await handle_command(runtime, message("/mode"), "/mode")
    assert "fast" in str(telegram.sent[-1]["text"])
    assert "Available:" in str(telegram.sent[-1]["text"])
    await handle_command(runtime, message("/mode nosuchmode"), "/mode nosuchmode")
    assert "Unknown mode" in str(telegram.sent[-1]["text"])
    assert store.get_settings("222").devin_mode == "fast"
    await handle_command(runtime, message("/mode default"), "/mode default")
    assert store.get_settings("222").devin_mode is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_repos_command_sets_shows_and_clears(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    store = Store(":memory:")
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    await handle_command(runtime, message("/repos a/b,c/d"), "/repos a/b,c/d")
    assert store.get_settings("222").repos == "a/b,c/d"
    await handle_command(runtime, message("/repos"), "/repos")
    assert "a/b,c/d" in str(telegram.sent[-1]["text"])
    await handle_command(runtime, message("/repos bogus"), "/repos bogus")
    assert "Usage" in str(telegram.sent[-1]["text"])
    await handle_command(runtime, message("/repos x/y"), "/repos x/y")
    assert "Not connected" in str(telegram.sent[-1]["text"])
    assert store.get_settings("222").repos == "a/b,c/d"
    await handle_command(runtime, message("/repos all"), "/repos all")
    assert store.get_settings("222").repos is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_repos_settings_submenu_toggles(tmp_path: Path) -> None:
    store = Store(":memory:")
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    callback = {
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
    }
    await runtime.handle_callback({**callback, "id": "cfg-1", "data": "cfg:repos:menu"})
    markup = telegram.markup_edits[-1]
    callbacks = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
    assert "cfg:repos:a/b" in callbacks
    assert "cfg:repos:all" in callbacks
    await runtime.handle_callback({**callback, "id": "cfg-2", "data": "cfg:repos:a/b"})
    assert store.get_settings("222").repos == "a/b"
    await runtime.handle_callback({**callback, "id": "cfg-3", "data": "cfg:repos:a/b"})
    assert store.get_settings("222").repos is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_devin_client_repos_lists_and_caches() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.url.path == "/v3beta1/organizations/o1/repositories"
        return httpx.Response(
            200,
            json={
                "items": [
                    {"repo_path": "a/b"},
                    {"repo_path": "c/d"},
                ],
                "has_next_page": False,
            },
        )

    devin = DevinClient(
        "key",
        "https://devin.test",
        3,
        service_user_api_key="svc",
        org_id="o1",
        transport=httpx.MockTransport(handler),
    )
    assert await devin.repos() == ["a/b", "c/d"]
    assert await devin.repos() == ["a/b", "c/d"]
    assert calls == 1
    await devin.close()


@pytest.mark.asyncio
async def test_platform_command_sets_shows_and_clears(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    store = Store(":memory:")
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    await handle_command(runtime, message("/platform mypool"), "/platform mypool")
    assert store.get_settings("222").platform == "mypool"
    await handle_command(runtime, message("/platform"), "/platform")
    assert "mypool" in str(telegram.sent[-1]["text"])
    await handle_command(runtime, message("/platform bad name"), "/platform bad name")
    assert "Usage" in str(telegram.sent[-1]["text"])
    await handle_command(runtime, message("/platform nosuchpool"), "/platform nosuchpool")
    assert "Unknown platform" in str(telegram.sent[-1]["text"])
    assert store.get_settings("222").platform == "mypool"
    await runtime.handle_user_turn(message("hello"), "hello")
    assert devin.created_platforms[-1] == "mypool"
    await handle_command(runtime, message("/platform default"), "/platform default")
    assert store.get_settings("222").platform is None
    await handle_command(runtime, message("/new"), "/new")
    await runtime.handle_user_turn(message("again"), "again")
    assert devin.created_platforms[-1] is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_session_options_commands_round_trip(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    store = Store(":memory:")
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    await handle_command(runtime, message("/acu 25"), "/acu 25")
    await handle_command(runtime, message("/tags alpha,beta"), "/tags alpha,beta")
    await handle_command(runtime, message("/knowledge k1,k2"), "/knowledge k1,k2")
    await handle_command(runtime, message("/snapshot snap-1"), "/snapshot snap-1")
    current = store.get_settings("222")
    assert current.acu_limit == 25
    assert current.tag_list == ["alpha", "beta"]
    assert current.knowledge_id_list == ["k1", "k2"]
    assert current.snapshot_id == "snap-1"
    await handle_command(runtime, message("/acu nope"), "/acu nope")
    assert "Usage" in str(telegram.sent[-1]["text"])
    await runtime.handle_user_turn(message("hello"), "hello")
    options = devin.created_options[-1]
    assert options == {
        "acu_limit": 25,
        "tags": ["alpha", "beta"],
        "secret_ids": None,
        "knowledge_ids": ["k1", "k2"],
        "snapshot_id": "snap-1",
        "unlisted": None,
        "idempotent": None,
    }
    await handle_command(runtime, message("/acu default"), "/acu default")
    await handle_command(runtime, message("/tags clear"), "/tags clear")
    current = store.get_settings("222")
    assert current.acu_limit is None
    assert current.tags is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_playbook_command_lists_and_launches(tmp_path: Path) -> None:
    # /playbook lists numbered titles, validates the pick, and hands the
    # chosen playbook_id to create_session with the prompt
    devin = _FakeDevin()
    # a "working" watcher would spin for the whole test — close it fast
    devin.get_session = lambda *_a, **_k: _async(  # type: ignore[method-assign]
        SessionState("blocked", "t", None, [])
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), Store(":memory:"), devin, telegram)  # type: ignore[arg-type]
    await handle_command(runtime, message("/playbook"), "/playbook")
    assert "No playbooks" in telegram.sent[-1]["text"]

    async def two_playbooks() -> list[Playbook]:
        return [Playbook("pb-1", "Deploy"), Playbook("pb-2", "Migrate")]

    devin.list_playbooks = two_playbooks  # type: ignore[method-assign]
    await handle_command(runtime, message("/playbook"), "/playbook")
    listing = telegram.sent[-1]["text"]
    assert "1. Deploy" in listing and "2. Migrate" in listing
    await handle_command(runtime, message("/playbook 9"), "/playbook 9")
    assert "not found" in telegram.sent[-1]["text"]
    await handle_command(runtime, message("/playbook nope"), "/playbook nope")
    assert "Usage" in telegram.sent[-1]["text"]
    await handle_command(
        runtime, message("/playbook 1 ship it"), "/playbook 1 ship it"
    )
    assert devin.created_playbooks == ["pb-1"]
    assert devin.created_titles == ["Deploy"]
    assert "ship it" in devin.created[-1]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_revoke_command(tmp_path: Path) -> None:
    # /revoke is admin-only: strangers get silence, admins get a parse
    # check, and a valid id drops both the live approval and the stored
    # request
    store = Store(":memory:")
    telegram = _FakeTelegram()
    config = settings(
        tmp_path,
        telegram_allowed_users="900",
        telegram_admin_user_ids="900",
    )
    runtime = Bridge(config, store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    store.save_access_request(333, "bob", "Bob")
    store.decide_access_request(333, "approved", 900)
    runtime.approved_users.add(333)

    await handle_command(runtime, message("/revoke 333", user_id=111), "/revoke 333")
    assert telegram.sent == []
    await handle_command(runtime, message("/revoke nope", user_id=900), "/revoke nope")
    assert "Usage" in telegram.sent[-1]["text"]
    await handle_command(runtime, message("/revoke 333", user_id=900), "/revoke 333")
    assert telegram.sent[-1]["text"] == "Revoked access for 333."
    assert 333 not in runtime.approved_users
    denied = store.list_access_requests("denied")
    assert [r.user_id for r in denied] == [333]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_retry_command(tmp_path: Path) -> None:
    # /retry resends the last user text on the active session — and, like
    # every local-session control, is operator-gated on /platform local
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    store.update_conversation("222", "s1", last_user_text="again")
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    devin.get_session = lambda *_a, **_k: _async(  # type: ignore[method-assign]
        SessionState("blocked", "t", None, [])
    )
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    await handle_command(runtime, message("/retry"), "/retry")
    for _ in range(50):
        if ("s1", "again") in devin.sent:
            break
        await asyncio.sleep(0.02)
    assert ("s1", "again") in devin.sent
    await runtime.shutdown()

    lonely_telegram = _FakeTelegram()
    lonely = Bridge(
        settings(tmp_path), Store(":memory:"), _FakeDevin(), lonely_telegram  # type: ignore[arg-type]
    )
    await handle_command(lonely, message("/retry"), "/retry")
    assert "Nothing to retry" in lonely_telegram.sent[-1]["text"]
    await lonely.shutdown()

    local_store = Store(":memory:")
    local_store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:x",
        session_url="local:x",
        title="t",
    )
    local_store.update_conversation("222", "local:x", last_user_text="again")
    local_telegram = _FakeTelegram()
    local_runtime = Bridge(
        settings(
            tmp_path,
            telegram_admin_user_ids="900",
            telegram_local_user_ids="777",
            telegram_allowed_users="111,777,900",
        ),
        local_store,
        _FakeDevin(),
        local_telegram,  # type: ignore[arg-type]
    )
    await handle_command(local_runtime, message("/retry", user_id=111), "/retry")
    assert "local operators only" in local_telegram.sent[-1]["text"]
    sent: list[tuple[str, str]] = []

    async def fake_local_send(session_id: str, text: str) -> None:
        sent.append((session_id, text))

    local_runtime.local.send_message = fake_local_send  # type: ignore[method-assign]
    local_runtime.start_watcher = lambda *a, **k: _async(None)  # type: ignore[method-assign]
    await handle_command(local_runtime, message("/retry", user_id=777), "/retry")
    assert sent == [("local:x", "again")]
    await local_runtime.shutdown()


@pytest.mark.asyncio
async def test_secrets_command_resolves_keys(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    store = Store(":memory:")
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    await handle_command(runtime, message("/secrets KEY_ONE"), "/secrets KEY_ONE")
    assert store.get_settings("222").secret_id_list == ["secret-1"]
    await handle_command(runtime, message("/secrets NOPE"), "/secrets NOPE")
    assert "Unknown secrets" in str(telegram.sent[-1]["text"])
    assert store.get_settings("222").secret_id_list == ["secret-1"]
    await runtime.handle_user_turn(message("hello"), "hello")
    assert devin.created_options[-1]["secret_ids"] == ["secret-1"]
    await handle_command(runtime, message("/secrets clear"), "/secrets clear")
    assert store.get_settings("222").secret_ids is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_secrets_acu_and_flag_settings_submenus(tmp_path: Path) -> None:
    store = Store(":memory:")
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    callback = {
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
    }
    await runtime.handle_callback({**callback, "id": "c1", "data": "cfg:secrets:menu"})
    callbacks = [
        b["callback_data"]
        for row in telegram.markup_edits[-1]["inline_keyboard"]
        for b in row
    ]
    assert "cfg:secrets:secret-1" in callbacks
    assert "cfg:secrets:clear" in callbacks
    await runtime.handle_callback({**callback, "id": "c2", "data": "cfg:secrets:secret-1"})
    assert store.get_settings("222").secret_id_list == ["secret-1"]
    await runtime.handle_callback({**callback, "id": "c3", "data": "cfg:secrets:secret-1"})
    assert store.get_settings("222").secret_ids is None
    await runtime.handle_callback({**callback, "id": "c4", "data": "cfg:acu:10"})
    assert store.get_settings("222").acu_limit == 10
    await runtime.handle_callback({**callback, "id": "c5", "data": "cfg:acu:default"})
    assert store.get_settings("222").acu_limit is None
    await runtime.handle_callback({**callback, "id": "c5b", "data": "cfg:acu:1000000"})
    assert store.get_settings("222").acu_limit is None
    await runtime.handle_callback({**callback, "id": "c5c", "data": "cfg:acu:nope"})
    assert store.get_settings("222").acu_limit is None
    await runtime.handle_callback({**callback, "id": "c5d", "data": "cfg:acu:0"})
    assert store.get_settings("222").acu_limit is None
    # superscript ² passes isdigit() but not isdecimal()/int()
    await runtime.handle_callback({**callback, "id": "c5e", "data": "cfg:acu:²"})
    assert store.get_settings("222").acu_limit is None
    await runtime.handle_callback({**callback, "id": "c6", "data": "cfg:unlisted:on"})
    assert store.get_settings("222").unlisted is True
    await runtime.handle_callback({**callback, "id": "c7", "data": "cfg:idempotent:off"})
    assert store.get_settings("222").idempotent is False
    await runtime.handle_callback({**callback, "id": "c8", "data": "cfg:unlisted:inherit"})
    assert store.get_settings("222").unlisted is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_devin_client_secrets_lists_and_caches() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.url.path == "/v3/organizations/o1/secrets"
        return httpx.Response(
            200,
            json={
                "items": [
                    {"key": "KEY_ONE", "secret_id": "secret-1"},
                    {"key": "KEY_TWO", "secret_id": "secret-2"},
                ]
            },
        )

    devin = DevinClient(
        "key",
        "https://devin.test",
        3,
        service_user_api_key="svc",
        org_id="o1",
        transport=httpx.MockTransport(handler),
    )
    assert await devin.secrets() == [("KEY_ONE", "secret-1"), ("KEY_TWO", "secret-2")]
    assert await devin.secrets() == [("KEY_ONE", "secret-1"), ("KEY_TWO", "secret-2")]
    assert calls == 1
    await devin.close()


@pytest.mark.asyncio
async def test_devin_client_create_session_sends_new_options() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.url.path == "/v3/organizations/o1/sessions"
        assert body["max_acu_limit"] == 7
        assert body["tags"] == ["telegram-bridge", "alpha"]
        assert body["secret_ids"] == ["secret-1"]
        assert body["knowledge_ids"] == ["k1"]
        assert body["snapshot_id"] == "snap-1"
        assert body["unlisted"] is True
        assert body["idempotent"] is False
        return httpx.Response(200, json={"session_id": "s1", "url": "u"})

    devin = DevinClient(
        "key",
        "https://devin.test",
        3,
        service_user_api_key="svc",
        org_id="o1",
        transport=httpx.MockTransport(handler),
    )
    await devin.create_session(
        "p",
        None,
        acu_limit=7,
        tags=["alpha"],
        secret_ids=["secret-1"],
        knowledge_ids=["k1"],
        snapshot_id="snap-1",
        unlisted=True,
        idempotent=False,
    )
    await devin.close()


@pytest.mark.asyncio
async def test_devin_modes_probes_once_and_caches() -> None:
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            422,
            json={"detail": "devin_mode: Input should be 'normal' or 'fast'"},
        )

    devin = DevinClient(
        "key",
        "https://devin.test",
        3,
        service_user_api_key="svc",
        org_id="o1",
        transport=httpx.MockTransport(handler),
    )
    assert await devin.devin_modes() == ["normal", "fast"]
    assert await devin.devin_modes() == ["normal", "fast"]
    assert calls == 1
    await devin.close()


@pytest.mark.asyncio
async def test_devin_client_create_session_clamps_acu_limit() -> None:
    bodies = []

    async def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"session_id": "s1", "url": "u"})

    devin = DevinClient(
        "key",
        "https://devin.test",
        3,
        service_user_api_key="svc",
        org_id="o1",
        transport=httpx.MockTransport(handler),
    )
    await devin.create_session("p", None, acu_limit=1000000)
    await devin.create_session("p", None, acu_limit=0)
    assert bodies[0]["max_acu_limit"] == MAX_ACU_LIMIT
    assert bodies[1]["max_acu_limit"] == 1
    await devin.close()

    devin = DevinClient(
        "key",
        "https://devin.test",
        5000,
        service_user_api_key="svc",
        org_id="o1",
        transport=httpx.MockTransport(handler),
    )
    await devin.create_session("p", None)
    assert bodies[2]["max_acu_limit"] == MAX_ACU_LIMIT
    await devin.close()


@pytest.mark.asyncio
async def test_telegram_topic_error_includes_description() -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"ok": False, "description": "Bad Request: not a forum"},
        )

    telegram = TelegramClient(
        "fake-token",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(RuntimeError, match="not a forum"):
        await telegram.create_forum_topic(222, "New topic")
    await telegram.close()


@pytest.mark.asyncio
async def test_answer_callback_query_swallows_only_stale_query_error() -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "ok": False,
                "description": (
                    "Bad Request: query is too old and response timeout "
                    "expired or query ID is invalid"
                ),
            },
        )

    telegram = TelegramClient(
        "fake-token",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(handler),
    )
    # a stale tap's failed ack must not take the handler's error path
    await telegram.answer_callback_query("cb-1")
    await telegram.answer_callback_query("cb-2", "This choice expired")
    await telegram.close()


@pytest.mark.asyncio
async def test_answer_callback_query_reraises_other_errors() -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"ok": False, "description": "Bad Request: chat not found"},
        )

    telegram = TelegramClient(
        "fake-token",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(RuntimeError, match="chat not found"):
        await telegram.answer_callback_query("cb-1")
    await telegram.close()


@pytest.mark.asyncio
async def test_telegram_parse_fallback_preserves_then_drops_markup() -> None:
    bodies: list[dict[str, object]] = []
    attempts = 0

    async def telegram_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        bodies.append(json.loads(request.content))
        if attempts == 1:
            return httpx.Response(
                400,
                json={
                    "ok": False,
                    "description": "Bad Request: can't parse entities",
                },
            )
        if attempts == 2:
            return httpx.Response(
                400,
                json={
                    "ok": False,
                    "description": "Bad Request: can't parse inline keyboard button",
                },
            )
        return httpx.Response(200, json={"ok": True, "result": {}})

    telegram = TelegramClient(
        "fake-token",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(telegram_handler),
    )
    await telegram.send_message(
        222,
        "*hello*",
        parse_mode="MarkdownV2",
        reply_markup={"inline_keyboard": []},
    )
    assert "parse_mode" not in bodies[1]
    assert "reply_markup" in bodies[1]
    assert "reply_markup" not in bodies[2]
    await telegram.close()


@pytest.mark.asyncio
async def test_watcher_settles_stale_status_and_renders_options() -> None:
    class FakeDevin:
        def __init__(self) -> None:
            self.calls = 0

        async def get_session(
            self, _: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            self.calls += 1
            messages = (
                [
                    DevinMessage(
                        "devin_message",
                        "event-1",
                        "**Done**\nOPTIONS: Yes | No.",
                        None,
                    )
                ]
                if self.calls == 4
                else []
            )
            status = (
                "working"
                if self.calls == 3
                else "blocked"
            )
            return SessionState(
                status,
                "title",
                None,
                messages,
                status_detail=(
                    "waiting_for_approval" if status == "blocked" else None
                ),
            )

    class FakeTelegram:
        def __init__(self) -> None:
            self.sent: list[dict[str, object]] = []
            self.reactions: list[str] = []

        async def send_message(self, chat_id: int, text: str, **kwargs: object) -> None:
            self.sent.append({"chat_id": chat_id, "text": text, **kwargs})

        async def send_markdown(
            self, chat_id: int, text: str, **kwargs: object
        ) -> list[dict[str, object]]:
            await self.send_message(chat_id, text, **kwargs)
            return [{**self.sent[-1], "message_id": len(self.sent)}]

        async def send_chat_action(self, *_: object, **__: object) -> None:
            return None

        async def set_message_reaction(
            self, _chat_id: int, _message_id: int, emoji: str
        ) -> None:
            self.reactions.append(emoji)

        async def react(
            self, chat_id: int, message_id: int | None, emoji: str | None
        ) -> bool:
            if message_id is None:
                return False
            try:
                await self.set_message_reaction(chat_id, message_id, emoji)
            except Exception:  # noqa: BLE001 - mirrors client
                return False
            return True

    now = 0.0

    def clock() -> float:
        return now

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += max(seconds, 1.0)

    config = settings(
        Path("/tmp"),
        devin_poll_seconds=1,
        devin_watch_timeout_seconds=20,
        devin_settle_seconds=30,
    )
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = FakeTelegram()
    devin = FakeDevin()
    await SessionWatcher(
        conversation,
        store,
        devin,
        telegram,  # type: ignore[arg-type]
        config,
        clock=clock,
        sleep=sleep,
        trigger_message_id=7,
    ).run()
    assert [item["text"] for item in telegram.sent] == [
        "**Done**",
        "💬 Waiting for your reply · approval",
    ]
    assert "parse_mode" not in telegram.sent[0]
    markup = cast(dict[str, object], telegram.sent[0]["reply_markup"])
    keyboard = cast(list[list[dict[str, str]]], markup["inline_keyboard"])
    assert [row[0]["text"] for row in keyboard] == ["Yes", "No."]
    assert devin.calls == 4
    assert telegram.reactions == ["👍"]
    # the finish notice for an approval-waiting session deep-links the card
    notice_markup = cast(dict[str, object], telegram.sent[1]["reply_markup"])
    notice_keyboard = cast(
        list[list[dict[str, str]]], notice_markup["inline_keyboard"]
    )
    assert notice_keyboard[0][0]["text"] == "✅ Open approval in Devin ↗"
    assert notice_keyboard[0][0]["url"] == "https://devin.test/s1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,detail,expected",
    [
        (
            "suspended",
            "inactivity",
            "💤 Session suspended — send a message to resume · idle timeout",
        ),
        ("finished", "inactivity", "✓ Finished · idle timeout"),
        ("blocked", None, "💬 Waiting for your reply"),
    ],
)
async def test_watcher_finish_notice_detail_suffix(
    status: str,
    detail: str | None,
    expected: str,
    tmp_path: Path,
) -> None:
    class FakeDevin:
        v3_enabled = False

        async def get_session(
            self,
            _: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            return SessionState(
                status,
                "title",
                None,
                [DevinMessage("devin_message", "e1", "Done", None)],
                status_detail=detail,
            )

        async def download_attachment(
            self, _url: str
        ) -> tuple[bytes, str] | None:
            return None

    telegram = _FakeTelegram()
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    await SessionWatcher(
        conversation,
        store,
        FakeDevin(),
        telegram,  # type: ignore[arg-type]
        settings(
            tmp_path,
            devin_poll_seconds=1,
            devin_watch_timeout_seconds=20,
            devin_settle_seconds=30,
        ),
        trigger_message_id=7,
    ).run()
    assert telegram.sent[-1]["text"] == expected
    assert telegram.reactions == ["👍"]


@pytest.mark.asyncio
async def test_watcher_timeout_close_keeps_detail_suffix(tmp_path: Path) -> None:
    # Working -> finished with no messages: the close waits on the settle
    # window (nothing delivered), so the watch timeout fires it — and the
    # notice keeps previous_detail's suffix.
    class FakeDevin:
        v3_enabled = False

        def __init__(self) -> None:
            self.calls = 0

        async def get_session(
            self,
            _: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            self.calls += 1
            status = "working" if self.calls == 1 else "finished"
            return SessionState(
                status,
                "title",
                None,
                [],
                status_detail="inactivity" if status == "finished" else None,
            )

        async def download_attachment(
            self, _url: str
        ) -> tuple[bytes, str] | None:
            return None

    now = 0.0

    def clock() -> float:
        return now

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += max(seconds, 1.0)

    telegram = _FakeTelegram()
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        last_event_id="e0",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    await SessionWatcher(
        conversation,
        store,
        FakeDevin(),
        telegram,  # type: ignore[arg-type]
        settings(
            tmp_path,
            devin_poll_seconds=1,
            devin_watch_timeout_seconds=5,
            devin_settle_seconds=30,
        ),
        clock=clock,
        sleep=sleep,
        trigger_message_id=7,
        trigger_at=now,
    ).run()
    assert telegram.sent[-1]["text"] == "✓ Finished · idle timeout"
    assert telegram.reactions == ["👍"]


@pytest.mark.asyncio
async def test_watcher_outlives_timeout_while_session_working(
    tmp_path: Path,
) -> None:
    # A still-working session must not lose its watcher at
    # DEVIN_WATCH_TIMEOUT_SECONDS — replies would strand until the next
    # user message. Only the larger active cap ends the watch.
    class FakeDevin:
        v3_enabled = False

        async def get_session(
            self,
            _: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            return SessionState("working", "title", None, [])

        async def download_attachment(
            self, _url: str
        ) -> tuple[bytes, str] | None:
            return None

    now = 0.0

    def clock() -> float:
        return now

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += max(seconds, 1.0)

    telegram = _FakeTelegram()
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        last_event_id="e0",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    await SessionWatcher(
        conversation,
        store,
        FakeDevin(),
        telegram,  # type: ignore[arg-type]
        settings(
            tmp_path,
            devin_poll_seconds=1,
            devin_watch_timeout_seconds=5,
            devin_active_watch_timeout_seconds=12,
            devin_settle_seconds=30,
        ),
        clock=clock,
        sleep=sleep,
        trigger_message_id=7,
        trigger_at=now,
    ).run()
    assert now >= 12
    assert telegram.sent[-1]["text"].startswith("⏳ Devin is still working")


@pytest.mark.asyncio
async def test_resume_watchers_covers_the_active_window(tmp_path: Path) -> None:
    # A bridge restart must recover watchers for sessions still inside the
    # active window — quiet-but-working conversations older than the short
    # timeout used to be skipped, stranding replies again.
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="recent",
    )
    store.save_conversation(
        conv_key="333",
        chat_id=333,
        thread_id=None,
        session_id="s2",
        session_url="https://devin.test/s2",
        title="ancient",
    )
    now = time.time()
    store.connection.execute(
        "UPDATE conversations SET updated_at = ? WHERE conv_key = '222'",
        (now - 3600,),
    )
    store.connection.execute(
        "UPDATE conversations SET updated_at = ? WHERE conv_key = '333'",
        (now - 90000,),
    )
    store.connection.commit()
    runtime = Bridge(
        settings(
            tmp_path,
            devin_watch_timeout_seconds=1800,
            devin_active_watch_timeout_seconds=86400,
        ),
        store,
        _FakeDevin(),
        _FakeTelegram(),  # type: ignore[arg-type]
    )
    await runtime._resume_watchers()
    assert set(runtime.watchers) == {"s1"}
    for task in runtime.watchers.values():
        task.cancel()
    await asyncio.gather(*runtime.watchers.values(), return_exceptions=True)


@pytest.mark.asyncio
async def test_resume_watchers_skips_idle_local_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(":memory:")

    def save_conversation(conv_key: str, session_id: str) -> None:
        store.save_conversation(
            conv_key=conv_key,
            chat_id=int(conv_key),
            thread_id=None,
            session_id=session_id,
            session_url=f"https://devin.test/{session_id}",
            title=session_id,
        )

    save_conversation("222", "local:idle")
    save_conversation("223", "local:pending")
    store.set_pending_prompt("223", "local:pending", "interrupted")
    save_conversation("224", "local:events")
    store.append_local_event("local:events", "1", None, "undelivered")
    save_conversation("225", "devin-cloud")
    runtime = Bridge(
        settings(tmp_path, admin_user_ids="111"),
        store,
        _FakeDevin(),
        _FakeTelegram(),  # type: ignore[arg-type]
    )
    started: list[str] = []

    async def record_start(conversation: object, **_kwargs: object) -> None:
        started.append(conversation.session_id)  # type: ignore[attr-defined]

    monkeypatch.setattr(runtime, "start_watcher", record_start)
    await runtime._resume_watchers()
    assert set(started) == {"local:pending", "local:events", "devin-cloud"}

    async def not_finished(_session_id: str) -> bool:
        return False

    async def send_session_message(_session_id: str, _text: str) -> None:
        return None

    monkeypatch.setattr(runtime, "_is_finished", not_finished)
    monkeypatch.setattr(runtime, "send_session_message", send_session_message)
    await runtime.handle_user_turn(message("follow-up"), "follow-up")
    assert started[-1] == "local:idle"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["blocked", "finished"])
async def test_watcher_skips_finish_notice_when_turns_queued(
    status: str, tmp_path: Path
) -> None:
    class QueuedDevin(_FakeDevin):
        async def get_session(
            self, _: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                status,
                "title",
                None,
                [DevinMessage("devin_message", "e1", "Done", None)],
            )

    now = 0.0

    def clock() -> float:
        return now

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += max(seconds, 1.0)

    config = settings(
        tmp_path,
        devin_poll_seconds=1,
        devin_watch_timeout_seconds=20,
        devin_settle_seconds=30,
    )
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        QueuedDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        config,
        clock=clock,
        sleep=sleep,
        trigger_message_id=7,
        has_queued=lambda: True,
    ).run()
    texts = [str(item["text"]) for item in telegram.sent]
    assert "Done" in texts
    assert "💬 Waiting for your reply" not in texts
    assert "✓ Finished" not in texts
    # the notice waits for the queued turn, but this turn's mark still lands
    assert telegram.reactions == ["👍"]


@pytest.mark.asyncio
async def test_recovery_watcher_collapses_backlog_into_digest(
    tmp_path: Path,
) -> None:
    class BacklogDevin(_FakeDevin):
        async def get_session(
            self, _: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "blocked",
                "title",
                None,
                [
                    DevinMessage("devin_message", f"e{i}", f"Reply {i}", None)
                    for i in range(1, 5)
                ],
            )

    now = 0.0

    def clock() -> float:
        return now

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += max(seconds, 1.0)

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        BacklogDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(
            tmp_path,
            devin_poll_seconds=1,
            devin_watch_timeout_seconds=20,
            devin_settle_seconds=30,
        ),
        clock=clock,
        sleep=sleep,
        resume_from=now,
    ).run()
    texts = [str(item["text"]) for item in telegram.sent]
    digests = [t for t in texts if "While the bridge was restarting" in t]
    assert len(digests) == 1
    assert "4 replies" in digests[0]
    for i in range(1, 5):
        assert f"Reply {i}" in digests[0]
    assert not [t for t in texts if t.startswith("Reply ")]
    assert store.get_conversation("222").last_event_id == "e4"


@pytest.mark.asyncio
async def test_recovery_digest_excludes_attachment_replies(
    tmp_path: Path,
) -> None:
    url = "https://app.devin.ai/attachments/x/report.csv"

    class BacklogDevin(_FakeDevin):
        async def get_session(
            self, _: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "blocked",
                "title",
                None,
                [
                    DevinMessage("devin_message", "e1", "Reply 1", None),
                    DevinMessage(
                        "devin_message",
                        "e2",
                        'Here is the CSV\nATTACHMENT:{"url":"' + url + '"}',
                        None,
                    ),
                    DevinMessage("devin_message", "e3", "Reply 3", None),
                    DevinMessage("devin_message", "e4", "Reply 4", None),
                ],
            )

    now = 0.0

    def clock() -> float:
        return now

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += max(seconds, 1.0)

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        BacklogDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(
            tmp_path,
            devin_poll_seconds=1,
            devin_watch_timeout_seconds=20,
            devin_settle_seconds=30,
        ),
        clock=clock,
        sleep=sleep,
        resume_from=now,
    ).run()
    texts = [str(item["text"]) for item in telegram.sent]
    digests = [t for t in texts if "While the bridge was restarting" in t]
    assert len(digests) == 1
    assert "3 replies" in digests[0]
    assert "Reply 1" in digests[0]
    # the prose+file reply is not folded into the digest — the digest is
    # plain text and covering it would silently drop the attachment
    assert "Here is the CSV" not in digests[0]
    delivered = [t for t in texts if "While the bridge was restarting" not in t]
    assert any("Here is the CSV" in t for t in delivered)
    assert store.get_conversation("222").last_event_id == "e4"


@pytest.mark.asyncio
async def test_recovery_digest_excludes_local_file_markdown_links(
    tmp_path: Path,
) -> None:
    artifact = tmp_path / "spec.md"
    artifact.write_text("# spec\n")
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="local:x",
        session_url="local", title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    watcher = SessionWatcher(
        conversation,
        store,
        LocalClient(cwd=str(tmp_path / "lw")),  # type: ignore[arg-type]
        telegram,
        settings(tmp_path),
    )
    covered = await watcher._deliver_digest(
        [
            DevinMessage("devin_message", "e1", "Reply 1", None),
            DevinMessage(
                "devin_message",
                "e2",
                f"Here is [the spec]({artifact.as_uri()})",
                None,
            ),
            DevinMessage("devin_message", "e3", "Reply 3", None),
        ],
        SessionState("blocked", "title", None, []),
    )
    assert covered == {0, 2}
    digest = str(telegram.sent[-1]["text"])
    assert "2 replies" in digest
    assert "Here is [the spec]" not in digest


@pytest.mark.asyncio
async def test_recovery_digest_stays_under_message_cap(
    tmp_path: Path,
) -> None:
    class HugeDevin(_FakeDevin):
        async def get_session(
            self, _: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "blocked",
                "title",
                None,
                [
                    DevinMessage(
                        "devin_message", f"e{i}", "x" * 300, None
                    )
                    for i in range(1, 40)
                ],
            )

    now = 0.0

    def clock() -> float:
        return now

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += max(seconds, 1.0)

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        HugeDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(
            tmp_path,
            devin_poll_seconds=1,
            devin_watch_timeout_seconds=20,
            devin_settle_seconds=30,
        ),
        clock=clock,
        sleep=sleep,
        resume_from=now,
    ).run()
    digests = [
        str(item["text"])
        for item in telegram.sent
        if "While the bridge was restarting" in str(item["text"])
    ]
    assert len(digests) == 1
    assert len(digests[0]) <= 4096
    assert "39 replies" in digests[0]


@pytest.mark.asyncio
async def test_recovery_digest_falls_back_for_marker_only_replies(
    tmp_path: Path,
) -> None:
    class MarkerDevin(_FakeDevin):
        async def get_session(
            self, _: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "blocked",
                "title",
                None,
                [
                    DevinMessage(
                        "devin_message", f"e{i}", "OPTIONS: Yes | No", None
                    )
                    for i in range(1, 4)
                ],
            )

    now = 0.0

    def clock() -> float:
        return now

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += max(seconds, 1.0)

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        MarkerDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(
            tmp_path,
            devin_poll_seconds=1,
            devin_watch_timeout_seconds=20,
            devin_settle_seconds=30,
        ),
        clock=clock,
        sleep=sleep,
        resume_from=now,
    ).run()
    texts = [str(item["text"]) for item in telegram.sent]
    assert not [t for t in texts if "While the bridge was restarting" in t]
    assert len([t for t in texts if "Choose an option:" in t]) == 3


@pytest.mark.asyncio
async def test_start_watcher_acks_superseded_trigger(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    await runtime.start_watcher(conversation, trigger_message_id=11)
    await runtime.start_watcher(conversation, trigger_message_id=22)
    assert telegram.reactions == []
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_webhook_new_message_watcher_and_duplicate(
    tmp_path: Path,
) -> None:
    state_calls = 0
    telegram_calls: list[tuple[str, dict[str, object]]] = []

    async def devin_handler(request: httpx.Request) -> httpx.Response:
        nonlocal state_calls
        if request.url.path == "/v1/sessions":
            return httpx.Response(
                200,
                json={"session_id": "s1", "url": "https://devin.test/s1"},
            )
        if request.url.path == "/v1/sessions/s1":
            state_calls += 1
            return httpx.Response(
                200,
                json={
                    "status_enum": "finished",
                    "title": "title",
                    "pull_request": None,
                    "messages": [
                        {
                            "type": "devin_message",
                            "event_id": "e1",
                            "message": "first",
                        },
                        {
                            "type": "devin_message",
                            "event_id": "e2",
                            "message": "second",
                        },
                    ],
                },
            )
        return httpx.Response(200, json={})

    async def telegram_handler(request: httpx.Request) -> httpx.Response:
        payload = request.content
        value = json.loads(payload) if payload else {}
        telegram_calls.append((request.url.path, value))
        return httpx.Response(200, json={"ok": True, "result": {}})

    config = settings(tmp_path)
    app = create_app(
        config,
        store=Store(config.database_path),
        devin=DevinClient(
            "fake-key",
            "https://devin.test",
            3,
            transport=httpx.MockTransport(devin_handler),
        ),
        telegram=TelegramClient(
            "fake-token",
            base_url="https://telegram.test/botfake",
            transport=httpx.MockTransport(telegram_handler),
        ),
    )
    runtime = cast(object, app.state.bridge)
    await runtime.startup()  # type: ignore[attr-defined]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        update = {"update_id": 1, "message": message("hello")}
        response = await client.post(
            "/telegram/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "secret-placeholder"},
            json=update,
        )
        assert response.status_code == 200
        duplicate = await client.post(
            "/telegram/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "secret-placeholder"},
            json=update,
        )
        assert duplicate.status_code == 200
        await asyncio.sleep(0.05)
    send_texts = [
        (
            value["text"]
            if path.endswith("/sendMessage")
            else cast(dict[str, object], value["rich_message"])["markdown"]
        )
        for path, value in telegram_calls
        if (
            path.endswith("/sendMessage")
            and isinstance(value.get("text"), str)
        )
        or (
            path.endswith("/sendRichMessage")
            and isinstance(value.get("rich_message"), dict)
        )
    ]
    assert any("Started session" in text for text in send_texts)
    assert "first" in send_texts
    assert "second" in send_texts
    assert state_calls == 1
    await runtime.shutdown()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_notify_auth_and_photo_upload(tmp_path: Path) -> None:
    devin_paths: list[str] = []
    telegram_calls: list[tuple[str, dict[str, object]]] = []

    async def devin_handler(request: httpx.Request) -> httpx.Response:
        devin_paths.append(request.url.path)
        if request.url.path == "/v1/sessions":
            return httpx.Response(
                200,
                json={"session_id": "s1", "url": "https://devin.test/s1"},
            )
        if request.url.path == "/v1/attachments":
            attachment_bodies.append(request.content)
            return httpx.Response(200, json="https://files.test/a")
        if request.url.path == "/v1/sessions/s1":
            return httpx.Response(
                200,
                json={
                    "status_enum": "working",
                    "title": "title",
                    "pull_request": None,
                    "messages": [],
                },
            )
        return httpx.Response(200, json={})

    async def telegram_handler(request: httpx.Request) -> httpx.Response:
        value = json.loads(request.content) if request.content else {}
        telegram_calls.append((request.url.path, value))
        if request.url.path.endswith("/getFile"):
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "photos/a.jpg"}})
        if request.url.path.startswith("/file/"):
            return httpx.Response(200, content=b"image")
        return httpx.Response(200, json={"ok": True, "result": {}})

    config = settings(tmp_path)
    attachment_bodies: list[bytes] = []
    app = create_app(
        config,
        store=Store(config.database_path),
        devin=DevinClient(
            "fake-key",
            "https://devin.test",
            3,
            transport=httpx.MockTransport(devin_handler),
        ),
        telegram=TelegramClient(
            "fake-token",
            base_url="https://telegram.test/botfake",
            transport=httpx.MockTransport(telegram_handler),
        ),
    )
    runtime = app.state.bridge
    await runtime.startup()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        unauthorized = await client.post("/notify", json={"text": "x"})
        assert unauthorized.status_code == 403
        notified = await client.post(
            "/notify",
            headers={"Authorization": "Bearer notify-placeholder"},
            json={"text": "x", "chat_id": 222},
        )
        assert notified.json() == {
            "sent": 1,
            "thread_id": None,
            "bound": False,
        }
        photo = message(
            "look",
            message_id=8,
        )
        photo["photo"] = [{"file_id": "file-1", "width": 1, "height": 1}]
        photo.pop("text")
        response = await client.post(
            "/telegram/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "secret-placeholder"},
            json={"update_id": 2, "message": photo},
        )
        assert response.status_code == 200
        await asyncio.sleep(0.03)
        voice = message("listen", message_id=9)
        voice["voice"] = {"file_id": "voice-1", "file_size": 10}
        voice.pop("text")
        response = await client.post(
            "/telegram/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "secret-placeholder"},
            json={"update_id": 3, "message": voice},
        )
        assert response.status_code == 200
        await asyncio.sleep(0.03)
    assert "/v1/attachments" in devin_paths
    assert any(b"voice.ogg" in body for body in attachment_bodies)
    assert any(
        value.get("chat_id") == 222
        for path, value in telegram_calls
        if path.endswith("/sendMessage")
    )
    await runtime.shutdown()


class _FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []
        self.reactions: list[str] = []
        self.answers: list[str] = []
        self.edits: list[str] = []
        self.markup_edits: list[dict[str, object]] = []
        self.drafts: list[dict[str, object]] = []
        self.actions: list[dict[str, object]] = []
        self.edited_topics: list[tuple[int, int, str]] = []
        self.created_topics: list[tuple[int, str]] = []
        self.deleted: list[tuple[int, int]] = []
        self.delete_error: Exception | None = None
        self.deleted_topics: list[tuple[int, int]] = []
        self.documents: list[dict[str, object]] = []
        self.photos: list[dict[str, object]] = []
        self.topic_error: Exception | None = None
        self.draft_error: Exception | None = None
        # Rich blocks off by default so existing tests exercise the HTML
        # fallback; tests for the blocks path opt in.
        self.rich_enabled = False
        self.rich_error: Exception | None = None
        self.pinned: list[tuple[int, int]] = []
        self.polls: list[dict[str, object]] = []
        self.reaction_targets: list[int] = []
        self.edit_kwargs: list[dict[str, object]] = []
        self.command_sets: list[tuple[list[dict], dict | None]] = []
        self.command_error: Exception | None = None
        self.send_error: Exception | None = None

    async def set_my_commands(
        self, commands: list[dict], scope: dict | None = None
    ) -> None:
        if self.command_error is not None:
            raise self.command_error
        self.command_sets.append((list(commands), scope))

    async def send_message(
        self,
        chat_id: int,
        text: str,
        **kwargs: object,
    ) -> dict[str, object]:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return {"message_id": len(self.sent)}

    async def send_markdown(
        self, chat_id: int, text: str, **kwargs: object
    ) -> list[dict[str, object]]:
        await self.send_message(chat_id, text, **kwargs)
        return [{**self.sent[-1], "message_id": len(self.sent)}]

    async def send_rich_message(
        self,
        chat_id: int,
        markdown: str = "",
        *,
        blocks: list[dict[str, object]] | None = None,
        **kwargs: object,
    ) -> dict[str, object]:
        if self.rich_error is not None:
            raise self.rich_error
        self.sent.append(
            {
                "chat_id": chat_id,
                "text": markdown,
                "blocks": blocks,
                **kwargs,
            }
        )
        return {"message_id": len(self.sent)}

    async def send_document(
        self,
        chat_id: int,
        filename: str,
        content: bytes,
        **kwargs: object,
    ) -> dict[str, object]:
        self.documents.append(
            {
                "chat_id": chat_id,
                "filename": filename,
                "content": content,
                **kwargs,
            }
        )
        return {"message_id": len(self.sent) + len(self.documents)}

    async def send_photo(
        self,
        chat_id: int,
        filename: str,
        content: bytes,
        **kwargs: object,
    ) -> dict[str, object]:
        self.photos.append(
            {
                "chat_id": chat_id,
                "filename": filename,
                "content": content,
                **kwargs,
            }
        )
        return {"message_id": len(self.sent) + len(self.photos)}

    async def create_forum_topic(self, chat_id: int, name: str) -> int:
        if self.topic_error is not None:
            raise self.topic_error
        self.created_topics.append((chat_id, name))
        return 18 + len(self.created_topics)

    async def send_chat_action(
        self, chat_id: int, **kwargs: object
    ) -> None:
        self.actions.append({"chat_id": chat_id, **kwargs})

    async def send_message_draft(
        self, chat_id: int, draft_id: int, text: str = "", **kwargs: object
    ) -> None:
        if self.draft_error is not None:
            raise self.draft_error
        self.drafts.append(
            {"chat_id": chat_id, "draft_id": draft_id, "text": text, **kwargs}
        )

    async def set_message_reaction(
        self, _chat_id: int, message_id: int, emoji: str
    ) -> None:
        self.reactions.append(emoji)
        self.reaction_targets.append(message_id)

    async def react(
        self, chat_id: int, message_id: int | None, emoji: str | None
    ) -> bool:
        if message_id is None:
            return False
        try:
            await self.set_message_reaction(chat_id, message_id, emoji)
        except Exception:  # noqa: BLE001 - mirrors client
            return False
        return True

    async def answer_callback_query(
        self, _callback_id: str, text: str | None = None
    ) -> None:
        if text is not None:
            self.answers.append(text)

    async def edit_message_text(
        self, _chat_id: int, _message_id: int, text: str, **kwargs: object
    ) -> None:
        self.edits.append(text)
        self.edit_kwargs.append(kwargs)

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append((chat_id, message_id))

    async def delete_forum_topic(self, chat_id: int, thread_id: int) -> None:
        self.deleted_topics.append((chat_id, thread_id))

    async def edit_message_reply_markup(
        self, _chat_id: int, _message_id: int, markup: dict[str, object] | None = None
    ) -> None:
        self.markup_edits.append(markup or {"inline_keyboard": []})

    async def edit_forum_topic(
        self, chat_id: int, thread_id: int, name: str
    ) -> None:
        self.edited_topics.append((chat_id, thread_id, name))

    async def get_me(self) -> dict[str, object]:
        return {}

    async def close(self) -> None:
        return None

    async def pin_chat_message(self, chat_id: int, message_id: int) -> None:
        self.pinned.append((chat_id, message_id))

    async def send_poll(
        self, chat_id: int, question: str, options: list[str], **kwargs: object
    ) -> dict[str, object]:
        self.polls.append(
            {"chat_id": chat_id, "question": question, "options": options, **kwargs}
        )
        return {"message_id": 10_000 + len(self.polls)}

    async def get_file(self, file_id: str) -> str:
        return f"path/{file_id}"

    async def download_file(self, _file_path: str) -> bytes:
        return b"audio"


class _FakeDevin:
    v3_enabled = False

    def __init__(self) -> None:
        self.created: list[str] = []
        self.created_titles: list[str | None] = []
        self.created_playbooks: list[str | None] = []
        self.created_modes: list[str | None] = []
        self.created_repos: list[list[str] | None] = []
        self.created_platforms: list[str | None] = []
        self.created_options: list[dict[str, object]] = []
        self.sent: list[tuple[str, str]] = []
        self.terminated: list[str] = []
        self.playbooks: list[tuple[str, str]] = []

    async def create_session(
        self,
        prompt: str,
        title: str | None,
        playbook_id: str | None = None,
        devin_mode: str | None = None,
        repos: list[str] | None = None,
        platform: str | None = None,
        **options: object,
    ) -> tuple[str, str]:
        self.created.append(prompt)
        self.created_titles.append(title)
        self.created_playbooks.append(playbook_id)
        self.created_modes.append(devin_mode)
        self.created_repos.append(repos)
        self.created_platforms.append(platform)
        self.created_options.append(options)
        return "s1", "https://devin.test/s1"

    async def send_message(self, session_id: str, text: str) -> None:
        self.sent.append((session_id, text))

    async def upload_attachment(
        self,
        filename: str,
        _content: bytes,
        _content_type: str,
    ) -> str:
        return f"https://files.test/{filename}"

    async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
        return SessionState("working", "title", None, [])

    async def devin_modes(self) -> list[str]:
        return list(DEVIN_MODES)

    async def repos(self) -> list[str]:
        return ["a/b", "c/d", "e/f"]

    async def platforms(self) -> list[str]:
        return ["linux", "macos", "windows", "mypool"]

    async def secrets(self) -> list[tuple[str, str]]:
        return [("KEY_ONE", "secret-1"), ("KEY_TWO", "secret-2")]

    async def terminate(self, session_id: str) -> None:
        self.terminated.append(session_id)

    async def list_playbooks(self) -> list[object]:
        return []

    async def download_attachment(self, _url: str) -> tuple[bytes, str] | None:
        return None

    async def fetch_github_pr(
        self,
        _url: str,
        _token: str | None = None,
    ) -> dict[str, object] | None:
        return None

    async def session_consumption(
        self,
        _org_id: str,
        _session_id: str,
        _start: object,
        _end: object,
    ) -> dict[str, object]:
        return {"data": []}

    async def close(self) -> None:
        return None


def test_short_reason_includes_http_status_detail_without_url() -> None:
    detail = (
        "devin_mode: Input should be 'normal', 'fast', 'fusion', 'lite', "
        "'ultra', 'swe-2-medium', 'swe-2-high' or 'swe-2-max'"
    )
    request = httpx.Request("POST", "https://devin.test/v3/sessions")
    response = httpx.Response(
        422,
        json={"detail": detail, "errors": [{"msg": "ignored error"}]},
        request=request,
    )
    error = httpx.HTTPStatusError(
        "request failed", request=request, response=response
    )

    reason = main_module._short_reason(error)
    status = f"{response.status_code} {response.reason_phrase}"
    assert reason.startswith(f"{status}: devin_mode:")
    assert len(reason) == 120
    assert "https://" not in reason

    response = httpx.Response(422, json={}, request=request)
    error = httpx.HTTPStatusError(
        "request failed", request=request, response=response
    )
    assert main_module._short_reason(error) == (
        f"{response.status_code} {response.reason_phrase}"
    )


def test_short_reason_formats_list_valued_http_detail() -> None:
    request = httpx.Request("POST", "https://devin.test/v3/sessions")
    response = httpx.Response(
        422,
        json={
            "detail": [
                {"loc": ["body", "mode"], "msg": "Field required"},
                {"loc": ["body", "mode"], "msg": "Invalid mode"},
                {"loc": ["body", "mode"], "msg": 1},
                "ignored",
            ],
            "errors": [{"msg": "ignored error"}],
        },
        request=request,
    )
    error = httpx.HTTPStatusError(
        "request failed", request=request, response=response
    )

    assert main_module._short_reason(error) == (
        f"{response.status_code} {response.reason_phrase}: "
        "Field required; Invalid mode"
    )


@pytest.mark.asyncio
async def test_concurrent_first_messages_share_one_session(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "lock.sqlite3"))
    class UntitledDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState("working", None, None, [])

    devin = UntitledDevin()
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    await asyncio.gather(
        runtime.handle_user_turn(message("one", message_id=1), "one"),
        runtime.handle_user_turn(message("two", message_id=2), "two"),
    )
    assert len(devin.created) == 1
    assert devin.created_titles == [None]
    assert {text for _, text in devin.sent} == {"two"}
    assert "one" in devin.created[0]
    stored = store.get_conversation("222")
    assert stored is not None
    assert stored.title_pending is True
    await runtime.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("v3_enabled", "mode", "expected_mode", "expected_warning"),
    [
        (
            True,
            "bypass",
            None,
            "⚠ mode bypass isn't available for cloud sessions — using the org default",
        ),
        (True, "fast", "fast", None),
        (False, "bypass", "bypass", None),
    ],
)
async def test_create_session_validates_cloud_mode(
    tmp_path: Path,
    v3_enabled: bool,
    mode: str,
    expected_mode: str | None,
    expected_warning: str | None,
) -> None:
    store = Store(":memory:")
    store.update_settings("222", devin_mode=mode)
    devin = _FakeDevin()
    devin.v3_enabled = v3_enabled
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]

    await runtime.create_session_for_message(
        message("hello"), "hello", None, start_watcher=False
    )

    assert devin.created_modes == [expected_mode]
    warnings = [
        item for item in telegram.sent if "isn't available" in str(item["text"])
    ]
    if expected_warning is None:
        assert warnings == []
    else:
        assert warnings[0]["text"] == expected_warning
        assert warnings[0]["disable_notification"] is True


@pytest.mark.asyncio
async def test_create_session_continues_when_cloud_mode_warning_fails(
    tmp_path: Path,
) -> None:
    class BrokenWarningTelegram(_FakeTelegram):
        async def send_message(
            self, chat_id: int, text: str, **kwargs: object
        ) -> dict[str, object]:
            if "isn't available for cloud sessions" in text:
                raise RuntimeError("Telegram is unavailable")
            return await super().send_message(chat_id, text, **kwargs)

    store = Store(":memory:")
    store.update_settings("222", devin_mode="bypass")
    devin = _FakeDevin()
    devin.v3_enabled = True
    runtime = Bridge(
        settings(tmp_path), store, devin, BrokenWarningTelegram()
    )  # type: ignore[arg-type]

    await runtime.create_session_for_message(
        message("hello"), "hello", None, start_watcher=False
    )

    assert devin.created_modes == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_mode"),
    [("bypass", None), ("org-turbo", "org-turbo")],
)
async def test_create_session_drops_local_mode_when_probe_fails(
    tmp_path: Path, mode: str, expected_mode: str | None
) -> None:
    # devin_modes() returns [] on a failed probe — an ACP-only mode like
    # 'bypass' must still be rejected or the cloud create 422s the whole
    # turn, but an org-specific mode the static list doesn't know has to
    # pass through and let the API arbitrate
    class UnprobedDevin(_FakeDevin):
        async def devin_modes(self) -> list[str]:
            return []

    store = Store(":memory:")
    store.update_settings("222", devin_mode=mode)
    devin = UnprobedDevin()
    devin.v3_enabled = True
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]

    await runtime.create_session_for_message(
        message("hello"), "hello", None, start_watcher=False
    )

    assert devin.created_modes == [expected_mode]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "new_sessions"),
    [("finished", 1), ("blocked", 1), ("expired", 2)],
)
async def test_follow_up_reuses_idle_session(
    tmp_path: Path, status: str, new_sessions: int
) -> None:
    class StatusDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(status, "title", None, [])

    devin = StatusDevin()
    runtime = Bridge(settings(tmp_path), Store(":memory:"), devin, _FakeTelegram())  # type: ignore[arg-type]
    await runtime.handle_user_turn(message("first", message_id=1), "first")
    await runtime.handle_user_turn(message("second", message_id=2), "second")
    assert len(devin.created) == new_sessions
    assert [text for _, text in devin.sent] == (["second"] if new_sessions == 1 else [])
    await runtime.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [404, 410, 500])
async def test_gone_session_starts_new_one_keeping_queue(
    tmp_path: Path, status_code: int
) -> None:
    class RejectingDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState("finished", "title", None, [])

        async def send_message(self, session_id: str, text: str) -> None:
            raise httpx.HTTPStatusError(
                "rejected",
                request=httpx.Request("POST", "https://devin.test"),
                response=httpx.Response(status_code),
            )

    devin = RejectingDevin()
    runtime = Bridge(settings(tmp_path), Store(":memory:"), devin, _FakeTelegram())  # type: ignore[arg-type]
    await runtime.handle_user_turn(message("first", message_id=1), "first")
    runtime.queued_turns["222"] = [(message("third", message_id=3), "third", None, [])]
    runtime.pending_turns["222"] = [(message("fourth", message_id=4), "fourth", None, [])]
    if status_code == 500:
        with pytest.raises(httpx.HTTPStatusError):
            await runtime.handle_user_turn(message("second", message_id=2), "second")
        assert len(devin.created) == 1
    else:
        await runtime.handle_user_turn(message("second", message_id=2), "second")
        assert len(devin.created) == 2
        assert "second" in devin.created[1]
    assert runtime.queued_count("222") == 2
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_session_instructions_prefix_new_session_prompt(tmp_path: Path) -> None:
    devin = _FakeDevin()
    runtime = Bridge(
        settings(tmp_path, devin_session_instructions="  Org rules here.  "),
        Store(":memory:"),
        devin,
        _FakeTelegram(),  # type: ignore[arg-type]
    )
    await runtime.handle_user_turn(message("hello", message_id=1), "hello")
    assert devin.created[0].startswith("Org rules here.\n\n")
    assert devin.created[0].endswith("hello")
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_topic_command_creates_and_seeds_topic(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), Store(":memory:"), _FakeDevin(), telegram)  # type: ignore[arg-type]
    command_message = {
        **message("/topic New topic"),
        "message_thread_id": 7,
        "is_topic_message": True,
    }
    await handle_command(runtime, command_message, "/topic New topic")
    assert telegram.created_topics == [(222, "New topic")]
    assert telegram.sent[0]["thread_id"] == 19
    assert str(telegram.sent[0]["text"]).startswith("📌 New topic")
    assert telegram.sent[1]["text"].startswith("✓ Created topic New topic")
    assert telegram.sent[1]["thread_id"] == 7
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_topic_command_reports_disabled_topics(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    telegram.topic_error = RuntimeError("Bad Request: not a forum")
    runtime = Bridge(settings(tmp_path), Store(":memory:"), _FakeDevin(), telegram)  # type: ignore[arg-type]
    await handle_command(runtime, message("/topic New topic"), "/topic New topic")
    assert len(telegram.sent) == 1
    assert str(telegram.sent[0]["text"]).startswith("Topics aren't enabled here")
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_dispatch_failure_notifies_and_reacts(tmp_path: Path) -> None:
    class FailingDevin(_FakeDevin):
        async def create_session(
            self,
            prompt: str,
            title: str | None,
            playbook_id: str | None = None,
            devin_mode: str | None = None,
            repos: list[str] | None = None,
            platform: str | None = None,
            **options: object,
        ) -> tuple[str, str]:
            raise RuntimeError("backend unavailable")

    store = Store(str(tmp_path / "failure.sqlite3"))
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path),
        store,
        FailingDevin(),
        telegram,  # type: ignore[arg-type]
    )
    await runtime.handle_update({"update_id": 1, "message": message("hello")})
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    # a retryable failure keeps the turn queued — 👎 is the terminal
    # mark and would lie about a message that can still be delivered
    assert "👎" not in telegram.reactions
    assert runtime.queued_count("222") == 1
    assert telegram.sent[0]["text"].startswith("⚠ Couldn't process that message:")
    assert "parse_mode" not in telegram.sent[0]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_terminal_flush_failure_marks_and_drops_turn(
    tmp_path: Path,
) -> None:
    class RejectingDevin(_FakeDevin):
        async def create_session(
            self,
            prompt: str,
            title: str | None,
            playbook_id: str | None = None,
            devin_mode: str | None = None,
            repos: list[str] | None = None,
            platform: str | None = None,
            **options: object,
        ) -> tuple[str, str]:
            raise httpx.HTTPStatusError(
                "422",
                request=httpx.Request("POST", "https://api.devin.ai/v3/x"),
                response=httpx.Response(
                    422,
                    request=httpx.Request("POST", "https://api.devin.ai/v3/x"),
                ),
            )

    store = Store(str(tmp_path / "terminal.sqlite3"))
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path),
        store,
        RejectingDevin(),
        telegram,  # type: ignore[arg-type]
    )
    await runtime.handle_update({"update_id": 1, "message": message("hello")})
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert telegram.reactions[-1] == "👎"
    assert telegram.sent[0]["text"].startswith("⚠ Couldn't process that message:")
    # a 4xx retry would fail the same way forever — the turn is dropped
    # instead of requeued, and its durable row won't replay at boot
    assert runtime.queued_count("222") == 0
    assert store.list_pending_updates() == []
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_auth_failure_keeps_queued_turn(tmp_path: Path) -> None:
    # a credential outage is a config problem, not a dead turn — the
    # message must survive for retry once the key is replaced
    class UnauthorizedDevin(_FakeDevin):
        async def create_session(
            self,
            prompt: str,
            title: str | None,
            playbook_id: str | None = None,
            devin_mode: str | None = None,
            repos: list[str] | None = None,
            platform: str | None = None,
            **options: object,
        ) -> tuple[str, str]:
            request = httpx.Request("POST", "https://api.devin.ai/v3/x")
            raise httpx.HTTPStatusError(
                "401",
                request=request,
                response=httpx.Response(401, request=request),
            )

    store = Store(str(tmp_path / "unauthorized.sqlite3"))
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path),
        store,
        UnauthorizedDevin(),
        telegram,  # type: ignore[arg-type]
    )
    await runtime.handle_update({"update_id": 1, "message": message("hello")})
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert "👎" not in telegram.reactions
    assert runtime.queued_count("222") == 1
    assert store.list_pending_updates() != []
    await runtime.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [408, 425])
async def test_retry_later_status_keeps_queued_turn(
    tmp_path: Path, status_code: int
) -> None:
    # 408/425 ask the client to retry later — classifying them terminal
    # drops a prompt that was never invalid
    class RejectingDevin(_FakeDevin):
        async def create_session(
            self,
            prompt: str,
            title: str | None,
            playbook_id: str | None = None,
            devin_mode: str | None = None,
            repos: list[str] | None = None,
            platform: str | None = None,
            **options: object,
        ) -> tuple[str, str]:
            request = httpx.Request("POST", "https://api.devin.ai/v3/x")
            raise httpx.HTTPStatusError(
                "retry later",
                request=request,
                response=httpx.Response(status_code, request=request),
            )

    store = Store(str(tmp_path / f"retry-{status_code}.sqlite3"))
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path),
        store,
        RejectingDevin(),
        telegram,  # type: ignore[arg-type]
    )
    await runtime.handle_update({"update_id": 1, "message": message("hello")})
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    # the turn stays queued and durable — 👎 is the terminal mark and
    # would lie about a prompt the next flush can still deliver
    assert "👎" not in telegram.reactions
    assert runtime.queued_count("222") == 1
    assert store.list_pending_updates() != []
    await runtime.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [408, 425])
async def test_retry_later_status_keeps_drained_turn(
    tmp_path: Path, status_code: int
) -> None:
    # same classification on the drain path: a queued batch whose send
    # hits a retry-later status requeues instead of being dropped
    class RejectingDevin(_FakeDevin):
        async def send_message(self, _session_id: str, _text: str) -> None:
            request = httpx.Request("POST", "https://api.devin.ai/v3/x")
            raise httpx.HTTPStatusError(
                "retry later",
                request=request,
                response=httpx.Response(status_code, request=request),
            )

    store = Store(str(tmp_path / f"drain-{status_code}.sqlite3"))
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path),
        store,
        RejectingDevin(),
        telegram,  # type: ignore[arg-type]
    )
    runtime.queued_turns["222"] = [
        (message("queued", message_id=8), "queued", None, []),
    ]
    await runtime._drain_queue("222")
    assert runtime.queued_count("222") == 1
    assert "👎" not in telegram.reactions
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_last_user_text_is_saved_before_send_failure(tmp_path: Path) -> None:
    class FailingSendDevin(_FakeDevin):
        async def send_message(self, _session_id: str, _text: str) -> None:
            raise RuntimeError("send failed")

    store = Store(str(tmp_path / "retry.sqlite3"))
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    runtime = Bridge(
        settings(tmp_path),
        store,
        FailingSendDevin(),
        _FakeTelegram(),  # type: ignore[arg-type]
    )
    with pytest.raises(RuntimeError):
        await runtime.handle_user_turn(message("retry me"), "retry me")
    conversation = store.get_conversation("222")
    assert conversation is not None
    assert conversation.last_user_text == "retry me"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_callback_rejects_wrong_chat_and_stale_session(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "callback.sqlite3"))
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s2",
        session_url="https://devin.test/s2",
        title="new",
    )
    store.add_choice("wrong-chat", "222", "s1", 222, "yes")
    store.add_choice("stale", "222", "s1", 222, "yes")
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    callback = {
        "id": "cb",
        "data": "wrong-chat",
        "from": {"id": 111},
        "message": {"message_id": 4, "chat": {"id": 333, "type": "private"}},
    }
    await runtime.handle_callback(callback)
    assert telegram.answers == ["This choice expired"]
    callback["data"] = "stale"
    callback["message"] = {"message_id": 4, "chat": {"id": 222, "type": "private"}}
    await runtime.handle_callback(callback)
    assert telegram.answers == ["This choice expired", "This choice expired"]
    await runtime.shutdown()


def test_guarded_store_updates_and_choices_are_replaced(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "guards.sqlite3"))
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="one",
    )
    store.add_choice("choice", "222", "s1", 222, "yes")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s2",
        session_url="https://devin.test/s2",
        title="two",
    )
    assert store.get_choice("choice") is None
    store.update_conversation("222", "s1", last_event_id="stale")
    assert store.get_conversation("222").last_event_id is None  # type: ignore[union-attr]
    store.clear_conversation("222", "s1")
    assert store.get_conversation("222") is not None
    store.clear_conversation("222", "s2")
    assert store.get_conversation("222") is None
    store.close()


@pytest.mark.asyncio
async def test_option_only_reply_and_pr_url_are_persisted(tmp_path: Path) -> None:
    class WatchDevin:
        calls = 0

        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            self.calls += 1
            return SessionState(
                "finished",
                "title",
                "https://github.test/pr/1",
                [
                    DevinMessage(
                        "devin_message",
                        "event-1",
                        "OPTIONS: Yes | No",
                        None,
                    )
                ] if self.calls == 1 else [],
            )

    store = Store(str(tmp_path / "watch.sqlite3"))
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    devin = WatchDevin()
    config = settings(tmp_path, devin_poll_seconds=0)
    await SessionWatcher(
        conversation,
        store,
        devin,  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        config,
        trigger_message_id=1,
    ).run()
    assert telegram.sent[0]["text"] == "Choose an option:"
    assert store.get_conversation("222").last_pr_url == "https://github.test/pr/1"  # type: ignore[union-attr]
    refreshed = store.get_conversation("222")
    assert refreshed is not None
    await SessionWatcher(
        refreshed,
        store,
        WatchDevin(),
        telegram,  # type: ignore[arg-type]
        config,
    ).run()
    assert sum(
        item["text"] == "🔗 PR: https://github.test/pr/1" for item in telegram.sent
    ) == 1


@pytest.mark.asyncio
async def test_unsupported_content_does_not_react_or_create_session(
    tmp_path: Path,
) -> None:
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), Store(":memory:"), devin, telegram)  # type: ignore[arg-type]
    sticker = message("", message_id=8)
    sticker.pop("text")
    sticker["sticker"] = {"file_id": "sticker"}
    await runtime.handle_message(sticker)
    assert telegram.sent[0]["text"].startswith("ℹ Unsupported message type")
    assert telegram.reactions == []
    assert devin.created == []
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_forum_topic_service_message_is_ignored(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), Store(":memory:"), devin, telegram)  # type: ignore[arg-type]
    service = message("", message_id=8)
    service.pop("text")
    service["forum_topic_created"] = {"name": "New topic"}
    await runtime.handle_message(service)
    assert telegram.sent == []
    assert telegram.reactions == []
    assert devin.created == []
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_download_file_enforces_streamed_size() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/too-large"):
            return httpx.Response(
                200,
                headers={"content-length": str(20 * 1024 * 1024 + 1)},
                content=b"x",
            )
        return httpx.Response(200, content=b"x" * (20 * 1024 * 1024 + 1))

    telegram = TelegramClient(
        "fake-token",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(ValueError):
        await telegram.download_file("too-large")
    with pytest.raises(ValueError):
        await telegram.download_file("streamed")
    await telegram.close()


@pytest.mark.asyncio
async def test_group_reply_requires_this_bot(tmp_path: Path) -> None:
    runtime = Bridge(settings(tmp_path), Store(":memory:"), _FakeDevin(), _FakeTelegram())  # type: ignore[arg-type]
    own = {
        **message("reply"),
        "chat": {"id": -222, "type": "group"},
        "reply_to_message": {"from": {"is_bot": True, "username": "TestBot"}},
    }
    other = {
        **own,
        "reply_to_message": {"from": {"is_bot": True, "username": "OtherBot"}},
    }
    assert should_respond_in_group(own, "testbot", frozenset())
    assert not should_respond_in_group(other, "testbot", frozenset())
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_commands_handle_unknown_status_and_pr_url(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "commands.sqlite3"))
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    store.add_history(
        conv_key="222",
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]

    async def failed_status(_: str) -> str:
        raise RuntimeError("status unavailable")

    async def state(_: str, **_kw: object) -> SessionState:
        return SessionState("working", "title", "https://github.test/pr/2", [])

    runtime.get_session_status = failed_status  # type: ignore[method-assign]
    runtime.get_state = state  # type: ignore[method-assign]
    command_message = message("/sessions")
    await handle_command(runtime, command_message, "/sessions")
    assert "unknown" in str(telegram.sent[-1]["text"])
    await handle_command(runtime, command_message, "/status")
    assert "PR: https://github.test/pr/2" in str(telegram.sent[-1]["text"])
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_status_shows_v3_detail_acus_and_prs(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "status.sqlite3"))
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]

    async def state(_: str, **_kw: object) -> SessionState:
        return SessionState(
            "suspended",
            "title",
            "https://github.test/pr/1",
            [],
            status_detail="inactivity",
            acus_consumed=3.25,
            pr_urls=("https://github.test/pr/1", "https://github.test/pr/2"),
        )

    runtime.get_state = state  # type: ignore[method-assign]
    await handle_command(runtime, message("/status"), "/status")
    text = str(telegram.sent[-1]["text"])
    assert "idle timeout" in text
    assert "ACUs: 3.25" in text
    assert "PR: https://github.test/pr/1" in text
    assert "PR: https://github.test/pr/2" in text

    async def zero_acu_state(_: str, **_kw: object) -> SessionState:
        return SessionState("working", "title", None, [], acus_consumed=0.0)

    runtime.get_state = zero_acu_state  # type: ignore[method-assign]
    await handle_command(runtime, message("/status"), "/status")
    assert "ACUs" not in str(telegram.sent[-1]["text"])
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_commands_send_rich_blocks_and_html_fallback(
    tmp_path: Path,
) -> None:
    store = Store(str(tmp_path / "html.sqlite3"))
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="<b& title",
    )
    store.add_history(
        conv_key="222",
        session_id="s1",
        session_url="https://devin.test/s1",
        title="<b& title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path, devin_org_id="org"), store, _FakeDevin(), telegram)  # type: ignore[arg-type]

    async def state(_: str, **_kw: object) -> SessionState:
        return SessionState(
            "suspended",
            "title",
            None,
            [],
            status_detail="inactivity",
            acus_consumed=1.5,
            pr_urls=("https://github.test/pr/1",),
        )

    runtime.get_state = state  # type: ignore[method-assign]
    telegram.rich_enabled = True

    # Rich blocks path: structured details/table blocks, no escaping needed.
    await handle_command(runtime, message("/status"), "/status")
    blocks = telegram.sent[-1]["blocks"]
    assert isinstance(blocks, list)
    assert blocks[0] == {
        "type": "paragraph",
        "text": {"type": "bold", "text": "<b& title"},
    }
    details = blocks[-1]
    assert details["type"] == "details"
    detail_text = str(details["blocks"])
    assert "s1" in detail_text
    assert "inactivity" in detail_text
    assert "1.5" in detail_text
    assert "github.test/pr/1" in detail_text

    await handle_command(runtime, message("/sessions"), "/sessions")
    blocks = telegram.sent[-1]["blocks"]
    assert isinstance(blocks, list)
    assert blocks[-1]["type"] == "details"
    assert "devin.test/s1" in str(blocks[-1]["blocks"])
    # Rich rows carry raw text, not HTML-escaped text.
    assert "<b& title" in str(blocks)
    assert "&lt;" not in str(blocks)

    async def consumption(*_: object, **__: object) -> dict[str, object]:
        return {
            "total_acus": 4.0,
            "consumption_by_date": [{"date": "2025-09-19", "acus": 4.0}],
        }

    runtime.devin.session_consumption = consumption  # type: ignore[method-assign]
    await runtime.usage(message("/usage"))
    blocks = telegram.sent[-1]["blocks"]
    assert isinstance(blocks, list)
    table = next(b for b in blocks if b["type"] == "table")
    assert table["cells"][0] == [
        {"text": "Date", "is_header": True},
        {"text": "ACUs", "is_header": True},
    ]
    assert [{"text": "2025-09-19"}, {"text": "4.00"}] in table["cells"]

    await handle_command(runtime, message("/help"), "/help")
    blocks = telegram.sent[-1]["blocks"]
    assert isinstance(blocks, list)
    assert sum(b["type"] == "details" for b in blocks) == 3
    assert blocks[0]["summary"] == {"type": "bold", "text": "Sessions"}
    # Private chat without Topics enabled: the tip reaches the rich path too.
    assert "Tip: enable Topics" in str(blocks[-1]["text"])

    # Detail entries trim one-by-one to fit the cap — a giant PR list keeps
    # as many links as fit rather than dropping the whole block.
    async def pr_heavy_state(_: str, **_kw: object) -> SessionState:
        return SessionState(
            "suspended",
            "title",
            None,
            [],
            pr_urls=tuple(f"https://github.test/pr/{i}" for i in range(200)),
        )

    runtime.get_state = pr_heavy_state  # type: ignore[method-assign]
    telegram.rich_enabled = False
    await handle_command(runtime, message("/status"), "/status")
    text = str(telegram.sent[-1]["text"])
    assert len(text) <= 4096
    assert "PR: https://github.test/pr/1" in text
    runtime.get_state = state  # type: ignore[method-assign]
    telegram.rich_enabled = True

    # HTML fallback when rich messages are unavailable.
    telegram.rich_enabled = False
    await handle_command(runtime, message("/status"), "/status")
    item = telegram.sent[-1]
    assert item.get("parse_mode") == "HTML"
    text = str(item["text"])
    assert "<b>&lt;b&amp; title</b>" in text
    assert "<blockquote expandable>" in text
    assert "id: <code>s1</code>" in text
    assert "PR: https://github.test/pr/1" in text
    await handle_command(runtime, message("/sessions"), "/sessions")
    item = telegram.sent[-1]
    assert "&lt;b&amp; title" in str(item["text"])
    assert "1. https://devin.test/s1" in str(item["text"])
    await handle_command(runtime, message("/help"), "/help")
    assert "<b>Sessions</b>" in str(telegram.sent[-1]["text"])
    assert "<blockquote expandable>" in str(telegram.sent[-1]["text"])

    # An oversized title must not make /status fail to reply: the details
    # block is dropped and the title is proportionally truncated.
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="t" * 5000,
    )
    await handle_command(runtime, message("/status"), "/status")
    text = str(telegram.sent[-1]["text"])
    assert len(text) <= 4096
    assert "Status:" in text
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_replacing_conversation_cancels_old_watcher(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "replace.sqlite3"))
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="old",
        session_url="https://devin.test/old",
        title="old",
    )
    runtime = Bridge(
        settings(tmp_path),
        store,
        _FakeDevin(),
        _FakeTelegram(),  # type: ignore[arg-type]
    )
    old_task = asyncio.create_task(asyncio.sleep(60))
    runtime.watchers["old"] = old_task
    await runtime.replace_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="new",
        session_url="https://devin.test/new",
        title="new",
    )
    assert old_task.cancelled()
    assert "old" not in runtime.watchers
    await runtime.shutdown()


def test_normalize_rich_linebreaks_preserves_fences_and_tables() -> None:
    text = "one\ntwo\n\n```python\nx\ny\n```\n| a | b |\n| c | d |\nlast"
    assert normalize_rich_linebreaks(text) == (
        "one  \ntwo\n\n```python\nx\ny\n```\n| a | b |\n| c | d |\nlast"
    )


@pytest.mark.asyncio
async def test_rich_message_primary_path_uses_raw_markdown() -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        calls.append((request.url.path, payload))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    client = TelegramClient(
        "token-placeholder",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(handler),
    )
    await client.send_markdown(222, "**raw**\nnext")
    assert calls[0][0].endswith("/sendRichMessage")
    assert calls[0][1]["rich_message"] == {"markdown": "**raw**  \nnext"}
    assert "parse_mode" not in calls[0][1]


@pytest.mark.asyncio
async def test_rich_message_400_falls_back_and_unknown_method_latches() -> None:
    paths: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/sendRichMessage"):
            return httpx.Response(400, json={"ok": False, "description": "bad markdown"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    client = TelegramClient(
        "token-placeholder",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(handler),
    )
    await client.send_markdown(222, "**raw**")
    assert paths == ["/botfake/sendRichMessage", "/botfake/sendMessage"]

    async def unknown_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={"ok": False, "description": "Method not found"},
        )

    unknown = TelegramClient(
        "token-placeholder",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(unknown_handler),
    )
    with pytest.raises(RuntimeError):
        await unknown.send_markdown(222, "raw")
    assert unknown.rich_enabled is False


@pytest.mark.asyncio
async def test_private_watcher_draft_falls_back_to_typing(tmp_path: Path) -> None:
    class DraftDevin:
        calls = 0

        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            self.calls += 1
            return SessionState("working" if self.calls == 1 else "finished", "title", None, [])

    store = Store(str(tmp_path / "drafts.sqlite3"))
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    telegram.draft_error = RuntimeError("draft unavailable")
    await SessionWatcher(
        conversation,
        store,
        DraftDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path, telegram_drafts=True),
    ).run()
    assert telegram.drafts == []
    assert telegram.actions


@pytest.mark.asyncio
async def test_implicit_topic_waits_for_the_generated_title(
    tmp_path: Path,
) -> None:
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), Store(":memory:"), _FakeDevin(), telegram)  # type: ignore[arg-type]
    service = {
        **message(""),
        "message_thread_id": 7,
        "is_topic_message": True,
        "forum_topic_created": {"is_name_implicit": True},
    }
    service.pop("text")
    await runtime.handle_message(service)
    await runtime.handle_message(
        {
            **message("First line\nsecond", message_id=9),
            "message_thread_id": 7,
            "is_topic_message": True,
        }
    )
    # an untitled session defers the rename — the generated session
    # title is a better subject than the first line of a long prompt
    assert telegram.edited_topics == []
    stored = runtime.store.get_conversation("222:7")
    assert stored is not None
    assert stored.title_pending is True
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_implicit_topic_uses_the_explicit_title(
    tmp_path: Path,
) -> None:
    telegram = _FakeTelegram()
    store = Store(":memory:")
    store.set_setting("pending_title:222:7", "My title")
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    service = {
        **message(""),
        "message_thread_id": 7,
        "is_topic_message": True,
        "forum_topic_created": {"is_name_implicit": True},
    }
    service.pop("text")
    await runtime.handle_message(service)
    await runtime.handle_message(
        {
            **message("prompt text", message_id=9),
            "message_thread_id": 7,
            "is_topic_message": True,
        }
    )
    assert telegram.edited_topics == [(222, 7, "My title")]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_explicit_topic_is_not_renamed(tmp_path: Path) -> None:
    explicit_telegram = _FakeTelegram()
    explicit = Bridge(
        settings(tmp_path),
        Store(":memory:"),
        _FakeDevin(),
        explicit_telegram,
    )  # type: ignore[arg-type]
    await explicit.handle_message(
        {
            **message("First line", message_id=10),
            "message_thread_id": 8,
            "is_topic_message": True,
        }
    )
    assert explicit_telegram.edited_topics == []
    await explicit.shutdown()


@pytest.mark.asyncio
async def test_watcher_renames_topic_to_session_title(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:7",
        chat_id=222,
        thread_id=7,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )
    conversation = store.get_conversation("222:7")
    assert conversation is not None
    telegram = _FakeTelegram()

    class TitledDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState("finished", "A useful session title", None, [])

    await SessionWatcher(
        conversation,
        store,
        TitledDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
    ).run()
    assert telegram.edited_topics == [(222, 7, "A useful session title")]
    assert store.get_conversation("222:7").title == "A useful session title"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_watcher_caps_a_long_session_title_for_the_topic(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:7",
        chat_id=222,
        thread_id=7,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )
    conversation = store.get_conversation("222:7")
    assert conversation is not None
    telegram = _FakeTelegram()

    class VerboseDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "finished",
                "Fix Pirushim Search iOS Keyboard, Selection Limit, and Guidance",
                None,
                [],
            )

    await SessionWatcher(
        conversation,
        store,
        VerboseDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
    ).run()
    # the topic stays glanceable; the stored title keeps the full text
    assert telegram.edited_topics == [
        (222, 7, "Fix Pirushim Search iOS Keyboard…")
    ]
    assert store.get_conversation("222:7").title == (  # type: ignore[union-attr]
        "Fix Pirushim Search iOS Keyboard, Selection Limit, and Guidance"
    )


@pytest.mark.asyncio
async def test_watcher_names_topic_from_prompt_when_title_never_arrives(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:7",
        chat_id=222,
        thread_id=7,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: fix the flaky test",
        title_pending=True,
    )
    conversation = store.get_conversation("222:7")
    assert conversation is not None
    telegram = _FakeTelegram()

    class SilentDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState("finished", "", None, [])

    await SessionWatcher(
        conversation,
        store,
        SilentDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path, devin_watch_timeout_seconds=30),
    ).run()
    assert telegram.edited_topics == [(222, 7, "fix the flaky test")]
    stored = store.get_conversation("222:7")
    assert stored is not None
    assert stored.title_pending is False


@pytest.mark.asyncio
async def test_watcher_keeps_manual_rename_during_auto_title(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:7",
        chat_id=222,
        thread_id=7,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )
    conversation = store.get_conversation("222:7")
    assert conversation is not None

    class ManualTelegram(_FakeTelegram):
        async def edit_forum_topic(
            self, chat_id: int, thread_id: int, name: str
        ) -> None:
            self.edited_topics.append((chat_id, thread_id, name))
            store.update_conversation(
                "222:7",
                "s1",
                title="Manual",
                title_pending=False,
            )

    class TitledDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState("finished", "A useful session title", None, [])

    telegram = ManualTelegram()
    await SessionWatcher(
        conversation,
        store,
        TitledDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
    ).run()
    stored = store.get_conversation("222:7")
    assert stored is not None
    assert stored.title == "Manual"
    assert stored.title_pending is False
    assert telegram.edited_topics[-1] == (222, 7, "Manual")


@pytest.mark.asyncio
async def test_watcher_retries_manual_title_after_failed_reconcile(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:7",
        chat_id=222,
        thread_id=7,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )
    conversation = store.get_conversation("222:7")
    assert conversation is not None

    class FlakyManualTelegram(_FakeTelegram):
        async def edit_forum_topic(
            self, chat_id: int, thread_id: int, name: str
        ) -> None:
            self.edited_topics.append((chat_id, thread_id, name))
            if name == "A useful session title":
                store.update_conversation(
                    "222:7",
                    "s1",
                    title="My carefully chosen six word topic name",
                    title_pending=False,
                )
            elif self.edited_topics.count((chat_id, thread_id, name)) <= 3:
                raise httpx.ReadTimeout("temporary failure")

    class TitledDevin(_FakeDevin):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            self.calls += 1
            return SessionState(
                "working" if self.calls == 1 else "finished",
                "A useful session title",
                None,
                [],
            )

    async def no_sleep(_: float) -> None:
        return None

    telegram = FlakyManualTelegram()
    await SessionWatcher(
        conversation,
        store,
        TitledDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        sleep=no_sleep,
    ).run()
    names = [name for _, _, name in telegram.edited_topics]
    # manual names are never shortened, even on reconcile retries
    assert names == ["A useful session title"] + [
        "My carefully chosen six word topic name"
    ] * 4
    stored = store.get_conversation("222:7")
    assert stored is not None
    assert stored.title == "My carefully chosen six word topic name"


@pytest.mark.asyncio
async def test_watcher_retries_topic_rename_on_terminal_poll(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:7",
        chat_id=222,
        thread_id=7,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )
    conversation = store.get_conversation("222:7")
    assert conversation is not None

    class FailingTelegram(_FakeTelegram):
        async def edit_forum_topic(
            self, chat_id: int, thread_id: int, name: str
        ) -> None:
            self.edited_topics.append((chat_id, thread_id, name))
            if len(self.edited_topics) <= 3:
                raise httpx.ReadTimeout("temporary failure")

    class FinishedDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState("finished", "A useful session title", None, [])

    async def no_sleep(_: float) -> None:
        return None

    telegram = FailingTelegram()
    await SessionWatcher(
        conversation,
        store,
        FinishedDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        sleep=no_sleep,
    ).run()
    assert len(telegram.edited_topics) == 4
    stored = store.get_conversation("222:7")
    assert stored is not None
    assert stored.title == "A useful session title"
    assert stored.title_pending is False


@pytest.mark.asyncio
async def test_watcher_survives_transient_poll_error(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None

    class FlakyDevin(_FakeDevin):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def get_session(
            self,
            _session_id: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            self.calls += 1
            if self.calls == 1:
                raise httpx.ReadTimeout("temporary failure")
            return SessionState(
                "blocked",
                "title",
                None,
                [DevinMessage("devin_message", "e1", "Done", None)],
            )

    async def no_sleep(_: float) -> None:
        return None

    telegram = _FakeTelegram()
    devin = FlakyDevin()
    await SessionWatcher(
        conversation,
        store,
        devin,  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        sleep=no_sleep,
    ).run()
    texts = [str(item["text"]) for item in telegram.sent]
    assert any("Done" in text for text in texts)
    assert not any("Couldn't reach Devin" in text for text in texts)


@pytest.mark.asyncio
async def test_watcher_error_budget_resets_between_successful_polls(
    tmp_path: Path,
) -> None:
    # five failures spread between working polls must not add up: each
    # success resets the budget even when the poll exits through the
    # typing-refresh `continue` (which skips try/else)
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None

    class AlternatingDevin(_FakeDevin):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def get_session(
            self,
            _session_id: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            self.calls += 1
            if self.calls % 2 == 1:
                raise httpx.ReadTimeout("flap")
            if self.calls < 10:
                return SessionState("working", "title", None, [])
            return SessionState("finished", "title", None, [])

    async def no_sleep(_: float) -> None:
        return None

    telegram = _FakeTelegram()
    devin = AlternatingDevin()
    await SessionWatcher(
        conversation,
        store,
        devin,  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        sleep=no_sleep,
    ).run()
    assert devin.calls == 10
    texts = [str(item["text"]) for item in telegram.sent]
    assert not any("Couldn't reach Devin" in text for text in texts)


@pytest.mark.asyncio
async def test_watcher_gives_up_after_poll_error_budget(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None

    class DownDevin(_FakeDevin):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def get_session(
            self,
            _session_id: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            self.calls += 1
            raise httpx.ReadTimeout("always down")

    async def no_sleep(_: float) -> None:
        return None

    telegram = _FakeTelegram()
    devin = DownDevin()
    await SessionWatcher(
        conversation,
        store,
        devin,  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        sleep=no_sleep,
    ).run()
    assert devin.calls == 5
    texts = [str(item["text"]) for item in telegram.sent]
    assert any("Couldn't reach Devin" in text for text in texts)


@pytest.mark.asyncio
async def test_watcher_marks_and_exits_quietly_on_gone_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A deleted topic fails every send permanently — mark the
    # conversation and exit quietly instead of burning the poll budget
    # into a counted failure on every janitor sweep.
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None

    class BacklogDevin(_FakeDevin):
        async def get_session(
            self,
            _session_id: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            return SessionState(
                "blocked",
                "title",
                None,
                [DevinMessage("devin_message", "e1", "Done", None)],
            )

    telegram = _FakeTelegram()
    telegram.send_error = TelegramTargetGone(
        "Bad Request: message thread not found"
    )
    increments: list[str] = []
    monkeypatch.setattr("app.metrics.incr", increments.append)
    await SessionWatcher(
        conversation,
        store,
        BacklogDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        trigger_message_id=7,
    ).run()
    assert store.get_setting("tg_gone:222") == "1"
    assert "watcher_failures" not in increments
    assert telegram.sent == []


@pytest.mark.asyncio
async def test_start_watcher_skips_gone_marked_conversation(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    store.set_setting("tg_gone:222", "1")
    conversation = store.get_conversation("222")
    assert conversation is not None
    runtime = Bridge(
        settings(tmp_path), store, _FakeDevin(), _FakeTelegram()
    )  # type: ignore[arg-type]
    await runtime.start_watcher(conversation, trigger_message_id=7)
    assert "s1" not in runtime.watchers
    stored = store.get_conversation("222")
    assert stored is not None
    assert stored.last_user_message_id is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_redeliver_backlog_skips_gone_marked_conversations(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    for conv_key, session_id in (("222:1", "s1"), ("222:2", "s2")):
        store.save_conversation(
            conv_key=conv_key,
            chat_id=222,
            thread_id=int(conv_key.split(":")[1]),
            session_id=session_id,
            session_url=f"https://devin.test/{session_id}",
            title="title",
        )
    store.set_setting("tg_gone:222:1", "1")

    class BacklogDevin(_FakeDevin):
        def __init__(self) -> None:
            super().__init__()
            self.probed: list[str] = []

        async def get_session(
            self,
            session_id: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            self.probed.append(session_id)
            return SessionState(
                "blocked",
                "title",
                None,
                [DevinMessage("devin_message", "e2", "backlog", None)],
            )

    devin = BacklogDevin()
    runtime = Bridge(
        settings(tmp_path), store, devin, _FakeTelegram()
    )  # type: ignore[arg-type]
    await runtime._redeliver_backlog()
    assert devin.probed == ["s2"]
    assert "s2" in runtime.watchers
    assert "s1" not in runtime.watchers
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_live_message_clears_gone_mark_but_replay_keeps_it(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    runtime = Bridge(
        settings(tmp_path), store, _FakeDevin(), _FakeTelegram()
    )  # type: ignore[arg-type]
    store.set_setting("tg_gone:222", "1")
    await runtime.handle_message(message("hello"), update_id=1, replayed=True)
    assert store.get_setting("tg_gone:222") == "1"
    await runtime.handle_message(message("hello"), update_id=2)
    assert store.get_setting("tg_gone:222") is None
    # commands bypass _queue_turn but must still unstick a stale mark
    store.set_setting("tg_gone:222", "1")
    await runtime.handle_message(message("/steer hello"), update_id=3)
    assert store.get_setting("tg_gone:222") is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_finish_notice_gone_error_marks_conversation(
    tmp_path: Path,
) -> None:
    # The notice is a best-effort send and swallows RuntimeError — but a
    # gone target must still propagate so the watcher marks the
    # conversation instead of being re-armed by the next backlog sweep.
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None

    class FinishNoticeGoneTelegram(_FakeTelegram):
        async def send_message(
            self, chat_id: int, text: str, **kwargs: object
        ) -> dict[str, object]:
            if text.startswith(("💬", "✓", "⚠")):
                raise TelegramTargetGone(
                    "Bad Request: message thread not found"
                )
            return await super().send_message(chat_id, text, **kwargs)

    class DoneDevin(_FakeDevin):
        async def get_session(
            self,
            _session_id: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            return SessionState(
                "blocked",
                "title",
                None,
                [DevinMessage("devin_message", "e1", "Done", None)],
            )

    telegram = FinishNoticeGoneTelegram()
    await SessionWatcher(
        conversation,
        store,
        DoneDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        trigger_message_id=7,
    ).run()
    assert store.get_setting("tg_gone:222") == "1"


@pytest.mark.asyncio
async def test_resume_keeps_title_pending(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "resume.sqlite3"))
    store.add_history(
        conv_key="222",
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )
    assert store.list_history("222")[0].title_pending is True
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), _FakeTelegram())  # type: ignore[arg-type]

    async def state(_: str, **_kw: object) -> SessionState:
        return SessionState("finished", None, None, [])

    runtime.get_state = state  # type: ignore[method-assign]
    await handle_command(runtime, message("/resume 1"), "/resume 1")
    stored = store.get_conversation("222")
    assert stored is not None
    assert stored.session_id == "s1"
    assert stored.title_pending is True
    store.update_history_title("222", "s1", "Generated")
    assert store.list_history("222")[0].title_pending is False
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_resume_local_requires_local_operator(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.add_history(
        conv_key="222",
        session_id="local:s1",
        session_url="local",
        title="local session",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_admin_user_ids="900",
            telegram_local_user_ids="777",
            telegram_allowed_users="111,777,900",
        ),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    calls: list[str] = []

    async def state(session_id: str, **_kw: object) -> SessionState:
        calls.append(session_id)
        return SessionState("finished", "local session", None, [])

    runtime.get_state = state  # type: ignore[method-assign]
    await handle_command(runtime, message("/resume 1"), "/resume 1")
    assert not calls
    assert "local operators only" in str(telegram.sent[-1]["text"]).lower()

    await handle_command(
        runtime,
        message("/resume 1", user_id=777),
        "/resume 1",
    )
    assert calls == ["local:s1"]
    assert store.get_conversation("222") is not None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_resume_adopts_generated_title(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "resume.sqlite3"))
    store.add_history(
        conv_key="222:9",
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]

    async def state(_: str, **_kw: object) -> SessionState:
        return SessionState("finished", "Generated", None, [])

    runtime.get_state = state  # type: ignore[method-assign]
    topic_message = {
        **message("/resume 1"),
        "message_thread_id": 9,
        "is_topic_message": True,
    }
    await handle_command(runtime, topic_message, "/resume 1")
    assert telegram.edited_topics == [(222, 9, "Generated")]
    stored = store.get_conversation("222:9")
    assert stored is not None
    assert stored.title == "Generated"
    assert stored.title_pending is False
    entry = store.list_history("222:9")[0]
    assert entry.title == "Generated"
    assert entry.title_pending is False
    assert telegram.sent[-1]["text"] == "✓ Resumed: Generated\nhttps://devin.test/s1"

    store.add_history(
        conv_key="222:9",
        session_id="s2",
        session_url="https://devin.test/s2",
        title="Manual title",
        title_pending=False,
    )
    await handle_command(runtime, topic_message, "/resume 1")
    assert telegram.edited_topics == [(222, 9, "Generated")]
    stored = store.get_conversation("222:9")
    assert stored is not None
    assert stored.title == "Manual title"
    assert stored.title_pending is False
    assert telegram.sent[-1]["text"] == "✓ Resumed: Manual title\nhttps://devin.test/s2"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_watcher_preserves_manual_topic_title(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:7",
        chat_id=222,
        thread_id=7,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: Manual topic title",
    )
    conversation = store.get_conversation("222:7")
    assert conversation is not None
    telegram = _FakeTelegram()

    class TitledDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState("finished", "A useful session title", None, [])

    await SessionWatcher(
        conversation,
        store,
        TitledDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
    ).run()
    assert telegram.edited_topics == []
    assert (
        store.get_conversation("222:7").title
        == "Telegram: Manual topic title"
    )  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_run_command_tolerates_process_exiting_at_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class VanishedProcess:
        returncode = 0

        def communicate(self) -> bytes:
            return b""

        def kill(self) -> None:
            raise ProcessLookupError

        async def wait(self) -> int:
            return 0

    async def fake_spawn(*_args: object, **_kwargs: object) -> VanishedProcess:
        return VanishedProcess()

    async def timed_out(_awaitable: object, _seconds: float) -> object:
        raise TimeoutError

    monkeypatch.setattr(main_module.asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr(main_module.asyncio, "wait_for", timed_out)
    assert await main_module._run_command(["true"], tmp_path) == (
        124,
        "timed out after 300s",
    )


@pytest.mark.asyncio
async def test_watcher_persists_session_title_without_topic(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()

    class TitledDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState("finished", "A useful session title", None, [])

    await SessionWatcher(
        conversation,
        store,
        TitledDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
    ).run()
    assert telegram.edited_topics == []
    assert store.get_conversation("222").title == "A useful session title"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_history_title_pending_survives_rename_and_resume(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    topic_message = {
        **message("hello", message_id=1),
        "message_thread_id": 9,
        "is_topic_message": True,
    }
    await runtime.handle_message(topic_message)
    conv_key = "222:9"
    assert store.list_history(conv_key)[0].title_pending is True
    await handle_command(
        runtime,
        {
            **message("/rename New name", message_id=2),
            "message_thread_id": 9,
            "is_topic_message": True,
        },
        "/rename New name",
    )
    assert store.list_history(conv_key)[0].title_pending is False
    store.add_history(
        conv_key=conv_key,
        session_id="s2",
        session_url="https://devin.test/s2",
        title="pending session",
        title_pending=True,
    )
    await handle_command(
        runtime,
        {
            **message("/resume 1", message_id=3),
            "message_thread_id": 9,
            "is_topic_message": True,
        },
        "/resume 1",
    )
    stored = store.get_conversation(conv_key)
    assert stored is not None
    assert stored.session_id == "s2"
    assert stored.title == "title"
    assert stored.title_pending is False
    entry = store.list_history(conv_key)[0]
    assert entry.title == "title"
    assert entry.title_pending is False
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_watcher_retries_title_past_finished_status(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:7",
        chat_id=222,
        thread_id=7,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )
    conversation = store.get_conversation("222:7")
    assert conversation is not None

    class FlakyTelegram(_FakeTelegram):
        async def edit_forum_topic(
            self, chat_id: int, thread_id: int, name: str
        ) -> None:
            self.edited_topics.append((chat_id, thread_id, name))
            if len(self.edited_topics) <= 3:
                raise RuntimeError("temporary failure")

    class FinishedDevin(_FakeDevin):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            self.calls += 1
            return SessionState("finished", "A useful session title", None, [])

    async def no_sleep(_: float) -> None:
        return None

    telegram = FlakyTelegram()
    devin = FinishedDevin()
    await SessionWatcher(
        conversation,
        store,
        devin,  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        sleep=no_sleep,
        trigger_message_id=7,
    ).run()
    assert telegram.edited_topics[-1] == (222, 7, "A useful session title")
    stored = store.get_conversation("222:7")
    assert stored is not None
    assert stored.title == "A useful session title"
    assert stored.title_pending is False
    assert devin.calls == 2
    assert telegram.reactions == []


@pytest.mark.asyncio
async def test_watcher_exits_after_bounded_title_retries(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:7",
        chat_id=222,
        thread_id=7,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )
    conversation = store.get_conversation("222:7")
    assert conversation is not None

    class FailingTelegram(_FakeTelegram):
        async def edit_forum_topic(
            self, chat_id: int, thread_id: int, name: str
        ) -> None:
            self.edited_topics.append((chat_id, thread_id, name))
            raise httpx.ReadTimeout("t")

    class FinishedDevin(_FakeDevin):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            self.calls += 1
            return SessionState("finished", "A useful session title", None, [])

    async def no_sleep(_: float) -> None:
        return None

    telegram = FailingTelegram()
    devin = FinishedDevin()
    await SessionWatcher(
        conversation,
        store,
        devin,  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        sleep=no_sleep,
        trigger_message_id=7,
    ).run()
    stored = store.get_conversation("222:7")
    assert stored is not None
    assert stored.title_pending is True
    assert devin.calls <= 4
    assert telegram.reactions == []


@pytest.mark.asyncio
async def test_watcher_terminal_cleanup_after_title_retry_deadline(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:7",
        chat_id=222,
        thread_id=7,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )
    conversation = store.get_conversation("222:7")
    assert conversation is not None

    class FailingTelegram(_FakeTelegram):
        async def edit_forum_topic(
            self, chat_id: int, thread_id: int, name: str
        ) -> None:
            self.edited_topics.append((chat_id, thread_id, name))
            raise httpx.ReadTimeout("t")

    class FinishedDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState("finished", "A useful session title", None, [])

    now = 0.0

    def clock() -> float:
        return now

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += max(seconds, 1.0)

    telegram = FailingTelegram()
    await SessionWatcher(
        conversation,
        store,
        FinishedDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path, devin_watch_timeout_seconds=2),
        clock=clock,
        sleep=sleep,
        trigger_message_id=7,
    ).run()
    assert telegram.reactions == []
    assert not any(
        "still working" in str(item["text"]) for item in telegram.sent
    )


@pytest.mark.asyncio
async def test_watcher_retries_topic_rename_after_failure(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:7",
        chat_id=222,
        thread_id=7,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )
    store.add_history(
        conv_key="222:7",
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
    )
    conversation = store.get_conversation("222:7")
    assert conversation is not None

    class FailingTelegram(_FakeTelegram):
        async def edit_forum_topic(
            self, chat_id: int, thread_id: int, name: str
        ) -> None:
            self.edited_topics.append((chat_id, thread_id, name))
            if len(self.edited_topics) == 1:
                raise RuntimeError("temporary failure")

    class RetryingDevin(_FakeDevin):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            self.calls += 1
            return SessionState(
                "working" if self.calls == 1 else "finished",
                "A useful session title",
                None,
                [],
            )

    async def no_sleep(_: float) -> None:
        return None

    telegram = FailingTelegram()
    await SessionWatcher(
        conversation,
        store,
        RetryingDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        sleep=no_sleep,
    ).run()
    stored = store.get_conversation("222:7")
    assert stored is not None
    assert telegram.edited_topics == [
        (222, 7, "A useful session title"),
        (222, 7, "A useful session title"),
    ]
    assert stored.title == "A useful session title"
    assert stored.title_pending is False
    assert store.list_history("222:7")[0].title == "A useful session title"


@pytest.mark.asyncio
async def test_watcher_tolerates_topic_rename_transport_errors(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:7",
        chat_id=222,
        thread_id=7,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )
    conversation = store.get_conversation("222:7")
    assert conversation is not None

    class TransportErrorTelegram(_FakeTelegram):
        async def edit_forum_topic(
            self, chat_id: int, thread_id: int, name: str
        ) -> None:
            self.edited_topics.append((chat_id, thread_id, name))
            raise httpx.ReadTimeout("t")

    class ReplyDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "finished",
                "A useful session title",
                None,
                [DevinMessage("devin_message", "e1", "reply", None)],
            )

    async def no_sleep(_: float) -> None:
        return None

    telegram = TransportErrorTelegram()
    await SessionWatcher(
        conversation,
        store,
        ReplyDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        sleep=no_sleep,
    ).run()
    stored = store.get_conversation("222:7")
    assert stored is not None
    assert stored.title_pending is True
    assert len(telegram.edited_topics) == 12
    assert [item["text"] for item in telegram.sent].count("reply") == 1


@pytest.mark.asyncio
async def test_option_callback_rebuilds_disabled_markup(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    store.add_choice("yes-id", "222", "s1", 222, "Yes", 4)
    store.add_choice("no-id", "222", "s1", 222, "No", 4)
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    await runtime.handle_callback(
        {
            "id": "callback",
            "data": "yes-id",
            "from": {"id": 111},
            "message": {
                "message_id": 4,
                "chat": {"id": 222, "type": "private"},
            },
        }
    )
    buttons = telegram.markup_edits[-1]["inline_keyboard"]
    assert buttons == [
        [{"text": "✅ Yes", "disabled": {}}],
        [{"text": "No", "disabled": {}}],
    ]
    assert telegram.edits == []
    await runtime.shutdown()


def test_pending_choices_migrate_message_id_column(tmp_path: Path) -> None:
    database_path = tmp_path / "pending.sqlite3"
    connection = sqlite3.connect(database_path)
    connection.executescript(
        """
        CREATE TABLE pending_choices (
            choice_id TEXT PRIMARY KEY,
            conv_key TEXT NOT NULL,
            session_id TEXT NOT NULL,
            option_text TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        INSERT INTO pending_choices(
            choice_id, conv_key, session_id, option_text, created_at
        ) VALUES ('legacy', '222', 's1', 'Legacy', 1);
        """
    )
    connection.commit()
    connection.close()

    store = Store(str(database_path))
    columns = {
        str(row["name"])
        for row in store.connection.execute("PRAGMA table_info(pending_choices)")
    }
    assert "message_id" in columns
    assert store.list_choice_messages("222") == []
    store.add_choice("new", "222", "s1", 222, "New", 17)
    assert store.list_choices("222", 17) == [("new", "New")]
    assert store.list_choice_messages("222") == [17]
    store.close()


@pytest.mark.asyncio
async def test_option_callback_scopes_keyboard_to_tapped_message(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    store.add_choice("old-a", "222", "s1", 222, "Old A", 11)
    store.add_choice("old-b", "222", "s1", 222, "Old B", 11)
    store.add_choice("new-a", "222", "s1", 222, "New A", 22)
    store.add_choice("new-b", "222", "s1", 222, "New B", 22)
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    await runtime.handle_callback(
        {
            "id": "callback",
            "data": "new-b",
            "from": {"id": 111},
            "message": {
                "message_id": 22,
                "chat": {"id": 222, "type": "private"},
            },
        }
    )
    assert telegram.markup_edits[-1] == {
        "inline_keyboard": [
            [{"text": "New A", "disabled": {}}],
            [{"text": "✅ New B", "disabled": {}}],
        ]
    }
    assert telegram.markup_edits[-1]["inline_keyboard"]  # type: ignore[index]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_second_options_message_clears_first_keyboard(tmp_path: Path) -> None:
    class OptionsDevin:
        calls = 0

        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            self.calls += 1
            messages = [
                DevinMessage(
                    "devin_message",
                    "event-1",
                    "First?\nOPTIONS: First A | First B",
                    None,
                )
            ]
            if self.calls >= 2:
                messages.append(
                    DevinMessage(
                        "devin_message",
                        "event-2",
                        "Second?\nOPTIONS: Second A | Second B",
                        None,
                    )
                )
            return SessionState(
                "working" if self.calls == 1 else "finished",
                "title",
                None,
                messages,
            )

    store = Store(str(tmp_path / "watch-options.sqlite3"))
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        OptionsDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path, devin_poll_seconds=0),
    ).run()
    assert {"inline_keyboard": []} in telegram.markup_edits
    assert store.list_choice_messages("222") == [2]


@pytest.mark.asyncio
async def test_multi_options_keyboard_adds_done_row(tmp_path: Path) -> None:
    class OptionsDevin:
        calls = 0

        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            self.calls += 1
            messages = [
                DevinMessage(
                    "devin_message",
                    "event-1",
                    "Pick all that apply\nOPTIONS+: A | B | C",
                    None,
                )
            ]
            return SessionState(
                "working" if self.calls == 1 else "finished",
                "title",
                None,
                messages,
            )

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        OptionsDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path, devin_poll_seconds=0),
    ).run()
    rows = telegram.sent[0]["reply_markup"]["inline_keyboard"]  # type: ignore[index]
    # unchecked options carry ☐ so a ✅ inside the label can't read
    # as pre-checked
    assert [row[0]["text"] for row in rows] == [
        "☐ A", "☐ B", "☐ C", "Done",
    ]
    stored = [option for _, option in store.list_choices("222")]
    assert stored == ["A", "B", "C", "__cmd:multi:done"]


@pytest.mark.asyncio
async def test_multi_options_toggle_then_done(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    for cid, label in (("a", "Alpha"), ("b", "Beta"), ("g", "Gamma")):
        store.add_choice(cid, "222", "s1", 222, label, 42)
    store.add_choice("done", "222", "s1", 222, "__cmd:multi:done", 42)
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    runtime.start_watcher = lambda *a, **k: _async(None)  # type: ignore[method-assign]

    keyboard = {
        "inline_keyboard": [
            [{"text": f"☐ {label}", "callback_data": cid}]
            for cid, label in (("a", "Alpha"), ("b", "Beta"), ("g", "Gamma"))
        ]
        + [[{"text": "Done", "callback_data": "done"}]]
    }
    taps = 0

    async def tap(data: str, markup: dict[str, object]) -> None:
        nonlocal taps
        taps += 1
        await runtime.handle_callback(
            {
                "id": f"cb-{taps}",
                "data": data,
                "from": {"id": 111},
                "message": {
                    "message_id": 42,
                    "chat": {"id": 222, "type": "private"},
                    "reply_markup": markup,
                },
            }
        )

    def labels() -> list[str]:
        rows = telegram.markup_edits[-1]["inline_keyboard"]  # type: ignore[index]
        return [row[0]["text"] for row in rows]

    # Done with nothing checked only toasts; the keyboard stays live
    await tap("done", keyboard)
    assert telegram.answers[-1] == "Tap options first, then Done."
    assert devin.sent == []
    assert store.get_choice("done") is not None

    # option taps flip ✅ in place; nothing reaches the session yet
    await tap("a", keyboard)
    await tap("b", telegram.markup_edits[-1])
    assert labels() == ["✅ Alpha", "✅ Beta", "☐ Gamma", "Done"]
    assert devin.sent == []

    # a second tap unchecks
    await tap("b", telegram.markup_edits[-1])
    assert labels() == ["✅ Alpha", "☐ Beta", "☐ Gamma", "Done"]

    # Done submits the checked set as one answer, then the keyboard is spent
    await tap("done", telegram.markup_edits[-1])
    assert devin.sent == [("s1", "Alpha")]
    dead = telegram.markup_edits[-1]["inline_keyboard"]  # type: ignore[index]
    assert [row[0]["text"] for row in dead] == ["✅ Alpha", "Beta", "Gamma"]
    assert all("disabled" in row[0] for row in dead)
    assert store.get_choice("a") is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_multi_options_label_starting_with_checkmark(
    tmp_path: Path,
) -> None:
    # a label that itself begins with ✅ must not count as pre-checked:
    # Done submits only what was actually tapped
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    store.add_choice("a", "222", "s1", 222, "✅ Run tests", 42)
    store.add_choice("b", "222", "s1", 222, "Build", 42)
    store.add_choice("done", "222", "s1", 222, "__cmd:multi:done", 42)
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    runtime.start_watcher = lambda *a, **k: _async(None)  # type: ignore[method-assign]

    keyboard = {
        "inline_keyboard": [
            [{"text": "☐ ✅ Run tests", "callback_data": "a"}],
            [{"text": "☐ Build", "callback_data": "b"}],
            [{"text": "Done", "callback_data": "done"}],
        ]
    }

    async def tap(data: str, markup: dict[str, object], n: int = 0) -> None:
        await runtime.handle_callback(
            {
                "id": f"cb-{data}-{n}",
                "data": data,
                "from": {"id": 111},
                "message": {
                    "message_id": 42,
                    "chat": {"id": 222, "type": "private"},
                    "reply_markup": markup,
                },
            }
        )

    # no taps → Done does not submit the ✅-looking label
    await tap("done", keyboard)
    assert telegram.answers[-1] == "Tap options first, then Done."
    assert devin.sent == []

    # tapping selects the option; the stored label keeps its own ✅
    await tap("a", keyboard)
    rows = telegram.markup_edits[-1]["inline_keyboard"]  # type: ignore[index]
    assert [row[0]["text"] for row in rows] == [
        "✅ ✅ Run tests", "☐ Build", "Done",
    ]
    # and a second tap restores the unchecked form
    await tap("a", telegram.markup_edits[-1], n=1)
    rows = telegram.markup_edits[-1]["inline_keyboard"]  # type: ignore[index]
    assert [row[0]["text"] for row in rows] == [
        "☐ ✅ Run tests", "☐ Build", "Done",
    ]
    await tap("a", telegram.markup_edits[-1], n=2)
    await tap("done", telegram.markup_edits[-1], n=1)
    assert devin.sent == [("s1", "✅ Run tests")]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_multi_options_toggle_gated_for_local_session(
    tmp_path: Path,
) -> None:
    # on a local session an outside user must not flip selections an operator
    # later submits — same host-access gate as option sends
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:x",
        session_url="local:x · local CLI",
        title="title",
    )
    store.add_choice("a", "222", "local:x", 222, "Alpha", 42)
    store.add_choice("done", "222", "local:x", 222, "__cmd:multi:done", 42)
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_admin_user_ids="900",
            telegram_local_user_ids="777",
            telegram_allowed_users="111,777,900",
        ),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    runtime.start_watcher = lambda *a, **k: _async(None)  # type: ignore[method-assign]

    keyboard = {
        "inline_keyboard": [
            [{"text": "☐ Alpha", "callback_data": "a"}],
            [{"text": "Done", "callback_data": "done"}],
        ]
    }

    async def tap(data: str, user_id: int, n: int = 0) -> None:
        await runtime.handle_callback(
            {
                "id": f"cb-{data}-{user_id}-{n}",
                "data": data,
                "from": {"id": user_id},
                "message": {
                    "message_id": 42,
                    "chat": {"id": 222, "type": "private"},
                    "reply_markup": keyboard,
                },
            }
        )

    # outside tap is refused and leaves the markup untouched
    await tap("a", 111)
    assert telegram.answers[-1] == (
        "Local operators only — this session runs on the bridge host."
    )
    assert telegram.markup_edits == []

    # a local operator's tap still toggles
    await tap("a", 777)
    rows = telegram.markup_edits[-1]["inline_keyboard"]  # type: ignore[index]
    assert rows[0][0]["text"] == "✅ Alpha"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_stop_keyboard_uses_bot_api_button_styles(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    await handle_command(runtime, message("/stop"), "/stop")
    markup = telegram.sent[-1]["reply_markup"]
    assert markup["inline_keyboard"][0][0]["style"] == "danger"  # type: ignore[index]
    assert markup["inline_keyboard"][0][1]["style"] == "primary"  # type: ignore[index]
    assert len(store.list_choices("222", 1)) == 2
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_whoami_group_send_includes_ephemeral_receiver(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), Store(":memory:"), _FakeDevin(), telegram)  # type: ignore[arg-type]
    await handle_command(
        runtime,
        {**message("/whoami"), "chat": {"id": -222, "type": "supergroup"}},
        "/whoami",
    )
    assert telegram.sent[-1]["receiver_user_id"] == 111
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_whoami_reports_approved_user_allowed(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path, telegram_allowed_users="111"),
        Store(":memory:"),
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    runtime.approved_users.add(222)
    await handle_command(runtime, message("/whoami", user_id=222), "/whoami")
    assert "Allowed: yes" in str(telegram.sent[-1]["text"])
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_flush_pending_indexes_every_fragment(tmp_path: Path) -> None:
    store = Store(":memory:")
    runtime = Bridge(
        settings(tmp_path, telegram_debounce_seconds=10),
        store,
        _FakeDevin(),
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    await runtime._queue_turn(message("one", message_id=1), "one", None)
    await runtime._queue_turn(message("two", message_id=2), "two", None)
    await runtime._flush_pending("222")
    assert store.conv_key_for_message(222, 1) == "222"
    assert store.conv_key_for_message(222, 2) == "222"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_batched_turn_marks_every_message(
    tmp_path: Path,
) -> None:
    """Merged messages share the turn's marks: 🫡 on receipt, 👀 once the
    agent actually has the text, 👍 when the turn finishes."""

    class FinishedDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "finished",
                "title",
                None,
                [DevinMessage("devin_message", "e1", "done", None)],
            )

    store = Store(":memory:")
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path),
        store,
        FinishedDevin(),
        telegram,
    )  # type: ignore[arg-type]
    await runtime._queue_turn(
        message("one", message_id=1), "one", None, update_id=1
    )
    await runtime._queue_turn(
        message("two", message_id=2), "two", None, update_id=2
    )
    await runtime._flush_pending("222")
    await asyncio.gather(*runtime.watchers.values(), return_exceptions=True)
    marks = list(zip(telegram.reaction_targets, telegram.reactions))
    # 🫡 (bridge receipt) lands before 👀 (agent has the text)
    assert marks.index((1, "🫡")) < marks.index((1, "👀"))
    assert marks.index((2, "🫡")) < marks.index((2, "👀"))
    # 👍 closes every feeding message's lifecycle when the turn finishes
    assert marks[-2:] == [(1, "👍"), (2, "👍")]
    # turn mids were persisted for crash recovery, cleared at close
    assert store.get_setting("turn_mids:222") is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_devin_send_message_accepts_non_object_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/message"):
            return httpx.Response(200, content=b"null")
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={})

    devin = DevinClient(
        "fake-key",
        "https://devin.test",
        3,
        transport=httpx.MockTransport(handler),
    )
    await devin.send_message("devin-1", "hello")
    await devin.terminate("devin-1")
    await devin.close()


@pytest.mark.asyncio
async def test_download_attachment_rejects_non_https_redirect() -> None:
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((
            str(request.url),
            request.headers.get("authorization", ""),
        ))
        return httpx.Response(
            302,
            headers={"Location": "http://bucket.s3.amazonaws.com/x?sig=1"},
        )

    devin = DevinClient(
        "fake-key",
        "https://devin.test",
        3,
        transport=httpx.MockTransport(handler),
    )
    assert (
        await devin.download_attachment(
            "https://app.devin.ai/attachments/1/file.txt"
        )
        is None
    )
    assert requests == [
        (
            "https://devin.test/v1/attachments/1/file.txt",
            "Bearer fake-key",
        )
    ]
    await devin.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://app.devin.ai/attachments/../sessions",
        "https://app.devin.ai/attachments/%2e%2e/sessions",
        "https://app.devin.ai/attachments/%252e%252e/sessions",
        "https://app.devin.ai/attachments/1/..",
        "https://app.devin.ai/attachments/./sessions",
        "https://app.devin.ai/attachments/1%2f..%2f..%2fsessions/x",
    ],
)
async def test_download_attachment_rejects_dot_segments(url: str) -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(200, content=b"{}")

    devin = DevinClient(
        "fake-key",
        "https://devin.test",
        3,
        transport=httpx.MockTransport(handler),
    )
    assert await devin.download_attachment(url) is None
    assert requests == []
    await devin.close()


@pytest.mark.asyncio
async def test_download_attachment_stream_limits_body() -> None:
    limit = 20 * 1024 * 1024

    class Chunks(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.reads = 0

        async def __aiter__(self) -> AsyncIterator[bytes]:
            self.reads += 1
            yield b"x" * (limit + 1)
            self.reads += 1
            yield b"should not be read"

        async def aclose(self) -> None:
            return None

    chunks = Chunks()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://devin.test/v1/attachments/1/file.txt"
        assert request.headers["authorization"] == "Bearer fake-key"
        return httpx.Response(200, stream=chunks)

    devin = DevinClient(
        "fake-key",
        "https://devin.test",
        3,
        transport=httpx.MockTransport(handler),
    )
    assert (
        await devin.download_attachment(
            "https://app.devin.ai/attachments/1/file.txt"
        )
        is None
    )
    assert chunks.reads == 1
    await devin.close()


@pytest.mark.asyncio
async def test_download_attachment_redirect_uses_public_client(monkeypatch) -> None:
    import app.clients as clients_mod

    async def public_host(_: str) -> bool:
        return True

    monkeypatch.setattr(clients_mod, "_is_public_host", public_host)
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((
            str(request.url),
            request.headers.get("authorization", ""),
        ))
        if len(requests) == 1:
            return httpx.Response(
                302,
                headers={"Location": "https://bucket.s3.amazonaws.com/x?sig=1"},
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/plain"},
            content=b"ok",
        )

    devin = DevinClient(
        "fake-key",
        "https://devin.test",
        3,
        transport=httpx.MockTransport(handler),
    )
    assert await devin.download_attachment(
        "https://app.devin.ai/attachments/1/file.txt"
    ) == (b"ok", "text/plain")
    assert requests == [
        (
            "https://devin.test/v1/attachments/1/file.txt",
            "Bearer fake-key",
        ),
        (
            "https://bucket.s3.amazonaws.com/x?sig=1",
            "",
        ),
    ]
    await devin.close()


@pytest.mark.asyncio
async def test_download_attachment_rejects_non_public_redirect(monkeypatch) -> None:
    import app.clients as clients_mod

    async def private_host(_: str) -> bool:
        return False

    monkeypatch.setattr(clients_mod, "_is_public_host", private_host)
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(
            302,
            headers={"Location": "https://169.254.169.254/x"},
        )

    devin = DevinClient(
        "fake-key",
        "https://devin.test",
        3,
        transport=httpx.MockTransport(handler),
    )
    assert await devin.download_attachment(
        "https://app.devin.ai/attachments/1/file.txt"
    ) is None
    assert requests == ["https://devin.test/v1/attachments/1/file.txt"]
    await devin.close()


@pytest.mark.asyncio
async def test_is_public_host_rejects_loopback() -> None:
    from app.clients import _is_public_host

    assert not await _is_public_host("127.0.0.1")


@pytest.mark.asyncio
async def test_download_attachment_rejects_invalid_path() -> None:
    called = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, content=b"unexpected")

    devin = DevinClient(
        "fake-key",
        "https://devin.test",
        3,
        transport=httpx.MockTransport(handler),
    )
    assert await devin.download_attachment(
        "https://app.devin.ai/sessions/x"
    ) is None
    assert not called
    await devin.close()


@pytest.mark.asyncio
async def test_github_pr_fetch_rejects_invalid_json() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json")

    devin = DevinClient(
        "fake-key",
        "https://devin.test",
        3,
        transport=httpx.MockTransport(handler),
    )
    assert await devin.fetch_github_pr(
        "https://github.com/org/repo/pull/1"
    ) is None
    await devin.close()


@pytest.mark.asyncio
async def test_get_session_since_event_id_skips_seen_messages() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "status_enum": "working",
                "title": "one",
                "pull_request": None,
                "messages": [
                    {"type": "devin_message", "event_id": "e1", "message": "old"},
                    {"type": "devin_message", "event_id": "e2", "message": "new"},
                    {"type": "user_message", "event_id": "e3", "message": "hi"},
                ],
            },
        )

    devin = DevinClient(
        "fake-key",
        "https://devin.test",
        3,
        transport=httpx.MockTransport(handler),
    )
    state = await devin.get_session("s1", since_event_id="e1")
    assert [m.event_id for m in state.messages] == ["e2", "e3"]
    state = await devin.get_session("s1", since_event_id="gone")
    assert [m.event_id for m in state.messages] == ["e1", "e2", "e3"]
    await devin.close()


@pytest.mark.asyncio
async def test_github_pr_fetch_caches_within_ttl() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"number": 1, "title": "PR"})

    devin = DevinClient(
        "fake-key",
        "https://devin.test",
        3,
        transport=httpx.MockTransport(handler),
    )
    url = "https://github.com/org/repo/pull/1"
    assert await devin.fetch_github_pr(url) == {"number": 1, "title": "PR"}
    assert await devin.fetch_github_pr(url) == {"number": 1, "title": "PR"}
    assert calls == 1
    await devin.close()


@pytest.mark.asyncio
async def test_telegram_non_parse_400_does_not_retry() -> None:
    attempts = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            400,
            json={"ok": False, "description": "Bad Request: chat not found"},
        )

    telegram = TelegramClient(
        "fake-token",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(RuntimeError, match="chat not found"):
        await telegram.send_message(222, "*hello*", parse_mode="MarkdownV2")
    assert attempts == 1
    await telegram.close()


def test_text_link_expansion_multiple_entities() -> None:
    from app.main import _expand_text_links

    value = {
        "text": "😀a link and another one😀",
        "entities": [
            {
                "type": "text_link",
                "offset": 4,
                "length": 4,
                "url": "https://one.test",
            },
            {
                "type": "text_link",
                "offset": 21,
                "length": 3,
                "url": "https://two.test",
            },
        ],
    }
    assert _expand_text_links(value, "text") == (
        "😀a link (https://one.test) and another "
        "one (https://two.test)😀"
    )


@pytest.mark.asyncio
async def test_github_pr_fetch_does_not_send_devin_token() -> None:
    observed: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        observed["authorization"] = request.headers.get("authorization", "")
        return httpx.Response(200, json={"number": 1, "title": "Example"})

    devin = DevinClient(
        "devin-secret",
        "https://devin.test",
        3,
        transport=httpx.MockTransport(handler),
    )
    result = await devin.fetch_github_pr("https://github.com/org/repo/pull/1")
    assert result == {"number": 1, "title": "Example"}
    assert observed["authorization"] == ""
    await devin.close()


@pytest.mark.asyncio
async def test_github_pr_fetch_rejects_non_github_url() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"number": 1})

    devin = DevinClient(
        "fake-key",
        "https://devin.test",
        3,
        transport=httpx.MockTransport(handler),
    )
    assert await devin.fetch_github_pr("https://example.com/org/repo/pull/1") is None
    assert calls == 0
    await devin.close()


@pytest.mark.asyncio
async def test_devin_session_consumption_uses_unix_time_params() -> None:
    start = datetime(2025, 1, 1, tzinfo=UTC)
    end = datetime(2025, 1, 2, tzinfo=UTC)
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.url.params.multi_items())
        return httpx.Response(200, json={"total_acus": 0, "consumption_by_date": []})

    devin = DevinClient(
        "fake-key",
        "https://devin.test",
        3,
        transport=httpx.MockTransport(handler),
    )
    await devin.session_consumption("org-1", "session-1", start, end)
    assert seen["time_after"] == str(int(start.timestamp()))
    assert seen["time_before"] == str(int(end.timestamp()))
    assert "start_time" not in seen
    assert "end_time" not in seen
    await devin.close()


@pytest.mark.asyncio
async def test_watcher_adaptive_polling_resets_after_delivery(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "adaptive.sqlite3"))
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    states = [
        SessionState("working", "title", None, []),
        SessionState("working", "title", None, []),
        SessionState(
            "working",
            "title",
            None,
            [DevinMessage("devin_message", "e1", "hello", None)],
        ),
        SessionState("working", "title", None, [DevinMessage("devin_message", "e1", "hello", None)]),
        SessionState("finished", "title", None, [DevinMessage("devin_message", "e1", "hello", None)]),
    ]

    class AdaptiveDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return states.pop(0)

    sleeps: list[float] = []
    now = 0.0

    def clock() -> float:
        return now

    async def sleep(seconds: float) -> None:
        nonlocal now
        sleeps.append(seconds)
        now += max(seconds, 1)

    await SessionWatcher(
        conversation,
        store,
        AdaptiveDevin(),  # type: ignore[arg-type]
        _FakeTelegram(),  # type: ignore[arg-type]
        settings(
            tmp_path,
            devin_poll_fast_seconds=1,
            devin_poll_seconds=3,
            devin_watch_timeout_seconds=20,
        ),
        clock=clock,
        sleep=sleep,
    ).run()
    assert sleeps[:3] == [1, 1.5, 1]


@pytest.mark.asyncio
async def test_watcher_status_callback_runs_after_delivery_and_persist(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    events: list[object] = []

    async def on_status_change(status: str) -> None:
        current = store.get_conversation("222")
        assert current is not None
        events.append(("status", status, current.last_event_id))

    class FinishedDevin(_FakeDevin):
        calls = 0

        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            self.calls += 1
            if self.calls == 1:
                return SessionState("working", "title", None, [])
            return SessionState(
                "finished",
                "title",
                None,
                [DevinMessage("devin_message", "e1", "done", None)],
            )

    watcher = SessionWatcher(
        conversation,
        store,
        FinishedDevin(),  # type: ignore[arg-type]
        _FakeTelegram(),  # type: ignore[arg-type]
        settings(tmp_path),
        on_status_change=on_status_change,
    )
    original_deliver = watcher._deliver

    async def deliver(*args: object, **kwargs: object) -> None:
        events.append("deliver")
        await original_deliver(*args, **kwargs)

    watcher._deliver = deliver  # type: ignore[method-assign]
    await watcher.run()
    assert events == ["deliver", ("status", "finished", "e1")]


@pytest.mark.asyncio
async def test_blocked_status_does_not_drain_until_watcher_finishes(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    blocked = asyncio.Event()
    release = asyncio.Event()

    class StatusDevin(_FakeDevin):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            self.calls += 1
            status = (
                "working"
                if self.calls == 1
                else "blocked"
                if self.calls == 2
                else "finished"
                if self.calls == 3
                else "working"
            )
            return SessionState(status, "title", None, [])

    async def sleep(_seconds: float) -> None:
        if not blocked.is_set():
            blocked.set()
            await release.wait()

    devin = StatusDevin()
    runtime = Bridge(
        settings(tmp_path, devin_settle_seconds=100),
        store,
        devin,
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    conversation = store.get_conversation("222")
    assert conversation is not None
    runtime.queued_turns["222"] = [
        (message("queued", message_id=8), "queued", None, []),
    ]
    drained = asyncio.Event()
    original_handle = runtime.handle_user_turn

    async def handle(
        queued_message: Mapping[str, object],
        text: str,
        *,
        attachment: object = None,
        message_ids: list[int] | None = None,
    ) -> None:
        await original_handle(
            queued_message,
            text,
            attachment=attachment,
            message_ids=message_ids,
        )
        drained.set()

    runtime.handle_user_turn = handle  # type: ignore[method-assign]
    await runtime.start_watcher(conversation)
    runtime.active_watchers["s1"].sleep = sleep
    await blocked.wait()
    assert runtime.queued_count("222") == 1
    assert devin.sent == []
    release.set()
    await runtime.watchers["s1"]
    await drained.wait()
    assert runtime.queued_count("222") == 0
    assert ("s1", "queued") in devin.sent
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_watcher_generation_change_uses_new_reply_anchor(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    watcher: SessionWatcher

    class TriggerDuringPollDevin(_FakeDevin):
        calls = 0

        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            self.calls += 1
            if self.calls == 1:
                watcher.set_trigger(22)
                return SessionState(
                    "working",
                    "title",
                    None,
                    [DevinMessage("devin_message", "e1", "old", None)],
                )
            return SessionState(
                "finished",
                "title",
                None,
                [DevinMessage("devin_message", "e1", "old", None)],
            )

    telegram = _FakeTelegram()
    watcher = SessionWatcher(
        conversation,
        store,
        TriggerDuringPollDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        trigger_message_id=11,
    )
    await watcher.run()
    assert telegram.sent[0]["reply_to_message_id"] == 22
    assert watcher.delivered is True


@pytest.mark.asyncio
async def test_stale_reply_does_not_earn_finish_mark(tmp_path: Path) -> None:
    # A reply predating the armed trigger is delivered but never counts as
    # this turn's evidence — the session stayed blocked the whole watch,
    # so the prompt's message keeps 👀 instead of a false 👍.
    class StaleDevin:
        v3_enabled = False
        calls = 0

        async def get_session(
            self, _: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            self.calls += 1
            messages = (
                [DevinMessage("devin_message", "e1", "old reply", "900000")]
                if self.calls == 1
                else []
            )
            return SessionState("blocked", "title", None, messages)

        async def download_attachment(self, _url: str) -> tuple[bytes, str] | None:
            return None

    now = 0.0

    def clock() -> float:
        return now

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += max(seconds, 1.0)

    telegram = _FakeTelegram()
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        last_event_id="e0",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    await SessionWatcher(
        conversation,
        store,
        StaleDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(
            tmp_path,
            devin_poll_seconds=1,
            devin_watch_timeout_seconds=60,
            devin_settle_seconds=2,
        ),
        clock=clock,
        sleep=sleep,
        trigger_message_id=9,
        trigger_at=1_000_000.0,
    ).run()
    assert telegram.reactions == []


@pytest.mark.asyncio
async def test_finish_mark_preserves_newly_armed_turn_mids(
    tmp_path: Path,
) -> None:
    # set_trigger during the mark await owns turn_mids — the close must
    # not delete a newer generation's persisted ids.
    watcher: SessionWatcher

    class ReactThenTriggerTelegram(_FakeTelegram):
        async def react(
            self, chat_id: int, message_id: int | None, emoji: str | None
        ) -> bool:
            watcher.set_trigger(8)
            return await super().react(chat_id, message_id, emoji)

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = ReactThenTriggerTelegram()
    watcher = SessionWatcher(
        conversation,
        store,
        _FakeDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        trigger_message_id=7,
    )
    watcher.delivered = True
    await watcher._close_turn(
        "blocked", gen=watcher.generation, mids=[7]
    )
    assert store.get_setting("turn_mids:222") == "7,8"


@pytest.mark.asyncio
async def test_watcher_status_and_cleanup(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    states = [
        SessionState(
            "working",
            "title",
            None,
            [],
            {"phase": "build", "count": 2, "ignored": ["x"]},
        ),
        SessionState(
            "working",
            "title",
            None,
            [],
            {"phase": "build", "count": 3},
        ),
        SessionState(
            "working",
            "title",
            None,
            [],
            {"phase": "build"},
        ),
        SessionState(
            "working",
            "title",
            None,
            [DevinMessage("devin_message", "e1", "done", None)],
            {"phase": "build"},
        ),
    ]

    class StatusDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return states.pop(0) if states else SessionState("finished", "title", None, [])

    telegram = _FakeTelegram()
    now = 0.0

    def clock() -> float:
        return now

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += max(seconds, 10)

    await SessionWatcher(
        conversation,
        store,
        StatusDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(
            tmp_path,
            devin_status_after_seconds=8,
            devin_poll_fast_seconds=1,
            devin_poll_seconds=1,
            devin_watch_timeout_seconds=40,
        ),
        transient_message_ids=[99],
        clock=clock,
        sleep=sleep,
    ).run()
    assert any("Working" in str(item["text"]) for item in telegram.sent)
    assert any("phase: build" in text for text in telegram.edits)
    assert (222, 99) in telegram.deleted
    assert any(message_id != 99 for _, message_id in telegram.deleted)


@pytest.mark.asyncio
async def test_cancelled_watcher_cleans_transient_status_messages(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    release_sleep = asyncio.Event()

    class WorkingDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState("working", "title", None, [])

    async def sleep(_seconds: float) -> None:
        await release_sleep.wait()

    task = asyncio.create_task(
        SessionWatcher(
            conversation,
            store,
            WorkingDevin(),  # type: ignore[arg-type]
            telegram,  # type: ignore[arg-type]
            settings(
                tmp_path,
                devin_status_after_seconds=0,
                devin_poll_seconds=5,
            ),
            transient_message_ids=[99],
            sleep=sleep,
        ).run()
    )
    for _ in range(10):
        await asyncio.sleep(0)
        if telegram.sent:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (222, 99) in telegram.deleted
    assert any(message_id != 99 for _, message_id in telegram.deleted)


@pytest.mark.asyncio
async def test_watcher_private_draft_uses_status_text(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    now = 0.0

    class DraftDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return (
                SessionState("working", "title", None, [])
                    if now <= 10
                else SessionState("finished", "title", None, [])
            )

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += max(seconds, 10)

    await SessionWatcher(
        conversation,
        store,
        DraftDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(
            tmp_path,
            telegram_drafts=True,
            devin_status_after_seconds=8,
            devin_poll_fast_seconds=1,
            devin_poll_seconds=1,
            devin_watch_timeout_seconds=40,
        ),
        clock=lambda: now,
        sleep=sleep,
    ).run()
    assert any("Working" in str(item["text"]) for item in telegram.drafts)


@pytest.mark.asyncio
async def test_reaction_retry_stop_and_edited_message(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:9",
        chat_id=222,
        thread_id=9,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        last_user_text="old",
        last_user_message_id=12,
    )
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    await runtime.handle_reaction(
        {
            "user": {"id": 111},
            "chat": {"id": 222, "type": "private"},
            "message_id": 8,
            "old_reaction": [],
            "new_reaction": [{"type": "emoji", "emoji": "🔁"}],
        }
    )
    assert devin.sent == [("s1", "old")]
    await runtime.handle_reaction(
        {
            "user": {"id": 111},
            "chat": {"id": 222, "type": "private"},
            "message_id": 8,
            "old_reaction": [],
            "new_reaction": [{"type": "emoji", "emoji": "🛑"}],
        }
    )
    assert devin.terminated == ["s1"]
    stopped = [item for item in telegram.sent if item["text"] == "🛑 Stopped session."]
    assert stopped
    assert stopped[-1]["thread_id"] == 9


@pytest.mark.asyncio
async def test_local_reaction_retry_requires_local_operator(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:s1",
        session_url="local",
        title="title",
        last_user_text="old",
        last_user_message_id=12,
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_admin_user_ids="900",
            telegram_local_user_ids="777",
            telegram_allowed_users="111,777,900",
        ),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    sent: list[tuple[str, str]] = []

    async def fake_send(session_id: str, text: str) -> None:
        sent.append((session_id, text))

    runtime.local.send_message = fake_send  # type: ignore[method-assign]
    runtime.start_watcher = lambda *a, **k: _async(None)  # type: ignore[method-assign]

    async def react(user_id: int) -> None:
        await runtime.handle_reaction({
            "user": {"id": user_id},
            "chat": {"id": 222, "type": "private"},
            "message_id": 12,
            "old_reaction": [],
            "new_reaction": [{"type": "emoji", "emoji": "🔁"}],
        })

    await react(111)
    assert not sent
    await react(777)
    assert sent == [("local:s1", "old")]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_retry_send_failure_restarts_watcher(tmp_path: Path) -> None:
    class FailingDevin(_FakeDevin):
        async def send_message(self, _session_id: str, _text: str) -> None:
            raise RuntimeError("send failed")

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        last_user_text="retry me",
    )
    runtime = Bridge(
        settings(tmp_path),
        store,
        FailingDevin(),
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    conversation = store.get_conversation("222")
    assert conversation is not None
    with pytest.raises(RuntimeError, match="send failed"):
        await runtime.retry_conversation(conversation, trigger_message_id=8)
    assert "s1" in runtime.watchers
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_startup_resumes_watchers_for_recent_conversations(
    tmp_path: Path,
) -> None:
    class BlockedDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "blocked",
                "title",
                None,
                [
                    DevinMessage("devin_message", "event-0", "Old", None),
                    DevinMessage("devin_message", "event-1", "Done", None),
                ],
            )

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        last_event_id="event-0",
        last_user_message_id=12,
    )
    store.save_conversation(
        conv_key="333",
        chat_id=333,
        thread_id=None,
        session_id="s2",
        session_url="https://devin.test/s2",
        title="title",
        created_at=time.time() - 100_000,
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path),
        store,
        BlockedDevin(),
        telegram,
    )  # type: ignore[arg-type]
    await runtime.startup()
    assert "s1" in runtime.watchers
    assert "s2" not in runtime.watchers
    await asyncio.gather(*runtime.watchers.values(), return_exceptions=True)
    delivered = [str(item["text"]) for item in telegram.sent]
    assert sum("Done" in text for text in delivered) == 1
    assert not any("Old" in text for text in delivered)
    assert telegram.reactions == ["👍"]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_startup_syncs_bridge_busy_marker_after_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_module, "_REPO_ROOT", tmp_path)
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:9",
        chat_id=222,
        thread_id=9,
        session_id="local:x",
        session_url="local:x · local CLI",
        title="t",
    )
    store.set_pending_prompt("222:9", "local:x", "answer me")
    runtime = Bridge(
        settings(tmp_path), store, _FakeDevin(), _FakeTelegram()
    )  # type: ignore[arg-type]
    marker = tmp_path / ".bridge-busy"

    async def no_watchers() -> None:
        return None

    async def replay() -> None:
        assert not marker.exists()
        runtime.local.sessions["local:x"] = SimpleNamespace(
            pending_prompt="answer me"
        )

    async def announce() -> bool:
        return True

    async def no_close() -> None:
        return None

    monkeypatch.setattr(runtime, "_resume_watchers", no_watchers)
    monkeypatch.setattr(runtime, "_replay_interrupted_turns", replay)
    monkeypatch.setattr(runtime, "_announce_update", announce)
    monkeypatch.setattr(runtime.local, "aclose", no_close)

    await runtime.startup()
    assert marker.is_file()
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_startup_resumes_watcher_without_cursor_delivers_downtime_reply(
    tmp_path: Path,
) -> None:
    downtime_reply_at = datetime.fromtimestamp(
        time.time() - 30, UTC
    ).isoformat()

    class BlockedDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "blocked",
                "title",
                None,
                [
                    DevinMessage(
                        "devin_message", "event-1", "Done", downtime_reply_at
                    )
                ],
            )

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        created_at=time.time() - 60,
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path, devin_watch_timeout_seconds=120),
        store,
        BlockedDevin(),
        telegram,
    )  # type: ignore[arg-type]
    await runtime.startup()
    assert "s1" in runtime.watchers
    await asyncio.gather(*runtime.watchers.values(), return_exceptions=True)
    delivered = [str(item["text"]) for item in telegram.sent]
    assert sum("Done" in text for text in delivered) == 1
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_edited_message_rechecks_target_after_lock(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        last_user_text="old",
        last_user_message_id=12,
    )
    runtime = Bridge(
        settings(tmp_path),
        store,
        _FakeDevin(),
        _FakeTelegram(),
    )  # type: ignore[arg-type]

    class ReloadLock:
        async def __aenter__(self) -> None:
            store.update_conversation(
                "222",
                "s1",
                last_user_message_id=13,
            )

        async def __aexit__(self, *_: object) -> None:
            return None

    runtime._lock = lambda _conv_key: ReloadLock()  # type: ignore[method-assign]
    await runtime.handle_edited_message({**message("new"), "message_id": 12})
    assert not runtime.devin.sent
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_edited_message_correction_and_noop(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        last_user_text="old",
        last_user_message_id=12,
    )
    devin = _FakeDevin()
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    edited = {**message("new"), "message_id": 12}
    await runtime.handle_edited_message(edited)
    assert devin.sent == [("s1", "Correction to my previous message: new")]
    await runtime.handle_edited_message({**edited, "text": "new"})
    assert devin.sent == [("s1", "Correction to my previous message: new")]


@pytest.mark.asyncio
async def test_local_edit_requires_local_operator(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:x",
        session_url="",
        title="title",
        last_user_text="old",
        last_user_message_id=12,
    )
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_admin_user_ids="900",
            telegram_local_user_ids="777",
            telegram_allowed_users="111,777,900",
        ),
        store,
        _FakeDevin(),
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    sent: list[tuple[str, str]] = []

    async def fake_send(session_id: str, text: str, **_kw: object) -> None:
        sent.append((session_id, text))

    runtime.local.send_message = fake_send  # type: ignore[method-assign]

    async def no_watcher(*_a: object, **_kw: object) -> None:
        pass

    runtime.start_watcher = no_watcher  # type: ignore[method-assign]
    # an outside user's fresh message to this chat is rejected by the local
    # operator gate but still records its id — the edit of that same message
    # must not become a prompt for the host session either
    await runtime.handle_edited_message({**message("new"), "message_id": 12})
    assert not sent
    # the same edit from a local operator still goes through
    await runtime.handle_edited_message(
        {**message("new", user_id=777), "message_id": 12}
    )
    assert sent == [("local:x", "Correction to my previous message: new")]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_historical_edit_is_ignored(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        last_user_text="old",
        last_user_message_id=12,
    )
    devin = _FakeDevin()
    runtime = Bridge(
        settings(tmp_path),
        store,
        devin,
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    await runtime.handle_edited_message({**message("new"), "message_id": 11})
    assert not devin.sent


@pytest.mark.asyncio
async def test_forum_reaction_uses_message_index(tmp_path: Path) -> None:
    store = Store(":memory:")
    for key, thread, session in (("222:9", 9, "s1"), ("222:10", 10, "s2")):
        store.save_conversation(
            conv_key=key,
            chat_id=222,
            thread_id=thread,
            session_id=session,
            session_url=f"https://devin.test/{session}",
            title="title",
            last_user_text=session,
        )
    store.index_message(222, 99, "222:10")
    devin = _FakeDevin()
    runtime = Bridge(
        settings(tmp_path),
        store,
        devin,
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    await runtime.handle_reaction(
        {
            "user": {"id": 111},
            "chat": {"id": 222, "type": "supergroup", "is_forum": True},
            "message_id": 99,
            "old_reaction": [],
            "new_reaction": [{"type": "emoji", "emoji": "🔁"}],
        }
    )
    assert devin.sent == [("s2", "s2")]


@pytest.mark.asyncio
async def test_unindexed_forum_reaction_is_ignored(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:9",
        chat_id=222,
        thread_id=9,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        last_user_text="old",
    )
    devin = _FakeDevin()
    runtime = Bridge(
        settings(tmp_path),
        store,
        devin,
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    await runtime.handle_reaction(
        {
            "user": {"id": 111},
            "chat": {"id": 222, "type": "supergroup", "is_forum": True},
            "message_id": 8,
            "old_reaction": [],
            "new_reaction": [{"type": "emoji", "emoji": "🔁"}],
        }
    )
    assert not devin.sent


@pytest.mark.asyncio
async def test_watcher_cleanup_can_delete_later_status_and_clear_draft(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    watcher = SessionWatcher(
        conversation,
        store,
        _FakeDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path, telegram_drafts=True),
    )
    watcher.status_message_id = 10
    watcher.draft_used = True
    await watcher._cleanup_transients()
    watcher.status_message_id = 11
    await watcher._cleanup_transients()
    assert (222, 10) in telegram.deleted
    assert (222, 11) in telegram.deleted
    assert [draft["text"] for draft in telegram.drafts] == [""]


def test_watcher_set_trigger_resets_delivery(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    watcher = SessionWatcher(
        conversation,
        store,
        _FakeDevin(),  # type: ignore[arg-type]
        _FakeTelegram(),  # type: ignore[arg-type]
        settings(tmp_path),
        trigger_message_id=1,
    )
    watcher.delivered = True
    watcher.set_trigger(2)
    assert watcher.trigger_message_id == 2
    assert watcher.delivered is False


def _iso(seconds_ago: float) -> str:
    return datetime.fromtimestamp(
        time.time() - seconds_ago, tz=UTC
    ).isoformat()


@pytest.mark.asyncio
async def test_watcher_pre_trigger_reply_not_attributed(tmp_path: Path) -> None:
    # A reply emitted before the new trigger (an orphaned message from the
    # previous turn) must be delivered unattributed and must not mark the
    # turn answered — otherwise the new message looks instantly resolved.
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        last_event_id="e0",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    stale = DevinMessage("devin_message", "e1", "old reply", _iso(300))
    fresh = DevinMessage("devin_message", "e2", "real answer", _iso(-60))
    settled = SessionState("blocked", "title", None, [stale, fresh])
    states = [
        SessionState("suspended", "title", None, [stale]),
        SessionState("working", "title", None, [stale, fresh]),
        settled,
    ]

    class SequenceDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return states.pop(0) if states else settled

    telegram = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        SequenceDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path, devin_watch_timeout_seconds=10),
        trigger_message_id=9,
        trigger_at=time.time(),
    ).run()
    texts = [item["text"] for item in telegram.sent]
    stale_index = texts.index("old reply")
    fresh_index = texts.index("real answer")
    assert stale_index < fresh_index
    assert telegram.sent[stale_index].get("reply_to_message_id") is None
    assert telegram.sent[fresh_index]["reply_to_message_id"] == 9


@pytest.mark.asyncio
@pytest.mark.parametrize("dead_status", ["suspended", "blocked", "finished"])
async def test_watcher_survives_stale_only_close(
    tmp_path: Path, dead_status: str
) -> None:
    # Without the trigger boundary, a stale delivery flips `delivered` and
    # the watcher closes + exits at the first non-active poll, orphaning the
    # real reply until the next user message.
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        last_event_id="e0",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    stale = DevinMessage("devin_message", "e1", "old reply", _iso(300))
    fresh = DevinMessage("devin_message", "e2", "real answer", _iso(-60))
    settled = SessionState("blocked", "title", None, [stale, fresh])
    states = [
        SessionState(dead_status, "title", None, [stale]),
        SessionState(dead_status, "title", None, [stale]),
        SessionState("working", "title", None, [stale, fresh]),
        settled,
    ]

    class SequenceDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return states.pop(0) if states else settled

    telegram = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        SequenceDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path, devin_watch_timeout_seconds=10),
        trigger_message_id=9,
        trigger_at=time.time(),
    ).run()
    texts = [item["text"] for item in telegram.sent]
    assert "real answer" in texts


@pytest.mark.asyncio
async def test_topic_close_and_rename_commands(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:9",
        chat_id=222,
        thread_id=9,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    store.add_history(
        conv_key="222:9",
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    await handle_command(runtime, message("/close"), "/close")
    assert "This command only works inside a topic." in telegram.sent[-1]["text"]
    topic_message = {
        **message("/rename New name"),
        "message_thread_id": 9,
        "is_topic_message": True,
    }
    await handle_command(runtime, topic_message, "/rename New name")
    assert telegram.edited_topics == [(222, 9, "New name")]
    assert store.get_conversation("222:9").title == "New name"  # type: ignore[union-attr]
    assert store.list_history("222:9")[0].title == "New name"
    assert store.get_conversation("222:9").title_pending is False  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_rename_rolls_back_when_topic_edit_fails(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:9",
        chat_id=222,
        thread_id=9,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )
    store.add_history(
        conv_key="222:9",
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )

    class FailingTelegram(_FakeTelegram):
        async def edit_forum_topic(
            self, chat_id: int, thread_id: int, name: str
        ) -> None:
            raise httpx.ReadTimeout("t")

    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), FailingTelegram())  # type: ignore[arg-type]
    topic_message = {
        **message("/rename New name"),
        "message_thread_id": 9,
        "is_topic_message": True,
    }
    with pytest.raises(httpx.ReadTimeout):
        await handle_command(runtime, topic_message, "/rename New name")
    stored = store.get_conversation("222:9")
    assert stored is not None
    assert stored.title == "Telegram: prompt"
    assert stored.title_pending is True
    entry = store.list_history("222:9")[0]
    assert entry.title == "Telegram: prompt"
    assert entry.title_pending is True
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_resume_survives_failed_topic_edit(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "resume.sqlite3"))
    store.add_history(
        conv_key="222:9",
        session_id="s1",
        session_url="https://devin.test/s1",
        title="Telegram: prompt",
        title_pending=True,
    )

    class FailingTelegram(_FakeTelegram):
        def __init__(self) -> None:
            super().__init__()
            self.edits: list[str] = []

        async def edit_forum_topic(
            self, chat_id: int, thread_id: int, name: str
        ) -> None:
            self.edits.append(name)
            if len(self.edits) == 1:
                raise httpx.ReadTimeout("t")

    class FinishedDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState("finished", "Generated", "https://gh.test/pr/1", [])

    telegram = FailingTelegram()
    runtime = Bridge(settings(tmp_path), store, FinishedDevin(), telegram)  # type: ignore[arg-type]
    topic_message = {
        **message("/resume 1"),
        "message_thread_id": 9,
        "is_topic_message": True,
    }
    await handle_command(runtime, topic_message, "/resume 1")
    stored = store.get_conversation("222:9")
    assert stored is not None
    assert stored.session_id == "s1"
    assert stored.title == "Telegram: prompt"
    assert stored.title_pending is True
    assert store.list_history("222:9")[0].title_pending is True
    assert telegram.sent[-1]["text"] == "✓ Resumed: Telegram: prompt\nhttps://devin.test/s1"
    await runtime.watchers["s1"]
    assert telegram.edits == ["Generated", "Generated"]
    stored = store.get_conversation("222:9")
    assert stored is not None
    assert stored.title == "Generated"
    assert stored.title_pending is False
    assert stored.last_pr_url == "https://gh.test/pr/1"
    assert not any("PR:" in sent["text"] for sent in telegram.sent)
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_close_clears_pending_turn_without_creating_session(
    tmp_path: Path,
) -> None:
    devin = _FakeDevin()
    runtime = Bridge(
        settings(tmp_path, telegram_debounce_seconds=10),
        Store(":memory:"),
        devin,
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    topic_message = {
        **message("hello", message_id=1),
        "message_thread_id": 9,
        "is_topic_message": True,
    }
    await runtime.handle_message(topic_message)
    assert runtime.queued_count("222:9") == 1
    await runtime.handle_message({
        **message("/close", message_id=2),
        "message_thread_id": 9,
        "is_topic_message": True,
    })
    assert runtime.queued_count("222:9") == 0
    assert devin.created == []
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_watcher_anchors_only_first_reply_and_cleans_transient(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None

    class TwoMessageDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "finished",
                "title",
                None,
                [
                    DevinMessage("devin_message", "e1", "one", None),
                    DevinMessage("devin_message", "e2", "two", None),
                ],
            )

    telegram = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        TwoMessageDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        trigger_message_id=44,
        transient_message_ids=[43],
    ).run()
    assert telegram.sent[0]["reply_to_message_id"] == 44
    assert "reply_to_message_id" not in telegram.sent[1]
    assert (222, 43) in telegram.deleted


@pytest.mark.asyncio
async def test_options_reply_does_not_paginate(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None

    class OptionsDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "finished",
                "title",
                None,
                [
                    DevinMessage(
                        "devin_message",
                        "e1",
                        "Choose:\n" + ("x" * 600) + "\nOPTIONS: Yes | No",
                        None,
                    )
                ],
            )

    telegram = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        OptionsDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path, telegram_long_reply_chars=100),
    ).run()
    assert not telegram.documents
    assert telegram.sent[-2]["reply_markup"]["inline_keyboard"]  # type: ignore[index]
    assert telegram.sent[-1]["text"] == "✓ Finished"
    assert store.list_choices("222", 1)


@pytest.mark.asyncio
async def test_queue_drains_when_watcher_status_becomes_blocked(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    telegram = _FakeTelegram()

    class StatusDevin(_FakeDevin):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            self.calls += 1
            status = "working" if self.calls == 1 else "blocked"
            return SessionState(status, "title", None, [])

    devin = StatusDevin()
    runtime = Bridge(
        settings(tmp_path, devin_settle_seconds=0),
        store,
        devin,
        telegram,
    )  # type: ignore[arg-type]
    conversation = store.get_conversation("222")
    assert conversation is not None
    runtime.queued_turns["222"] = [(message("queued", message_id=8), "queued", None, [])]
    await runtime.start_watcher(conversation)
    watcher_task = runtime.watchers["s1"]
    await watcher_task
    await asyncio.sleep(0)
    assert runtime.queued_count("222") == 0
    assert ("s1", "queued") in devin.sent
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_debounce_joins_fragments_and_uses_last_message(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path, telegram_debounce_seconds=0.01),
        Store(":memory:"),
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    first = message("one", message_id=1)
    second = message("two", message_id=2)
    await runtime._queue_turn(first, "one", None)
    await runtime._queue_turn(second, "two", None)
    await asyncio.sleep(0.02)
    assert runtime.store.get_conversation("222") is not None
    assert runtime.store.get_conversation("222").last_user_text == "one\n\ntwo"  # type: ignore[union-attr]
    assert telegram.reactions[0] == "🫡"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_shutdown_flushes_pending_turns(tmp_path: Path) -> None:
    devin = _FakeDevin()
    runtime = Bridge(
        settings(tmp_path, telegram_debounce_seconds=10),
        Store(":memory:"),
        devin,
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    await runtime._queue_turn(message("pending"), "pending", None)
    assert runtime.queued_count("222") == 1
    await runtime.shutdown()
    assert any("pending" in prompt for prompt in devin.created)


@pytest.mark.asyncio
async def test_shutdown_delivers_pending_turn_for_busy_conversation(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    devin = _FakeDevin()
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    conversation = store.get_conversation("222")
    assert conversation is not None
    watcher = SessionWatcher(
        conversation,
        store,
        devin,  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
    )
    watcher.last_status = "working"
    runtime.active_watchers["s1"] = watcher
    runtime.watchers["s1"] = asyncio.create_task(asyncio.sleep(10))
    runtime.pending_turns["222"] = [(message("pending"), "pending", None, [])]
    runtime.queued_turns["222"] = [(message("queued"), "queued", None, [])]
    await runtime.shutdown()
    assert devin.sent[-1:] == [("s1", "queued\n\npending")]
    assert not runtime.queued_turns


@pytest.mark.asyncio
async def test_second_attachment_flushes_previous_turn(tmp_path: Path) -> None:
    devin = _FakeDevin()
    runtime = Bridge(
        settings(tmp_path, telegram_debounce_seconds=10),
        Store(":memory:"),
        devin,
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    attachment = ("a.txt", b"a", "text/plain")
    await runtime._queue_turn(message("a", message_id=1), "a", attachment)
    await runtime._queue_turn(message("b", message_id=2), "b", attachment)
    assert len(devin.created) == 1
    assert "a" in devin.created[0]
    assert runtime.pending_turns["222"][0][1] == "b"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_busy_turn_is_queued_and_drained(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path, telegram_queue_while_busy=True),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    conversation = store.get_conversation("222")
    assert conversation is not None
    watcher = SessionWatcher(
        conversation,
        store,
        _FakeDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
    )
    runtime.active_watchers["s1"] = watcher
    task = asyncio.create_task(asyncio.sleep(10))
    runtime.watchers["s1"] = task
    await runtime._queue_turn(message("next", message_id=9), "next", None)
    assert runtime.queued_count("222") == 1
    assert telegram.reactions[-1] == "🤔"
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    runtime.watchers.pop("s1", None)
    runtime.active_watchers.pop("s1", None)
    await runtime._drain_queue("222")
    assert runtime.queued_count("222") == 0
    assert telegram.reactions[-1] == "👀"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_busy_queue_marks_via_real_update_path(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_queue_while_busy=True,
            telegram_debounce_seconds=0,
        ),
        store,
        devin,
        telegram,
    )  # type: ignore[arg-type]
    conversation = store.get_conversation("222")
    assert conversation is not None
    watcher = SessionWatcher(
        conversation,
        store,
        devin,  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
    )
    watcher.last_status = "working"
    runtime.active_watchers["s1"] = watcher
    task = asyncio.create_task(asyncio.sleep(60))
    runtime.watchers["s1"] = task
    await runtime.handle_update(
        {"update_id": 500, "message": message("queued one", message_id=9)}
    )
    await runtime._update_queue.join()
    marks = list(zip(telegram.reaction_targets, telegram.reactions))
    assert runtime.queued_count("222") == 1
    assert (9, "🫡") in marks
    assert marks[-1] == (9, "🤔")
    # durable row survives while the turn waits behind the busy session
    assert [u.get("update_id") for u in store.list_pending_updates()] == [500]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    runtime.watchers.pop("s1", None)
    runtime.active_watchers.pop("s1", None)
    await runtime._drain_queue("222")
    assert runtime.queued_count("222") == 0
    assert ("s1", "queued one") in devin.sent
    marks = list(zip(telegram.reaction_targets, telegram.reactions))
    assert marks[-1] == (9, "👀")
    assert store.list_pending_updates() == []
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_local_durable_pending_prompt_queues_without_live_session(
    tmp_path: Path,
) -> None:
    # the restart/crash window: the conversation row still owes a turn
    # replay (durable pending_prompt) but the live session object is
    # gone — not yet reloaded, process died, or evicted. A message
    # landing here must queue behind the replay instead of steering
    # into it and cancelling in-flight work
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:x",
        session_url="local:x",
        title="title",
    )
    store.set_pending_prompt("222", "local:x", "interrupted work")
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_queue_while_busy=True,
            telegram_debounce_seconds=0,
        ),
        store,
        devin,
        telegram,
    )  # type: ignore[arg-type]
    assert "local:x" not in runtime.local.sessions
    assert runtime._conversation_busy("222")
    await runtime.handle_update(
        {"update_id": 500, "message": message("queued one", message_id=9)}
    )
    await runtime._update_queue.join()
    assert runtime.queued_count("222") == 1
    marks = list(zip(telegram.reaction_targets, telegram.reactions))
    assert marks[-1] == (9, "🤔")
    assert devin.sent == []
    # clearing the durable marker with no live turn must not stay busy —
    # /stop and replay-failure paths depend on the marker clearing
    store.set_pending_prompt("222", "local:x", None)
    assert not runtime._conversation_busy("222")
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_park_behind_orphaned_marker_triggers_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a durable marker with no live session behind it must not deadlock
    # the chat: parking a message starts a deduplicated replay of the
    # owed prompt, and the settle hook drains the backlog after it
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:x",
        session_url="local:x",
        title="title",
    )
    store.set_pending_prompt("222", "local:x", "owed prompt")
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_queue_while_busy=True,
            telegram_debounce_seconds=0,
        ),
        store,
        devin,
        telegram,
    )  # type: ignore[arg-type]
    replays: list[tuple[str, str]] = []

    async def fake_send(session_id: str, text: str, **kwargs: object) -> None:
        replays.append((session_id, text))

    monkeypatch.setattr(runtime.local, "send_message", fake_send)
    await runtime.handle_update(
        {"update_id": 500, "message": message("queued one", message_id=9)}
    )
    await runtime._update_queue.join()
    for _ in range(50):
        if replays:
            break
        await asyncio.sleep(0.05)
    assert replays == [("local:x", "owed prompt")]
    assert runtime.queued_count("222") == 1
    # a second message while the first replay is still in flight does
    # not stack a duplicate
    runtime._replay_tasks.add("222")
    await runtime._replay_pending_prompt(
        store.get_conversation("222")  # type: ignore[arg-type]
    )
    assert replays == [("local:x", "owed prompt")]
    runtime._replay_tasks.discard("222")
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_busy_queue_debounced_batch_marks_every_message(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_queue_while_busy=True,
            telegram_debounce_seconds=0.01,
        ),
        store,
        devin,
        telegram,
    )  # type: ignore[arg-type]
    conversation = store.get_conversation("222")
    assert conversation is not None
    watcher = SessionWatcher(
        conversation,
        store,
        devin,  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
    )
    watcher.last_status = "working"
    runtime.active_watchers["s1"] = watcher
    task = asyncio.create_task(asyncio.sleep(60))
    runtime.watchers["s1"] = task
    await runtime.handle_update(
        {"update_id": 500, "message": message("first", message_id=9)}
    )
    await runtime.handle_update(
        {"update_id": 501, "message": message("second", message_id=10)}
    )
    await runtime._update_queue.join()
    await asyncio.sleep(0.05)  # debounce fires → merge → queue
    assert runtime.queued_count("222") == 1
    marks = list(zip(telegram.reaction_targets, telegram.reactions))
    assert (9, "🤔") in marks and (10, "🤔") in marks
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    runtime.watchers.pop("s1", None)
    runtime.active_watchers.pop("s1", None)
    await runtime._drain_queue("222")
    assert runtime.queued_count("222") == 0
    assert ("s1", "first\n\nsecond") in devin.sent
    marks = list(zip(telegram.reaction_targets, telegram.reactions))
    assert (9, "👀") in marks and (10, "👀") in marks
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_queued_turn_drains_when_real_watcher_finishes(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )

    class BlockedDevin(_FakeDevin):
        async def get_session(
            self,
            _session_id: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            return SessionState("blocked", "title", None, [])

    devin = BlockedDevin()
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_queue_while_busy=True,
            telegram_debounce_seconds=0,
            devin_settle_seconds=0,
        ),
        store,
        devin,
        telegram,
    )  # type: ignore[arg-type]
    conversation = store.get_conversation("222")
    assert conversation is not None
    # start the watcher while the session is "busy": force last_status by
    # parking a live task, queue the message, then swap in the real watcher
    runtime.watchers["s1"] = asyncio.create_task(asyncio.sleep(60))
    busy_probe = SessionWatcher(
        conversation,
        store,
        devin,  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
    )
    busy_probe.last_status = "working"
    runtime.active_watchers["s1"] = busy_probe
    await runtime.handle_update(
        {"update_id": 500, "message": message("queued", message_id=9)}
    )
    await runtime._update_queue.join()
    assert runtime.queued_count("222") == 1
    runtime.watchers["s1"].cancel()
    await asyncio.gather(runtime.watchers["s1"], return_exceptions=True)
    runtime.watchers.pop("s1", None)
    runtime.active_watchers.pop("s1", None)
    # now a REAL watcher over the blocked session: it should close and its
    # done-callback should drain the queued turn without a manual call
    await runtime.start_watcher(conversation)
    watcher_task = runtime.watchers["s1"]
    await watcher_task
    for _ in range(50):
        if runtime.queued_count("222") == 0:
            break
        await asyncio.sleep(0.01)
    assert runtime.queued_count("222") == 0
    assert ("s1", "queued") in devin.sent
    marks = list(zip(telegram.reaction_targets, telegram.reactions))
    assert marks[-1] == (9, "👀")
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_queue_drain_coalesces_turns_into_one_send(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    devin = _FakeDevin()
    runtime = Bridge(
        settings(tmp_path),
        store,
        devin,
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    runtime.queued_turns["222"] = [
        (message("one", message_id=1), "one", None, []),
        (message("two", message_id=2), "two", None, []),
        (message("three", message_id=3), "three", None, []),
    ]
    await runtime._drain_queue("222")
    assert devin.sent == [("s1", "one\n\ntwo\n\nthree")]
    assert runtime.queued_count("222") == 0
    assert store.conv_key_for_message(222, 1) == "222"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_queue_drain_splits_attachment_turns(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    devin = _FakeDevin()
    runtime = Bridge(
        settings(tmp_path),
        store,
        devin,
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    runtime.queued_turns["222"] = [
        (message("one", message_id=1), "one", ("a.txt", b"a", "text/plain"), []),
    ]
    await runtime._flush_fragments(
        "222",
        [(message("two", message_id=2), "two", ("b.txt", b"b", "text/plain"), [])],
    )
    assert len(devin.sent) == 2
    assert devin.sent[0][0] == "s1" and "a.txt" in devin.sent[0][1]
    assert devin.sent[1][0] == "s1" and "b.txt" in devin.sent[1][1]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_new_defers_session_until_first_message(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="old",
        session_url="https://devin.test/old",
        title="old",
    )
    devin = _FakeDevin()
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    await handle_command(runtime, message("/new My title"), "/new My title")
    assert devin.created == []
    assert devin.sent == []
    assert devin.terminated == []
    assert store.get_setting("pending_title:222") == "My title"
    assert store.get_conversation("222") is None
    assert "New conversation: My title" in str(telegram.sent[-1]["text"])
    await runtime.handle_user_turn(message("hello"), "hello")
    assert len(devin.created) == 1
    assert devin.created_titles == ["My title"]
    assert store.get_setting("pending_title:222") is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_pending_title_survives_create_failure(tmp_path: Path) -> None:
    class FlakyDevin(_FakeDevin):
        def __init__(self) -> None:
            super().__init__()
            self.fail_next = True

        async def create_session(
            self,
            prompt: str,
            title: str | None,
            playbook_id: str | None = None,
            devin_mode: str | None = None,
            repos: list[str] | None = None,
            platform: str | None = None,
            **options: object,
        ) -> tuple[str, str]:
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("create failed")
            return await super().create_session(
                prompt, title, playbook_id, devin_mode, repos, platform,
                **options,
            )

    store = Store(":memory:")
    devin = FlakyDevin()
    runtime = Bridge(settings(tmp_path), store, devin, _FakeTelegram())  # type: ignore[arg-type]
    await handle_command(runtime, message("/new T"), "/new T")
    with pytest.raises(RuntimeError, match="create failed"):
        await runtime.handle_user_turn(message("hi"), "hi")
    assert store.get_setting("pending_title:222") == "T"
    await runtime.handle_user_turn(message("hi"), "hi")
    assert len(devin.created) == 1
    assert devin.created_titles == ["T"]
    assert store.get_setting("pending_title:222") is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_resume_clears_pending_title(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "resume.sqlite3"))
    store.add_history(
        conv_key="222",
        session_id="s1",
        session_url="https://devin.test/s1",
        title="old",
        title_pending=False,
    )
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, _FakeTelegram())  # type: ignore[arg-type]
    await handle_command(runtime, message("/new T"), "/new T")
    assert store.get_setting("pending_title:222") == "T"
    await handle_command(runtime, message("/resume 1"), "/resume 1")
    assert store.get_setting("pending_title:222") is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_clear_queued_turns_stops_batch_loop(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, _FakeTelegram())  # type: ignore[arg-type]
    runtime.queued_turns["222"] = [
        (message("one", message_id=1), "one", ("a.txt", b"a", "text/plain"), []),
        (message("two", message_id=2), "two", ("b.txt", b"b", "text/plain"), []),
    ]

    original = runtime.handle_user_turn

    async def send_then_clear(
        turn_message: Mapping[str, object],
        text: str,
        *,
        attachment: object = None,
        message_ids: list[int] | None = None,
    ) -> None:
        await original(turn_message, text, attachment=attachment, message_ids=message_ids)  # type: ignore[arg-type]
        runtime.clear_queued_turns("222")

    runtime.handle_user_turn = send_then_clear  # type: ignore[method-assign]
    await runtime._flush_fragments(
        "222",
        [(message("three", message_id=3), "three", None, [])],
    )
    assert len(devin.sent) == 1
    assert "a.txt" in devin.sent[0][1]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_busy_turn_queue_survives_reaction_failure(tmp_path: Path) -> None:
    class FailingReactionTelegram(_FakeTelegram):
        async def set_message_reaction(
            self, _chat_id: int, _message_id: int, _emoji: str
        ) -> None:
            raise RuntimeError("reaction invalid")

        async def react(
            self, chat_id: int, message_id: int | None, emoji: str | None
        ) -> bool:
            if message_id is None:
                return False
            try:
                await self.set_message_reaction(chat_id, message_id, emoji)
            except Exception:  # noqa: BLE001 - mirrors client
                return False
            return True

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    telegram = FailingReactionTelegram()
    runtime = Bridge(
        settings(tmp_path, telegram_queue_while_busy=True),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    conversation = store.get_conversation("222")
    assert conversation is not None
    runtime.active_watchers["s1"] = SessionWatcher(
        conversation,
        store,
        _FakeDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
    )
    task = asyncio.create_task(asyncio.sleep(10))
    runtime.watchers["s1"] = task
    await runtime._queue_turn(message("next", message_id=9), "next", None)
    assert runtime.queued_count("222") == 1
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    runtime.watchers.pop("s1", None)
    runtime.active_watchers.pop("s1", None)
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_steer_local_requires_local_operator(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:s1",
        session_url="local",
        title="title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_admin_user_ids="900",
            telegram_local_user_ids="777",
            telegram_allowed_users="111,777,900",
        ),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    sent: list[tuple[str, str]] = []

    async def fake_send(session_id: str, text: str) -> None:
        sent.append((session_id, text))

    runtime.local.send_message = fake_send  # type: ignore[method-assign]
    runtime.start_watcher = lambda *a, **k: _async(None)  # type: ignore[method-assign]
    await handle_command(runtime, message("/steer hurry"), "/steer hurry")
    assert not sent
    assert "local operators only" in str(telegram.sent[-1]["text"]).lower()

    await handle_command(
        runtime,
        message("/steer hurry", user_id=777),
        "/steer hurry",
    )
    assert sent == [("local:s1", "hurry")]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_steer_sends_immediately_without_queueing(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        last_user_text="previous",
    )
    devin = _FakeDevin()
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path, telegram_queue_while_busy=True),
        store,
        devin,
        telegram,
    )  # type: ignore[arg-type]
    start_calls: list[tuple[str, int | None]] = []

    async def start_watcher(
        conversation: object,
        *,
        trigger_message_id: int | None = None,
    ) -> None:
        start_calls.append(
            (conversation.session_id, trigger_message_id)  # type: ignore[attr-defined]
        )

    runtime.start_watcher = start_watcher  # type: ignore[method-assign]
    await handle_command(
        runtime,
        message("/steer hurry up", message_id=19),
        "/steer hurry up",
    )
    assert devin.sent == [("s1", "hurry up")]
    assert runtime.queued_count("222") == 0
    assert telegram.reactions[-1] == "👀"
    assert start_calls == [("s1", 19)]
    assert store.get_conversation("222").last_user_text == "previous"  # type: ignore[union-attr]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_react_swallows_http_error(tmp_path: Path) -> None:
    class FailingReactionTelegram(_FakeTelegram):
        async def set_message_reaction(
            self, _chat_id: int, _message_id: int, _emoji: str
        ) -> None:
            raise httpx.HTTPError("reaction transport failed")

        async def react(
            self, chat_id: int, message_id: int | None, emoji: str | None
        ) -> bool:
            if message_id is None:
                return False
            try:
                await self.set_message_reaction(chat_id, message_id, emoji)
            except Exception:  # noqa: BLE001 - mirrors client
                return False
            return True

    runtime = Bridge(
        settings(tmp_path),
        Store(":memory:"),
        _FakeDevin(),
        FailingReactionTelegram(),
    )  # type: ignore[arg-type]
    await runtime.react(message("steer"), "👀")
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_steer_without_args_sends_usage(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    await handle_command(runtime, message("/steer"), "/steer")
    assert telegram.sent[-1]["text"] == (
        "Usage: /steer <text> — send a message to the running session immediately."
    )
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_steer_without_conversation_reports_no_active_session(
    tmp_path: Path,
) -> None:
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), Store(":memory:"), _FakeDevin(), telegram)  # type: ignore[arg-type]
    await handle_command(runtime, message("/steer x"), "/steer x")
    assert telegram.sent[-1]["text"] == "No active session."
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_long_reply_extracts_document_and_pages(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None

    class LongDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "finished",
                "title",
                None,
                [DevinMessage("devin_message", "e1", "```python\n" + "x" * 1600 + "\n```", None)],
            )

    telegram = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        LongDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path, telegram_long_reply_chars=500),
        trigger_message_id=7,
    ).run()
    assert telegram.documents[0]["filename"] == "snippet-1.python"
    assert "📎 snippet-1.python" in str(telegram.sent[0]["text"])


def test_reply_and_forward_context(tmp_path: Path) -> None:
    runtime = Bridge(
        settings(tmp_path),
        Store(":memory:"),
        _FakeDevin(),
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    quoted = {
        **message("new"),
        "reply_to_message": {
            "from": {"id": 111, "is_bot": False},
            "text": "quoted text",
        },
        "quote": {"text": "quoted text"},
        "forward_origin": {"text": "forwarded"},
    }
    assert runtime._contextualize_message(quoted, "new") == (
        '> Re: "quoted text"\n\nForwarded message:\nforwarded'
    )


def test_settings_validate_polling_mode(tmp_path: Path) -> None:
    config = settings(
        tmp_path,
        telegram_mode="polling",
        public_base_url=None,
        telegram_webhook_secret=None,
    )
    assert config.telegram_mode == "polling"
    with pytest.raises(ValueError):
        settings(tmp_path, telegram_mode="invalid")


def test_settings_validate_image_delivery_mode(tmp_path: Path) -> None:
    config = settings(tmp_path, telegram_images_as_documents="AUTO")
    assert config.telegram_images_as_documents == "auto"
    with pytest.raises(ValueError, match="telegram_images_as_documents"):
        settings(tmp_path, telegram_images_as_documents="sometimes")


def test_settings_validate_transcription_backend(tmp_path: Path) -> None:
    local = settings(tmp_path, transcription_backend="LOCAL")
    assert local.transcription_backend == "local"
    assert local.transcription_enabled
    whispercpp = settings(tmp_path, transcription_backend="WHISPERCPP")
    assert whispercpp.transcription_backend == "whispercpp"
    assert whispercpp.transcription_enabled
    assert not settings(tmp_path, transcription_backend="api").transcription_enabled
    with pytest.raises(ValueError, match="transcription_backend"):
        settings(tmp_path, transcription_backend="foo")


@pytest.mark.asyncio
async def test_get_updates_accepts_list_result() -> None:
    requests: list[dict[str, object]] = []
    timeouts: list[dict[str, int]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(cast(dict[str, object], json.loads(request.content)))
        timeout = request.extensions["timeout"]
        assert isinstance(timeout, dict)
        timeouts.append(cast(dict[str, int], timeout))
        return httpx.Response(
            200,
            json={"ok": True, "result": [{"update_id": 4, "message": {}}]},
        )

    telegram = TelegramClient(
        "token",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(handler),
    )
    updates = await telegram.get_updates(4, 50, ["message"])
    assert updates == [{"update_id": 4, "message": {}}]
    assert requests == [{"offset": 4, "timeout": 50, "allowed_updates": ["message"]}]
    assert timeouts == [{"connect": 60, "read": 60, "write": 60, "pool": 60}]
    await telegram.close()


@pytest.mark.asyncio
async def test_polling_mode_disables_webhook_route(tmp_path: Path) -> None:
    config = settings(
        tmp_path,
        telegram_mode="polling",
        public_base_url=None,
        telegram_webhook_secret=None,
    )
    app = create_app(
        config,
        store=Store(":memory:"),
        devin=_FakeDevin(),  # type: ignore[arg-type]
        telegram=_FakeTelegram(),  # type: ignore[arg-type]
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/telegram/webhook", json={})
        health = await client.get("/health")
    assert response.status_code == 404
    assert health.json() == {"status": "ok"}

@pytest.mark.asyncio
async def test_conversation_settings_callbacks_and_watcher_effects(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "conversation-settings.sqlite3"))
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path, telegram_drafts=True), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    callback = {
        "id": "cfg-1",
        "data": "cfg:silent:1",
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
    }
    await runtime.handle_callback(callback)
    assert store.get_settings("222").silent
    await runtime.handle_callback({**callback, "id": "cfg-2", "data": "cfg:drafts:off"})
    await runtime.handle_callback({**callback, "id": "cfg-3", "data": "cfg:status_timer:off"})
    store.update_settings("222", default_playbook="pb-1")
    assert runtime._conversation_drafts("222") is False
    assert runtime._conversation_status_after("222") == float("inf")
    assert runtime._conversation_silent("222")
    assert store.get_settings("222").default_playbook == "pb-1"
    await runtime.send_text(message("reply"), "quiet")
    assert telegram.sent[-1]["disable_notification"] is True
    await runtime.shutdown()

    fresh_devin = _FakeDevin()
    fresh_store = Store(":memory:")
    fresh_store.update_settings("222", default_playbook="pb-1")
    fresh_runtime = Bridge(settings(tmp_path), fresh_store, fresh_devin, _FakeTelegram())  # type: ignore[arg-type]
    await fresh_runtime.handle_user_turn(message("first"), "first")
    assert fresh_devin.created_playbooks == ["pb-1"]
    await fresh_runtime.shutdown()


@pytest.mark.asyncio
async def test_forwarded_settings_callback_is_unavailable(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.update_settings("222", silent=False)
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    await runtime.handle_callback({
        "id": "forwarded",
        "data": "cfg:silent:1",
        "from": {"id": 111, "is_bot": False},
        "message": {
            "message_id": 44,
            "chat": {"id": 222, "type": "private"},
            "forward_origin": {"type": "user"},
        },
    })
    assert not store.get_settings("222").silent
    assert telegram.answers[-1] == "Not available on forwarded messages"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_access_request_admin_approval_denial_and_non_admin(tmp_path: Path) -> None:
    config = settings(tmp_path, telegram_admin_user_ids="900", telegram_allowed_users="")
    store = Store(str(tmp_path / "access.sqlite3"))
    telegram = _FakeTelegram()
    runtime = Bridge(config, store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    request = {
        "id": "request",
        "data": "acc:req",
        "from": {"id": 222, "username": "alice", "first_name": "Alice"},
        "message": {"message_id": 1, "chat": {"id": 222, "type": "private"}},
    }
    await runtime.handle_callback(request)
    assert store.get_access_request(222) is not None
    assert telegram.sent[-1]["chat_id"] == 900
    approve = {
        "id": "approve",
        "data": "acc:ok:222",
        "from": {"id": 900},
        "message": {"message_id": 2, "chat": {"id": 900, "type": "private"}},
    }
    await runtime.handle_callback(approve)
    assert 222 in runtime.approved_users
    assert is_allowed(message("hi", user_id=222), config, runtime.approved_users)
    denied_request = {
        **request,
        "id": "request-2",
        "from": {"id": 333, "username": "bob", "first_name": "Bob"},
        "message": {
            "message_id": 3,
            "chat": {"id": 333, "type": "private"},
        },
    }
    await runtime.handle_callback(denied_request)
    await runtime.handle_callback({
        **approve, "id": "deny", "data": "acc:no:333",
    })
    denied = store.get_access_request(333)
    assert denied is not None and denied.status == "denied"
    assert any(item["chat_id"] == 333 for item in telegram.sent)
    await runtime.handle_callback({
        **approve, "id": "deny", "data": "acc:no:222", "from": {"id": 223},
    })
    assert 222 in runtime.approved_users
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_users_lists_env_and_approved(tmp_path: Path) -> None:
    config = settings(
        tmp_path,
        telegram_admin_user_ids="900",
        telegram_allowed_users="222:Sarah, 900",
    )
    assert config.allowed_users == frozenset({222, 900})
    assert config.admin_user_ids == frozenset({900})
    store = Store(str(tmp_path / "users.sqlite3"))
    store.save_access_request(333, "bob", "Bob")
    store.decide_access_request(333, "approved", 900)
    store.bump_user_stats(333, sessions=1)
    telegram = _FakeTelegram()
    runtime = Bridge(config, store, _FakeDevin(), telegram)  # type: ignore[arg-type]

    await runtime.handle_message(message("/users", user_id=222, chat_id=222))
    assert telegram.sent[-1]["text"] == "Admins only."

    await runtime.handle_message(message("/users", user_id=900, chat_id=900))
    assert telegram.sent[-1]["text"] == (
        "222 · Sarah · 0 sessions · 1 msgs · last seen just now\n"
        "900 · allowed via .env · 0 sessions · 1 msgs · last seen just now\n"
        "333 · Bob · 1 sessions · 0 msgs · last seen just now"
    )
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_sethome_requires_admin(tmp_path: Path) -> None:
    config = settings(
        tmp_path,
        telegram_admin_user_ids="900",
        telegram_allowed_users="222,900",
    )
    store = Store(str(tmp_path / "sethome.sqlite3"))
    telegram = _FakeTelegram()
    runtime = Bridge(config, store, _FakeDevin(), telegram)  # type: ignore[arg-type]

    await runtime.handle_message(message("/sethome", user_id=222, chat_id=222))
    assert store.get_setting("home_chat_id") is None
    assert not any(
        item["text"] == "📌 This chat is now the notification home."
        for item in telegram.sent
    )

    await runtime.handle_message(message("/sethome", user_id=900, chat_id=900))
    assert store.get_setting("home_chat_id") == "900"
    assert telegram.sent[-1]["text"] == "📌 This chat is now the notification home."
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_access_request_prompt_and_retry_after_denial(tmp_path: Path) -> None:
    config = settings(
        tmp_path,
        telegram_admin_user_ids="900",
        telegram_allowed_users="",
    )
    store = Store(":memory:")
    telegram = _FakeTelegram()
    runtime = Bridge(config, store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    unauthorized = message("hello", user_id=222)
    await runtime.handle_message(unauthorized)
    assert store.get_access_request(222) is None
    assert telegram.sent[-1]["reply_markup"]["inline_keyboard"]  # type: ignore[index]
    await runtime.handle_message(unauthorized)
    assert len(telegram.sent) == 1

    callback = {
        "id": "request-1",
        "data": "acc:req",
        "from": {"id": 222, "username": "alice"},
        "message": {"message_id": 1, "chat": {"id": 222, "type": "private"}},
    }
    await runtime.handle_callback(callback)
    assert len(telegram.sent) == 2
    assert store.get_access_request(222).status == "requested"  # type: ignore[union-attr]
    await runtime.handle_callback({**callback, "id": "request-2"})
    assert len(telegram.sent) == 2
    await runtime.handle_callback({
        **callback,
        "id": "deny",
        "from": {"id": 900},
        "data": "acc:no:222",
        "message": {"message_id": 2, "chat": {"id": 900, "type": "private"}},
    })
    assert store.get_access_request(222).status == "denied"  # type: ignore[union-attr]
    await runtime.handle_callback({**callback, "id": "request-3"})
    assert len(telegram.sent) == 4
    assert store.get_access_request(222).status == "requested"  # type: ignore[union-attr]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_access_request_callback_requires_requester_chat(
    tmp_path: Path,
) -> None:
    config = settings(tmp_path, telegram_admin_user_ids="900")
    store = Store(":memory:")
    telegram = _FakeTelegram()
    runtime = Bridge(config, store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    await runtime.handle_callback({
        "id": "request",
        "data": "acc:req",
        "from": {"id": 222, "username": "alice"},
        "message": {"message_id": 1, "chat": {"id": 999, "type": "private"}},
    })
    assert store.get_access_request(222) is None
    assert telegram.answers[-1] == "Not allowed"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_access_request_duplicate_does_not_notify_admin(
    tmp_path: Path,
) -> None:
    config = settings(
        tmp_path,
        telegram_admin_user_ids="900",
        telegram_allowed_users="",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(config, Store(":memory:"), _FakeDevin(), telegram)  # type: ignore[arg-type]
    callback = {
        "id": "request-1",
        "data": "acc:req",
        "from": {"id": 222, "username": "alice"},
        "message": {"message_id": 1, "chat": {"id": 222, "type": "private"}},
    }
    await runtime.handle_callback(callback)
    sent_count = len(telegram.sent)
    await runtime.handle_callback({**callback, "id": "request-2"})
    assert len(telegram.sent) == sent_count
    assert telegram.answers[-1] == "Request already pending"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_attachment_photo_document_and_download_fallback(tmp_path: Path) -> None:
    class ArtifactDevin(_FakeDevin):
        async def download_attachment(self, url: str) -> tuple[bytes, str] | None:
            if "small" in url:
                return _png(800, 600), "image/png"
            if "large" in url:
                return _png(1650, 3000), "image/png"
            if "missing" in url:
                return None
            return b"zip", "application/zip"

    store = Store(str(tmp_path / "artifacts.sqlite3"))
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    small_image_url = "https://app.devin.ai/attachments/1/small.png"
    large_image_url = "https://app.devin.ai/attachments/2/large.png"
    doc_url = "https://app.devin.ai/attachments/2/archive.zip"
    hd_watcher = SessionWatcher(
        conversation, store, ArtifactDevin(), telegram, settings(tmp_path),  # type: ignore[arg-type]
    )
    await hd_watcher._deliver(
        DevinMessage("devin_message", "0", small_image_url, None),
        SessionState("finished", "title", None, []),
    )
    assert telegram.photos[0]["filename"] == "small.png"
    await hd_watcher._deliver(
        DevinMessage("devin_message", "1", large_image_url, None),
        SessionState("finished", "title", None, []),
    )
    assert telegram.documents[0]["filename"] == "large.png"
    await hd_watcher._deliver(
        DevinMessage("devin_message", "2", doc_url, None),
        SessionState("finished", "title", None, []),
    )
    assert telegram.documents[1]["filename"] == "archive.zip"
    watcher = SessionWatcher(
        conversation, store, ArtifactDevin(), telegram,  # type: ignore[arg-type]
        settings(tmp_path, telegram_images_as_documents="true"),
    )
    await watcher._deliver(
        DevinMessage("devin_message", "3", small_image_url, None),
        SessionState("finished", "title", None, []),
    )
    assert telegram.documents[2]["filename"] == "small.png"
    false_watcher = SessionWatcher(
        conversation, store, ArtifactDevin(), telegram,  # type: ignore[arg-type]
        settings(tmp_path, telegram_images_as_documents="false"),
    )
    await false_watcher._deliver(
        DevinMessage("devin_message", "4", large_image_url, None),
        SessionState("finished", "title", None, []),
    )
    assert telegram.photos[1]["filename"] == "large.png"
    assert store.conv_key_for_message(222, 1) == "222"
    sent_before = len(telegram.sent)
    await watcher._deliver(
        DevinMessage(
            "devin_message",
            "attachment-only",
            small_image_url,
            None,
        ),
        SessionState("finished", "title", None, []),
    )
    assert len(telegram.sent) == sent_before
    missing = "https://app.devin.ai/attachments/3/missing.txt"
    await watcher._deliver(DevinMessage("devin_message", "3", missing, None), SessionState("finished", "title", None, []))
    assert missing in str(telegram.sent[-1]["text"])


@pytest.mark.asyncio
async def test_local_file_attachment_delivers_document(tmp_path: Path) -> None:
    artifact = tmp_path / "local artifact.txt"
    artifact.write_bytes(b"local artifact bytes")
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="local:x",
        session_url="local", title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    watcher = SessionWatcher(
        conversation,
        store,
        LocalClient(cwd=str(tmp_path / "lw")),  # type: ignore[arg-type]
        telegram,
        settings(tmp_path),
    )
    await watcher._deliver(
        DevinMessage(
            "devin_message",
            "local-file",
            f'Here is the file\nATTACHMENT:{{"url":"{artifact.as_uri()}"}}',
            None,
        ),
        SessionState("finished", "title", None, []),
    )
    assert telegram.documents[0]["filename"] == "local artifact.txt"
    assert telegram.documents[0]["content"] == b"local artifact bytes"
    assert "ATTACHMENT:" not in str(telegram.sent[-1]["text"])


@pytest.mark.asyncio
async def test_local_file_markdown_link_delivers_document(tmp_path: Path) -> None:
    artifact = tmp_path / "2026-12-24-consumable-qqq-sleeve-design.md"
    artifact.write_bytes(b"# spec\n")
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="local:x",
        session_url="local", title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    watcher = SessionWatcher(
        conversation,
        store,
        LocalClient(cwd=str(tmp_path / "lw")),  # type: ignore[arg-type]
        telegram,
        settings(tmp_path),
    )
    await watcher._deliver(
        DevinMessage(
            "devin_message",
            "local-file-link",
            "Spec updated, self-reviewed, and committed as `9b0814d`: "
            "`docs/superpowers/specs/2026-12-24-consumable-qqq-sleeve-design.md` "
            f"[2026-12-24-consumable-qqq-sleeve-design.md]({artifact.as_uri()})\n\n"
            "Please review it before I create the implementation plan.\n\n"
            "OPTIONS: Approve spec | Revise spec",
            None,
        ),
        SessionState("finished", "title", None, []),
    )
    assert telegram.documents[0]["filename"] == artifact.name
    assert telegram.documents[0]["content"] == b"# spec\n"
    sent_text = str(telegram.sent[-1]["text"])
    assert "2026-12-24-consumable-qqq-sleeve-design.md" in sent_text
    assert "file://" not in sent_text
    assert "OPTIONS:" not in sent_text
    markup = cast(dict[str, object], telegram.sent[-1]["reply_markup"])
    keyboard = cast(list[list[dict[str, str]]], markup["inline_keyboard"])
    assert [button["text"] for row in keyboard for button in row] == [
        "Approve spec",
        "Revise spec",
    ]


@pytest.mark.asyncio
async def test_local_file_attachment_html_served_as_report_link(
    tmp_path: Path,
) -> None:
    artifact = tmp_path / "report.html"
    artifact.write_bytes(b"<h1>local report</h1>")
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="local:x",
        session_url="local", title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    watcher = SessionWatcher(
        conversation,
        store,
        LocalClient(cwd=str(tmp_path / "lw")),  # type: ignore[arg-type]
        telegram,
        settings(tmp_path),
    )
    await watcher._deliver(
        DevinMessage(
            "devin_message",
            "local-html",
            f'ATTACHMENT:{{"url":"{artifact.as_uri()}"}}',
            None,
        ),
        SessionState("finished", "title", None, []),
    )
    assert not telegram.documents
    markup = cast(dict[str, object], telegram.sent[-1]["reply_markup"])
    keyboard = cast(list[list[dict[str, str]]], markup["inline_keyboard"])
    assert keyboard[0][0]["text"] == "Open report.html"
    assert keyboard[0][0]["url"].startswith("http://localhost/r/")


@pytest.mark.asyncio
async def test_attachment_url_matching_strips_markdown_punctuation(
    tmp_path: Path,
) -> None:
    class URLDevin(_FakeDevin):
        def __init__(self) -> None:
            super().__init__()
            self.urls: list[str] = []

        async def download_attachment(self, url: str) -> tuple[bytes, str] | None:
            self.urls.append(url)
            return None

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    devin = URLDevin()
    watcher = SessionWatcher(
        conversation,
        store,
        devin,
        _FakeTelegram(),
        settings(tmp_path),
    )
    clean = "https://app.devin.ai/attachments/1/report.pdf"
    await watcher._deliver(
        DevinMessage("devin_message", "1", f"[report]({clean})", None),
        SessionState("finished", "title", None, []),
    )
    await watcher._deliver(
        DevinMessage("devin_message", "2", f"{clean}.", None),
        SessionState("finished", "title", None, []),
    )
    await watcher._deliver(
        DevinMessage("devin_message", "3", f'see "{clean}" now', None),
        SessionState("finished", "title", None, []),
    )
    assert devin.urls == [clean, clean, clean]


@pytest.mark.asyncio
async def test_attachment_line_delivers_document_and_options(tmp_path: Path) -> None:
    class AttachmentDevin(_FakeDevin):
        async def download_attachment(self, _url: str) -> tuple[bytes, str] | None:
            return b"data", "text/plain"

    store = Store(str(tmp_path / "attachment-line.sqlite3"))
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    watcher = SessionWatcher(
        conversation,
        store,
        AttachmentDevin(),
        telegram,
        settings(tmp_path),
    )
    await watcher._deliver(
        DevinMessage(
            "devin_message",
            "attachment-line",
            'Here is the file\nOPTIONS: Yes | No\n'
            'ATTACHMENT:{"url":"https://app.devin.ai/attachments/1/report.txt","fileSize":5}',
            None,
        ),
        SessionState("finished", "title", None, []),
    )
    assert telegram.documents[0]["filename"] == "report.txt"
    sent_text = str(telegram.sent[-1]["text"])
    assert "Here is the file" in sent_text
    assert "ATTACHMENT:" not in sent_text
    assert "OPTIONS:" not in sent_text
    markup = cast(dict[str, object], telegram.sent[-1]["reply_markup"])
    keyboard = cast(list[list[dict[str, str]]], markup["inline_keyboard"])
    assert len(keyboard) == 2


@pytest.mark.asyncio
async def test_attachment_link_fallback_when_download_fails(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "attachment-fallback.sqlite3"))
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    watcher = SessionWatcher(
        conversation,
        store,
        _FakeDevin(),
        telegram,
        settings(tmp_path),
    )
    url = "https://app.devin.ai/attachments/9/big.zip"
    await watcher._deliver(
        DevinMessage(
            "devin_message",
            "metadata-only",
            f'ATTACHMENT:{{"url":"{url}","fileSize":1}}',
            None,
        ),
        SessionState("finished", "title", None, []),
    )
    assert url in str(telegram.sent[-1]["text"])
    assert not telegram.documents
    await watcher._deliver(
        DevinMessage(
            "devin_message",
            "text-options-metadata",
            f'Text\nOPTIONS: A | B\nATTACHMENT:{{"url":"{url}","fileSize":1}}',
            None,
        ),
        SessionState("finished", "title", None, []),
    )
    sent_text = str(telegram.sent[-1]["text"])
    assert "Text" in sent_text
    assert url in sent_text
    assert "ATTACHMENT:" not in sent_text
    markup = cast(dict[str, object], telegram.sent[-1]["reply_markup"])
    keyboard = cast(list[list[dict[str, str]]], markup["inline_keyboard"])
    assert len(keyboard) == 2


@pytest.mark.asyncio
async def test_pr_card_rendering_and_failure_fallback(tmp_path: Path) -> None:
    class PRDevin(_FakeDevin):
        async def fetch_github_pr(self, _url: str, _token: str | None = None) -> dict[str, object] | None:
            return {
                "number": 7, "title": "Fix bridge", "state": "open", "merged": False,
                "additions": 4, "deletions": 2,
                "base": {"ref": "main"}, "head": {"ref": "feature"},
            }

    store = Store(str(tmp_path / "pr.sqlite3"))
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    watcher = SessionWatcher(conversation, store, PRDevin(), telegram, settings(tmp_path))  # type: ignore[arg-type]
    url = "https://github.com/acme/repo/pull/7"
    await watcher._deliver(DevinMessage("devin_message", "1", url, None), SessionState("finished", "title", None, []))
    assert "PR #7" in str(telegram.sent[-1]["text"])
    failed = SessionWatcher(conversation, store, _FakeDevin(), telegram, settings(tmp_path))  # type: ignore[arg-type]
    await failed._deliver(DevinMessage("devin_message", "2", url, None), SessionState("finished", "title", None, []))
    assert url in str(telegram.sent[-1]["text"])


@pytest.mark.asyncio
async def test_voice_transcription_success_and_failure_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ResponseClient:
        def __init__(self, response: httpx.Response) -> None:
            self.response = response
        async def __aenter__(self) -> Self:
            return self
        async def __aexit__(self, *_: object) -> None:
            return None
        async def post(self, *_: object, **__: object) -> httpx.Response:
            return self.response
        async def aclose(self) -> None:
            return None

    voice = {**message("caption"), "text": None, "voice": {"file_id": "voice-1"}}
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(
        settings(tmp_path, transcription_api_key="transcribe", telegram_attach_voice=False),
        Store(":memory:"), devin, telegram,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **_: ResponseClient(
            httpx.Response(
                200,
                json={"text": "hello"},
                request=httpx.Request("POST", "https://transcribe.test"),
            )
        ),
    )
    await runtime.handle_message(voice)
    assert "Voice note transcript:" in devin.created[0]
    assert "hello" in devin.created[0]
    assert "✍" in telegram.reactions
    await runtime.shutdown()

    failed_devin = _FakeDevin()
    failed_runtime = Bridge(
        settings(tmp_path, transcription_api_key="transcribe", database_path=str(tmp_path / "voice-failure.sqlite3")),
        Store(str(tmp_path / "voice-failure.sqlite3")), failed_devin, _FakeTelegram(),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **_: ResponseClient(
            httpx.Response(
                500,
                request=httpx.Request("POST", "https://transcribe.test"),
            )
        ),
    )
    await failed_runtime.handle_message(voice)
    assert "Attached file" in failed_devin.created[0]
    await failed_runtime.shutdown()


@pytest.mark.asyncio
async def test_local_transcription_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    voice = {**message("caption"), "text": None, "voice": {"file_id": "voice-1"}}

    async def transcribe(_content: bytes, _filename: str, _model: str, _language: str | None) -> str | None:
        return "hello local"

    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(
        settings(
            tmp_path,
            transcription_backend="local",
            telegram_attach_voice=False,
        ),
        Store(":memory:"),
        devin,
        telegram,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(main_module, "transcribe_local", transcribe)
    await runtime.handle_message(voice)
    assert "Voice note transcript:" in devin.created[0]
    assert "hello local" in devin.created[0]
    assert "✍" in telegram.reactions
    await runtime.shutdown()

    failed_devin = _FakeDevin()

    async def unavailable(
        _content: bytes,
        _filename: str,
        _model: str,
        _language: str | None,
    ) -> None:
        return None

    monkeypatch.setattr(main_module, "transcribe_local", unavailable)
    failed_runtime = Bridge(
        settings(
            tmp_path,
            transcription_backend="local",
            telegram_attach_voice=False,
            database_path=str(tmp_path / "local-failure.sqlite3"),
        ),
        Store(str(tmp_path / "local-failure.sqlite3")),
        failed_devin,
        _FakeTelegram(),  # type: ignore[arg-type]
    )
    await failed_runtime.handle_message(voice)
    assert "Attached file" in failed_devin.created[0]
    await failed_runtime.shutdown()


@pytest.mark.asyncio
async def test_whispercpp_transcription_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    voice = {**message("caption"), "text": None, "voice": {"file_id": "voice-1"}}

    allowed_languages: list[object] = []

    async def transcribe(
        _content: bytes,
        _filename: str,
        _binary: str,
        _model: str,
        _language: str | None,
        **kwargs: object,
    ) -> str | None:
        allowed_languages.append(kwargs.get("allowed_languages"))
        return "hello whispercpp"

    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(
        settings(
            tmp_path,
            transcription_backend="whispercpp",
            transcription_allowed_languages="en,fr,he",
            telegram_attach_voice=False,
        ),
        Store(":memory:"),
        devin,
        telegram,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(main_module, "transcribe_whispercpp", transcribe)
    await runtime.handle_message(voice)
    assert "Voice note transcript:" in devin.created[0]
    assert "hello whispercpp" in devin.created[0]
    assert allowed_languages == [frozenset({"en", "fr", "he"})]
    assert "✍" in telegram.reactions
    await runtime.shutdown()

    failed_devin = _FakeDevin()

    async def unavailable(
        _content: bytes,
        _filename: str,
        _binary: str,
        _model: str,
        _language: str | None,
        **_: object,
    ) -> None:
        return None

    monkeypatch.setattr(main_module, "transcribe_whispercpp", unavailable)
    failed_runtime = Bridge(
        settings(
            tmp_path,
            transcription_backend="whispercpp",
            telegram_attach_voice=False,
            database_path=str(tmp_path / "whispercpp-failure.sqlite3"),
        ),
        Store(str(tmp_path / "whispercpp-failure.sqlite3")),
        failed_devin,
        _FakeTelegram(),  # type: ignore[arg-type]
    )
    await failed_runtime.handle_message(voice)
    assert "Attached file" in failed_devin.created[0]
    await failed_runtime.shutdown()


@pytest.mark.asyncio
async def test_per_user_voice_transcription_language(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    voice = {**message("caption"), "text": None, "voice": {"file_id": "voice-1"}}
    languages: list[str | None] = []

    async def transcribe(
        _content: bytes,
        _filename: str,
        _binary: str,
        _model: str,
        language: str | None,
        **_: object,
    ) -> str:
        languages.append(language)
        return "hello"

    store = Store(":memory:")
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(
            tmp_path,
            transcription_backend="whispercpp",
            transcription_language="en",
            telegram_attach_voice=False,
        ),
        store,
        _FakeDevin(),
        telegram,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(main_module, "transcribe_whispercpp", transcribe)

    await handle_command(runtime, message("/lang he"), "/lang he")
    assert store.get_setting("lang:111") == "he"
    assert telegram.sent[-1]["text"] == "Voice language set to he."
    await runtime.handle_message(voice)
    assert languages[-1] == "he"

    await handle_command(runtime, message("/lang"), "/lang")
    assert telegram.sent[-1]["text"] == "Voice language: he"

    await handle_command(runtime, message("/lang auto"), "/lang auto")
    await runtime.handle_message(voice)
    assert languages[-1] is None

    await handle_command(runtime, message("/lang off"), "/lang off")
    assert store.get_setting("lang:111") is None
    await runtime.handle_message(voice)
    assert languages[-1] == "en"

    await handle_command(runtime, message("/lang english!"), "/lang english!")
    assert telegram.sent[-1]["text"] == (
        "Usage: /lang <code|auto|off> (e.g. /lang he)"
    )
    assert store.get_setting("lang:111") is None

    await handle_command(runtime, message("/lang zz"), "/lang zz")
    assert telegram.sent[-1]["text"] == (
        "Usage: /lang <code|auto|off> (e.g. /lang he)"
    )
    assert store.get_setting("lang:111") is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_usage_formatting_missing_org_and_forbidden(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "usage.sqlite3"))
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path, devin_org_id="org"), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    async def consumption(*_: object, **__: object) -> dict[str, object]:
        return {
            "total_acus": 12.345,
            "consumption_by_date": [
                {"date": "2025-09-18", "acus": 2.5},
                {"date": "2025-09-19", "acus": 9.845},
            ],
        }
    runtime.devin.session_consumption = consumption  # type: ignore[method-assign]
    await runtime.usage(message("/usage"))
    usage_text = str(telegram.sent[-1]["text"])
    assert "Session ACUs: 12.35" in usage_text
    assert "2025-09-19 · 9.85" in usage_text
    assert "Usage is aggregated daily" in usage_text
    async def empty_consumption(*_: object, **__: object) -> dict[str, object]:
        return {"total_acus": 0, "consumption_by_date": []}
    runtime.devin.session_consumption = empty_consumption  # type: ignore[method-assign]
    await runtime.usage(message("/usage"))
    assert "No consumption data returned" in str(telegram.sent[-1]["text"])
    runtime.settings.devin_org_id = None  # type: ignore[misc]
    await runtime.usage(message("/usage"))
    assert "DEVIN_ORG_ID is required" in str(telegram.sent[-1]["text"])

    runtime.settings.devin_org_id = "org"  # type: ignore[misc]
    async def forbidden(*_: object, **__: object) -> dict[str, object]:
        request = httpx.Request("GET", "https://devin.test")
        raise httpx.HTTPStatusError("forbidden", request=request, response=httpx.Response(403, request=request))
    runtime.devin.session_consumption = forbidden  # type: ignore[method-assign]
    await runtime.usage(message("/usage"))
    assert "can't read consumption" in str(telegram.sent[-1]["text"])
    await runtime.shutdown()

@pytest.mark.asyncio
async def test_poll_reuses_fastapi_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.poll as poll_module

    assert poll_module.bridge is main_module.bridge
    store_calls = 0
    original_store = main_module.Store

    def counted_store(*args: object, **kwargs: object) -> Store:
        nonlocal store_calls
        store_calls += 1
        return original_store(*args, **kwargs)

    async def startup() -> None:
        return None

    async def shutdown() -> None:
        return None

    async def run_polling(*_: object) -> None:
        return None

    monkeypatch.setattr(main_module, "Store", counted_store)
    monkeypatch.setattr(poll_module.bridge, "startup", startup)
    monkeypatch.setattr(poll_module.bridge, "shutdown", shutdown)
    monkeypatch.setattr(poll_module, "run_polling", run_polling)
    await poll_module.main()
    assert store_calls == 0


@pytest.mark.asyncio
async def test_concurrent_queue_drains_serialize(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), _FakeTelegram())  # type: ignore[arg-type]
    runtime.queued_turns["222"] = [
        (message("one", message_id=1), "one", None, []),
        (message("two", message_id=2), "two", None, []),
    ]
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    async def handle_turn(
        _: Mapping[str, object],
        text: str,
        *,
        attachment: object = None,
        message_ids: list[int] | None = None,
    ) -> None:
        calls.append(text)
        started.set()
        await release.wait()

    runtime.handle_user_turn = handle_turn  # type: ignore[method-assign]
    first = asyncio.create_task(runtime._drain_queue("222"))
    await started.wait()
    second = asyncio.create_task(runtime._drain_queue("222"))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second)
    assert calls == ["one\n\ntwo"]
    assert runtime.queued_count("222") == 0
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_queue_drain_failure_keeps_turn_for_retry(tmp_path: Path) -> None:
    runtime = Bridge(
        settings(tmp_path),
        Store(":memory:"),
        _FakeDevin(),
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    turn = (message("queued", message_id=8), "queued", None, [])
    runtime.queued_turns["222"] = [turn]

    async def fail(
        _message: Mapping[str, object],
        _text: str,
        *,
        attachment: object = None,
        message_ids: list[int] | None = None,
    ) -> None:
        raise RuntimeError("send failed")

    runtime.handle_user_turn = fail  # type: ignore[method-assign]
    await runtime._drain_queue("222")
    assert runtime.queued_turns["222"] == [turn]
    assert "retried with the next message or status change" in str(
        runtime.telegram.sent[-1]["text"]
    )
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_flush_failure_retries_before_next_pending_turn(tmp_path: Path) -> None:
    runtime = Bridge(
        settings(tmp_path, telegram_debounce_seconds=10),
        Store(":memory:"),
        _FakeDevin(),
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    calls: list[str] = []

    async def handle(
        _message: Mapping[str, object],
        text: str,
        *,
        attachment: object = None,
        message_ids: list[int] | None = None,
    ) -> None:
        calls.append(text)
        if text == "first" and calls.count("first") == 1:
            raise RuntimeError("send failed")

    runtime.handle_user_turn = handle  # type: ignore[method-assign]
    await runtime._queue_turn(message("first", message_id=1), "first", None)
    await runtime._flush_pending("222")
    assert runtime.queued_turns["222"][0][1] == "first"
    await runtime._queue_turn(message("second", message_id=2), "second", None)
    await runtime._flush_pending("222")
    assert calls == ["first", "first\n\nsecond"]
    assert not runtime.queued_turns
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_rate_limit_does_not_block_commands(tmp_path: Path) -> None:
    runtime = Bridge(settings(tmp_path), Store(":memory:"), _FakeDevin(), _FakeTelegram())  # type: ignore[arg-type]
    runtime._rate_limited = lambda _user_id: True  # type: ignore[method-assign]
    await runtime.handle_message(message("/status"))
    assert "Slow down" not in str(runtime.telegram.sent[-1]["text"])
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_rate_limit_blocks_reaction_retry(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        last_user_text="old",
        last_user_message_id=12,
    )
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, _FakeTelegram())  # type: ignore[arg-type]
    runtime._rate_limited = lambda _user_id: True  # type: ignore[method-assign]
    await runtime.handle_reaction(
        {
            "user": {"id": 111},
            "chat": {"id": 222, "type": "private"},
            "message_id": 12,
            "old_reaction": [],
            "new_reaction": [{"type": "emoji", "emoji": "🔁"}],
        }
    )
    assert devin.sent == []
    assert not runtime.watchers
    await runtime.handle_reaction(
        {
            "user": {"id": 111},
            "chat": {"id": 222, "type": "private"},
            "message_id": 12,
            "old_reaction": [],
            "new_reaction": [{"type": "emoji", "emoji": "🛑"}],
        }
    )
    assert devin.terminated == ["s1"]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_rate_limit_blocks_edited_message_correction(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
        last_user_text="old",
        last_user_message_id=12,
    )
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, _FakeTelegram())  # type: ignore[arg-type]
    runtime._rate_limited = lambda _user_id: True  # type: ignore[method-assign]
    await runtime.handle_edited_message({**message("new"), "message_id": 12})
    assert devin.sent == []
    conversation = store.get_conversation("222")
    assert conversation is not None
    assert conversation.last_user_text == "old"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_rate_limit_blocks_choice_callback(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    store.add_choice("pick", "222", "s1", 222, "yes", message_id=4)
    store.add_choice("cancel", "222", "s1", 222, "__cmd:cancel", message_id=4)
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    runtime._rate_limited = lambda _user_id: True  # type: ignore[method-assign]
    await runtime.handle_callback(
        {
            "id": "cb",
            "data": "pick",
            "from": {"id": 111},
            "message": {"message_id": 4, "chat": {"id": 222, "type": "private"}},
        }
    )
    assert devin.sent == []
    assert store.get_choice("pick") is not None
    assert telegram.answers == ["⏳ Slow down — try again in a moment."]
    await runtime.handle_callback(
        {
            "id": "cb2",
            "data": "cancel",
            "from": {"id": 111},
            "message": {"message_id": 4, "chat": {"id": 222, "type": "private"}},
        }
    )
    assert store.get_choice("cancel") is None
    assert "Cancelled." in telegram.edits
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_rate_limit_wait_choice_resends_failed_prompt(
    tmp_path: Path,
) -> None:
    # tapping "Wait until … and retry" must reschedule the stashed prompt,
    # not send the button's label as a new turn
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:x",
        session_url="local:x · local CLI",
        title="title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path, telegram_admin_user_ids="111"),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    sess = SimpleNamespace(
        inflight=0,
        pending_prompt=None,
        rate_limit=(
            "redo me",
            "Wait until 21:04 UTC and retry",
            time.time() - 1,
        ),
    )
    runtime.local.sessions["local:x"] = sess  # type: ignore[assignment]
    sent: list[tuple[str, str]] = []

    async def fake_send(session_id: str, text: str, **_kw: object) -> None:
        sent.append((session_id, text))

    runtime.local.send_message = fake_send  # type: ignore[method-assign]

    async def no_watcher(*_a: object, **_kw: object) -> None:
        pass

    runtime.start_watcher = no_watcher  # type: ignore[method-assign]
    store.add_choice(
        "wait-id", "222", "local:x", 222,
        "Wait until 21:04 UTC and retry", message_id=4,
    )
    await runtime.handle_callback({
        "id": "cb",
        "data": "wait-id",
        "from": {"id": 111},
        "message": {"message_id": 4, "chat": {"id": 222, "type": "private"}},
    })
    for _ in range(50):
        if sent:
            break
        await asyncio.sleep(0.02)
    assert sent == [("local:x", "redo me")]
    assert sess.rate_limit is None
    runtime.local.sessions.pop("local:x")
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_rate_limit_switch_choice_opens_model_menu(
    tmp_path: Path,
) -> None:
    # "Switch to a different model" opens the model picker; the pick
    # applies the model and resends the stashed prompt
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:x",
        session_url="local:x · local CLI",
        title="title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path, telegram_admin_user_ids="111"),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    sess = SimpleNamespace(
        inflight=0,
        pending_prompt=None,
        rate_limit=("redo me", "Wait until 21:04 UTC and retry", None),
    )
    runtime.local.sessions["local:x"] = sess  # type: ignore[assignment]
    runtime.local.models = lambda: _async(["m1"])  # type: ignore[method-assign]
    runtime.local.model_costs = lambda: _async({})  # type: ignore[method-assign]
    sent: list[tuple[str, str]] = []
    models: list[str] = []

    async def fake_send(session_id: str, text: str, **_kw: object) -> None:
        sent.append((session_id, text))

    async def fake_set_model(session_id: str, model: str) -> None:
        models.append(model)

    runtime.local.send_message = fake_send  # type: ignore[method-assign]
    runtime.local.set_model = fake_set_model  # type: ignore[method-assign]

    async def no_watcher(*_a: object, **_kw: object) -> None:
        pass

    runtime.start_watcher = no_watcher  # type: ignore[method-assign]
    store.add_choice(
        "sw-id", "222", "local:x", 222,
        "Switch to a different model", message_id=4,
    )
    await runtime.handle_callback({
        "id": "cb",
        "data": "sw-id",
        "from": {"id": 111},
        "message": {"message_id": 4, "chat": {"id": 222, "type": "private"}},
    })
    rows = telegram.markup_edits[-1]["inline_keyboard"]
    callbacks = [b["callback_data"] for row in rows for b in row]
    assert "cfg:model:m1" in callbacks
    # the stash survives the menu — the model pick consumes it
    assert sess.rate_limit is not None
    await runtime.handle_callback({
        "id": "cb2",
        "data": "cfg:model:m1",
        "from": {"id": 111},
        "message": {"message_id": 4, "chat": {"id": 222, "type": "private"}},
    })
    assert models == ["m1"]
    assert sent == [("local:x", "redo me")]
    assert sess.rate_limit is None
    runtime.local.sessions.pop("local:x")
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_local_turn_still_queues_after_watcher_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a CLI turn can outlive its watcher — busy detection must read the
    # local session's turn state, not just the watcher task, or queued
    # follow-ups steer into a running goal
    monkeypatch.setattr(main_module, "_REPO_ROOT", tmp_path)
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:x",
        session_url="local:x · local CLI",
        title="title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path, telegram_queue_while_busy=True),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    sess = SimpleNamespace(inflight=1, running=True, pending_prompt="goal")
    runtime.local.sessions["local:x"] = sess  # type: ignore[assignment]

    async def no_send(*_a: object, **_kw: object) -> None:
        pass

    runtime.local.send_message = no_send  # type: ignore[method-assign]
    runtime.local.get_session = lambda *a, **k: _async(  # type: ignore[method-assign]
        SessionState(status_enum="working", title="t", pr_url=None, messages=[])
    )
    assert runtime._conversation_busy("222")
    await runtime._queue_turn(message("later", message_id=9), "later", None)
    assert runtime.queued_count("222") == 1
    # turn settling (pending_prompt -> None) drains even with no watcher
    sess.inflight = 0
    sess.running = False
    drained: list[str] = []

    async def spy(conv_key: str) -> None:
        drained.append(conv_key)

    runtime._drain_queue = spy  # type: ignore[method-assign]
    runtime._on_local_prompt_state("local:x", None)
    for _ in range(50):
        if drained:
            break
        await asyncio.sleep(0.02)
    assert drained == ["222"]
    runtime.local.sessions.pop("local:x")
    await runtime.shutdown()


class _FakeLocalSession:
    """_AcpSession-shaped fake — the bridge only reads a handful of fields."""

    def __init__(self) -> None:
        self.turns = 0
        self.inflight = 0
        self.pending_prompt: str | None = None
        self.tail: asyncio.Task | None = None
        self.dead = False
        self.events: list[DevinMessage] = []
        self.title = "fake"

    @property
    def running(self) -> bool:
        return self.turns > 0


class _FakeLocal:
    """LocalClient-shaped fake — send_message chains prompts the way the
    real sess.tail does: it returns once the prompt is chained, long before
    it actually reaches the agent."""

    def __init__(self, cwd: Path) -> None:
        self.sessions: dict[str, _FakeLocalSession] = {}
        self.on_emit = None
        self.on_permission = None
        self.on_prompt_state = None
        self.on_mode_change = None
        self.resume_config = None
        self.cwd = cwd
        self.prompts: list[str] = []
        self.gate = asyncio.Event()
        self.gate.set()
        self._tasks: set[asyncio.Task] = set()

    async def create_session(
        self, prompt: str, title: str | None = None, **_: object
    ) -> tuple[str, str]:
        session_id = "local:fake-sid"
        self.sessions[session_id] = _FakeLocalSession()
        await self.send_message(session_id, prompt)
        return session_id, "local-url"

    async def send_message(self, session_id: str, text: str) -> None:
        sess = self.sessions[session_id]
        sess.turns += 1
        prev = sess.tail

        async def _turn() -> None:
            if prev is not None:
                try:
                    await prev
                except (RuntimeError, asyncio.CancelledError):
                    pass
            await self.gate.wait()
            sess.inflight += 1
            sess.pending_prompt = text
            self.prompts.append(text)

        task = asyncio.create_task(_turn())
        sess.tail = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(
            lambda f, t=text: self._done(session_id, sess, t)
        )

    def _done(
        self, session_id: str, sess: _FakeLocalSession, text: str
    ) -> None:
        sess.turns -= 1
        sess.inflight = max(0, sess.inflight - 1)
        if sess.pending_prompt == text:
            sess.pending_prompt = None
        if not sess.turns and self.on_prompt_state is not None:
            # the real client fires prompt_state(None) as the turn-settle
            # hook — it is what drains the busy queue with no watcher left
            self.on_prompt_state(session_id, None)

    async def get_session(
        self,
        session_id: str,
        *,
        since_event_id: str | None = None,
        fetch_messages: bool = True,
    ) -> SessionState:
        sess = self.sessions.get(session_id)
        status = (
            "expired"
            if sess is None or sess.dead
            else ("working" if sess.running else "blocked")
        )
        return SessionState(status, "title", None, [])

    def save_attachment(self, filename: str, content: bytes) -> Path:
        dest = self.cwd / filename
        dest.write_bytes(content)
        return dest

    async def aclose(self) -> None:
        self.gate.set()
        for sess in self.sessions.values():
            sess.dead = True
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self.sessions.clear()

    async def terminate(self, session_id: str) -> None:
        self.sessions.pop(session_id, None)


async def _local_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Store, _FakeTelegram, Bridge, _FakeLocal, str]:
    """Bridge wired to a _FakeLocal with a turn in flight: the gate stays
    closed so sess.turns > 0 — a real busy session — until the test opens
    it to release the chain."""
    # _on_local_prompt_state syncs a .bridge-busy marker under _REPO_ROOT —
    # point it at tmp so the test can't touch the real checkout's marker
    monkeypatch.setattr(main_module, "_REPO_ROOT", tmp_path)
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:fake-sid",
        session_url="local:fake-sid",
        title="title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_queue_while_busy=True,
            telegram_debounce_seconds=0,
            devin_settle_seconds=0,
        ),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    local = _FakeLocal(tmp_path)
    local.on_emit = runtime._on_local_emit
    local.on_permission = runtime._on_local_permission
    local.on_prompt_state = runtime._on_local_prompt_state
    local.on_mode_change = runtime._on_local_mode_change
    local.resume_config = runtime._local_resume_config
    runtime.local = local
    local.gate.clear()  # every prompt now occupies the session until opened
    session_id, _ = await local.create_session("first", "first")
    assert local.sessions[session_id].turns == 1
    return store, telegram, runtime, local, session_id


@pytest.mark.asyncio
async def test_local_busy_check_sees_turns_behind_stale_watcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the watcher only refreshes last_status on a poll — between the turn
    # starting and the next poll it still reports the pre-turn "blocked".
    # The turn is chained but not yet writing (inflight/pending_prompt are
    # empty), so only sess.running keeps it visibly busy
    store, telegram, runtime, local, session_id = await _local_bridge(
        tmp_path, monkeypatch
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    watcher = SessionWatcher(
        conversation,
        store,
        local,  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
    )
    watcher.last_status = "blocked"
    runtime.active_watchers[session_id] = watcher
    runtime.watchers[session_id] = asyncio.create_task(asyncio.sleep(60))
    try:
        await runtime._queue_turn(
            message("second", message_id=10), "second", None
        )
        marks = list(zip(telegram.reaction_targets, telegram.reactions))
        assert runtime.queued_count("222") == 1
        assert (10, "🤔") in marks
        assert (10, "👀") not in marks
        # the message must not have entered the session's turn chain
        assert local.sessions[session_id].turns == 1
    finally:
        runtime.watchers[session_id].cancel()
        await asyncio.gather(
            runtime.watchers[session_id], return_exceptions=True
        )
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_flush_requeues_later_batches_when_turn_starts_mid_flush(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # attachment turns can't coalesce: once the first batch's send makes
    # the session busy, the next batch must re-queue visibly (🤔) instead
    # of chaining into sess.tail under a premature 👀
    _store, telegram, runtime, local, session_id = await _local_bridge(
        tmp_path, monkeypatch
    )
    try:
        local.gate.set()  # let "first" finish so the session starts idle
        for _ in range(50):
            if local.sessions[session_id].turns == 0:
                break
            await asyncio.sleep(0.01)
        assert local.prompts == ["first"]
        attachment_a = ("a.txt", b"a", "text/plain")
        attachment_b = ("b.txt", b"b", "text/plain")
        runtime._update_msg[101] = 1
        runtime.queued_turns["222"] = [
            (message("one", message_id=1), "one", attachment_a, [101])
        ]
        local.gate.clear()  # sends now occupy the session
        runtime._update_msg[102] = 2
        await runtime._flush_fragments(
            "222",
            [(message("two", message_id=2), "two", attachment_b, [102])],
        )
        # "one" sent and holds the session; "two" must be visibly queued
        sess = local.sessions[session_id]
        marks = list(zip(telegram.reaction_targets, telegram.reactions))
        assert sess.turns == 1
        assert runtime.queued_count("222") == 1
        assert (2, "🤔") in marks
        assert (2, "👀") not in marks

        local.gate.set()
        for _ in range(100):
            if not runtime.queued_count("222"):
                break
            await asyncio.sleep(0.02)
        assert runtime.queued_count("222") == 0
        marks = list(zip(telegram.reaction_targets, telegram.reactions))
        assert (2, "👀") in marks
        for _ in range(100):
            if local.prompts[-1].endswith("(b.txt — saved on the bridge host)"):
                break
            await asyncio.sleep(0.02)
        assert any("b.txt" in prompt for prompt in local.prompts)
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_stop_cancel_keeps_queued_turns(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    runtime.queued_turns["222"] = [(message("queued"), "queued", None, [])]
    await handle_command(runtime, message("/stop"), "/stop")
    choices = store.list_choices("222", 1)
    cancel_id = next(choice_id for choice_id, option in choices if option == "__cmd:cancel")
    await runtime.handle_callback({
        "id": "cancel", "data": cancel_id,
        "from": {"id": 111},
        "message": {"message_id": 1, "chat": {"id": 222, "type": "private"}},
    })
    assert runtime.queued_count("222") == 1
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_confirmed_stop_clears_queued_turns(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, _FakeTelegram())  # type: ignore[arg-type]
    runtime.queued_turns["222"] = [(message("queued"), "queued", None, [])]
    await handle_command(runtime, message("/stop"), "/stop")
    terminate_id = next(
        choice_id
        for choice_id, option in store.list_choices("222", 1)
        if option.startswith("__cmd:terminate:")
    )
    await runtime.handle_callback({
        "id": "terminate",
        "data": terminate_id,
        "from": {"id": 111},
        "message": {"message_id": 1, "chat": {"id": 222, "type": "private"}},
    })
    assert runtime.queued_count("222") == 0
    assert store.get_conversation("222") is None
    assert not devin.created
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_stop_terminate_failure_preserves_local_state(tmp_path: Path) -> None:
    class FailingDevin(_FakeDevin):
        async def terminate(self, _session_id: str) -> None:
            raise RuntimeError("terminate failed")

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    runtime = Bridge(
        settings(tmp_path),
        store,
        FailingDevin(),
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    conversation = store.get_conversation("222")
    assert conversation is not None
    watcher = SessionWatcher(
        conversation,
        store,
        runtime.devin,  # type: ignore[arg-type]
        runtime.telegram,  # type: ignore[arg-type]
        settings(tmp_path),
    )
    task = asyncio.create_task(asyncio.sleep(10))
    runtime.watchers["s1"] = task
    runtime.active_watchers["s1"] = watcher
    runtime.queued_turns["222"] = [(message("queued"), "queued", None, [])]
    runtime.pending_turns["222"] = [(message("pending"), "pending", None, [])]
    with pytest.raises(RuntimeError, match="terminate failed"):
        await runtime.stop_conversation(conversation)
    assert runtime.queued_turns["222"]
    assert runtime.pending_turns["222"]
    assert task.cancelled()
    assert runtime.watchers["s1"] is not task
    assert runtime.active_watchers["s1"] is not watcher
    assert store.get_conversation("222") is not None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_forum_reaction_resolves_document_message_index(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:9", chat_id=222, thread_id=9, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    conversation = store.get_conversation("222:9")
    assert conversation is not None
    telegram = _FakeTelegram()

    class DocumentDevin(_FakeDevin):
        async def get_session(
            self, _session_id: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "finished", "title", None,
                [DevinMessage("devin_message", "e1", "```python\n" + "x" * 1600 + "\n```", None)],
            )

    await SessionWatcher(
        conversation, store, DocumentDevin(), telegram, settings(tmp_path),  # type: ignore[arg-type]
    ).run()
    await Bridge(settings(tmp_path), store, _FakeDevin(), telegram).handle_reaction({
        "user": {"id": 111},
        "chat": {"id": 222, "type": "supergroup", "is_forum": True},
        "message_id": 1,
        "old_reaction": [],
        "new_reaction": [{"type": "emoji", "emoji": "🔁"}],
    })
    assert store.conv_key_for_message(222, 1) == "222:9"


@pytest.mark.asyncio
async def test_unindexed_private_topic_reaction_does_not_use_chat_fallback(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    for thread_id in (1, 2):
        store.save_conversation(
            conv_key=f"222:{thread_id}",
            chat_id=222,
            thread_id=thread_id,
            session_id=f"s{thread_id}",
            session_url=f"https://devin.test/s{thread_id}",
            title="title",
            last_user_text="work",
        )
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, _FakeTelegram())  # type: ignore[arg-type]
    await runtime.handle_reaction({
        "user": {"id": 111},
        "chat": {"id": 222, "type": "private"},
        "message_id": 99,
        "old_reaction": [],
        "new_reaction": [{"type": "emoji", "emoji": "🛑"}],
    })
    assert devin.terminated == []
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_long_text_token_survives_send_failure(tmp_path: Path) -> None:
    class FailingTelegram(_FakeTelegram):
        async def send_markdown(self, *_: object, **__: object) -> list[dict[str, object]]:
            raise RuntimeError("send failed")

    store = Store(":memory:")
    store.add_long_text("token", "222", 222, "remaining text")
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), FailingTelegram())  # type: ignore[arg-type]
    callback_message = {"message_id": 4, "chat": {"id": 222, "type": "private"}}
    with pytest.raises(RuntimeError):
        await runtime._handle_long_text_callback("cb", callback_message, "222", "token")
    assert store.get_long_text("token") is not None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_long_text_token_consumed_when_markup_edit_fails(tmp_path: Path) -> None:
    class MarkupFailTelegram(_FakeTelegram):
        async def edit_message_reply_markup(
            self,
            _chat_id: int,
            _message_id: int,
            markup: dict[str, object] | None = None,
        ) -> None:
            raise RuntimeError("edit failed")

    store = Store(":memory:")
    store.add_long_text("token", "222", 222, "remaining text")
    telegram = MarkupFailTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    callback_message = {"message_id": 4, "chat": {"id": 222, "type": "private"}}
    await runtime._handle_long_text_callback("cb", callback_message, "222", "token")
    assert store.get_long_text("token") is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_edit_pending_debounce_turn_uses_edited_text(tmp_path: Path) -> None:
    devin = _FakeDevin()
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path, telegram_debounce_seconds=10),
        Store(":memory:"), devin, telegram,  # type: ignore[arg-type]
    )
    original = message("original", message_id=12)
    await runtime._queue_turn(original, "original", None)
    await runtime.handle_edited_message({**original, "text": "edited"})
    assert runtime.pending_turns["222"][0][1] == "edited"
    assert telegram.reactions[-1] == "✏️"
    await runtime._flush_pending("222")
    assert "edited" in devin.created[0]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_voice_transcription_reaction_failure_is_nonfatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    voice = {**message("caption"), "text": None, "voice": {"file_id": "voice-1"}}

    async def transcribe(
        _content: bytes,
        _filename: str,
        _binary: str,
        _model: str,
        _language: str | None,
        **_: object,
    ) -> str:
        return "hello"

    class FailingReactionTelegram(_FakeTelegram):
        async def set_message_reaction(self, _chat_id, _message_id, emoji):
            raise RuntimeError("Bad Request: REACTION_INVALID")

        async def react(self, chat_id, message_id, emoji):
            if message_id is None:
                return False
            try:
                await self.set_message_reaction(chat_id, message_id, emoji)
            except Exception as exc:  # noqa: BLE001 - mirrors client
                logging.getLogger("app.clients").warning(
                    "reaction %r failed: %s", emoji, exc
                )
                return False
            return True

    telegram = FailingReactionTelegram()
    devin = _FakeDevin()
    runtime = Bridge(
        settings(
            tmp_path,
            transcription_backend="whispercpp",
            telegram_attach_voice=False,
        ),
        Store(":memory:"),
        devin,
        telegram,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(main_module, "transcribe_whispercpp", transcribe)
    with caplog.at_level(logging.WARNING):
        await runtime.handle_message(voice)
    assert "Voice note transcript:\nhello" in devin.created[0]
    assert any("REACTION_INVALID" in record.message for record in caplog.records)
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_voice_transcription_uses_writing_reaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    voice = {**message("caption"), "text": None, "voice": {"file_id": "voice-1"}}

    telegram = _FakeTelegram()

    async def transcribe(
        _content: bytes,
        _filename: str,
        _binary: str,
        _model: str,
        _language: str | None,
        **_: object,
    ) -> str:
        # the mark must already be up — it is the only "processing"
        # signal while transcription runs (the 🫡 waits on the result)
        assert "✍" in telegram.reactions
        return "hello"

    runtime = Bridge(
        settings(
            tmp_path,
            transcription_backend="whispercpp",
            telegram_attach_voice=False,
        ),
        Store(":memory:"),
        _FakeDevin(),
        telegram,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(main_module, "transcribe_whispercpp", transcribe)
    await runtime.handle_message(voice)
    assert "✍" in telegram.reactions
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_react_noops_without_message_id(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path),
        Store(":memory:"),
        _FakeDevin(),
        telegram,  # type: ignore[arg-type]
    )
    await runtime._react(222, None, "👀")
    assert telegram.reactions == []


@pytest.mark.asyncio
async def test_telegram_client_react() -> None:
    calls: list[dict[str, object]] = []

    async def ok_handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": True})

    telegram = TelegramClient(
        "fake-token",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(ok_handler),
    )
    assert await telegram.react(222, None, "👍") is False
    assert calls == []
    assert await telegram.react(222, 7, "👍") is True
    assert calls[-1]["message_id"] == 7
    await telegram.close()


@pytest.mark.asyncio
async def test_telegram_client_react_failure_returns_false(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"ok": False, "description": "REACTION_INVALID"}
        )

    telegram = TelegramClient(
        "fake-token",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(fail_handler),
    )
    with caplog.at_level(logging.WARNING):
        assert await telegram.react(222, 7, "👍") is False
    assert any("reaction" in record.message for record in caplog.records)
    await telegram.close()


@pytest.mark.asyncio
async def test_watcher_finish_reaction_failure_is_not_reported_as_devin_error(
    tmp_path: Path,
) -> None:
    class FakeDevin:
        async def get_session(
            self, _: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "finished",
                "title",
                None,
                [DevinMessage("devin_message", "event-1", "Done", None)],
            )

    class FakeTelegram:
        def __init__(self) -> None:
            self.sent: list[dict[str, object]] = []

        async def send_message(
            self, chat_id: int, text: str, **kwargs: object
        ) -> None:
            self.sent.append({"chat_id": chat_id, "text": text, **kwargs})

        async def send_markdown(
            self, chat_id: int, text: str, **kwargs: object
        ) -> list[dict[str, object]]:
            await self.send_message(chat_id, text, **kwargs)
            return [{**self.sent[-1], "message_id": len(self.sent)}]

        async def send_chat_action(self, *_: object, **__: object) -> None:
            return None

        async def set_message_reaction(
            self, _chat_id: int, _message_id: int, _emoji: str
        ) -> None:
            raise RuntimeError("Bad Request: REACTION_INVALID")

        async def react(
            self, chat_id: int, message_id: int | None, emoji: str | None
        ) -> bool:
            if message_id is None:
                return False
            try:
                await self.set_message_reaction(chat_id, message_id, emoji)
            except Exception:  # noqa: BLE001 - mirrors client
                return False
            return True

    now = 0.0

    def clock() -> float:
        return now

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += max(seconds, 1.0)

    config = settings(
        tmp_path,
        devin_poll_seconds=1,
        devin_watch_timeout_seconds=20,
        devin_settle_seconds=30,
    )
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        FakeDevin(),
        telegram,  # type: ignore[arg-type]
        config,
        clock=clock,
        sleep=sleep,
        trigger_message_id=7,
    ).run()
    texts = [item["text"] for item in telegram.sent]
    assert not any("Couldn't reach Devin" in text for text in texts)


@pytest.mark.asyncio
async def test_approval_waiting_reply_gets_open_button(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    watcher = SessionWatcher(
        conversation, store, _FakeDevin(), telegram, settings(tmp_path)  # type: ignore[arg-type]
    )
    state = SessionState("blocked", "title", None, [])
    await watcher._deliver(
        DevinMessage(
            "devin_message",
            "e1",
            "The automation update is waiting for your approval on the card; "
            "nothing has changed yet.",
            None,
        ),
        state,
    )
    markup = cast(dict[str, object], telegram.sent[-1]["reply_markup"])
    keyboard = cast(list[list[dict[str, str]]], markup["inline_keyboard"])
    assert keyboard[0][0]["text"] == "✅ Open approval in Devin ↗"
    assert keyboard[0][0]["url"] == "https://devin.test/s1"

    # a plain reply carries no approval button
    sent_before = len(telegram.sent)
    await watcher._deliver(
        DevinMessage("devin_message", "e2", "All done here.", None),
        state,
    )
    assert len(telegram.sent) > sent_before
    markup = cast(dict[str, object], telegram.sent[-1].get("reply_markup") or {})
    rows = cast(list[list[dict[str, str]]], markup.get("inline_keyboard") or [])
    assert not [
        row for row in rows if "approval" in row[0].get("text", "").lower()
    ]

    # local sessions have no web card to open — no button even with the phrase
    local_store = Store(":memory:")
    local_store.save_conversation(
        conv_key="333", chat_id=333, thread_id=None, session_id="local:x",
        session_url="", title="title",
    )
    local_conversation = local_store.get_conversation("333")
    assert local_conversation is not None
    local_telegram = _FakeTelegram()
    local_watcher = SessionWatcher(
        local_conversation, local_store, _FakeDevin(), local_telegram,  # type: ignore[arg-type]
        settings(tmp_path),
    )
    await local_watcher._deliver(
        DevinMessage(
            "devin_message",
            "e3",
            "This is waiting for your approval on the card.",
            None,
        ),
        state,
    )
    markup = cast(dict[str, object], local_telegram.sent[-1].get("reply_markup") or {})
    rows = cast(list[list[dict[str, str]]], markup.get("inline_keyboard") or [])
    assert not [
        row for row in rows if "approval" in row[0].get("text", "").lower()
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["Report\nOPTIONS: Yes | No", "", "x" * 20000])
async def test_html_attachment_served_as_report_link(tmp_path: Path, body: str) -> None:
    class HtmlDevin(_FakeDevin):
        async def download_attachment(self, _url: str) -> tuple[bytes, str] | None:
            return b"<h1>caf\xe9</h1>", "text/html; charset=iso-8859-1"

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    watcher = SessionWatcher(
        conversation, store, HtmlDevin(), telegram, settings(tmp_path)
    )
    await watcher._deliver(
        DevinMessage(
            "devin_message",
            "html",
            f"{body}\n"
            'ATTACHMENT:{"url":"https://app.devin.ai/attachments/1/report.html","fileSize":5}',
            None,
        ),
        SessionState("finished", "title", None, []),
    )
    assert [doc["filename"] for doc in telegram.documents] == (
        ["reply.md"] if len(body) > 4 * 3500 else []
    )
    markup = cast(dict[str, object], telegram.sent[-1]["reply_markup"])
    keyboard = cast(list[list[dict[str, str]]], markup["inline_keyboard"])
    assert len(keyboard) == (3 if "OPTIONS" in body else 1)
    assert keyboard[0][0]["text"] == "Open report.html"
    url = keyboard[0][0]["url"]
    assert url.startswith("http://localhost/r/")
    if not body:
        assert telegram.sent[-1]["text"] == "Report ready:"

    app = create_app(settings(tmp_path), store=store, devin=HtmlDevin(), telegram=telegram)  # type: ignore[arg-type]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(url.replace("http://localhost", ""))
        assert response.status_code == 200
        assert response.headers["content-type"] == "text/html; charset=iso-8859-1"
        assert response.headers["content-security-policy"] == "sandbox allow-scripts"
        assert response.content == b"<h1>caf\xe9</h1>"
        assert (await client.get("/r/nope")).status_code == 404
    store.cleanup_reports(max_age_seconds=0)
    assert store.get_report(url.rsplit("/", 1)[-1]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url", ["http://localhost", None])
async def test_notify_html_report(tmp_path: Path, base_url: str | None) -> None:
    store = Store(":memory:")
    telegram = _FakeTelegram()
    config = settings(
        tmp_path, public_base_url=base_url, telegram_mode="webhook" if base_url else "polling"
    )
    app = create_app(config, store=store, devin=_FakeDevin(), telegram=telegram)  # type: ignore[arg-type]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        bad = await client.post(
            "/notify",
            headers={"Authorization": "Bearer notify-placeholder"},
            json={"text": "x", "chat_id": 222, "html": "<p>x</p>", "html_name": "evil.exe"},
        )
        assert bad.status_code == 400
        ok = await client.post(
            "/notify",
            headers={"Authorization": "Bearer notify-placeholder"},
            json={"text": "eod", "chat_id": 222, "html": "<p>hi</p>", "html_name": "eod.html"},
        )
        assert ok.json() == {
            "sent": 1,
            "thread_id": None,
            "bound": False,
        }
        too_big = await client.post(
            "/notify",
            headers={"Authorization": "Bearer notify-placeholder"},
            json={"text": "x", "chat_id": 222, "html": "a" * (2 * 1024 * 1024 + 1)},
        )
        assert too_big.status_code == 413
        empty = await client.post(
            "/notify",
            headers={"Authorization": "Bearer notify-placeholder"},
            json={"text": "", "chat_id": 222, "html": "<p>e</p>", "silent": True},
        )
        assert empty.json() == {
            "sent": 1,
            "thread_id": None,
            "bound": False,
        }
        assert telegram.sent[-1]["text"] == "Report: report.html"
        if base_url is None:
            assert telegram.documents[-1]["disable_notification"] is True
            telegram.documents.pop()
            assert telegram.sent[-2]["reply_markup"] is None
            assert [(d["filename"], d["content"]) for d in telegram.documents] == [
                ("eod.html", b"<p>hi</p>")
            ]
            return
        assert telegram.documents == []
        markup = cast(dict[str, object], telegram.sent[-2]["reply_markup"])
        button = cast(list[list[dict[str, str]]], markup["inline_keyboard"])[0][0]
        assert button["text"] == "Open eod.html"
        response = await client.get(button["url"].replace(base_url, ""))
        assert response.status_code == 200
        assert response.content == b"<p>hi</p>"


@pytest.mark.asyncio
async def test_notify_topic_and_session_binding(tmp_path: Path) -> None:
    store = Store(":memory:")
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    config = settings(tmp_path)
    app = create_app(config, store=store, devin=devin, telegram=telegram)  # type: ignore[arg-type]
    runtime = app.state.bridge
    await runtime.startup()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        bound = await client.post(
            "/notify",
            headers={"Authorization": "Bearer notify-placeholder"},
            json={
                "text": "eod",
                "chat_id": 222,
                "topic": "paper: eod",
                "session_id": "devin-s1",
            },
        )
        assert bound.json() == {"sent": 1, "thread_id": 19, "bound": True}
        assert telegram.created_topics == [(222, "paper: eod")]
        assert telegram.sent[-1]["thread_id"] == 19
        conv = store.get_conversation("222:19")
        assert conv is not None
        assert conv.session_id == "devin-s1"
        assert conv.session_url == "https://app.devin.ai/sessions/s1"
        assert conv.title == "paper: eod"
        # a reply in that topic routes to the bound session
        reply = message("ping", message_id=11)
        reply["chat"] = {"id": 222, "type": "private"}
        reply["message_thread_id"] = 19
        reply["is_topic_message"] = True
        response = await client.post(
            "/telegram/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "secret-placeholder"},
            json={"update_id": 1, "message": reply},
        )
        assert response.status_code == 200
        await asyncio.sleep(0.03)
        assert ("devin-s1", "ping") in devin.sent
        # rebinding the same session moves it wholly: the old topic's
        # binding is released and the new one takes over
        moved = await client.post(
            "/notify",
            headers={"Authorization": "Bearer notify-placeholder"},
            json={
                "text": "open",
                "chat_id": 222,
                "topic": "paper: open",
                "session_id": "devin-s1",
            },
        )
        assert moved.json() == {"sent": 1, "thread_id": 20, "bound": True}
        assert store.get_conversation("222:19") is None
        assert store.get_conversation("222:20") is not None
        assert [h.session_id for h in store.list_history("222:20")] == [
            "devin-s1"
        ]
        # session_id without a thread must not rebind the main stream
        main_stream = await client.post(
            "/notify",
            headers={"Authorization": "Bearer notify-placeholder"},
            json={"text": "x", "chat_id": 333, "session_id": "devin-s9"},
        )
        assert main_stream.json() == {
            "sent": 1,
            "thread_id": None,
            "bound": False,
        }
        assert store.get_conversation("333") is None
        # topic creation failure falls back to the configured target
        telegram.topic_error = RuntimeError("not a forum")
        fallback = await client.post(
            "/notify",
            headers={"Authorization": "Bearer notify-placeholder"},
            json={
                "text": "x",
                "chat_id": 333,
                "topic": "paper: open",
                "session_id": "devin-s9",
            },
        )
        assert fallback.json() == {
            "sent": 1,
            "thread_id": None,
            "bound": False,
        }
        assert store.get_conversation("333") is None
    await runtime.shutdown()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_notify_move_releases_local_session_without_suspend(
    tmp_path: Path,
) -> None:
    # moving an already-bound session releases the old binding but must
    # not suspend a local session — its in-flight turn keeps running
    # under the new topic, and the event cursor carries over so the new
    # watcher resumes instead of replaying history
    store = Store(":memory:")
    telegram = _FakeTelegram()
    telegram.created_topics.append((222, "earlier"))  # next topic id -> 20
    store.save_conversation(
        conv_key="222:19",
        chat_id=222,
        thread_id=19,
        session_id="local:s1",
        session_url="local-url",
        title="old",
        last_event_id="e5",
    )
    store.set_pending_prompt("222:19", "local:s1", "/goal pending")
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    killed: list[str] = []
    runtime.local.suspend = (  # type: ignore[method-assign]
        lambda sid: killed.append(sid) or _async(None)
    )
    result = await runtime.notify(
        "report",
        chat_id=222,
        thread_id=None,
        silent=False,
        markdown=False,
        topic="paper: next",
        session_id="local:s1",
    )
    assert result == {"sent": 1, "thread_id": 20, "bound": True}
    assert killed == []
    assert store.get_conversation("222:19") is None
    moved = store.get_conversation("222:20")
    assert moved is not None
    assert moved.session_id == "local:s1"
    assert moved.last_event_id == "e5"
    # the restart-replay marker moved with the session
    assert moved.pending_prompt == "/goal pending"
    await runtime.shutdown()


def test_parse_rich_segments_no_markers() -> None:
    assert parse_rich_segments("plain **markdown** reply") is None
    # Marker lines without content stay plain text, not empty blocks.
    assert parse_rich_segments("TABLE:\nno rows") is None
    assert parse_rich_segments("DETAILS:\nEND DETAILS") is None


def test_parse_rich_segments_table_and_details() -> None:
    segments = parse_rich_segments(
        "Intro line\n"
        "TABLE:\n"
        "| A | B |\n"
        "| --- | --- |\n"
        "| 1 | 2 |\n"
        "END TABLE\n"
        "Middle\n"
        "DETAILS: More info\n"
        "line one\n"
        "line two\n"
        "END DETAILS\n"
        "Tail"
    )
    assert segments is not None
    assert ["markdown" in s for s in segments] == [True, False, True, False, True]
    table = segments[1]["blocks"][0]
    assert table["type"] == "table"
    assert table["cells"] == [
        [
            {"text": "A", "is_header": True},
            {"text": "B", "is_header": True},
        ],
        [{"text": "1", "is_header": False}, {"text": "2", "is_header": False}],
    ]
    details = segments[3]["blocks"][0]
    assert details["type"] == "details"
    assert details["summary"] == "More info"
    assert [b["text"] for b in details["blocks"]] == ["line one", "line two"]


def test_parse_rich_segments_unterminated_details() -> None:
    segments = parse_rich_segments("DETAILS: open\nstill content")
    assert segments is not None
    assert segments[0]["blocks"][0]["type"] == "details"
    assert segments[0]["blocks"][0]["summary"] == "open"


def test_parse_rich_segments_suggest() -> None:
    segments = parse_rich_segments(
        "Heads up\nSUGGEST: knowledge — bridge quirks\nthe why\nmore detail\n"
        "END SUGGEST\nTail"
    )
    assert segments is not None
    assert ["markdown" in s for s in segments] == [True, False, True]
    block = segments[1]["blocks"][0]
    assert block["type"] == "details"
    assert block["summary"] == "💡 knowledge — bridge quirks"
    assert [b["text"] for b in block["blocks"]] == ["the why", "more detail"]
    assert segments[1]["fallback"] == (
        "💡 knowledge — bridge quirks\nthe why\nmore detail"
    )

    # Markers inside a fence stay literal.
    assert (
        parse_rich_segments("```\nSUGGEST: x\nbody\nEND SUGGEST\n```") is None
    )

    # A mismatched closer stays content; only END SUGGEST ends the section.
    segments = parse_rich_segments(
        "SUGGEST: x\nfirst\nEND DETAILS\nsecond\nEND SUGGEST"
    )
    assert segments is not None
    assert [
        b["text"] for b in segments[0]["blocks"][0]["blocks"]
    ] == ["first", "END DETAILS", "second"]

    # A terminator quoted inside a body fence stays content too.
    segments = parse_rich_segments(
        "SUGGEST: x\nExample:\n```\nEND SUGGEST\n```\nmore\nEND SUGGEST"
    )
    assert segments is not None
    assert [
        b["text"] for b in segments[0]["blocks"][0]["blocks"]
    ] == ["Example:", "```", "END SUGGEST", "```", "more"]

    # An empty suggestion keeps its marker as plain text — with no block
    # produced, the reply takes the plain send path entirely (same as
    # a lone empty DETAILS:).
    assert parse_rich_segments("SUGGEST: x\nEND SUGGEST\nkeep") is None


def test_parse_rich_segments_edge_cases() -> None:
    # Markers inside a code fence are literal text, not live markers.
    assert parse_rich_segments("```\nTABLE:\n| A |\nEND TABLE\n```") is None

    # A mismatched closer stays content; only END DETAILS ends details.
    segments = parse_rich_segments(
        "DETAILS: Notes\nfirst\nEND TABLE\nsecond\nEND DETAILS"
    )
    assert segments is not None
    detail = segments[0]["blocks"][0]
    assert [b["text"] for b in detail["blocks"]] == [
        "first",
        "END TABLE",
        "second",
    ]

    # A terminator quoted inside a body fence stays content too.
    segments = parse_rich_segments(
        "DETAILS: x\n```\nEND DETAILS\n```\nmore\nEND DETAILS"
    )
    assert segments is not None
    assert [
        b["text"] for b in segments[0]["blocks"][0]["blocks"]
    ] == ["```", "END DETAILS", "```", "more"]

    # Blank lines before END TABLE still consume the terminator.
    segments = parse_rich_segments("TABLE:\n| A |\n| 1 |\n\nEND TABLE\ntail")
    assert segments is not None
    assert segments[1] == {"markdown": "tail"}

    # An empty details section keeps its marker + summary as plain text.
    assert parse_rich_segments(
        "DETAILS: Summary\nEND DETAILS\nTABLE:\n| A |\n| 1 |"
    ) == [
        {"markdown": "DETAILS: Summary"},
        {
            "blocks": [
                {
                    "type": "table",
                    "is_compact": True,
                    "is_striped": True,
                    "cells": [
                        [{"text": "A", "is_header": True}],
                        [{"text": "1", "is_header": False}],
                    ],
                }
            ],
            "fallback": "| A |\n| 1 |",
        },
    ]


@pytest.mark.asyncio
async def test_watcher_delivers_table_marker_as_blocks(tmp_path: Path) -> None:
    reply = "Intro line\nTABLE:\n| A | B |\n| - | - |\n| 1 | 2 |\nEND TABLE\nTail line"

    class FakeDevin:
        v3_enabled = False

        def __init__(self) -> None:
            self.calls = 0

        async def get_session(
            self,
            _: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            self.calls += 1
            messages = (
                [DevinMessage("devin_message", "event-1", reply, None)]
                if self.calls == 2
                else []
            )
            status = "working" if self.calls == 1 else "blocked"
            return SessionState(status, "title", None, messages)

        async def download_attachment(self, _url: str) -> tuple[bytes, str] | None:
            return None

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    telegram.rich_enabled = True
    config = settings(
        tmp_path,
        devin_poll_seconds=1,
        devin_watch_timeout_seconds=20,
        devin_settle_seconds=30,
    )
    await SessionWatcher(
        conversation,
        store,
        FakeDevin(),
        telegram,  # type: ignore[arg-type]
        config,
        trigger_message_id=7,
    ).run()
    texts = [item.get("blocks") or item["text"] for item in telegram.sent]
    assert texts[0] == "Intro line"
    assert texts[1][0]["type"] == "table"
    assert texts[1][0]["cells"][1] == [
        {"text": "1", "is_header": False},
        {"text": "2", "is_header": False},
    ]
    assert texts[2] == "Tail line"
    assert telegram.sent[-1]["text"] == "💬 Waiting for your reply"

    # Without rich support the same reply falls back to plain markdown rows.
    telegram2 = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        FakeDevin(),
        telegram2,  # type: ignore[arg-type]
        config,
        trigger_message_id=7,
    ).run()
    assert telegram2.sent[1]["text"] == "| A | B |\n| - | - |\n| 1 | 2 |"


@pytest.mark.asyncio
async def test_watcher_delivers_suggest_card_with_options(tmp_path: Path) -> None:
    reply = (
        "SUGGEST: knowledge — bridge quirks\nwhy it helps\nEND SUGGEST\n"
        "OPTIONS: Save it | Skip"
    )

    class FakeDevin:
        v3_enabled = False

        def __init__(self) -> None:
            self.calls = 0

        async def get_session(
            self,
            _: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            self.calls += 1
            messages = (
                [DevinMessage("devin_message", "event-1", reply, None)]
                if self.calls == 2
                else []
            )
            status = "working" if self.calls == 1 else "blocked"
            return SessionState(status, "title", None, messages)

        async def download_attachment(self, _url: str) -> tuple[bytes, str] | None:
            return None

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    telegram.rich_enabled = True
    config = settings(
        tmp_path,
        devin_poll_seconds=1,
        devin_watch_timeout_seconds=20,
        devin_settle_seconds=30,
    )
    await SessionWatcher(
        conversation,
        store,
        FakeDevin(),
        telegram,  # type: ignore[arg-type]
        config,
        trigger_message_id=7,
    ).run()
    card = telegram.sent[0]
    assert card["blocks"][0]["type"] == "details"
    assert card["blocks"][0]["summary"] == "💡 knowledge — bridge quirks"
    keyboard = card["reply_markup"]["inline_keyboard"]  # type: ignore[index]
    assert [row[0]["text"] for row in keyboard] == ["Save it", "Skip"]

    # Without rich support the card degrades to its 💡-labeled fallback text.
    telegram2 = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        FakeDevin(),
        telegram2,  # type: ignore[arg-type]
        config,
        trigger_message_id=7,
    ).run()
    assert telegram2.sent[0]["text"] == (
        "💡 knowledge — bridge quirks\nwhy it helps"
    )


def test_extract_controls() -> None:
    body, controls = extract_controls(
        "Report\nREACT: 👀\nURGENT:\nPIN:\nPOLL: pick? | a | b | c\nlast"
    )
    assert body == "Report\nlast"
    assert controls == {
        "react": "👀",
        "urgent": True,
        "pin": True,
        "poll": ["pick?", "a", "b", "c"],
    }

    body, controls = extract_controls("PROGRESS:\nSILENT:")
    assert body == ""
    assert controls == {"progress": True, "silent": True}

    # Malformed markers stay ordinary text.
    body, controls = extract_controls("REACT:\nPOLL: only | two\nURGENT: nope")
    assert "REACT:" in body and "POLL:" in body and "URGENT: nope" in body
    assert controls == {}

    # Marker-looking lines inside code fences or DETAILS: bodies are literal.
    body, controls = extract_controls(
        "```\nPIN:\n```\nDETAILS: x\nURGENT:\nEND DETAILS\ndone"
    )
    assert controls == {}
    assert "PIN:" in body and "URGENT:" in body

    # Same inside a SUGGEST: body — a quoted marker must not trigger.
    body, controls = extract_controls(
        "SUGGEST: skill — marker docs\nPIN:\nEND SUGGEST\ndone"
    )
    assert controls == {}
    assert "PIN:" in body

    # A mismatched terminator inside a section stays literal — only the
    # section's own END closes it, so later "controls" remain inert.
    body, controls = extract_controls(
        "SUGGEST: x\nEND DETAILS\nPIN:\nEND SUGGEST\ndone"
    )
    assert controls == {}
    assert "PIN:" in body
    body, controls = extract_controls(
        "DETAILS: x\nEND SUGGEST\nURGENT:\nEND DETAILS\ndone"
    )
    assert controls == {}
    assert "URGENT:" in body

    # Polls outside Telegram's limits stay text instead of silently failing.
    body, controls = extract_controls("POLL: " + "q" * 301 + " | a | b")
    assert controls == {} and "POLL:" in body
    body, controls = extract_controls(
        "POLL: q | " + " | ".join(f"o{i}" for i in range(11))
    )
    assert controls == {} and "POLL:" in body


@pytest.mark.asyncio
async def test_watcher_delivers_control_markers(tmp_path: Path) -> None:
    reply = "Result\nREACT: 👀\nPIN:\nURGENT:\nPOLL: pick? | a | b"

    class FakeDevin:
        v3_enabled = False

        def __init__(self) -> None:
            self.calls = 0

        async def get_session(
            self,
            _: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            self.calls += 1
            messages = (
                [DevinMessage("devin_message", "event-1", reply, None)]
                if self.calls == 2
                else []
            )
            status = "working" if self.calls == 1 else "blocked"
            return SessionState(status, "title", None, messages)

        async def download_attachment(self, _url: str) -> tuple[bytes, str] | None:
            return None

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    config = settings(
        tmp_path,
        devin_poll_seconds=1,
        devin_watch_timeout_seconds=20,
        devin_settle_seconds=30,
    )
    # silent=True proves URGENT: overrides the computed quiet flag.
    await SessionWatcher(
        conversation,
        store,
        FakeDevin(),
        telegram,  # type: ignore[arg-type]
        config,
        trigger_message_id=7,
        silent=True,
    ).run()
    # REACT: acks the turn — the completion mark still lands on close.
    assert telegram.reactions == ["👀", "👍"]
    assert telegram.reaction_targets == [7, 7]
    assert telegram.sent[0]["text"] == "Result"
    assert telegram.sent[0]["disable_notification"] is False
    assert telegram.pinned == [(222, 1)]
    assert telegram.polls[0]["question"] == "pick?"
    assert telegram.polls[0]["options"] == ["a", "b"]
    assert telegram.polls[0]["disable_notification"] is False


@pytest.mark.asyncio
async def test_watcher_progress_edits_previous_message(tmp_path: Path) -> None:
    replies = [
        DevinMessage("devin_message", "event-1", "step 1\nPROGRESS:", None),
        DevinMessage(
            "devin_message", "event-2", "step 2\nPROGRESS:\nREACT: 🎉", None
        ),
    ]

    class FakeDevin:
        v3_enabled = False

        def __init__(self) -> None:
            self.calls = 0

        async def get_session(
            self,
            _: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            self.calls += 1
            messages = replies if self.calls == 2 else []
            status = "working" if self.calls == 1 else "blocked"
            return SessionState(status, "title", None, messages)

        async def download_attachment(self, _url: str) -> tuple[bytes, str] | None:
            return None

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    config = settings(
        tmp_path,
        devin_poll_seconds=1,
        devin_watch_timeout_seconds=20,
        devin_settle_seconds=30,
    )
    await SessionWatcher(
        conversation,
        store,
        FakeDevin(),
        telegram,  # type: ignore[arg-type]
        config,
        trigger_message_id=7,
    ).run()
    bodies = [item["text"] for item in telegram.sent]
    assert bodies[0] == "step 1"
    assert "step 2" not in bodies  # second PROGRESS: edited instead of sent
    assert telegram.edits == ["step 2"]
    # The edit clears any stale keyboard the replaced message carried.
    assert telegram.edit_kwargs[0]["reply_markup"] == {"inline_keyboard": []}
    # A non-stale later reply can still react to the turn's trigger message;
    # the finish mark lands behind it on close.
    assert telegram.reactions == ["🎉", "👍"]
    assert telegram.reaction_targets == [7, 7]


def test_markdown_v2_spoiler_and_expandable_quote() -> None:
    rendered = markdown_to_telegram_markdown_v2(
        "**>Long part\n>more\n>||\nhide ||secret|| please\n||"
    ).split("\n")
    assert rendered[:3] == ["**>Long part", ">more", ">||"]
    assert "||secret||" in rendered[3]
    assert rendered[4] == "||"


def test_markdown_v2_expandable_quote_closer_line() -> None:
    # Telegram closes the quote with || at the end of the last line, so a
    # standalone '||' line is glued onto the previous content line, and
    # every continuation line carries its own '>' prefix (a bare line
    # would end the quote and turn the || into an unclosed spoiler).
    assert markdown_to_telegram_markdown_v2(
        "**>Tap to expand\nsecond line\n||"
    ) == "**>Tap to expand\n>second line||"
    # Single-line form.
    assert (
        markdown_to_telegram_markdown_v2("**>one liner||")
        == "**>one liner||"
    )
    # A spoiler line inside a quote is content, not the closer.
    assert markdown_to_telegram_markdown_v2(
        "**>q\n||hidden||\nlast||"
    ) == "**>q\n>||hidden||\n>last||"
    # Outside a quote a '||' line stays literal.
    assert markdown_to_telegram_markdown_v2("a\n||") == "a\n||"


def test_preamble_documents_every_marker() -> None:
    # Any capability the bridge supports must be taught to fresh sessions.
    assert "ATTACHMENT:" in LOCAL_SYSTEM_PREAMBLE
    assert "file:///" in LOCAL_SYSTEM_PREAMBLE
    assert LOCAL_SYSTEM_PREAMBLE != SYSTEM_PREAMBLE
    for marker in (
        "OPTIONS:",
        "OPTIONS+:",
        "**>",
        "||spoiler||",
        "DETAILS:",
        "TABLE:",
        "SUGGEST:",
        "REACT:",
        "PIN:",
        "URGENT:",
        "SILENT:",
        "PROGRESS:",
        "POLL:",
        "ALLOW_HOSTS:",
    ):
        assert marker in SYSTEM_PREAMBLE, marker


def test_markdown_v2_expandable_quote_trailing_spoiler() -> None:
    # ||secret|| on the opener line is a spoiler, not the quote closer.
    assert markdown_to_telegram_markdown_v2(
        "**>Title ||secret||\n>more\n||"
    ) == "**>Title ||secret||\n>more||"
    # Same ambiguity on a continuation line.
    assert markdown_to_telegram_markdown_v2(
        "**>q\ntext ||spoiler||\nlast||"
    ) == "**>q\n>text ||spoiler||\n>last||"


def test_has_expandable_quote_ignores_fences_and_inline() -> None:
    assert has_expandable_quote("**>line\nbody||")
    assert not has_expandable_quote("```\n**>example\n```")
    assert not has_expandable_quote("mid **> text")


def test_chunk_reopens_expandable_quote_at_boundary() -> None:
    parts = chunk(
        "**>open\n" + "x" * 200 + "\nlast||",
        limit=120,
    )
    assert len(parts) > 1
    # Every part is a complete quote: opened with **> and closed with ||
    # (the closer injected at split boundaries, real one on the last).
    assert all(part.startswith("**>") for part in parts)
    assert all(
        part.rsplit(" (", 1)[0].rstrip().endswith("||") for part in parts
    )
    assert parts[-1].rsplit(" (", 1)[0].rstrip().endswith("last||")


def test_chunk_splits_long_quote_line_and_stays_inside() -> None:
    # A single continuation line over the limit: each fragment needs the
    # quote marker, the boundary part a synthetic closer, the last part
    # the reopen and the real closer.
    parts = chunk("**>open\n>" + "x" * 200 + "||", limit=120)
    assert len(parts) > 1
    assert parts[0].startswith("**>")
    assert parts[0].rsplit(" (", 1)[0].rstrip().endswith("||")
    for part in parts[1:]:
        lines = part.rsplit(" (", 1)[0].splitlines()
        assert lines[0] == "**>"
        assert all(line.startswith(">") for line in lines[1:])
    assert parts[-1].rsplit(" (", 1)[0].rstrip().endswith("||")


def test_markdown_v2_expandable_quote_preserves_indent() -> None:
    # Indentation inside the quote is content; only the '>' marker and
    # one separator space are stripped.
    assert markdown_to_telegram_markdown_v2(
        "**>Example\n>    if ready:\n>        run()||"
    ) == "**>Example\n>   if ready:\n>       run\\(\\)||"
    # Bare indented continuations keep every leading space too.
    assert markdown_to_telegram_markdown_v2(
        "**>Example\n    indented\nlast||"
    ) == "**>Example\n>    indented\n>last||"


@pytest.mark.asyncio
async def test_send_markdown_expandable_quote_skips_rich() -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    client = TelegramClient(
        "token-placeholder",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(handler),
    )
    # Rich markdown cannot render **> expandable quotes: go straight to
    # sendMessage/MarkdownV2.
    await client.send_markdown(222, "**>expand me\nbody||")
    assert calls == ["/botfake/sendMessage"]


@pytest.mark.asyncio
async def test_react_falls_back_to_thumbs_up_on_invalid_emoji() -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        emoji = json.loads(request.content)["reaction"][0]["emoji"]
        calls.append(emoji)
        if emoji == "\U0001f3ac":
            return httpx.Response(
                400,
                json={
                    "ok": False,
                    "description": "Bad Request: REACTION_INVALID",
                },
            )
        return httpx.Response(200, json={"ok": True, "result": True})

    client = TelegramClient(
        "token-placeholder",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(handler),
    )
    assert await client.react(222, 5, "\U0001f3ac") is True
    assert calls == ["\U0001f3ac", "\U0001f44d"]


@pytest.mark.asyncio
async def test_send_markdown_fenced_quote_stays_rich() -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    client = TelegramClient(
        "token-placeholder",
        base_url="https://telegram.test/botfake",
        transport=httpx.MockTransport(handler),
    )
    await client.send_markdown(222, "example:\n```\n**>fake\n```")
    # A fenced **> is literal text, so the rich path is fine.
    assert calls == ["/botfake/sendRichMessage"]


@pytest.mark.asyncio
async def test_model_settings_submenu_paginates(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.update_chat_settings("222", platform="local")
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    models = [f"m{i:03d}" for i in range(75)]
    runtime.local.models = lambda: _async(models)  # type: ignore[method-assign]
    runtime.local.model_costs = lambda: _async(  # type: ignore[method-assign]
        {
            "m000": "Free",
            "m001": "Med cost",
            "m002": "High cost",
            "m003": "Low cost",
            "m004": "Med cost",
        }
    )
    # m004 is a newer family than m001, so within Med cost it sorts first
    runtime.local.model_rank = lambda: {"m001": 9, "m004": 0}  # type: ignore[method-assign]

    callback = {
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
    }
    await runtime.handle_callback({**callback, "id": "cfg-1", "data": "cfg:model:menu"})
    rows = telegram.markup_edits[-1]["inline_keyboard"]
    callbacks = [b["callback_data"] for row in rows for b in row]
    assert "cfg:model:default" in callbacks
    # untiered models sort first, so the tiered ones move off page one
    assert "cfg:model:m005" in callbacks
    assert "cfg:model:m034" in callbacks
    assert "cfg:model:m000" not in callbacks
    assert "cfg:modelpage:1" in callbacks
    texts = [b["text"] for row in rows for b in row]
    assert "m005" in texts  # unknown tier -> bare slug

    await runtime.handle_callback({**callback, "id": "cfg-2", "data": "cfg:modelpage:2"})
    rows = telegram.markup_edits[-1]["inline_keyboard"]
    callbacks = [b["callback_data"] for row in rows for b in row]
    # the sorted tail holds the tiered models, cheapest first and
    # newer families first within a tier
    tail = [c for c in callbacks if c.startswith("cfg:model:m")]
    assert tail == [
        "cfg:model:m065",
        "cfg:model:m066",
        "cfg:model:m067",
        "cfg:model:m068",
        "cfg:model:m069",
        "cfg:model:m070",
        "cfg:model:m071",
        "cfg:model:m072",
        "cfg:model:m073",
        "cfg:model:m074",
        "cfg:model:m000",
        "cfg:model:m003",
        "cfg:model:m004",
        "cfg:model:m001",
        "cfg:model:m002",
    ]
    texts = [b["text"] for row in rows for b in row]
    assert "🎁 m000" in texts
    assert "🏷️ m003" in texts
    assert "💰 m004" in texts
    assert "💰 m001" in texts
    assert "💎 m002" in texts
    assert "cfg:modelpage:1" in callbacks
    assert "cfg:modelpage:3" not in callbacks
    await runtime.shutdown()


async def _async(value: object) -> object:
    return value


@pytest.mark.asyncio
async def test_unknown_command_forwards_to_local_session(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:s1",
        session_url="local",
        title="t",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    sent: list[tuple[str, str]] = []

    async def fake_send(session_id: str, text: str) -> None:
        sent.append((session_id, text))

    runtime.local.send_message = fake_send  # type: ignore[method-assign]
    start_calls: list[int | None] = []

    async def start_watcher(
        conversation: object, *, trigger_message_id: int | None = None
    ) -> None:
        start_calls.append(trigger_message_id)

    runtime.start_watcher = start_watcher  # type: ignore[method-assign]
    await handle_command(
        runtime, message("/fast skip thinking", message_id=19), "/fast skip thinking"
    )
    assert sent == [("local:s1", "/fast skip thinking")]
    assert telegram.reactions[-1] == "👀"
    assert start_calls == [19]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_unknown_command_stays_unknown_off_local(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="t",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    await handle_command(runtime, message("/bogus"), "/bogus")
    assert "Unknown command" in str(telegram.sent[-1]["text"])
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_think_command_sets_shows_and_resets(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.update_chat_settings("222", platform="local")
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    runtime.local.think_levels = lambda: _async(["medium", "high", "max"])  # type: ignore[method-assign]
    await handle_command(runtime, message("/think max"), "/think max")
    assert store.get_settings("222").thought_level == "max"
    await handle_command(runtime, message("/think"), "/think")
    assert "max" in str(telegram.sent[-1]["text"])
    await handle_command(runtime, message("/think bogus"), "/think bogus")
    assert "Unknown thinking level" in str(telegram.sent[-1]["text"])
    await handle_command(runtime, message("/think default"), "/think default")
    assert store.get_settings("222").thought_level is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_local_operator_can_tune_local_session(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.update_chat_settings("222", platform="local")
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_admin_user_ids="900",
            telegram_local_user_ids="777",
            telegram_allowed_users="111,777,900",
        ),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    runtime.local.modes = lambda: _async(["fast", "bypass"])  # type: ignore[method-assign]
    runtime.local.models = lambda: _async(["m1"])  # type: ignore[method-assign]
    runtime.local.model_costs = lambda: _async({})  # type: ignore[method-assign]
    runtime.local.model_rank = dict  # type: ignore[method-assign]
    runtime.local.think_levels = lambda: _async(["high"])  # type: ignore[method-assign]

    await handle_command(runtime, message("/mode fast", user_id=777), "/mode fast")
    assert store.get_settings("222").devin_mode == "fast"
    await handle_command(runtime, message("/model m1", user_id=777), "/model m1")
    assert store.get_settings("222").local_model == "m1"
    await handle_command(runtime, message("/think high", user_id=777), "/think high")
    assert store.get_settings("222").thought_level == "high"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_think_command_rejects_non_local(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path), Store(":memory:"), _FakeDevin(), telegram
    )  # type: ignore[arg-type]
    await handle_command(runtime, message("/think"), "/think")
    assert "local sessions" in str(telegram.sent[-1]["text"])
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_think_settings_submenu(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.update_chat_settings("222", platform="local")
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    runtime.local.think_levels = lambda: _async(["medium", "high", "max"])  # type: ignore[method-assign]
    callback = {
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
    }
    await runtime.handle_callback({**callback, "id": "t-1", "data": "cfg:think:menu"})
    callbacks = [
        b["callback_data"]
        for row in telegram.markup_edits[-1]["inline_keyboard"]
        for b in row
    ]
    assert "cfg:think:high" in callbacks
    await runtime.handle_callback({**callback, "id": "t-2", "data": "cfg:think:max"})
    assert store.get_settings("222").thought_level == "max"
    await runtime.handle_callback({**callback, "id": "t-3", "data": "cfg:think:default"})
    assert store.get_settings("222").thought_level is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_rate_limit_settings_submenus(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.update_chat_settings("222", platform="local")
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    runtime.local.models = lambda: _async(["swe-2-high", "swe-2-low"])  # type: ignore[method-assign]
    runtime.local.model_costs = lambda: _async({})  # type: ignore[method-assign]
    runtime.local.model_rank = dict  # type: ignore[method-assign]
    callback = {
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
    }
    await runtime.handle_callback({**callback, "id": "r-1", "data": "cfg:rl:menu"})
    callbacks = [
        b["callback_data"]
        for row in telegram.markup_edits[-1]["inline_keyboard"]
        for b in row
    ]
    assert "cfg:rl:fallback" in callbacks
    await runtime.handle_callback({**callback, "id": "r-2", "data": "cfg:rl:fallback"})
    assert store.get_settings("222").rate_limit_policy == "fallback"
    await runtime.handle_callback({**callback, "id": "r-3", "data": "cfg:rlmodel:menu"})
    callbacks = [
        b["callback_data"]
        for row in telegram.markup_edits[-1]["inline_keyboard"]
        for b in row
    ]
    assert "cfg:rlmodel:swe-2-low" in callbacks
    await runtime.handle_callback(
        {**callback, "id": "r-4", "data": "cfg:rlmodel:swe-2-low"}
    )
    assert store.get_settings("222").fallback_model == "swe-2-low"
    await runtime.handle_callback(
        {**callback, "id": "r-5", "data": "cfg:rlmodel:default"}
    )
    assert store.get_settings("222").fallback_model is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_commands_browser_and_run(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:s1",
        session_url="local",
        title="t",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    runtime.local.commands = lambda: _async([  # type: ignore[method-assign]
        {"name": "fast", "description": "Fastest model",
         "category": "Session", "hint": "[prompt]"},
        {"name": "ponytail", "description": "Lazy dev",
         "category": "Skills", "hint": ""},
    ])
    sent: list[tuple[str, str]] = []

    async def fake_send(session_id: str, text: str) -> None:
        sent.append((session_id, text))

    runtime.local.send_message = fake_send  # type: ignore[method-assign]

    async def noop_watcher(
        conversation: object, *, trigger_message_id: int | None = None
    ) -> None:
        return None

    runtime.start_watcher = noop_watcher  # type: ignore[method-assign]
    callback = {
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
    }

    await handle_command(runtime, message("/commands"), "/commands")
    keyboard = telegram.sent[-1]["reply_markup"]["inline_keyboard"]  # type: ignore[index]
    callbacks = [b["callback_data"] for row in keyboard for b in row]
    assert "cmd:c:Session" in callbacks
    assert "cmd:c:Skills" in callbacks

    await runtime.handle_callback({**callback, "id": "c-1", "data": "cmd:c:Session"})
    keyboard = telegram.markup_edits[-1]["inline_keyboard"]
    callbacks = [b["callback_data"] for row in keyboard for b in row]
    assert "cmd:r:fast" in callbacks

    await runtime.handle_callback({**callback, "id": "c-2", "data": "cmd:r:fast"})
    assert sent == [("local:s1", "/fast")]
    assert telegram.answers[-1] == "Sent /fast"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_commands_run_requires_local_operator(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:s1",
        session_url="local",
        title="t",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_admin_user_ids="900",
            telegram_local_user_ids="777",
            telegram_allowed_users="111,777,900",
        ),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    sent: list[tuple[str, str]] = []

    async def fake_send(session_id: str, text: str) -> None:
        sent.append((session_id, text))

    runtime.local.send_message = fake_send  # type: ignore[method-assign]
    runtime.start_watcher = lambda *a, **k: _async(None)  # type: ignore[method-assign]
    callback = {
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
        "data": "cmd:r:fast",
    }

    await runtime.handle_callback({
        **callback,
        "id": "cmd-denied",
        "from": {"id": 111, "is_bot": False},
    })
    assert not sent
    assert "local operators only" in telegram.answers[-1].lower()

    await runtime.handle_callback({
        **callback,
        "id": "cmd-local-operator",
        "from": {"id": 777, "is_bot": False},
    })
    assert sent == [("local:s1", "/fast")]
    assert telegram.answers[-1] == "Sent /fast"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_commands_run_needs_local_session(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path), Store(":memory:"), _FakeDevin(), telegram
    )  # type: ignore[arg-type]
    callback = {
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
    }
    await runtime.handle_callback({**callback, "id": "c-1", "data": "cmd:r:fast"})
    assert telegram.answers[-1] == "Needs a running local session"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_namespaced_skill_forwards_to_local_session(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:s1",
        session_url="local",
        title="t",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_admin_user_ids="900",
            telegram_local_user_ids="777",
            telegram_allowed_users="111,777,900",
        ),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    sent: list[tuple[str, str]] = []

    async def fake_send(session_id: str, text: str) -> None:
        sent.append((session_id, text))

    runtime.local.send_message = fake_send  # type: ignore[method-assign]
    await handle_command(
        runtime,
        message("/ponytail:ponytail-review", user_id=777),
        "/ponytail:ponytail-review",
    )
    assert sent == [("local:s1", "/ponytail:ponytail-review")]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_goal_command_creates_session_on_local_chat(tmp_path: Path) -> None:
    # /goal on a local-platform chat with no session starts one: the
    # preamble goes first as a hidden turn, then the command runs
    store = Store(":memory:")
    store.update_chat_settings("222", platform="local")
    telegram = _FakeTelegram()
    runtime = Bridge(  # type: ignore[arg-type]
        settings(tmp_path, gh_watch_bin=sys.executable),
        store,
        _FakeDevin(),
        telegram,
    )
    sent: list[tuple[str, str]] = []
    created: list[dict[str, object]] = []

    async def fake_send(session_id: str, text: str) -> None:
        sent.append((session_id, text))

    runtime.local.send_message = fake_send  # type: ignore[method-assign]
    await runtime.startup()

    async def fake_create(
        message_obj: object, prompt: str, title: object, **kw: object
    ) -> object:
        created.append({"prompt": prompt, **kw})
        store.save_conversation(
            conv_key="222",
            chat_id=222,
            thread_id=None,
            session_id="local:new1",
            session_url="local",
            title="t",
        )
        return store.get_conversation("222")

    runtime.create_session_for_message = fake_create  # type: ignore[method-assign]

    async def noop_watcher(
        conversation: object, *, trigger_message_id: int | None = None
    ) -> None:
        return None

    runtime.start_watcher = noop_watcher  # type: ignore[method-assign]
    await handle_command(runtime, message("/goal ship it"), "/goal ship it")
    assert created[0]["prompt"] == LOCAL_SYSTEM_PREAMBLE
    assert created[0]["suppress_prompt"] is True
    assert sent == [("local:new1", "/goal ship it")]
    assert telegram.reactions[-1] == "👀"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_goal_preamble_follows_running_gh_watcher(tmp_path: Path) -> None:
    # installing gh after startup must not make a new prompt promise wakeups
    # from a watcher task that was never launched
    store = Store(":memory:")
    store.update_chat_settings("222", platform="local")
    telegram = _FakeTelegram()
    runtime = Bridge(  # type: ignore[arg-type]
        settings(tmp_path), store, _FakeDevin(), telegram
    )
    await runtime.startup()
    runtime.settings.gh_watch_bin = sys.executable
    created: list[dict[str, object]] = []

    async def fake_send(session_id: str, text: str) -> None:
        return None

    runtime.local.send_message = fake_send  # type: ignore[method-assign]

    async def fake_create(
        message_obj: object, prompt: str, title: object, **kw: object
    ) -> object:
        created.append({"prompt": prompt, **kw})
        store.save_conversation(
            conv_key="222",
            chat_id=222,
            thread_id=None,
            session_id="local:new1",
            session_url="local",
            title="t",
        )
        return store.get_conversation("222")

    async def noop_watcher(
        conversation: object, *, trigger_message_id: int | None = None
    ) -> None:
        return None

    runtime.create_session_for_message = fake_create  # type: ignore[method-assign]
    runtime.start_watcher = noop_watcher  # type: ignore[method-assign]
    await handle_command(runtime, message("/goal ship it"), "/goal ship it")

    assert "[github-watch]" not in str(created[0]["prompt"])
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_racing_goal_commands_create_one_local_session(
    tmp_path: Path,
) -> None:
    # two unknown-command updates landing together used to both see no
    # conversation and spawn one ACP process each — the dispatch lock
    # serializes the create, so the second forwards into the first
    store = Store(":memory:")
    store.update_chat_settings("222", platform="local")
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    sent: list[tuple[str, str]] = []
    created: list[str] = []

    async def fake_send(session_id: str, text: str) -> None:
        sent.append((session_id, text))

    runtime.local.send_message = fake_send  # type: ignore[method-assign]

    async def fake_create(
        message_obj: object, prompt: str, title: object, **kw: object
    ) -> object:
        created.append(str(prompt))
        # widen the race window — without the lock both forwards land here
        await asyncio.sleep(0.05)
        store.save_conversation(
            conv_key="222",
            chat_id=222,
            thread_id=None,
            session_id="local:new1",
            session_url="local",
            title="t",
        )
        return store.get_conversation("222")

    runtime.create_session_for_message = fake_create  # type: ignore[method-assign]

    async def noop_watcher(
        conversation: object, *, trigger_message_id: int | None = None
    ) -> None:
        return None

    runtime.start_watcher = noop_watcher  # type: ignore[method-assign]
    await asyncio.gather(
        runtime.handle_message(message("/goal one", message_id=1)),
        runtime.handle_message(message("/goal two", message_id=2)),
    )
    assert len(created) == 1
    assert sorted(t for _, t in sent) == ["/goal one", "/goal two"]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_busy_local_turn_queues_text_but_steers_commands(
    tmp_path: Path,
) -> None:
    # ordinary text on a busy local session queues like cloud (users
    # reported mid-turn messages landing as unintended steers); slash
    # commands still go straight through — queueing them would lock
    # /goal pause|resume|clear out for the whole run
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:s1",
        session_url="local",
        title="t",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path, telegram_queue_while_busy=True),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    conversation = store.get_conversation("222")
    assert conversation is not None
    watcher = SessionWatcher(
        conversation,
        store,
        _FakeDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
    )
    watcher.last_status = "working"
    runtime.active_watchers["local:s1"] = watcher
    task = asyncio.create_task(asyncio.sleep(10))
    runtime.watchers["local:s1"] = task
    sent: list[str] = []

    async def fake_send(session_id: str, text: str) -> None:
        sent.append(text)

    runtime.local.send_message = fake_send  # type: ignore[method-assign]

    async def fake_get(*_: object, **__: object) -> SessionState:
        # keep the fake conversation alive — an "expired" state would
        # route the turn through session creation instead of send
        return SessionState("working", "t", None, [])

    runtime.local.get_session = fake_get  # type: ignore[method-assign]
    await runtime._queue_turn(message("/goal pause", message_id=9), "/goal pause", None)
    for _ in range(50):
        if sent:
            break
        await asyncio.sleep(0.05)
    # a slash command reaches the CLI mid-turn — queueing it would
    # strand /goal controls behind the run they are meant to stop
    assert runtime.queued_count("222") == 0
    assert sent == ["/goal pause"]
    await runtime._queue_turn(message("queue me", message_id=10), "queue me", None)
    for _ in range(50):
        if runtime.queued_count("222"):
            break
        await asyncio.sleep(0.05)
    assert runtime.queued_count("222") == 1
    assert sent == ["/goal pause"]
    assert any(
        emoji == "🤔" and mid == 10
        for emoji, mid in zip(
            telegram.reactions, telegram.reaction_targets, strict=False
        )
    )
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_slash_command_stays_unknown_off_local_chat(tmp_path: Path) -> None:
    # no conversation + cloud platform — no session is created
    store = Store(":memory:")
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    await handle_command(runtime, message("/goal ship it"), "/goal ship it")
    assert "Unknown command" in str(telegram.sent[-1]["text"])
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_passthrough_respects_rate_limit(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:s1",
        session_url="local",
        title="t",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path, telegram_rate_limit_per_minute=1),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    sent: list[tuple[str, str]] = []

    async def fake_send(session_id: str, text: str) -> None:
        sent.append((session_id, text))

    runtime.local.send_message = fake_send  # type: ignore[method-assign]

    async def noop_watcher(
        conversation: object, *, trigger_message_id: int | None = None
    ) -> None:
        return None

    runtime.start_watcher = noop_watcher  # type: ignore[method-assign]
    await handle_command(runtime, message("/compact"), "/compact")
    await handle_command(runtime, message("/context"), "/context")
    assert sent == [("local:s1", "/compact")]
    assert "Slow down" in str(telegram.sent[-1]["text"])
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_private_chat_menu_hides_local_and_admin_commands(
    tmp_path: Path,
) -> None:
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), Store(":memory:"), _FakeDevin(), telegram)  # type: ignore[arg-type]
    await runtime.handle_message(message("hi"))
    chat_scoped = [
        (cmds, scope)
        for cmds, scope in telegram.command_sets
        if scope and scope.get("type") == "chat"
    ]
    assert len(chat_scoped) == 1
    names = {c["command"] for c in chat_scoped[0][0]}
    assert {"model", "think", "commands"}.isdisjoint(names)
    assert {"update", "users", "revoke", "sethome"}.isdisjoint(names)
    assert "status" in names
    # pushed once per chat per process
    await runtime.handle_message(message("hi again"))
    assert len(chat_scoped) == 1
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_platform_local_adds_local_commands_to_chat_menu(
    tmp_path: Path,
) -> None:
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), Store(":memory:"), _FakeDevin(), telegram)  # type: ignore[arg-type]
    runtime.devin.platforms = lambda: _async(["azure"])  # type: ignore[method-assign]
    await handle_command(runtime, message("/platform local"), "/platform local")
    chat_scoped = [
        cmds
        for cmds, scope in telegram.command_sets
        if scope and scope.get("type") == "chat"
    ]
    names = {c["command"] for c in chat_scoped[-1]}
    assert {"model", "think", "commands"} <= names
    await handle_command(
        runtime, message("/platform default"), "/platform default"
    )
    chat_scoped = [
        cmds
        for cmds, scope in telegram.command_sets
        if scope and scope.get("type") == "chat"
    ]
    names = {c["command"] for c in chat_scoped[-1]}
    assert {"model", "think", "commands"}.isdisjoint(names)
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_failed_menu_push_retries_on_next_message(
    tmp_path: Path,
) -> None:
    telegram = _FakeTelegram()
    telegram.command_error = RuntimeError("telegram 429")
    runtime = Bridge(settings(tmp_path), Store(":memory:"), _FakeDevin(), telegram)  # type: ignore[arg-type]
    await runtime.handle_message(message("hi"))
    assert not telegram.command_sets
    telegram.command_error = None
    await runtime.handle_message(message("hi again"))
    chat_scoped = [
        scope
        for _, scope in telegram.command_sets
        if scope and scope.get("type") == "chat"
    ]
    assert len(chat_scoped) == 1
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_admin_chat_menu_includes_admin_commands(
    tmp_path: Path,
) -> None:
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path, telegram_admin_user_ids="222"),
        Store(":memory:"),
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    await runtime.handle_message(message("hi"))
    chat_scoped = [
        (cmds, scope)
        for cmds, scope in telegram.command_sets
        if scope and scope.get("type") == "chat"
    ]
    names = {c["command"] for c in chat_scoped[0][0]}
    assert {"update", "users", "revoke", "sethome"} <= names
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_redeliver_backlog_recovers_undelivered_events(
    tmp_path: Path,
) -> None:
    # a local session can hold emitted events no watcher ever delivered
    # (watcher exited mid-turn); the janitor sweep restarts delivery
    from types import SimpleNamespace

    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), Store(":memory:"), _FakeDevin(), telegram)  # type: ignore[arg-type]
    runtime.store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:x",
        session_url="",
        title="t",
        last_event_id="100",
    )
    runtime.local.sessions["local:x"] = SimpleNamespace(  # type: ignore[assignment]
        dead=False,
        running=False,
        title="",
        activity="",
        config={},
        events=[DevinMessage("devin_message", "200", "missed reply", None)],
        flusher=None,
        tail=None,
        turns=0,
        replaying=False,
        suppressed_inflight=0,
        acp_id="x",
        proc=SimpleNamespace(
            terminate=lambda: None,
            wait=lambda: asyncio.sleep(0),
            kill=lambda: None,
        ),
    )
    await runtime._redeliver_backlog()
    for _ in range(50):
        if any("missed reply" in str(s.get("text")) for s in telegram.sent):
            break
        await asyncio.sleep(0.05)
    assert any("missed reply" in str(s.get("text")) for s in telegram.sent)
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_redeliver_backlog_recovers_before_first_reply(
    tmp_path: Path,
) -> None:
    # last_event_id is NULL until the first delivered reply — a watcher
    # that exits before it must not strand that reply forever
    from types import SimpleNamespace

    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), Store(":memory:"), _FakeDevin(), telegram)  # type: ignore[arg-type]
    runtime.store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:y",
        session_url="",
        title="t",
    )
    runtime.local.sessions["local:y"] = SimpleNamespace(  # type: ignore[assignment]
        dead=False,
        running=False,
        title="",
        activity="",
        config={},
        events=[DevinMessage("devin_message", "200", "first reply", None)],
        flusher=None,
        tail=None,
        turns=0,
        replaying=False,
        suppressed_inflight=0,
        acp_id="y",
        proc=SimpleNamespace(
            terminate=lambda: None,
            wait=lambda: asyncio.sleep(0),
            kill=lambda: None,
        ),
    )
    await runtime._redeliver_backlog()
    for _ in range(50):
        if any("first reply" in str(s.get("text")) for s in telegram.sent):
            break
        await asyncio.sleep(0.05)
    assert any("first reply" in str(s.get("text")) for s in telegram.sent)
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_local_emit_hook_restarts_delivery(
    tmp_path: Path,
) -> None:
    # a live local turn keeps emitting after its watcher exits — the emit
    # hook restarts delivery on the next event, not the janitor's schedule
    from types import SimpleNamespace

    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), Store(":memory:"), _FakeDevin(), telegram)  # type: ignore[arg-type]
    runtime.store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:y",
        session_url="",
        title="t",
        last_user_message_id=42,
    )
    sess = SimpleNamespace(  # type: ignore[assignment]
        dead=False,
        running=False,
        title="",
        activity="",
        config={},
        events=[],
        next_event=0,
        event_base=0,
        flusher=None,
        tail=None,
        turns=0,
        replaying=False,
        suppressed_inflight=0,
        acp_id="y",
        proc=SimpleNamespace(
            terminate=lambda: None,
            wait=lambda: asyncio.sleep(0),
            kill=lambda: None,
        ),
    )
    runtime.local.sessions["local:y"] = sess
    runtime.local._emit(sess, "mid-turn reply")
    for _ in range(50):
        if any("mid-turn reply" in str(s.get("text")) for s in telegram.sent):
            break
        await asyncio.sleep(0.05)
    delivered = [
        s for s in telegram.sent if "mid-turn reply" in str(s.get("text"))
    ]
    assert delivered and delivered[0].get("reply_to_message_id") == 42
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_redeliver_backlog_probes_cloud_conversations(
    tmp_path: Path,
) -> None:
    # cloud conversations have no in-memory event list — the sweep probes
    # get_session(since_event_id) and restarts delivery when the remote
    # history has moved past the persisted cursor
    class _DevinWithBacklog(_FakeDevin):
        async def get_session(
            self,
            _session_id: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            if since_event_id != "e2":
                return SessionState(
                    "finished",
                    "t",
                    None,
                    [DevinMessage("devin_message", "e2", "cloud backlog", None)],
                )
            return SessionState("finished", "t", None, [])

    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path), Store(":memory:"), _DevinWithBacklog(), telegram  # type: ignore[arg-type]
    )
    runtime.store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s9",
        session_url="https://devin.test/s9",
        title="t",
        last_event_id="e1",
    )
    await runtime._redeliver_backlog()
    for _ in range(50):
        if any("cloud backlog" in str(s.get("text")) for s in telegram.sent):
            break
        await asyncio.sleep(0.05)
    assert any("cloud backlog" in str(s.get("text")) for s in telegram.sent)
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_redeliver_backlog_skips_unchanged_cloud_sessions(
    tmp_path: Path,
) -> None:
    # once a cloud session's updated_at is recorded, later sweeps only
    # re-fetch its metadata — an unchanged session can't have new
    # devin_messages, so the messages pages are skipped
    class _IdleDevin(_FakeDevin):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[bool, str | None]] = []

        async def get_session(
            self,
            _session_id: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            self.calls.append((fetch_messages, since_event_id))
            return SessionState(
                "finished", "t", None, [], updated_at="2026-01-01T00:00:00Z"
            )

    devin = _IdleDevin()
    runtime = Bridge(
        settings(tmp_path),
        Store(":memory:"),
        devin,  # type: ignore[arg-type]
        _FakeTelegram(),
    )
    runtime.store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s9",
        session_url="https://devin.test/s9",
        title="t",
        last_event_id="e1",
    )
    await runtime._redeliver_backlog()
    assert devin.calls == [(False, "e1"), (True, "e1")]
    devin.calls.clear()
    await runtime._redeliver_backlog()
    assert devin.calls == [(False, "e1")]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_redeliver_backlog_reprobes_undelivered_cloud_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a detected reply whose recovery watcher dies without advancing the
    # persisted cursor must be re-probed on the next sweep — stamping the
    # session before delivery would strand it until the next update
    class _BacklogDevin(_FakeDevin):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[bool, str | None]] = []

        async def get_session(
            self,
            _session_id: str,
            since_event_id: str | None = None,
            fetch_messages: bool = True,
        ) -> SessionState:
            self.calls.append((fetch_messages, since_event_id))
            return SessionState(
                "finished",
                "t",
                None,
                # v3-shaped: the metadata-only probe carries no messages,
                # so the sweep must issue the second call to see the reply
                (
                    [DevinMessage("devin_message", "e2", "lost reply", None)]
                    if fetch_messages
                    else []
                ),
                updated_at="2026-01-01T00:00:00Z",
            )

    devin = _BacklogDevin()
    runtime = Bridge(
        settings(tmp_path),
        Store(":memory:"),
        devin,  # type: ignore[arg-type]
        _FakeTelegram(),
    )
    runtime.store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s9",
        session_url="https://devin.test/s9",
        title="t",
        last_event_id="e1",
    )
    starts: list[object] = []

    async def _failing_watcher(conv: object, **_kwargs: object) -> None:
        # watcher dies without delivering: the cursor never moves
        starts.append(conv)

    monkeypatch.setattr(runtime, "start_watcher", _failing_watcher)
    await runtime._redeliver_backlog()
    await runtime._redeliver_backlog()
    assert len(starts) == 2
    # no stamp recorded while the reply is undelivered: the second sweep
    # re-fetches messages instead of stopping at the metadata probe
    assert devin.calls == [
        (False, "e1"),
        (True, "e1"),
        (False, "e1"),
        (True, "e1"),
    ]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_pending_updates_replayed_after_restart(tmp_path: Path) -> None:
    # an update persisted but not yet dispatched at shutdown is re-queued
    # on startup — the in-memory queue no longer drops accepted updates
    store = Store(str(tmp_path / "bridge.sqlite3"))
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    await runtime.handle_update({"update_id": 7, "message": message("live")})
    assert [u.get("update_id") for u in store.list_pending_updates()] == [7]
    for _ in range(50):
        if not store.list_pending_updates():
            break
        await asyncio.sleep(0.05)
    # dispatched updates drop their pending row — no double delivery
    assert not store.list_pending_updates()

    # crash between persist and dispatch: the row survives for startup
    update = {"update_id": 8, "message": message("survived restart", chat_id=333)}
    store.mark_update_seen(8, json.dumps(update))
    await runtime.shutdown()

    runtime2 = Bridge(
        settings(tmp_path),
        Store(str(tmp_path / "bridge.sqlite3")),
        devin,
        telegram,  # type: ignore[arg-type]
    )
    await runtime2.startup()
    for _ in range(50):
        if any("survived restart" in p for p in devin.created):
            break
        await asyncio.sleep(0.05)
    assert any("survived restart" in p for p in devin.created)
    assert not runtime2.store.list_pending_updates()
    await runtime2.shutdown()

@pytest.mark.asyncio
async def test_pending_update_survives_debounce_staging(tmp_path: Path) -> None:
    # a dispatched update still staged in pending_turns keeps its durable
    # row — deleting it at dispatch loses it if the process restarts
    store = Store(str(tmp_path / "bridge.sqlite3"))
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(
        settings(tmp_path, telegram_debounce_seconds=60),
        store,
        devin,
        telegram,  # type: ignore[arg-type]
    )
    await runtime.handle_update(
        {"update_id": 9, "message": message("staged", chat_id=444)}
    )
    for _ in range(50):
        if runtime.pending_turns:
            break
        await asyncio.sleep(0.05)
    assert runtime.pending_turns
    # dispatched but not yet delivered: the row survives for replay
    assert [u.get("update_id") for u in store.list_pending_updates()] == [9]

    # abandon the process without a graceful shutdown (no flush)
    for task in runtime.debounce_tasks.values():
        task.cancel()
    for task in runtime._worker_tasks:
        task.cancel()

    runtime2 = Bridge(
        settings(tmp_path, telegram_debounce_seconds=0),
        Store(str(tmp_path / "bridge.sqlite3")),
        devin,
        telegram,  # type: ignore[arg-type]
    )
    await runtime2.startup()
    for _ in range(50):
        if any("staged" in p for p in devin.created):
            break
        await asyncio.sleep(0.05)
    assert any("staged" in p for p in devin.created)
    assert not runtime2.store.list_pending_updates()
    await runtime2.shutdown()


@pytest.mark.asyncio
async def test_edit_to_staged_turn_survives_restart(tmp_path: Path) -> None:
    # an edit applied to a debounce-staged fragment keeps its durable row:
    # replay dispatches original then edit, so Devin gets corrected text
    store = Store(str(tmp_path / "bridge.sqlite3"))
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(
        settings(tmp_path, telegram_debounce_seconds=60),
        store,
        devin,
        telegram,  # type: ignore[arg-type]
    )
    original = message("alpha-msg", chat_id=444, message_id=5)
    await runtime.handle_update({"update_id": 10, "message": original})
    for _ in range(50):
        if runtime.pending_turns.get("444"):
            break
        await asyncio.sleep(0.05)
    edited = {**original, "text": "omega-msg"}
    await runtime.handle_update({"update_id": 11, "edited_message": edited})
    for _ in range(50):
        pending = runtime.pending_turns.get("444", [])
        if pending and pending[0][1] == "omega-msg":
            break
        await asyncio.sleep(0.05)
    # the edit's row rides with the fragment it rewrote
    assert [u.get("update_id") for u in store.list_pending_updates()] == [10, 11]
    for task in (*runtime.debounce_tasks.values(), *runtime._worker_tasks):
        task.cancel()

    runtime2 = Bridge(
        settings(tmp_path, telegram_debounce_seconds=0),
        Store(str(tmp_path / "bridge.sqlite3")),
        devin,
        telegram,  # type: ignore[arg-type]
    )
    await runtime2.startup()
    # replayed turns hold in pending_turns until every row is dispatched,
    # so the edit lands before the original flushes — one corrected turn,
    # no stale original + follow-up correction
    assert any("omega-msg" in p for p in devin.created)
    assert not any("alpha-msg" in p for p in devin.created)
    assert not runtime2.store.list_pending_updates()
    await runtime2.shutdown()


@pytest.mark.asyncio
async def test_replay_drops_already_delivered_turn(tmp_path: Path) -> None:
    # a pending row that outlives its delivery is dropped on replay via
    # the sent_turn marker instead of re-sending the prompt to Devin
    store = Store(str(tmp_path / "bridge.sqlite3"))
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    await runtime.handle_update(
        {"update_id": 20, "message": message("first", chat_id=444, message_id=5)}
    )
    for _ in range(50):
        if devin.created:
            break
        await asyncio.sleep(0.05)
    assert len(devin.created) == 1
    assert not store.list_pending_updates()
    for task in runtime._worker_tasks:
        task.cancel()

    # same message redelivered under a new update_id (or a row that
    # survived past delivery): replay must not send it again
    update = {
        "update_id": 21,
        "message": message("first", chat_id=444, message_id=5),
    }
    store.mark_update_seen(21, json.dumps(update))
    runtime2 = Bridge(
        settings(tmp_path),
        Store(str(tmp_path / "bridge.sqlite3")),
        devin,
        telegram,  # type: ignore[arg-type]
    )
    await runtime2.startup()
    assert not runtime2.store.list_pending_updates()
    assert len(devin.created) == 1
    await runtime2.shutdown()


@pytest.mark.asyncio
async def test_live_update_below_sent_marker_still_delivers(
    tmp_path: Path,
) -> None:
    # concurrent workers can hold an older update until a newer turn has
    # already delivered — the sent_turn marker must not drop live updates
    store = Store(str(tmp_path / "bridge.sqlite3"))
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    await runtime.handle_update(
        {"update_id": 30, "message": message("newer", chat_id=444, message_id=9)}
    )
    for _ in range(50):
        if devin.created:
            break
        await asyncio.sleep(0.05)
    assert store.get_setting("sent_turn:444") == "9"

    # delayed older update arriving after the marker advanced still sends
    await runtime.handle_update(
        {"update_id": 31, "message": message("older", chat_id=444, message_id=8)}
    )
    for _ in range(50):
        if any(text == "older" for _, text in devin.sent):
            break
        await asyncio.sleep(0.05)
    assert any(text == "older" for _, text in devin.sent)
    assert not store.list_pending_updates()
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_status_message_repins_after_deliveries(
    tmp_path: Path,
) -> None:
    # "⏳ Working…" re-posts after delivered replies so progress stays the
    # last message instead of scrolling out of view
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="t",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    now = [0.0]
    watcher = SessionWatcher(
        conversation,
        store,
        _FakeDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        drafts_enabled=False,
        status_after_seconds=0,
        clock=lambda: now[0],
    )
    state = SessionState("working", "t", None, [])
    await watcher._refresh_progress(0.0, state)
    first_id = watcher.status_message_id
    assert first_id is not None

    watcher.delivered_count = 2
    await watcher._refresh_progress(0.0, state)
    assert (222, first_id) in telegram.deleted
    assert watcher.status_message_id is not None
    second_id = watcher.status_message_id
    assert second_id != first_id

    # another delivery inside the repin cooldown leaves the status in place
    watcher.delivered_count = 3
    await watcher._refresh_progress(0.0, state)
    assert (222, second_id) not in telegram.deleted
    assert watcher.status_message_id == second_id

    # after the cooldown it re-posts at the bottom again
    now[0] += 11
    await watcher._refresh_progress(0.0, state)
    assert (222, second_id) in telegram.deleted
    assert watcher.status_message_id != second_id


@pytest.mark.asyncio
async def test_failed_repin_delete_is_retried_by_cleanup(
    tmp_path: Path,
) -> None:
    # a rejected repin delete must not orphan the old "Working…" — the id
    # stays tracked so turn cleanup retries it
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="t",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    watcher = SessionWatcher(
        conversation,
        store,
        _FakeDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(tmp_path),
        drafts_enabled=False,
        status_after_seconds=0,
    )
    state = SessionState("working", "t", None, [])
    await watcher._refresh_progress(0.0, state)
    first_id = watcher.status_message_id
    assert first_id is not None

    telegram.delete_error = RuntimeError("rejected")
    watcher.delivered_count = 1
    await watcher._refresh_progress(0.0, state)
    assert first_id in watcher.transient_message_ids
    assert watcher.status_message_id != first_id

    telegram.delete_error = None
    await watcher._cleanup_transients()
    assert (222, first_id) in telegram.deleted


@pytest.mark.asyncio
async def test_local_attachment_saved_on_host(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.update_chat_settings("222", platform="local")
    telegram = _FakeTelegram()
    runtime = Bridge(  # type: ignore[arg-type]
        settings(
            tmp_path,
            devin_local_cwd=str(tmp_path / "lw"),
            gh_watch_bin=sys.executable,
        ),
        store,
        _FakeDevin(),
        telegram,
    )
    created: list[str] = []

    async def fake_create(
        prompt: str, title: str | None, **kwargs: object
    ) -> tuple[str, str]:
        created.append(prompt)
        return "local:s1", "local"

    runtime.local.create_session = fake_create  # type: ignore[method-assign]
    await runtime.startup()
    photo = message("look")
    photo.pop("text")
    photo["photo"] = [{"file_id": "file-1", "width": 1, "height": 1}]
    await runtime.handle_message(photo)
    assert created
    assert created[0].startswith(LOCAL_SYSTEM_PREAMBLE)
    attached = next(
        line for line in created[0].splitlines() if "Attached file:" in line
    )
    path = Path(attached.split("Attached file: ")[1].split(" ")[0])
    assert path.read_bytes() == b"audio"  # _FakeTelegram.download_file
    assert path.parent == tmp_path / "lw" / "attachments"
    assert "saved on the bridge host" in attached
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_local_session_warns_on_ignored_cloud_options(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.update_chat_settings(
        "222", platform="local", acu_limit=5, repos="a/b", tags="t1"
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]

    async def fake_create(
        prompt: str, title: str | None, **kwargs: object
    ) -> tuple[str, str]:
        return "local:s1", "local"

    runtime.local.create_session = fake_create  # type: ignore[method-assign]
    await runtime.handle_message(message("hi"))
    warnings = [
        str(s["text"]) for s in telegram.sent if "ignore cloud options" in str(s["text"])
    ]
    assert warnings and all(
        name in warnings[0] for name in ("repos", "acu", "tags")
    )
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_permission_prompt_buttons_route_answer(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:s1",
        session_url="local",
        title="t",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    answered: list[tuple[str, int | str, str | None]] = []

    def fake_answer(
        session_id: str, req_id: int | str, option_id: str | None
    ) -> str | None:
        answered.append((session_id, req_id, option_id))
        return "Reject"

    runtime.local.answer_permission = fake_answer  # type: ignore[method-assign]
    runtime.start_watcher = lambda *a, **k: _async(None)  # type: ignore[method-assign]
    # ACP request ids can be UUID strings — int() on them used to crash
    # the prompt task and leave the permission request unanswered forever
    msg = {
        "id": "4c05946c-1b32-49c7-878a-235fb99f8d86",
        "params": {
            "toolCall": {"title": "Run rm -rf"},
            "options": [
                {"optionId": "allow", "name": "Allow"},
                {"optionId": "reject", "name": "Reject"},
            ],
        },
    }
    await runtime._send_permission_prompt("local:s1", msg)
    sent = telegram.sent[-1]
    assert "Run rm -rf" in str(sent["text"])
    buttons = [
        button
        for row in sent["reply_markup"]["inline_keyboard"]  # type: ignore[index]
        for button in row
    ]
    assert [b["text"] for b in buttons] == ["Allow", "Reject"]
    await runtime.handle_callback({
        "id": "cb1",
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 1, "chat": {"id": 222, "type": "private"}},
        "data": buttons[1]["callback_data"],
    })
    assert answered == [
        ("local:s1", "4c05946c-1b32-49c7-878a-235fb99f8d86", "reject")
    ]
    assert "Reject" in str(telegram.edits[-1])
    # an already-answered request surfaces as expired
    answered.clear()
    runtime.local.answer_permission = lambda *a: None  # type: ignore[method-assign]
    store.add_choice(
        "cb2", "222", "local:s1", 222, "__cmd:perm:NQ==:allow", 1
    )
    await runtime.handle_callback({
        "id": "cb2",
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 1, "chat": {"id": 222, "type": "private"}},
        "data": "cb2",
    })
    assert "expired" in str(telegram.edits[-1])
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_permission_callback_roundtrips_request_ids(
    tmp_path: Path,
) -> None:
    # digit-only strings, negative ints, and ids containing colons must
    # all survive the choice -> callback -> answer_permission round-trip
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:s1",
        session_url="local",
        title="t",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    answered: list[tuple[str, int | str, str | None]] = []
    runtime.local.answer_permission = (  # type: ignore[method-assign]
        lambda s, r, o: answered.append((s, r, o)) or "Allow"
    )
    for req_id in (123, "123", -5, "a:b:c"):
        await runtime._send_permission_prompt("local:s1", {
            "id": req_id,
            "params": {
                "toolCall": {"title": "x"},
                "options": [{"optionId": "allow", "name": "Allow"}],
            },
        })
        cid = telegram.sent[-1]["reply_markup"]["inline_keyboard"][0][0][  # type: ignore[index]
            "callback_data"
        ]
        await runtime.handle_callback({
            "id": "cb",
            "from": {"id": 111, "is_bot": False},
            "message": {
                "message_id": 1,
                "chat": {"id": 222, "type": "private"},
            },
            "data": cid,
        })
    assert [r for _s, r, _o in answered] == [123, "123", -5, "a:b:c"]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_attachment_uploads_after_local_session_expires(
    tmp_path: Path,
) -> None:
    # expired local conv + platform now cloud -> the file must upload to
    # cloud storage, not be saved as an unreachable host path
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:old",
        session_url="local",
        title="t",
    )
    telegram = _FakeTelegram()
    devin = _FakeDevin()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    runtime._is_finished = lambda _sid: _async(True)  # type: ignore[method-assign]
    created: list[str] = []
    original = devin.create_session

    async def record(*args: object, **kwargs: object) -> tuple[str, str]:
        created.append(str(args[0]))
        return await original(*args, **kwargs)

    devin.create_session = record  # type: ignore[method-assign]
    photo = message("look")
    photo.pop("text")
    photo["photo"] = [{"file_id": "file-1", "width": 1, "height": 1}]
    await runtime.handle_message(photo)
    assert created
    assert "files.test/" in created[0]
    await runtime.shutdown()


def test_delete_choices_preserves_perm_prompts(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.add_choice("a1", "222", "local:s1", 222, "option one", 50)
    store.add_choice("a2", "222", "local:s1", 222, "__cmd:perm:NQ==:allow", 51)
    store.delete_choices("222")
    assert store.get_choice("a1") is None
    assert store.get_choice("a2") is not None
    store.add_choice("b1", "222", "local:s1", 222, "option two", 50)
    store.delete_choices_for_message("222", 51)
    assert store.get_choice("a2") is None
    assert store.get_choice("b1") is not None


@pytest.mark.asyncio
async def test_permission_prompt_unauthorized_tap_preserves_buttons(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:s1",
        session_url="local",
        title="t",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_admin_user_ids="900",
            telegram_local_user_ids="777",
            telegram_allowed_users="111,777,900",
        ),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    answered: list[tuple[str, int, str | None]] = []
    runtime.local.answer_permission = (  # type: ignore[method-assign]
        lambda s, r, o: answered.append((s, r, o)) or "Reject"
    )
    runtime.start_watcher = lambda *a, **k: _async(None)  # type: ignore[method-assign]
    msg = {
        "id": 5,
        "params": {
            "toolCall": {"title": "Run rm -rf"},
            "options": [
                {"optionId": "allow", "name": "Allow"},
                {"optionId": "reject", "name": "Reject"},
            ],
        },
    }
    await runtime._send_permission_prompt("local:s1", msg)
    sent = telegram.sent[-1]
    reject = next(
        b["callback_data"]
        for row in sent["reply_markup"]["inline_keyboard"]  # type: ignore[index]
        for b in row
        if b["text"] == "Reject"
    )

    # an outside tap must not consume the keyboard: the request stays
    # answerable for a local operator
    await runtime.handle_callback({
        "id": "cb-non-admin",
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 1, "chat": {"id": 222, "type": "group"}},
        "data": reject,
    })
    assert not answered
    assert "local operators only" in telegram.answers[-1].lower()
    assert store.get_choice(str(reject)) is not None

    await runtime.handle_callback({
        "id": "cb-local-operator",
        "from": {"id": 777, "is_bot": False},
        "message": {"message_id": 1, "chat": {"id": 222, "type": "group"}},
        "data": reject,
    })
    assert answered == [("local:s1", 5, "reject")]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_platform_local_requires_local_operator(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    store = Store(":memory:")
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_admin_user_ids="900",
            telegram_local_user_ids="777",
            telegram_allowed_users="111,777,900",
        ),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    # command and settings-button paths both refuse users outside the role
    await handle_command(runtime, message("/platform local"), "/platform local")
    assert store.get_settings("222").platform is None
    assert "local operators only" in str(telegram.sent[-1]["text"]).lower()
    await runtime.handle_callback({
        "id": "cfg-p",
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
        "data": "cfg:platform:local",
    })
    assert store.get_settings("222").platform is None
    assert "local operators only" in telegram.answers[-1].lower()

    await handle_command(
        runtime,
        message("/platform local", user_id=777),
        "/platform local",
    )
    assert store.get_settings("222").platform == "local"
    await handle_command(
        runtime,
        message("/platform default", user_id=900),
        "/platform default",
    )
    assert store.get_settings("222").platform is None
    await runtime.handle_callback({
        "id": "cfg-p-local",
        "from": {"id": 777, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
        "data": "cfg:platform:local",
    })
    assert store.get_settings("222").platform == "local"
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_approval_skipping_modes_are_admin_only(tmp_path: Path) -> None:
    telegram = _FakeTelegram()
    store = Store(":memory:")
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_admin_user_ids="900",
            telegram_local_user_ids="777",
            telegram_allowed_users="111,777,900",
        ),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]
    # even a local operator needs full admin for unattended auto-approval
    await handle_command(
        runtime,
        message("/mode bypass", user_id=777),
        "/mode bypass",
    )
    assert store.get_settings("222").devin_mode is None
    assert "admins only" in str(telegram.sent[-1]["text"]).lower()
    await runtime.handle_callback({
        "id": "cfg-m",
        "from": {"id": 777, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
        "data": "cfg:mode:smart",
    })
    assert store.get_settings("222").devin_mode is None
    assert "Admins only" in telegram.answers[-1]
    # prompting modes stay open to everyone
    await handle_command(runtime, message("/mode fast"), "/mode fast")
    assert store.get_settings("222").devin_mode == "fast"
    await runtime.handle_callback({
        "id": "cfg-m2",
        "from": {"id": 900, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
        "data": "cfg:mode:bypass",
    })
    assert store.get_settings("222").devin_mode == "bypass"
    await runtime.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "setting", "expected"),
    [
        ("cfg:mode:fast", "devin_mode", "fast"),
        ("cfg:model:m1", "local_model", "m1"),
        ("cfg:think:high", "thought_level", "high"),
        ("cfg:rl:fallback", "rate_limit_policy", "fallback"),
        ("cfg:rlmodel:m1", "fallback_model", "m1"),
    ],
)
async def test_local_config_callbacks_stay_gated_after_platform_flip(
    tmp_path: Path, data: str, setting: str, expected: str
) -> None:
    # the platform can flip back to cloud while a local session is still live;
    # buttons that write straight into that session keep the host-access gate
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:s1",
        session_url="local",
        title="t",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_admin_user_ids="900",
            telegram_local_user_ids="777",
            telegram_allowed_users="111,777,900",
        ),
        store,
        _FakeDevin(),
        telegram,
    )  # type: ignore[arg-type]

    await runtime.handle_callback({
        "id": "cfg-live-local",
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
        "data": data,
    })

    assert getattr(store.get_settings("222"), setting) is None
    assert "local operators only" in telegram.answers[-1].lower()

    async def noop_live_update(*_args: object) -> None:
        return None

    runtime.local.set_mode = noop_live_update  # type: ignore[method-assign]
    runtime.local.set_model = noop_live_update  # type: ignore[method-assign]
    runtime.local.set_thought_level = noop_live_update  # type: ignore[method-assign]
    await runtime.handle_callback({
        "id": "cfg-live-local-operator",
        "from": {"id": 777, "is_bot": False},
        "message": {"message_id": 44, "chat": {"id": 222, "type": "private"}},
        "data": data,
    })

    assert getattr(store.get_settings("222"), setting) == expected
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_local_session_requires_local_operator(tmp_path: Path) -> None:
    # even when an admin set platform=local, only local operators may create
    # or drive a host session — otherwise any chat member gets host access
    telegram = _FakeTelegram()
    store = Store(":memory:")
    devin = _FakeDevin()
    runtime = Bridge(
        settings(
            tmp_path,
            telegram_admin_user_ids="900",
            telegram_local_user_ids="777",
            telegram_allowed_users="111,777,900",
        ),
        store,
        devin,
        telegram,
    )  # type: ignore[arg-type]
    runtime._is_finished = lambda _sid: _async(False)  # type: ignore[method-assign]
    runtime.start_watcher = lambda *a, **k: _async(None)  # type: ignore[method-assign]
    store.update_settings("222", platform="local")
    created: list[object] = []
    runtime.local.create_session = (  # type: ignore[method-assign]
        lambda *a, **k: created.append(a) or _async(("local:s1", "local"))
    )
    sent: list[tuple[str, str]] = []
    runtime.local.send_message = (  # type: ignore[method-assign]
        lambda s, t: sent.append((s, t)) or _async(None)
    )
    await runtime.handle_user_turn(message("hi"), "hi")
    assert not created
    assert "local operators only" in str(telegram.sent[-1]["text"]).lower()

    await runtime.handle_user_turn(message("hi", user_id=777), "hi")
    assert created
    await runtime.handle_user_turn(message("more"), "more")
    assert not sent
    assert "local operators only" in str(telegram.sent[-1]["text"]).lower()

    # an OPTIONS: button tap drives the session just like a typed turn
    store.add_choice("c1", "222", "local:s1", 222, "yes", 50)
    await runtime.handle_callback({
        "id": "cb-opt",
        "from": {"id": 111, "is_bot": False},
        "message": {
            "message_id": 50,
            "chat": {"id": 222, "type": "private"},
        },
        "data": "c1",
    })
    assert not sent
    assert "local operators only" in telegram.answers[-1].lower()
    await runtime.handle_callback({
        "id": "cb-opt-local",
        "from": {"id": 777, "is_bot": False},
        "message": {
            "message_id": 50,
            "chat": {"id": 222, "type": "private"},
        },
        "data": "c1",
    })
    assert sent == [("local:s1", "yes")]

    await runtime.handle_user_turn(message("more", user_id=777), "more")
    assert sent[-1] == ("local:s1", "more")
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_detach_suspends_local_session(tmp_path: Path) -> None:
    # /new must not leave a detached agent running on the host — its
    # permission prompts would have no conversation to surface in; the
    # process stops but the persisted session stays /resume-able
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:s1",
        session_url="local",
        title="t",
    )
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    killed: list[str] = []
    runtime.local.suspend = (  # type: ignore[method-assign]
        lambda sid: killed.append(sid) or _async(None)
    )
    conv = store.get_conversation("222")
    assert conv is not None
    await runtime.detach_conversation(conv)
    assert killed == ["local:s1"]
    assert store.get_conversation("222") is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_permission_prompt_fails_closed(tmp_path: Path) -> None:
    # no mapped conversation, or a failed prompt delivery -> the request
    # is rejected, never auto-allowed
    telegram = _FakeTelegram()
    store = Store(":memory:")
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    rejected: list[tuple[str, object]] = []
    runtime.local.reject_permission = (  # type: ignore[method-assign]
        lambda s, r: rejected.append((s, r))
    )
    msg = {
        "id": 9,
        "params": {
            "toolCall": {"title": "Run rm -rf"},
            "options": [
                {"optionId": "allow", "name": "Allow"},
                {"optionId": "reject", "name": "Reject"},
            ],
        },
    }
    await runtime._send_permission_prompt("local:detached", msg)
    assert rejected == [("local:detached", 9)]
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="local:s1",
        session_url="local",
        title="t",
    )

    async def boom(*_a: object, **_k: object) -> list[dict[str, object]]:
        raise RuntimeError("blocked")

    runtime.telegram.send_markdown = boom  # type: ignore[method-assign]
    rejected.clear()
    await runtime._send_permission_prompt("local:s1", msg)
    assert rejected == [("local:s1", 9)]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_sessions_merges_cli_session_db(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.add_history(
        conv_key="222",
        session_id="local:tracked",
        session_url="tracked · local CLI (no cloud URL)",
        title="tracked",
    )
    store.update_settings("222", platform="local")
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    runtime.local.list_sessions = lambda: _async(  # type: ignore[method-assign]
        [
            {"sessionId": "tracked", "title": "tracked"},
            {"sessionId": "ghost", "title": "ghost session"},
            {"title": "idless — skipped"},
        ]
    )
    probed: list[str] = []
    runtime.get_session_status = lambda sid: probed.append(sid) or _async("blocked")  # type: ignore[method-assign]
    await handle_command(runtime, message("/sessions"), "/sessions")
    text = str(telegram.sent[-1]["text"])
    assert "ghost session" in text
    # neither dormant local row is probed — probing would resume it into
    # the process pool and evict live sessions
    assert text.count("dormant (local)") == 2 and probed == []
    # a dormant untracked session is listed but not resumable — its owning
    # chat is unknown, so loading it could leak another chat's session
    await handle_command(runtime, message("/resume 2"), "/resume 2")
    assert "isn't tracked" in str(telegram.sent[-1]["text"])
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_recovery_digest_keeps_option_replies_interactive(
    tmp_path: Path,
) -> None:
    class BacklogDevin(_FakeDevin):
        async def get_session(
            self, _: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "blocked",
                "title",
                None,
                [
                    DevinMessage(
                        "devin_message", "e1",
                        "Pick one\nOPTIONS: " + "a " * 40 + "| Skip", None,
                    ),
                    DevinMessage("devin_message", "e2", "Update", None),
                    DevinMessage("devin_message", "e3", "Done", None),
                ],
            )

    now = 0.0

    def clock() -> float:
        return now

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += max(seconds, 1.0)

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222",
        chat_id=222,
        thread_id=None,
        session_id="s1",
        session_url="https://devin.test/s1",
        title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        BacklogDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(
            tmp_path,
            devin_poll_seconds=1,
            devin_watch_timeout_seconds=20,
            devin_settle_seconds=30,
        ),
        clock=clock,
        sleep=sleep,
        resume_from=now,
    ).run()
    texts = [str(item["text"]) for item in telegram.sent]
    digests = [t for t in texts if "While the bridge was restarting" in t]
    # the option reply is delivered normally with its keyboard, not digested
    assert all("Pick one" not in d for d in digests)
    pick = next(t for t in texts if "Pick one" in t)
    assert pick is not None
    assert telegram.sent[[str(i["text"]) for i in telegram.sent].index(pick)].get(
        "reply_markup"
    )


@pytest.mark.asyncio
async def test_replay_interrupted_turns_resends_pending_prompt(
    tmp_path: Path,
) -> None:
    # a turn in flight when the bridge stopped keeps its prompt — the next
    # boot must replay it instead of silently eating the user's question
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:9",
        chat_id=222,
        thread_id=9,
        session_id="local:x",
        session_url="local:x · local CLI",
        title="t",
    )
    store.set_pending_prompt("222:9", "local:x", "answer me")
    store.save_conversation(
        conv_key="222:10",
        chat_id=222,
        thread_id=10,
        session_id="devin-cloud1",
        session_url="https://devin.test/s1",
        title="t",
    )
    store.set_pending_prompt("222:10", "devin-cloud1", "cloud prompt")
    tg = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path), store, _FakeDevin(), tg
    )  # type: ignore[arg-type]
    sent: list[tuple[str, str]] = []

    async def fake_send(session_id: str, message: str) -> None:
        sent.append((session_id, message))

    runtime.local.send_message = fake_send  # type: ignore[method-assign]
    await runtime._replay_interrupted_turns()
    # only local prompts replay — a cloud session's watcher covers its own
    assert sent == [("local:x", "answer me")]

    async def broken_send(session_id: str, message: str) -> None:
        raise RuntimeError("gone")

    store.set_pending_prompt("222:9", "local:x", "answer me")
    runtime.local.send_message = broken_send  # type: ignore[method-assign]
    await runtime._replay_interrupted_turns()
    # a session that can't resume doesn't wedge the replay loop forever
    conv = store.get_conversation("222:9")
    assert conv is not None and conv.pending_prompt is None
    # and the drop is announced — a silent gap reads as a lost reply
    assert any(
        "resend" in m["text"] and m.get("thread_id") == 9
        for m in tg.sent
        if m["chat_id"] == 222
    )


@pytest.mark.asyncio
async def test_replay_interrupted_turns_keeps_prompt_when_shutting_down(
    tmp_path: Path,
) -> None:
    # a restart that lands mid-replay fails send_message through no fault of
    # the session — the prompt must survive for the next boot to retry, with
    # no "resend" notice for a turn that may still be resumable
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:9",
        chat_id=222,
        thread_id=9,
        session_id="local:x",
        session_url="local:x · local CLI",
        title="t",
    )
    store.set_pending_prompt("222:9", "local:x", "answer me")
    tg = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path), store, _FakeDevin(), tg
    )  # type: ignore[arg-type]

    async def reaped_send(session_id: str, message: str) -> None:
        raise RuntimeError("acp process exited")

    runtime.local.send_message = reaped_send  # type: ignore[method-assign]
    runtime.shutting_down = True
    await runtime._replay_interrupted_turns()
    conv = store.get_conversation("222:9")
    assert conv is not None and conv.pending_prompt == "answer me"
    assert not any("resend" in m["text"] for m in tg.sent if m["chat_id"] == 222)


@pytest.mark.asyncio
async def test_replay_interrupted_turns_keeps_prompt_when_notice_fails(
    tmp_path: Path,
) -> None:
    # an undeliverable resend notice must not burn the prompt — the next
    # boot may still be able to replay the turn itself
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:9",
        chat_id=222,
        thread_id=9,
        session_id="local:x",
        session_url="local:x · local CLI",
        title="t",
    )
    store.set_pending_prompt("222:9", "local:x", "answer me")
    tg = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path), store, _FakeDevin(), tg
    )  # type: ignore[arg-type]

    async def broken_send(session_id: str, message: str) -> None:
        raise RuntimeError("gone")

    async def broken_notice(*args: object, **kwargs: object) -> None:
        raise RuntimeError("telegram down")

    runtime.local.send_message = broken_send  # type: ignore[method-assign]
    runtime.telegram.send_message = broken_notice  # type: ignore[method-assign]
    await runtime._replay_interrupted_turns()
    conv = store.get_conversation("222:9")
    assert conv is not None and conv.pending_prompt == "answer me"


def test_bot_token_scrub_redacts_message_and_exception() -> None:
    # the API URL embeds the bot token — an httpx failure logged raw
    # (message or traceback) would leak the credential into the bridge log
    req = httpx.Request(
        "GET",
        "https://api.telegram.org/bot12345:SECRETTOKENXYZ/getUpdates",
    )
    resp = httpx.Response(429, request=req)
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        record = logging.LogRecord(
            "app.polling",
            logging.WARNING,
            __file__,
            80,
            "Telegram polling failed: %s",
            (exc,),
            (type(exc), exc, None),
        )
        assert main_module._BotTokenScrub().filter(record)
        rendered = record.getMessage()
        assert "SECRETTOKENXYZ" not in rendered
        assert "bot0:REDACTED" in rendered
        # traceback text comes from the exception itself — it must be
        # scrubbed too, not just the log line
        assert "SECRETTOKENXYZ" not in str(exc)


def test_bot_token_scrub_walks_exception_chain() -> None:
    # logger.exception wraps the httpx error in __context__ — the
    # traceback renders the chain, so scrubbing only the outer exception
    # still leaks the token
    req = httpx.Request(
        "GET",
        "https://api.telegram.org/bot12345:SECRETTOKENXYZ/getUpdates",
    )
    try:
        try:
            httpx.Response(429, request=req).raise_for_status()
        except httpx.HTTPStatusError:
            raise RuntimeError("polling failed")
    except RuntimeError as outer:
        record = logging.LogRecord(
            "app.polling",
            logging.WARNING,
            __file__,
            80,
            "wrap",
            (),
            (type(outer), outer, None),
        )
        assert main_module._BotTokenScrub().filter(record)
        assert "SECRETTOKENXYZ" not in str(outer.__context__)
        rendered = logging.Formatter().format(record)
        assert "SECRETTOKENXYZ" not in rendered


def test_bot_token_scrub_invalidates_cached_exc_text() -> None:
    # a handler that formats the record first caches exc_text with the
    # raw token — the scrub must force a re-render, not emit the cache
    req = httpx.Request(
        "GET",
        "https://api.telegram.org/bot12345:SECRETTOKENXYZ/getUpdates",
    )
    resp = httpx.Response(429, request=req)
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        record = logging.LogRecord(
            "app.polling",
            logging.WARNING,
            __file__,
            80,
            "poll failed",
            (),
            (type(exc), exc, None),
        )
        first = logging.Formatter().format(record)  # caches exc_text raw
        assert "SECRETTOKENXYZ" in first
        assert main_module._BotTokenScrub().filter(record)
        second = logging.Formatter().format(record)
        assert "SECRETTOKENXYZ" not in second


def test_bot_token_scrub_reaches_uvicorn_handlers() -> None:
    # a startup failure logs through uvicorn's own handlers — records
    # emitted there never touch the root filter
    handler = logging.StreamHandler(io.StringIO())
    uvicorn_error = logging.getLogger("uvicorn.error")
    uvicorn_error.addHandler(handler)
    try:
        main_module._stamp_uvicorn_loggers()
        assert any(
            isinstance(f, main_module._BotTokenScrub) for f in handler.filters
        )
    finally:
        uvicorn_error.removeHandler(handler)


def test_bot_token_scrub_keeps_uvicorn_access_args() -> None:
    # AccessFormatter re-renders the request line by unpacking the args
    # 5-tuple itself — zeroing them made every request line a
    # "not enough values to unpack" logging error
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        0,
        '%s - "%s %s %s" %s',
        (
            "52.87.95.254:0",
            "GET",
            "/bot12345:SECRETTOKENXYZ/x",
            "HTTP/1.1",
            404,
        ),
        None,
    )
    assert main_module._BotTokenScrub().filter(record)
    rendered = AccessFormatter("%(message)s", use_colors=False).format(record)
    assert "52.87.95.254" in rendered
    assert "SECRETTOKENXYZ" not in rendered
    assert "bot0:REDACTED" in rendered


@pytest.mark.asyncio
async def test_telegram_client_errors_never_carry_token() -> None:
    # the boundary scrub means the token can't reach a log, a notice, or
    # a stderr traceback at all — even with no logging filter installed
    def telegram_api(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={}, request=request)

    client = TelegramClient(
        "12345:SECRETTOKENXYZ",
        transport=httpx.MockTransport(telegram_api),
    )
    try:
        await client.send_message(1, "hi")
        raise AssertionError("expected HTTPStatusError")
    except httpx.HTTPStatusError as exc:
        assert "SECRETTOKENXYZ" not in str(exc)
        assert "bot0:REDACTED" in str(exc)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_replay_interrupted_turns_keeps_prompt_on_resume_timeout(
    tmp_path: Path,
) -> None:
    # a session/load timeout means "not yet", not "unresumable" — burning
    # the durable prompt drops a turn the next boot could have replayed,
    # so it must survive (a user resend overwrites the row in the
    # meantime) while the notice still tells the user the turn died
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:9",
        chat_id=222,
        thread_id=9,
        session_id="local:x",
        session_url="local:x · local CLI",
        title="t",
    )
    store.set_pending_prompt("222:9", "local:x", "answer me")
    store.save_conversation(
        conv_key="222:10",
        chat_id=222,
        thread_id=10,
        session_id="local:y",
        session_url="local:y · local CLI",
        title="t",
    )
    store.set_pending_prompt("222:10", "local:y", "answer me too")
    tg = _FakeTelegram()
    runtime = Bridge(
        settings(tmp_path), store, _FakeDevin(), tg
    )  # type: ignore[arg-type]

    async def slow_send(session_id: str, message: str) -> None:
        # a session/load or spawn/handshake deadline propagates unwrapped
        # — the bridge must read either as "not yet"
        raise TimeoutError()

    runtime.local.send_message = slow_send  # type: ignore[method-assign]
    await runtime._replay_interrupted_turns()
    conv = store.get_conversation("222:9")
    assert conv is not None and conv.pending_prompt == "answer me"
    conv = store.get_conversation("222:10")
    assert conv is not None and conv.pending_prompt == "answer me too"
    # both still get the notice — the turn did not run
    assert sum("resend" in m["text"] for m in tg.sent if m["chat_id"] == 222) == 2


@pytest.mark.asyncio
async def test_replay_interrupted_turns_continues_past_spawn_failure(
    tmp_path: Path,
) -> None:
    # a local session whose acp subprocess can't spawn raises OSError, not
    # RuntimeError — it must not abort the whole startup replay
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:9",
        chat_id=222,
        thread_id=9,
        session_id="local:x",
        session_url="local:x · local CLI",
        title="t",
    )
    store.set_pending_prompt("222:9", "local:x", "answer me")
    store.save_conversation(
        conv_key="222:10",
        chat_id=222,
        thread_id=10,
        session_id="local:y",
        session_url="local:y · local CLI",
        title="t",
    )
    store.set_pending_prompt("222:10", "local:y", "answer me too")
    runtime = Bridge(
        settings(tmp_path), store, _FakeDevin(), _FakeTelegram()
    )  # type: ignore[arg-type]
    sent: list[tuple[str, str]] = []

    async def flaky_send(session_id: str, message: str) -> None:
        if session_id == "local:x":
            raise OSError("spawn failed")
        sent.append((session_id, message))

    runtime.local.send_message = flaky_send  # type: ignore[method-assign]
    await runtime._replay_interrupted_turns()
    assert sent == [("local:y", "answer me too")]
    conv = store.get_conversation("222:9")
    assert conv is not None and conv.pending_prompt is None


def test_prompt_state_hook_persists_and_resume_config_reads_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_module, "_REPO_ROOT", tmp_path)
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:9",
        chat_id=222,
        thread_id=9,
        session_id="local:x",
        session_url="local:x · local CLI",
        title="t",
    )
    store.update_settings(
        "222", devin_mode="bypass", local_model="m1", thought_level="high"
    )
    runtime = Bridge(
        settings(tmp_path), Store(":memory:"), _FakeDevin(), _FakeTelegram()
    )  # type: ignore[arg-type]
    runtime.store = store
    live_session = SimpleNamespace(pending_prompt="pending question")
    runtime.local.sessions["local:x"] = live_session
    runtime._on_local_prompt_state("local:x", "pending question")
    conv = store.get_conversation("222:9")
    assert conv is not None and conv.pending_prompt == "pending question"
    marker = tmp_path / ".bridge-busy"
    assert marker.is_file()
    os.utime(marker, (1_700_000_000, 1_700_000_000))
    marker_mtime = marker.stat().st_mtime_ns
    live_session.pending_prompt = "updated pending question"
    runtime._on_local_prompt_state("local:x", "updated pending question")
    assert marker.stat().st_mtime_ns == marker_mtime
    live_session.pending_prompt = None
    runtime._on_local_prompt_state("local:x", None)
    conv = store.get_conversation("222:9")
    assert conv is not None and conv.pending_prompt is None
    assert not marker.exists()
    assert runtime._local_resume_config("local:x") == {
        "mode": "bypass",
        "model": "m1",
        "thought_level": "high",
    }
    # unknown sessions return None, not a crash
    assert runtime._local_resume_config("local:missing") is None
    # a CLI-side mode switch persists chat-wide like /mode — a topic-only
    # write would re-prompt on every session in a new topic
    runtime._on_local_mode_change("local:x", "smart")
    assert runtime._local_resume_config("local:x")["mode"] == "smart"  # type: ignore[index]
    assert store.get_settings("222").devin_mode == "smart"
    runtime._on_local_mode_change("local:missing", "smart")
    # a legacy topic override equal to the reported mode must not mask a
    # stale chat default — the write still lands chat-wide and clears it
    store.update_settings("222:9", devin_mode="bypass")
    runtime._on_local_mode_change("local:x", "bypass")
    assert store.get_settings("222").devin_mode == "bypass"
    row = store.connection.execute(
        "SELECT devin_mode FROM conversation_settings WHERE conv_key = '222:9'"
    ).fetchone()
    assert row is not None and row["devin_mode"] is None


def test_prompt_state_hook_sets_marker_before_conversation_is_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_module, "_REPO_ROOT", tmp_path)
    runtime = Bridge(
        settings(tmp_path), Store(":memory:"), _FakeDevin(), _FakeTelegram()
    )  # type: ignore[arg-type]
    runtime.local.sessions["local:new"] = SimpleNamespace(
        pending_prompt="first prompt"
    )

    runtime._on_local_prompt_state("local:new", "first prompt")

    assert runtime.store.get_conversation("222") is None
    assert (tmp_path / ".bridge-busy").is_file()


@pytest.mark.asyncio
async def test_janitor_clears_busy_marker_without_live_pending_prompts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_module, "_REPO_ROOT", tmp_path)
    runtime = Bridge(
        settings(tmp_path), Store(":memory:"), _FakeDevin(), _FakeTelegram()
    )  # type: ignore[arg-type]
    marker = tmp_path / ".bridge-busy"
    marker.touch()

    async def no_wait(_seconds: float) -> None:
        return None

    async def stop_after_sweep() -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(main_module.asyncio, "sleep", no_wait)
    monkeypatch.setattr(runtime, "_redeliver_backlog", stop_after_sweep)
    with pytest.raises(asyncio.CancelledError):
        await runtime._janitor()

    assert not marker.exists()


@pytest.mark.asyncio
async def test_manual_update_forces_self_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = Bridge(
        settings(tmp_path, admin_user_ids="111"),
        Store(":memory:"),
        _FakeDevin(),
        _FakeTelegram(),
    )  # type: ignore[arg-type]
    captured_env: dict[str, str] = {}

    async def run_update(
        _argv: list[str],
        _cwd: Path,
        *,
        env: Mapping[str, str] | None = None,
    ) -> tuple[int, str]:
        captured_env.update(env or {})
        return 0, "up to date"

    monkeypatch.setattr(runtime, "_run_command", run_update)
    await runtime.self_update(message("/update"), "")
    assert captured_env["SELF_UPDATE_FORCE"] == "1"


def test_save_conversation_drops_pending_prompt_on_session_swap() -> None:
    # a pending marker belongs to the session it was sent to — /resume
    # swapping the row's session must not replay the old prompt into the
    # replacement
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222:9",
        chat_id=222,
        thread_id=9,
        session_id="local:a",
        session_url="local:a · local CLI",
        title="t",
    )
    store.set_pending_prompt("222:9", "local:a", "for A")
    store.save_conversation(
        conv_key="222:9",
        chat_id=222,
        thread_id=9,
        session_id="local:b",
        session_url="local:b · local CLI",
        title="t",
    )
    conv = store.get_conversation("222:9")
    assert conv is not None and conv.pending_prompt is None
    # same-session save preserves it
    store.set_pending_prompt("222:9", "local:b", "for B")
    store.save_conversation(
        conv_key="222:9",
        chat_id=222,
        thread_id=9,
        session_id="local:b",
        session_url="local:b · local CLI",
        title="t2",
    )
    conv = store.get_conversation("222:9")
    assert conv is not None and conv.pending_prompt == "for B"


def test_stamp_uvicorn_loggers_prefixes_formatters() -> None:
    import uvicorn.logging

    attached: list[tuple[str, logging.Handler]] = []
    for name, formatter in (
        ("uvicorn.error", logging.Formatter("%(levelname)s %(message)s")),
        (
            "uvicorn.access",
            uvicorn.logging.DefaultFormatter(
                "%(levelprefix)s %(message)s", use_colors=False
            ),
        ),
    ):
        handler = logging.StreamHandler(io.StringIO())
        handler.setFormatter(formatter)
        logging.getLogger(name).addHandler(handler)
        attached.append((name, handler))
    try:
        main_module._stamp_uvicorn_loggers()
        for _, handler in attached:
            assert handler.formatter._fmt.startswith("%(asctime)s")
        main_module._stamp_uvicorn_loggers()  # idempotent
        for _, handler in attached:
            assert handler.formatter._fmt.count("%(asctime)s") == 1
    finally:
        for name, handler in attached:
            logging.getLogger(name).removeHandler(handler)


def test_extract_controls_allow_hosts() -> None:
    body, controls = extract_controls("Blocked.\nALLOW_HOSTS: En.Wikipedia.org, raw.githubusercontent.com en.wikipedia.org")
    assert body == "Blocked."
    assert controls == {"allow_hosts": ["en.wikipedia.org", "raw.githubusercontent.com"]}
    # wildcards, URLs, empty and more than 5 hosts stay ordinary text
    for value in ("*.github.com", "https://x.com/a", "", "a.io b.io c.io d.io e.io f.io"):
        body, controls = extract_controls(f"ALLOW_HOSTS: {value}")
        assert controls == {} and "ALLOW_HOSTS:" in body


@pytest.mark.asyncio
async def test_allow_hosts_patches_automation_net_policy() -> None:
    patched: list[dict[str, object]] = []
    automation_of = {"devin-s1": "auto-1", "devin-s2": None}

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and "/sessions/" in path:
            return httpx.Response(200, json={"automation_id": automation_of[path.rsplit("/", 1)[1]]})
        if request.method == "GET" and path.endswith("/automations/auto-1"):
            return httpx.Response(200, json={"session_settings": {
                "devin_mode": "normal",
                "net_policy": {"allow": [{"hostname": "github.com"}], "deny": ["x"]},
            }})
        assert request.method == "PATCH" and path == "/v3/organizations/org-1/automations/auto-1"
        patched.append(json.loads(request.content))
        return httpx.Response(200, json={})

    devin = DevinClient(
        "fake-key", "https://devin.test", 3, transport=httpx.MockTransport(handler),
        service_user_api_key="svc-placeholder", org_id="org-1",
    )
    await devin.allow_hosts("s1", ["github.com", "en.wikipedia.org"])
    assert patched == [{"session_settings": {
        "devin_mode": "normal",
        "net_policy": {
            "allow": [{"hostname": "github.com"}, {"hostname": "en.wikipedia.org"}],
            "deny": ["x"],
        },
    }}]
    with pytest.raises(ValueError, match="automation"):
        await devin.allow_hosts("s2", ["en.wikipedia.org"])
    await devin.close()


@pytest.mark.asyncio
async def test_allow_hosts_callback_grants_and_tells_session(tmp_path: Path) -> None:
    class AllowDevin(_FakeDevin):
        v3_enabled = True

        def __init__(self) -> None:
            super().__init__()
            self.allowed: list[tuple[str, list[str]]] = []

        async def allow_hosts(self, session_id: str, hosts: list[str]) -> None:
            self.allowed.append((session_id, hosts))

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None,
        session_id="s1", session_url="https://devin.test/s1", title="t",
    )
    store.add_choice("c1", "222", "s1", 222, "__cmd:allow:en.wikipedia.org,raw.githubusercontent.com", 1)
    devin = AllowDevin()
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, devin, telegram)  # type: ignore[arg-type]
    await runtime.handle_callback({
        "id": "cb1",
        "from": {"id": 111, "is_bot": False},
        "message": {"message_id": 1, "chat": {"id": 222, "type": "private"}},
        "data": "c1",
    })
    assert devin.allowed == [("s1", ["en.wikipedia.org", "raw.githubusercontent.com"])]
    assert devin.sent[-1][1].startswith(
        "Network access granted from Telegram for en.wikipedia.org, raw.githubusercontent.com "
    )
    assert "Allowed en.wikipedia.org" in str(telegram.markup_edits[-1])
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_wrapped_approval_phrase_still_links(tmp_path: Path) -> None:
    # a soft line wrap inside the paragraph must not hide the card reference
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    watcher = SessionWatcher(
        conversation, store, _FakeDevin(), telegram, settings(tmp_path)  # type: ignore[arg-type]
    )
    state = SessionState("blocked", "title", None, [])
    await watcher._deliver(
        DevinMessage(
            "devin_message", "e1",
            "The automation update is waiting for your approval\non the card.",
            None,
        ),
        state,
    )
    markup = cast(dict[str, object], telegram.sent[-1].get("reply_markup") or {})
    rows = cast(list[list[dict[str, str]]], markup.get("inline_keyboard") or [])
    assert any(
        "approval" in btn.get("text", "").lower() and "url" in btn
        for row in rows for btn in row
    )


@pytest.mark.asyncio
async def test_conversational_approval_without_card_gets_no_button(
    tmp_path: Path,
) -> None:
    # "waiting for your approval" alone is a conversational ask — the
    # deep-link only makes sense when a web card is referenced
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    watcher = SessionWatcher(
        conversation, store, _FakeDevin(), telegram, settings(tmp_path)  # type: ignore[arg-type]
    )
    state = SessionState("blocked", "title", None, [])
    await watcher._deliver(
        DevinMessage(
            "devin_message", "e1",
            "The window changes are waiting for your approval.", None,
        ),
        state,
    )
    markup = cast(dict[str, object], telegram.sent[-1].get("reply_markup") or {})
    rows = cast(list[list[dict[str, str]]], markup.get("inline_keyboard") or [])
    assert not [
        row for row in rows if "approval" in row[0].get("text", "").lower()
    ]


@pytest.mark.asyncio
async def test_recovery_digest_excludes_approval_replies(tmp_path: Path) -> None:
    class BacklogDevin(_FakeDevin):
        async def get_session(
            self, _: str, since_event_id: str | None = None, fetch_messages: bool = True
        ) -> SessionState:
            return SessionState(
                "blocked",
                "title",
                None,
                [
                    DevinMessage("devin_message", "e1", "Reply 1", None),
                    DevinMessage(
                        "devin_message", "e2",
                        "The automation update is waiting for your approval "
                        "on the card.", None,
                    ),
                    DevinMessage("devin_message", "e3", "Reply 3", None),
                    DevinMessage("devin_message", "e4", "Reply 4", None),
                ],
            )

    now = 0.0

    def clock() -> float:
        return now

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += max(seconds, 1.0)

    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    await SessionWatcher(
        conversation,
        store,
        BacklogDevin(),  # type: ignore[arg-type]
        telegram,  # type: ignore[arg-type]
        settings(
            tmp_path,
            devin_poll_seconds=1,
            devin_watch_timeout_seconds=20,
            devin_settle_seconds=30,
        ),
        clock=clock,
        sleep=sleep,
    ).run()
    # the approval reply must get normal delivery with its deep-link button,
    # not a plain-text digest slot
    approval_messages = [
        s for s in telegram.sent
        if "waiting for your approval" in str(s.get("text", ""))
    ]
    assert approval_messages
    markup = cast(dict[str, object], approval_messages[0].get("reply_markup") or {})
    rows = cast(list[list[dict[str, str]]], markup.get("inline_keyboard") or [])
    assert any(
        "approval" in btn.get("text", "").lower() and "url" in btn
        for row in rows for btn in row
    )


@pytest.mark.asyncio
async def test_show_more_preserves_url_buttons(tmp_path: Path) -> None:
    store = Store(":memory:")
    store.add_long_text("token", "222", 222, "remaining text")
    telegram = _FakeTelegram()
    runtime = Bridge(settings(tmp_path), store, _FakeDevin(), telegram)  # type: ignore[arg-type]
    callback_message = {
        "message_id": 4,
        "chat": {"id": 222, "type": "private"},
        "reply_markup": {
            "inline_keyboard": [
                [{"text": "✅ Open approval in Devin ↗", "url": "https://devin.test/s1"}],
                [{"text": "Show more ▾", "callback_data": "more:token"}],
            ]
        },
    }
    await runtime._handle_long_text_callback("cb", callback_message, "222", "token")
    assert telegram.markup_edits
    rows = cast(
        list[list[dict[str, str]]],
        telegram.markup_edits[-1].get("inline_keyboard") or [],
    )
    flat = [btn for row in rows for btn in row]
    assert any("url" in btn for btn in flat)
    assert not any("callback_data" in btn for btn in flat)
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_card_in_option_label_only_gets_no_button(tmp_path: Path) -> None:
    # a card mentioned only inside an OPTIONS label is a Telegram decision,
    # not a web approval card
    store = Store(":memory:")
    store.save_conversation(
        conv_key="222", chat_id=222, thread_id=None, session_id="s1",
        session_url="https://devin.test/s1", title="title",
    )
    conversation = store.get_conversation("222")
    assert conversation is not None
    telegram = _FakeTelegram()
    watcher = SessionWatcher(
        conversation, store, _FakeDevin(), telegram, settings(tmp_path)  # type: ignore[arg-type]
    )
    state = SessionState("blocked", "title", None, [])
    await watcher._deliver(
        DevinMessage(
            "devin_message", "e1",
            "The design is waiting for your approval.\n"
            "OPTIONS: Use the compact card | Keep the current layout",
            None,
        ),
        state,
    )
    markup = cast(dict[str, object], telegram.sent[-1].get("reply_markup") or {})
    rows = cast(list[list[dict[str, str]]], markup.get("inline_keyboard") or [])
    flat = [btn for row in rows for btn in row]
    assert not [
        btn for btn in flat
        if "approval" in btn.get("text", "").lower() and "url" in btn
    ]
    assert any("compact card" in btn.get("text", "") for btn in flat)


@pytest.mark.asyncio
async def test_gh_watch_task_requires_configured_binary(tmp_path: Path) -> None:
    missing_store = Store(":memory:")
    missing = Bridge(  # type: ignore[arg-type]
        settings(tmp_path), missing_store, _FakeDevin(), _FakeTelegram()
    )
    await missing.startup()
    assert missing._gh_watch_task is None
    await missing.shutdown()

    present_store = Store(":memory:")
    present = Bridge(  # type: ignore[arg-type]
        settings(tmp_path, gh_watch_bin=sys.executable),
        present_store,
        _FakeDevin(),
        _FakeTelegram(),
    )
    await present.startup()
    assert present._gh_watch_task is not None
    assert not present._gh_watch_task.done()
    await present.shutdown()
    assert present._gh_watch_task is None


@pytest.mark.asyncio
async def test_gh_watch_starts_after_interrupted_prompt_replay(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    runtime = Bridge(  # type: ignore[arg-type]
        settings(tmp_path, gh_watch_bin=sys.executable),
        store,
        _FakeDevin(),
        _FakeTelegram(),
    )
    seen: list[asyncio.Task[None] | None] = []

    async def fake_replay() -> None:
        seen.append(runtime._gh_watch_task)

    runtime._replay_interrupted_turns = fake_replay  # type: ignore[method-assign]
    await runtime.startup()

    assert seen == [None]
    assert runtime._gh_watch_task is not None
    await runtime.shutdown()
