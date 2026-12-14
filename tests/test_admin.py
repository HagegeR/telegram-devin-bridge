from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from dotenv import dotenv_values
from fastapi import FastAPI

from app.admin import register_admin_route
from app.config import Settings
from app.store import Store


def settings(tmp_path: Path, **overrides: object) -> Settings:
    env_path = tmp_path / ".env"
    env_path.write_text(
        "TELEGRAM_ALLOWED_USERS=111\n"
        "# a comment\n"
        "TELEGRAM_BOT_TOKEN=bot123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n"
        "TELEGRAM_WEBHOOK_SECRET=secret-placeholder\n"
        "DEVIN_API_KEY=apk_user_abcdef123456\n"
        "PUBLIC_BASE_URL=https://bridge.example.ts.net\n"
        "DEVIN_MAX_ACU_LIMIT=3\n"
    )
    log_path = tmp_path / "bridge.log"
    log_path.write_text(
        "INFO ok\n"
        "token bot123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA used\n"
        "key apk_user_abcdef123456 here\n"
    )
    values: dict[str, object] = {
        "telegram_bot_token": "bot123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        "telegram_webhook_secret": "secret-placeholder",
        "devin_api_key": "apk_user_abcdef123456",
        "public_base_url": "https://bridge.example.ts.net",
        "database_path": str(tmp_path / "bridge.sqlite3"),
        "telegram_allowed_users": "111",
        "notify_secret": "notify-placeholder",
        "admin_secret": "admin-secret-abcdef",
        "admin_env_path": str(env_path),
        "admin_log_path": str(log_path),
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def make_app(
    tmp_path: Path,
    sleep_func=None,
    notify_func=None,
    background_tasks: set[asyncio.Task] | None = None,
    **overrides: object,
):
    spawned: list[str] = []
    ran: list[tuple[str, Path, dict[str, str]]] = []
    notices: list[str] = []
    sleeps: list[float] = []
    clock = {"t": 1000.0}

    async def fake_spawn(command: str) -> object:
        spawned.append(command)
        return None

    async def fake_run(
        argv: list[str],
        cwd: Path,
        *,
        env: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        ran.append((" ".join(argv), cwd, env or {}))
        return 0, "\x1b[31mup to date\x1b[0m"

    async def fake_notify(text: str, **kwargs) -> int:
        if notify_func is not None:
            return await notify_func(text, **kwargs)
        notices.append(text)
        return 0

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    runtime = SimpleNamespace(
        notify=fake_notify,
        store=Store(str(tmp_path / "bridge.sqlite3")),
    )
    app = FastAPI()
    register_admin_route(
        app,
        runtime,  # type: ignore[arg-type]
        settings(tmp_path, **overrides),
        port=8000,
        run_shell=fake_run,
        spawn_shell=fake_spawn,
        clock=lambda: clock["t"],
        sleep=sleep_func or fake_sleep,
        background_tasks=background_tasks,
    )
    return app, spawned, ran, clock, notices, sleeps


def authed(client: httpx.AsyncClient, body: dict):
    return client.post(
        "/admin",
        json=body,
        headers={"Authorization": "Bearer admin-secret-abcdef"},
    )


@pytest.mark.asyncio
async def test_admin_404_without_secret(tmp_path: Path) -> None:
    app, *_ = make_app(tmp_path, admin_secret=None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/admin", json={"action": "logs"})
        assert response.status_code == 404


@pytest.mark.asyncio
async def test_admin_403_bad_bearer(tmp_path: Path) -> None:
    app, *_ = make_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/admin",
            json={"action": "logs"},
            headers={"Authorization": "Bearer wrong"},
        )
        assert response.status_code == 403


@pytest.mark.asyncio
async def test_admin_unknown_action(tmp_path: Path) -> None:
    app, _, _, _, notices, _ = make_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await authed(
            client,
            {"action": "x\nAdmin API: restart — ok"},
        )
        assert response.status_code == 400
        assert "doctor" in response.json()["detail"]
        await asyncio.sleep(0)
    assert notices == [
        (
            "Admin API: invalid — error 400: "
            "unknown action; one of ['doctor', 'logs', 'get-env', 'set-env', "
            "'restart', 'update', 'db-check', 'backup']"
        )
    ]


@pytest.mark.asyncio
async def test_admin_malformed_json(tmp_path: Path) -> None:
    app, *_ = make_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/admin",
            content=b"{",
            headers={
                "Authorization": "Bearer admin-secret-abcdef",
                "Content-Type": "application/json",
            },
        )
    assert response.status_code == 400
    assert response.json()["detail"] == "invalid JSON"


@pytest.mark.asyncio
async def test_admin_logs_rejects_bool_lines(tmp_path: Path) -> None:
    app, *_ = make_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await authed(client, {"action": "logs", "lines": True})
    assert response.status_code == 400
    assert response.json()["detail"] == "lines must be int"


@pytest.mark.asyncio
async def test_admin_set_env_allowed(tmp_path: Path) -> None:
    app, _, _, _, notices, _ = make_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await authed(
            client,
            {"action": "set-env", "key": "DEVIN_MAX_ACU_LIMIT", "value": "5"},
        )
    assert response.status_code == 200
    assert response.json()["restart_required"] is True
    env_text = (tmp_path / ".env").read_text()
    assert "DEVIN_MAX_ACU_LIMIT=5" in env_text
    assert "# a comment" in env_text
    assert "TELEGRAM_ALLOWED_USERS=111" in env_text
    await asyncio.sleep(0)
    assert any("ok" in notice for notice in notices)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="chmod mode bits")
async def test_admin_set_env_mode_preserved(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("")
    os.chmod(env_path, 0o600)
    app, *_ = make_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await authed(
            client,
            {"action": "set-env", "key": "BOT_USERNAME", "value": "mybot"},
        )
    assert env_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_admin_set_env_validates_before_replace(tmp_path: Path) -> None:
    app, *_ = make_app(tmp_path)
    env_path = tmp_path / ".env"
    original = env_path.read_text()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        invalid = await authed(
            client,
            {
                "action": "set-env",
                "key": "DEVIN_MAX_ACU_LIMIT",
                "value": "abc",
            },
        )
        after_invalid = env_path.read_text()
        valid = await authed(
            client,
            {
                "action": "set-env",
                "key": "DEVIN_MAX_ACU_LIMIT",
                "value": "7",
            },
        )
    assert invalid.status_code == 400
    assert "invalid value for DEVIN_MAX_ACU_LIMIT" in invalid.json()["detail"]
    assert after_invalid == original
    assert dotenv_values(env_path)["DEVIN_MAX_ACU_LIMIT"] == "7"
    assert valid.status_code == 200


@pytest.mark.asyncio
async def test_admin_set_env_validates_csv_lists(tmp_path: Path) -> None:
    app, *_ = make_app(tmp_path)
    env_path = tmp_path / ".env"
    original = env_path.read_text()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        invalid = await authed(
            client,
            {
                "action": "set-env",
                "key": "TELEGRAM_ALLOWED_USERS",
                "value": "111,alice",
            },
        )
        after_invalid = env_path.read_text()
        valid = await authed(
            client,
            {
                "action": "set-env",
                "key": "TELEGRAM_ALLOWED_USERS",
                "value": "111,222",
            },
        )
    assert invalid.status_code == 400
    assert "telegram_allowed_users" in invalid.json()["detail"]
    assert after_invalid == original
    assert valid.status_code == 200
    assert dotenv_values(env_path)["TELEGRAM_ALLOWED_USERS"] == "111,222"


@pytest.mark.asyncio
async def test_admin_set_env_preserves_multiline_dotenv_bindings(
    tmp_path: Path,
) -> None:
    app, *_ = make_app(tmp_path)
    env_path = tmp_path / ".env"
    env_path.write_text(
        "TELEGRAM_BOT_TOKEN=bot123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n"
        "# a comment\n"
        "TELEGRAM_WEBHOOK_SECRET=secret-placeholder\n"
        "DEVIN_API_KEY=apk_user_abcdef123456\n"
        "PUBLIC_BASE_URL=https://bridge.example.ts.net\n"
        'DEVIN_SESSION_INSTRUCTIONS="a\n'
        "DEVIN_MAX_ACU_LIMIT=notes\n"
        'b"\n'
        "DEVIN_MAX_ACU_LIMIT=3\n"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await authed(
            client,
            {
                "action": "set-env",
                "key": "DEVIN_SESSION_INSTRUCTIONS",
                "value": "updated",
            },
        )
    assert response.status_code == 200
    text = env_path.read_text()
    assert "# a comment" in text
    assert text.index("TELEGRAM_BOT_TOKEN") < text.index("# a comment")
    assert text.index("# a comment") < text.index("DEVIN_SESSION_INSTRUCTIONS")
    values = dotenv_values(env_path)
    assert values["DEVIN_SESSION_INSTRUCTIONS"] == "updated"
    assert values["DEVIN_MAX_ACU_LIMIT"] == "3"
    assert "DEVIN_MAX_ACU_LIMIT=notes" not in values


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="chmod mode bits")
async def test_admin_set_env_new_file_mode(tmp_path: Path, monkeypatch) -> None:
    env_path = tmp_path / "new.env"
    monkeypatch.setenv(
        "TELEGRAM_BOT_TOKEN",
        "bot123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
    )
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "secret-placeholder")
    monkeypatch.setenv("DEVIN_API_KEY", "apk_user_abcdef123456")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://bridge.example.ts.net")
    app, *_ = make_app(tmp_path, admin_env_path=str(env_path))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await authed(
            client,
            {"action": "set-env", "key": "BOT_USERNAME", "value": "mybot"},
        )
    assert response.status_code == 200
    assert env_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_admin_set_env_disallowed_and_bad_value(tmp_path: Path) -> None:
    app, *_ = make_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (
            await authed(
                client,
                {"action": "set-env", "key": "TELEGRAM_BOT_TOKEN", "value": "x"},
            )
        ).status_code == 400
        assert (
            await authed(
                client,
                {"action": "set-env", "key": "BOT_USERNAME", "value": "a\nb"},
            )
        ).status_code == 400


@pytest.mark.asyncio
async def test_admin_set_env_round_trip_values(tmp_path: Path) -> None:
    app, *_ = make_app(tmp_path)
    env_path = tmp_path / ".env"
    values = (
        "review changes # no deployment",
        'quote " and slash \\ value',
        "",
        "  leading and trailing spaces  ",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for value in values:
            response = await authed(
                client,
                {
                    "action": "set-env",
                    "key": "DEVIN_SESSION_INSTRUCTIONS",
                    "value": value,
                },
            )
            assert response.status_code == 200
            assert (
                dotenv_values(env_path)["DEVIN_SESSION_INSTRUCTIONS"] == value
            )
            get_response = await authed(client, {"action": "get-env"})
            assert get_response.json()["env"]["DEVIN_SESSION_INSTRUCTIONS"] == value
            loaded = Settings(
                _env_file=env_path,
                telegram_bot_token="bot123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                telegram_webhook_secret="secret-placeholder",
                devin_api_key="apk_user_abcdef123456",
                public_base_url="https://bridge.example.ts.net",
            )
            assert loaded.devin_session_instructions == value


@pytest.mark.asyncio
async def test_admin_set_env_rejects_interpolation(tmp_path: Path) -> None:
    app, *_ = make_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await authed(
            client,
            {
                "action": "set-env",
                "key": "DEVIN_SESSION_INSTRUCTIONS",
                "value": "${X}",
            },
        )
    assert response.status_code == 400
    assert response.json()["detail"] == "interpolation syntax not allowed"


@pytest.mark.asyncio
async def test_admin_env_never_keys_are_rejected_and_hidden(tmp_path: Path) -> None:
    app, *_ = make_app(
        tmp_path,
        admin_env_allowlist="DEVIN_MAX_ACU_LIMIT,SELF_UPDATE_COMMAND",
    )
    env_path = tmp_path / ".env"
    with env_path.open("a", encoding="utf-8") as handle:
        handle.write("SELF_UPDATE_COMMAND=sh deploy/self-update.sh\n")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        set_response = await authed(
            client,
            {
                "action": "set-env",
                "key": "SELF_UPDATE_COMMAND",
                "value": "echo unsafe",
            },
        )
        get_response = await authed(client, {"action": "get-env"})
    assert set_response.status_code == 400
    assert "SELF_UPDATE_COMMAND" not in get_response.json()["env"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key",
    [
        "DEVIN_LOCAL_CLI",
        "TRANSCRIPTION_COMMAND",
        "TRANSCRIPTION_DOCKER_IMAGE",
        "WHISPER_CPP_BIN",
        "WHISPER_CPP_MODEL",
        "GH_WATCH_BIN",
    ],
)
async def test_admin_env_exec_vector_keys_never_settable(
    tmp_path: Path, key: str
) -> None:
    app, *_ = make_app(tmp_path, admin_env_allowlist=key)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await authed(
            client,
            {"action": "set-env", "key": key, "value": "/bin/sh"},
        )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_admin_get_env_allowlist_only(tmp_path: Path) -> None:
    app, *_ = make_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await authed(client, {"action": "get-env"})
    env = response.json()["env"]
    assert env["DEVIN_MAX_ACU_LIMIT"] == "3"
    assert env["TELEGRAM_ALLOWED_USERS"] == "111"
    assert "TELEGRAM_BOT_TOKEN" not in env


@pytest.mark.asyncio
async def test_admin_logs_redacts(tmp_path: Path) -> None:
    app, *_ = make_app(
        tmp_path,
        github_token="github-secret",
        transcription_api_key="transcription-secret",
    )
    (tmp_path / "bridge.log").write_text(
        "INFO ok\n"
        "github github-secret transcription transcription-secret\n",
        encoding="utf-8",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await authed(client, {"action": "logs", "lines": 50})
    assert response.status_code == 200
    text = "\n".join(response.json()["lines"])
    assert "bot123456:AAAA" not in text
    assert "apk_user_abcdef123456" not in text
    assert "github-secret" not in text
    assert "transcription-secret" not in text
    assert "***" in text
    assert "INFO ok" in text


@pytest.mark.asyncio
async def test_admin_restart_and_update(tmp_path: Path) -> None:
    app, spawned, ran, _, notices, _ = make_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await authed(client, {"action": "restart"})
        assert response.status_code == 200
        assert response.json()["scheduled"] is True
        assert len(spawned) == 1

        response = await authed(client, {"action": "update"})
        assert response.status_code == 200
        assert response.json()["exit_code"] == 0
        assert response.json()["output"] == "up to date"
        assert ran and "self-update" in ran[-1][0]
        assert ran[-1][2]["SELF_UPDATE_FORCE"] == "1"
        await asyncio.sleep(0)
    assert any("Admin API" in n for n in notices)
    assert any("ok" in n for n in notices)


@pytest.mark.asyncio
async def test_admin_set_env_concurrent_writes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("app.admin._RATE_LIMIT", 100)
    app, *_ = make_app(tmp_path)
    requests = [
        {
            "action": "set-env",
            "key": key,
            "value": value,
        }
        for key, value in (
            ("DEVIN_MAX_ACU_LIMIT", "5"),
            ("TELEGRAM_ALLOWED_USERS", "222"),
        )
        for _ in range(10)
    ]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        responses = await asyncio.gather(*(authed(client, body) for body in requests))
    assert all(response.status_code == 200 for response in responses)
    env = dotenv_values(tmp_path / ".env")
    assert env["DEVIN_MAX_ACU_LIMIT"] == "5"
    assert env["TELEGRAM_ALLOWED_USERS"] == "222"


@pytest.mark.asyncio
async def test_admin_rate_limit(tmp_path: Path) -> None:
    app, *_ = make_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        codes = [
            (await authed(client, {"action": "get-env"})).status_code
            for _ in range(11)
        ]
    assert codes[:10] == [200] * 10
    assert codes[10] == 429


@pytest.mark.asyncio
async def test_admin_auth_failures_never_lock_out(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    app, _, _, _, _, sleeps = make_app(tmp_path)
    caplog.set_level(logging.DEBUG)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        responses = [
            await client.post(
                "/admin",
                json={"action": "get-env"},
                headers={"Authorization": "Bearer wrong"},
            )
            for _ in range(25)
        ]
        valid_response = await authed(client, {"action": "get-env"})
    auth_records = [
        record for record in caplog.records if "admin auth failed" in record.message
    ]
    assert [response.status_code for response in responses] == [403] * 25
    assert valid_response.status_code == 200
    assert sleeps == [1.0] * 25
    assert sum(record.levelno == logging.WARNING for record in auth_records) == 10


@pytest.mark.asyncio
async def test_admin_auth_failures_are_serialized(tmp_path: Path) -> None:
    active = 0
    max_active = 0
    release = asyncio.Event()

    async def gated_sleep(_: float) -> None:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await release.wait()
        active -= 1

    app, *_ = make_app(tmp_path, sleep_func=gated_sleep)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        requests = [
            asyncio.create_task(
                client.post(
                    "/admin",
                    json={"action": "get-env"},
                    headers={"Authorization": "Bearer wrong"},
                )
            )
            for _ in range(3)
        ]
        for _ in range(10):
            await asyncio.sleep(0)
            if active:
                break
        assert active == 1
        blocked_valid = asyncio.create_task(
            authed(client, {"action": "get-env"})
        )
        blocked_valid_response = await blocked_valid
        release.set()
        responses = await asyncio.gather(*requests)
        recovered = await authed(client, {"action": "get-env"})
    assert sum(response.status_code == 403 for response in responses) == 1
    assert sum(response.status_code == 429 for response in responses) == 2
    assert blocked_valid_response.status_code == 429
    assert recovered.status_code == 200
    assert max_active == 1


@pytest.mark.asyncio
async def test_admin_authenticated_rate_limit_notifies(tmp_path: Path) -> None:
    app, _, _, _, notices, _ = make_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        responses = [
            await authed(client, {"action": "get-env"})
            for _ in range(11)
        ]
        await asyncio.sleep(0)
    assert [response.status_code for response in responses[:10]] == [200] * 10
    assert responses[10].status_code == 429
    assert any("error 429" in notice for notice in notices)


@pytest.mark.asyncio
async def test_admin_db_check_ok(tmp_path: Path) -> None:
    app, *_ = make_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await authed(client, {"action": "db-check"})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "results": ["ok"]}


@pytest.mark.asyncio
async def test_admin_backup_copies_database(tmp_path: Path) -> None:
    app, *_ = make_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await authed(client, {"action": "backup"})
    assert response.status_code == 200
    dest = Path(response.json()["path"])
    assert dest.name.startswith("bridge-backup-")
    assert dest.suffix == ".sqlite3"
    copy = sqlite3.connect(dest)
    try:
        assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        tables = {
            row[0]
            for row in copy.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "conversations" in tables
    finally:
        copy.close()


@pytest.mark.asyncio
async def test_admin_outcome_task_retained_until_done(tmp_path: Path) -> None:
    gate = asyncio.Event()
    tasks: set[asyncio.Task] = set()

    async def gated_notify(text: str, **kwargs) -> int:
        await gate.wait()
        return 0

    app, *_ = make_app(tmp_path, notify_func=gated_notify, background_tasks=tasks)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await authed(client, {"action": "unknown"})
        assert response.status_code == 400
        for _ in range(10):
            if tasks:
                break
            await asyncio.sleep(0)
        assert len(tasks) == 1
        (task,) = tasks
        gate.set()
        await task
    assert not tasks


@pytest.mark.asyncio
async def test_drain_tasks_cancels_outliers() -> None:
    from app.admin import drain_tasks

    done = asyncio.Event()

    async def stuck() -> None:
        await done.wait()

    tasks = {asyncio.create_task(stuck())}
    await drain_tasks(tasks, timeout=0.01)
    assert all(task.cancelled() or task.cancelling() for task in tasks)


@pytest.mark.asyncio
async def test_drain_tasks_waits_for_completion() -> None:
    from app.admin import drain_tasks

    finished: list[str] = []

    async def quick() -> None:
        finished.append("sent")

    tasks = {asyncio.create_task(quick())}
    await drain_tasks(tasks, timeout=5)
    assert finished == ["sent"]
    await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_empty_restart_command_terms_self(monkeypatch) -> None:
    from app import admin, config

    monkeypatch.setattr(config.os, "geteuid", lambda: 1000, raising=False)
    assert config._default_restart_command() == ""
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(admin.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    handle = await admin._default_spawn("")
    handle._run()  # fire the scheduled callback now instead of after 1 s
    handle.cancel()
    assert killed == [(os.getpid(), admin.signal.SIGTERM)]
