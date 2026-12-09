from __future__ import annotations

import json

import pytest

from app.ghwatch import GhWatcher, diff_pr_state, extract_pr_refs


def test_extract_pr_refs_finds_pull_urls() -> None:
    text = (
        "PR opened: https://github.com/bible-on-site/bible-on-site/pull/2306 — "
        "CI running. Dup https://github.com/bible-on-site/bible-on-site/pull/2306."
    )
    assert extract_pr_refs(text) == [("bible-on-site/bible-on-site", 2306)]


def test_extract_pr_refs_ignores_non_pull_links() -> None:
    text = (
        "https://github.com/org/repo/actions/runs/1 "
        "https://github.com/org/repo/issues/9 "
        "https://github.com/org/repo/pull/7/files"
    )
    assert extract_pr_refs(text) == [("org/repo", 7)]


def test_diff_baseline_emits_nothing() -> None:
    assert diff_pr_state({}, {"state": "OPEN", "checks": {"a": "fail"}}) == []


def test_diff_reports_new_check_failure() -> None:
    old = {"state": "OPEN", "checks": {"build": "pending", "lint": "pending"}}
    new = {"state": "OPEN", "checks": {"build": "fail", "lint": "pending"}}
    assert diff_pr_state(old, new) == ['check "build" failed']


def test_diff_failure_of_last_pending_check_also_summarizes() -> None:
    old = {"state": "OPEN", "checks": {"build": "pending", "lint": "pass"}}
    new = {"state": "OPEN", "checks": {"build": "fail", "lint": "pass"}}
    assert diff_pr_state(old, new) == [
        'check "build" failed',
        "all checks done — 1 pass, 0 skipped, 1 failing: build",
    ]


def test_diff_ignores_pending_churn() -> None:
    old = {"state": "OPEN", "checks": {"a": "pending", "b": "pass"}}
    new = {"state": "OPEN", "checks": {"a": "pending", "b": "pass", "c": "pending"}}
    assert diff_pr_state(old, new) == []


def test_diff_all_done_summary() -> None:
    old = {"state": "OPEN", "checks": {"a": "pending", "b": "pending"}}
    new = {"state": "OPEN", "checks": {"a": "pass", "b": "fail"}}
    events = diff_pr_state(old, new)
    assert 'check "b" failed' in events
    assert any(e.startswith("all checks done — 1 pass") for e in events)


def test_diff_state_transition() -> None:
    old = {"state": "OPEN", "checks": {"a": "pass"}}
    new = {"state": "MERGED", "checks": {"a": "pass"}}
    assert diff_pr_state(old, new) == ["PR merged"]


def test_diff_new_review_and_comments() -> None:
    old = {
        "state": "OPEN",
        "reviews": [{"a": "alice", "s": "COMMENTED"}],
        "comments": 2,
        "rc_id": 10,
    }
    new = {
        "state": "OPEN",
        "reviews": [
            {"a": "alice", "s": "COMMENTED"},
            {"a": "bob", "s": "CHANGES_REQUESTED"},
        ],
        "comments": 4,
        "rc_id": 11,
    }
    assert diff_pr_state(old, new) == [
        "new review from @bob: CHANGES_REQUESTED",
        "2 new PR comment(s)",
        "new inline review comment",
    ]


class _Store:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, int, str], dict] = {}
        self.events: list[tuple[str, str]] = []

    def list_local_events_since(self, since: float):
        return self.events

    def upsert_gh_watch(self, repo: str, pr: int, session_id: str) -> None:
        self.rows.setdefault(
            (repo, pr, session_id),
            {"repo": repo, "pr": pr, "session_id": session_id,
             "state_json": "{}", "active": True},
        )

    def list_gh_watches(self):
        return list(self.rows.values())

    def update_gh_watch(self, repo, pr, session_id, state_json, *, active=True):
        row = self.rows[(repo, pr, session_id)]
        row["state_json"] = state_json
        row["active"] = active

    def get_conversation_for_session(self, session_id: str):
        return None


class _Settings:
    gh_watch_interval_seconds = 180
    gh_watch_bin = "gh"


class _Local:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_message(self, session_id: str, message: str) -> None:
        self.sent.append((session_id, message))


class _Telegram:
    pass


@pytest.mark.asyncio
async def test_cycle_registers_polls_and_delivers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store()
    store.events = [
        ("local:sess-1", "PR opened: https://github.com/o/r/pull/5")
    ]
    local = _Local()
    watcher = GhWatcher(_Settings(), store, local, _Telegram())
    baseline = {
        "checks": [{"name": "build", "state": "SUCCESS", "bucket": "pass"}],
        "view": {"state": "OPEN", "reviews": [], "comments": []},
        "comments": [],
    }
    calls: list[tuple[str, ...]] = []

    async def fake_gh(*args: str):
        calls.append(args)
        if args[0:2] == ("pr", "checks"):
            return baseline["checks"]
        if args[0:2] == ("pr", "view"):
            return baseline["view"]
        return baseline["comments"]

    monkeypatch.setattr(watcher, "_gh", fake_gh)
    await watcher._cycle()
    row = store.rows[("o/r", 5, "local:sess-1")]
    assert json.loads(row["state_json"])["state"] == "OPEN"
    assert local.sent == []  # baseline poll delivers nothing

    # second cycle: a check now fails -> event injected + topic post skipped
    baseline["checks"] = [{"name": "build", "state": "FAILURE", "bucket": "fail"}]
    await watcher._cycle()
    assert len(local.sent) == 1
    session_id, text = local.sent[0]
    assert session_id == "local:sess-1"
    assert 'check "build" failed' in text
    assert "https://github.com/o/r/pull/5" in text

    # terminal state deactivates the watch
    baseline["view"] = {"state": "MERGED", "reviews": [], "comments": []}
    await watcher._cycle()
    assert store.rows[("o/r", 5, "local:sess-1")]["active"] is False
