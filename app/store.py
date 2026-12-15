from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

UNSET = object()
PLACEHOLDER_TITLE_PREFIX = "Telegram: "


@dataclass(frozen=True)
class Conversation:
    conv_key: str
    chat_id: int
    thread_id: int | None
    session_id: str
    session_url: str
    title: str
    title_pending: bool
    last_event_id: str | None
    created_at: float
    last_user_text: str | None
    last_user_message_id: int | None
    last_pr_url: str | None
    updated_at: float
    # a local prompt whose turn never settled — replayed on the next boot
    pending_prompt: str | None = None


@dataclass(frozen=True)
class HistoryEntry:
    id: int
    conv_key: str
    session_id: str
    session_url: str
    title: str
    created_at: float
    title_pending: bool = False


@dataclass(frozen=True)
class ConversationSettings:
    silent: bool = False
    drafts: bool | None = None
    status_timer: bool | None = None
    default_playbook: str | None = None
    devin_mode: str | None = None
    local_model: str | None = None
    thought_level: str | None = None
    repos: str | None = None
    platform: str | None = None
    tags: str | None = None
    secret_ids: str | None = None
    knowledge_ids: str | None = None
    snapshot_id: str | None = None
    acu_limit: int | None = None
    unlisted: bool | None = None
    idempotent: bool | None = None
    rate_limit_policy: str | None = None
    fallback_model: str | None = None

    @property
    def repo_list(self) -> list[str] | None:
        if not self.repos:
            return None
        return [repo.strip() for repo in self.repos.split(",") if repo.strip()]

    def _list(self, field: str | None) -> list[str] | None:
        if not field:
            return None
        return [item.strip() for item in field.split(",") if item.strip()]

    @property
    def tag_list(self) -> list[str] | None:
        return self._list(self.tags)

    @property
    def secret_id_list(self) -> list[str] | None:
        return self._list(self.secret_ids)

    @property
    def knowledge_id_list(self) -> list[str] | None:
        return self._list(self.knowledge_ids)


@dataclass(frozen=True)
class AccessRequest:
    user_id: int
    username: str | None
    first_name: str | None
    status: str
    requested_at: float
    decided_at: float | None
    decided_by: int | None


@dataclass(frozen=True)
class UserStats:
    messages: int = 0
    sessions: int = 0
    last_seen_at: float | None = None


class Store:
    def __init__(self, database_path: str) -> None:
        if database_path:
            Path(database_path).parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(database_path, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        # sqlite reports the filename it actually opened here — empty for
        # :memory:, URI targets, and temporary (empty-path) databases — so
        # backups always land beside the live file, never a resolved guess
        row = self.connection.execute("PRAGMA database_list").fetchone()
        self.path = Path(row[2]).resolve() if row and row[2] else None
        self._last_processed_prune = 0.0
        self._closed = False
        self._initialize()

    def integrity_check(self) -> list[str]:
        with self.lock:
            return [
                row[0]
                for row in self.connection.execute("PRAGMA integrity_check")
            ]

    def backup_to(self, dest: Path) -> None:
        # sqlite's online backup API tolerates concurrent readers/writers, so
        # this deliberately runs outside self.lock; the snapshot is written to
        # a temp file and renamed so a failed copy never leaves a valid-looking
        # backup behind
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=dest.parent, prefix=dest.name + ".", suffix=".tmp"
        )
        os.close(fd)
        tmp_path = Path(tmp)
        try:
            target = sqlite3.connect(tmp_path)
            try:
                self.connection.backup(target)
            finally:
                target.close()
            os.replace(tmp_path, dest)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    @staticmethod
    def conv_key(
        chat_id: int,
        thread_id: int | None = None,
        *,
        is_forum: bool = False,
    ) -> str:
        if is_forum and thread_id is not None:
            return f"{chat_id}:{thread_id}"
        return str(chat_id)

    def _initialize(self) -> None:
        with self.lock, self.connection:
            self.connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    conv_key TEXT PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    thread_id INTEGER,
                    session_id TEXT NOT NULL,
                    session_url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    title_pending INTEGER NOT NULL DEFAULT 0,
                    last_event_id TEXT,
                    created_at REAL NOT NULL,
                    last_user_text TEXT,
                    last_user_message_id INTEGER,
                    last_pr_url TEXT,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS session_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conv_key TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    session_url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    title_pending INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS processed_updates (
                    update_id INTEGER PRIMARY KEY,
                    seen_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pending_updates (
                    update_id INTEGER PRIMARY KEY,
                    payload TEXT NOT NULL,
                    seen_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS local_events (
                    session_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    timestamp TEXT,
                    message TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (session_id, event_id)
                );
                CREATE TABLE IF NOT EXISTS pending_choices (
                    choice_id TEXT PRIMARY KEY,
                    conv_key TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    chat_id INTEGER NOT NULL,
                    option_text TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    message_id INTEGER
                );
                CREATE TABLE IF NOT EXISTS long_texts (
                    token TEXT PRIMARY KEY,
                    conv_key TEXT NOT NULL,
                    chat_id INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reports (
                    token TEXT PRIMARY KEY,
                    conv_key TEXT NOT NULL,
                    chat_id INTEGER NOT NULL,
                    content BLOB NOT NULL,
                    content_type TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS message_index (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    conv_key TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(chat_id, message_id)
                );
                CREATE TABLE IF NOT EXISTS conversation_settings (
                    conv_key TEXT PRIMARY KEY,
                    silent INTEGER NOT NULL DEFAULT 0,
                    drafts INTEGER,
                    status_timer INTEGER,
                    default_playbook TEXT,
                    devin_mode TEXT,
                    local_model TEXT,
                    thought_level TEXT,
                    repos TEXT,
                    platform TEXT,
                    tags TEXT,
                    secret_ids TEXT,
                    knowledge_ids TEXT,
                    snapshot_id TEXT,
                    acu_limit INTEGER,
                    unlisted INTEGER,
                    idempotent INTEGER,
                    rate_limit_policy TEXT,
                    fallback_model TEXT
                );
                CREATE TABLE IF NOT EXISTS access_requests (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    status TEXT NOT NULL,
                    requested_at REAL NOT NULL,
                    decided_at REAL,
                    decided_by INTEGER
                );
                CREATE TABLE IF NOT EXISTS user_stats (
                    user_id INTEGER PRIMARY KEY,
                    messages INTEGER NOT NULL DEFAULT 0,
                    sessions INTEGER NOT NULL DEFAULT 0,
                    last_seen_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS gh_watches (
                    repo TEXT NOT NULL,
                    pr INTEGER NOT NULL,
                    session_id TEXT NOT NULL,
                    state_json TEXT NOT NULL DEFAULT '{}',
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    checked_at REAL,
                    PRIMARY KEY (repo, pr, session_id)
                );
                """
            )
            columns = {
                str(row["name"])
                for row in self.connection.execute(
                    "PRAGMA table_info(conversations)"
                )
            }
            if "last_user_text" not in columns:
                self.connection.execute(
                    "ALTER TABLE conversations ADD COLUMN last_user_text TEXT"
                )
            if "last_pr_url" not in columns:
                self.connection.execute(
                    "ALTER TABLE conversations ADD COLUMN last_pr_url TEXT"
                )
            if "updated_at" not in columns:
                self.connection.execute(
                    "ALTER TABLE conversations ADD COLUMN updated_at REAL"
                )
                self.connection.execute(
                    "UPDATE conversations SET updated_at = created_at "
                    "WHERE updated_at IS NULL"
                )
            if "last_user_message_id" not in columns:
                self.connection.execute(
                    "ALTER TABLE conversations ADD COLUMN last_user_message_id INTEGER"
                )
            if "title_pending" not in columns:
                self.connection.execute(
                    "ALTER TABLE conversations ADD COLUMN title_pending INTEGER NOT NULL DEFAULT 0"
                )
            if "pending_prompt" not in columns:
                self.connection.execute(
                    "ALTER TABLE conversations ADD COLUMN pending_prompt TEXT"
                )
            history_columns = {
                str(row["name"])
                for row in self.connection.execute(
                    "PRAGMA table_info(session_history)"
                )
            }
            if "title_pending" not in history_columns:
                self.connection.execute(
                    "ALTER TABLE session_history ADD COLUMN title_pending INTEGER NOT NULL DEFAULT 0"
                )
            choice_columns = {
                str(row["name"])
                for row in self.connection.execute(
                    "PRAGMA table_info(pending_choices)"
                )
            }
            if "chat_id" not in choice_columns:
                self.connection.execute(
                    "ALTER TABLE pending_choices ADD COLUMN chat_id INTEGER"
                )
            if "message_id" not in choice_columns:
                self.connection.execute(
                    "ALTER TABLE pending_choices ADD COLUMN message_id INTEGER"
                )
            settings_columns = {
                str(row["name"])
                for row in self.connection.execute(
                    "PRAGMA table_info(conversation_settings)"
                )
            }
            for new_column, column_type in {
                "devin_mode": "TEXT",
                "local_model": "TEXT",
                "thought_level": "TEXT",
                "repos": "TEXT",
                "platform": "TEXT",
                "tags": "TEXT",
                "secret_ids": "TEXT",
                "knowledge_ids": "TEXT",
                "snapshot_id": "TEXT",
                "acu_limit": "INTEGER",
                "unlisted": "INTEGER",
                "idempotent": "INTEGER",
                "rate_limit_policy": "TEXT",
                "fallback_model": "TEXT",
            }.items():
                if new_column not in settings_columns:
                    self.connection.execute(
                        "ALTER TABLE conversation_settings "
                        f"ADD COLUMN {new_column} {column_type}"
                    )
            message_index_columns = {
                str(row["name"])
                for row in self.connection.execute(
                    "PRAGMA table_info(message_index)"
                )
            }
            if "created_at" not in message_index_columns:
                self.connection.execute(
                    "ALTER TABLE message_index ADD COLUMN created_at REAL"
                )
                self.connection.execute(
                    "UPDATE message_index SET created_at = ? "
                    "WHERE created_at IS NULL",
                    (time.time(),),
                )
            legacy_table = self.connection.execute(
                """
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'chat_sessions'
                """
            ).fetchone()
            if legacy_table is not None:
                self._migrate_legacy_sessions()
            self.connection.execute(
                "DELETE FROM message_index WHERE created_at < ?",
                (time.time() - 30 * 86400,),
            )
            # Indexed after the column migrations above: some keys live on
            # columns added by ALTER TABLE on legacy databases.
            self.connection.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_conversations_chat_updated
                    ON conversations(chat_id, updated_at);
                CREATE INDEX IF NOT EXISTS idx_conversations_updated
                    ON conversations(updated_at);
                CREATE INDEX IF NOT EXISTS idx_history_conv_id
                    ON session_history(conv_key, id);
                CREATE INDEX IF NOT EXISTS idx_choices_conv_message
                    ON pending_choices(conv_key, message_id);
                CREATE INDEX IF NOT EXISTS idx_long_texts_created
                    ON long_texts(created_at);
                CREATE INDEX IF NOT EXISTS idx_processed_updates_seen
                    ON processed_updates(seen_at);
                CREATE INDEX IF NOT EXISTS idx_message_index_created
                    ON message_index(created_at);
                """
            )

    def _migrate_legacy_sessions(self) -> None:
        rows = self.connection.execute(
            """
            SELECT chat_id, devin_session_id, last_message_id
            FROM chat_sessions
            """
        ).fetchall()
        for row in rows:
            chat_id = int(row["chat_id"])
            session_id = str(row["devin_session_id"])
            conv_key = str(chat_id)
            session_url = (
                "https://app.devin.ai/sessions/"
                f"{session_id.removeprefix('devin-')}"
            )
            timestamp = time.time()
            exists = self.connection.execute(
                "SELECT 1 FROM conversations WHERE conv_key = ?",
                (conv_key,),
            ).fetchone()
            if exists is None:
                self.connection.execute(
                    """
                    INSERT INTO conversations(
                        conv_key, chat_id, thread_id, session_id, session_url,
                        title, last_event_id, created_at, last_user_text,
                        last_user_message_id, updated_at
                    ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, NULL, NULL, ?)
                    """,
                    (
                        conv_key,
                        chat_id,
                        session_id,
                        session_url,
                        "Telegram conversation",
                        row["last_message_id"],
                        timestamp,
                        timestamp,
                    ),
                )
            self.connection.execute(
                """
                INSERT INTO session_history(
                    conv_key, session_id, session_url, title, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    conv_key,
                    session_id,
                    session_url,
                    "Telegram conversation",
                    timestamp,
                ),
            )
        self.connection.execute("DROP TABLE chat_sessions")

    def close(self) -> None:
        with self.lock:
            self._closed = True
            self.connection.close()

    def get_conversation(self, conv_key: str) -> Conversation | None:
        with self.lock:
            row = self.connection.execute(
                "SELECT * FROM conversations WHERE conv_key = ?",
                (conv_key,),
            ).fetchone()
        return self._conversation(row)

    def save_conversation(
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
        created_at: float | None = None,
    ) -> None:
        timestamp = time.time() if created_at is None else created_at
        with self.lock, self.connection:
            self.connection.execute(
                "DELETE FROM pending_choices WHERE conv_key = ?",
                (conv_key,),
            )
            self.connection.execute(
                """
                INSERT INTO conversations(
                    conv_key, chat_id, thread_id, session_id, session_url,
                    title, title_pending, last_event_id, created_at, last_user_text,
                    last_user_message_id, last_pr_url, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conv_key) DO UPDATE SET
                    chat_id = excluded.chat_id,
                    thread_id = excluded.thread_id,
                    session_id = excluded.session_id,
                    session_url = excluded.session_url,
                    title = excluded.title,
                    title_pending = excluded.title_pending,
                    last_event_id = excluded.last_event_id,
                    last_user_text = excluded.last_user_text,
                    last_user_message_id = excluded.last_user_message_id,
                    last_pr_url = excluded.last_pr_url,
                    -- an interrupted-turn marker belongs to the session it
                    -- was sent to: swapping sessions must not replay the
                    -- old prompt into the replacement
                    pending_prompt = CASE
                        WHEN conversations.session_id = excluded.session_id
                        THEN conversations.pending_prompt ELSE NULL END,
                    updated_at = excluded.updated_at
                """,
                (
                    conv_key,
                    chat_id,
                    thread_id,
                    session_id,
                    session_url,
                    title,
                    int(title_pending),
                    last_event_id,
                    timestamp,
                    last_user_text,
                    last_user_message_id,
                    last_pr_url,
                    timestamp,
                ),
            )

    def update_conversation(
        self,
        conv_key: str,
        session_id: str,
        *,
        title: str | None = None,
        title_pending: bool | None = None,
        last_event_id: str | None = None,
        last_user_text: str | None = None,
        last_user_message_id: object = UNSET,
        last_pr_url: str | None = None,
    ) -> None:
        assignments: list[str] = []
        values: list[object] = []
        if title is not None:
            assignments.append("title = ?")
            values.append(title)
        if title_pending is not None:
            assignments.append("title_pending = ?")
            values.append(int(title_pending))
        if last_event_id is not None:
            assignments.append("last_event_id = ?")
            values.append(last_event_id)
        if last_user_text is not None:
            assignments.append("last_user_text = ?")
            values.append(last_user_text)
        if last_user_message_id is not UNSET:
            assignments.append("last_user_message_id = ?")
            values.append(last_user_message_id)
        if last_pr_url is not None:
            assignments.append("last_pr_url = ?")
            values.append(last_pr_url)
        if not assignments:
            return
        values.append(time.time())
        assignments.append("updated_at = ?")
        values.extend((conv_key, session_id))
        with self.lock, self.connection:
            self.connection.execute(
                f"UPDATE conversations SET {', '.join(assignments)} "
                "WHERE conv_key = ? AND session_id = ?",
                values,
            )
            if title is not None:
                self.connection.execute(
                    "UPDATE session_history SET title = ? "
                    "WHERE conv_key = ? AND session_id = ?",
                    (title, conv_key, session_id),
                )
            if title_pending is not None:
                self.connection.execute(
                    "UPDATE session_history SET title_pending = ? "
                    "WHERE conv_key = ? AND session_id = ?",
                    (int(title_pending), conv_key, session_id),
                )

    def set_pending_prompt(
        self, conv_key: str, session_id: str, prompt: str | None
    ) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "UPDATE conversations SET pending_prompt = ? "
                "WHERE conv_key = ? AND session_id = ?",
                (prompt, conv_key, session_id),
            )

    def clear_conversation(self, conv_key: str, session_id: str) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "DELETE FROM conversations WHERE conv_key = ? AND session_id = ?",
                (conv_key, session_id),
            )

    def get_conversation_for_chat(self, chat_id: int) -> Conversation | None:
        with self.lock:
            row = self.connection.execute(
                "SELECT * FROM conversations WHERE chat_id = ? "
                "ORDER BY updated_at DESC, created_at DESC LIMIT 1",
                (chat_id,),
            ).fetchone()
        return self._conversation(row)

    def get_conversation_for_session(
        self, session_id: str
    ) -> Conversation | None:
        with self.lock:
            row = self.connection.execute(
                "SELECT * FROM conversations WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return self._conversation(row) if row is not None else None

    def list_recent_conversations(self, since: float) -> list[Conversation]:
        with self.lock:
            rows = self.connection.execute(
                "SELECT * FROM conversations WHERE updated_at >= ? "
                "ORDER BY updated_at",
                (since,),
            ).fetchall()
        return [
            conversation
            for row in rows
            if (conversation := self._conversation(row)) is not None
        ]

    def list_conversations(self) -> list[Conversation]:
        # every conversation regardless of age — callers that must not miss
        # old rows (the cloud backlog sweep) shouldn't fake it with since=0
        return self.list_recent_conversations(0)

    def count_conversations_for_chat(self, chat_id: int) -> int:
        with self.lock:
            row = self.connection.execute(
                "SELECT COUNT(*) AS count FROM conversations WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
        return int(row["count"]) if row is not None else 0

    @staticmethod
    def settings_key(conv_key: str) -> str:
        """Where settings writes go: chat level, so they persist across topics.
        Per-topic rows still exist as overrides (see get_settings)."""
        return conv_key.split(":", 1)[0]

    def get_settings(self, conv_key: str) -> ConversationSettings:
        """Topic settings inherit unset fields from the chat-level row, so a
        setting made once in a chat applies to every new topic."""
        chat_key = Store.settings_key(conv_key)
        rows: dict[str, sqlite3.Row] = {}
        with self.lock:
            for key in {conv_key, chat_key}:
                row = self.connection.execute(
                    "SELECT silent, drafts, status_timer, default_playbook, "
                    "devin_mode, local_model, thought_level, repos, platform, "
                    "tags, secret_ids, knowledge_ids, snapshot_id, acu_limit, "
                    "unlisted, idempotent, rate_limit_policy, fallback_model "
                    "FROM conversation_settings WHERE conv_key = ?",
                    (key,),
                ).fetchone()
                if row is not None:
                    rows[key] = row
        topic = rows.get(conv_key)
        chat = rows.get(chat_key) if chat_key != conv_key else None
        if topic is None and chat is None:
            return ConversationSettings()

        def pick(field: str) -> object:
            if topic is not None:
                value = topic[field]
                # NULL means unset; silent is the exception — its column
                # defaults to 0, so an explicit off is indistinguishable
                # from unset and inherits instead
                if value is not None and (field != "silent" or value):
                    return value
            if chat is not None:
                return chat[field]
            return topic[field] if topic is not None else None

        return ConversationSettings(
            silent=bool(pick("silent")),
            drafts=None if pick("drafts") is None else bool(pick("drafts")),
            status_timer=(
                None if pick("status_timer") is None else bool(pick("status_timer"))
            ),
            default_playbook=(
                None if pick("default_playbook") is None else str(pick("default_playbook"))
            ),
            devin_mode=(
                None if pick("devin_mode") is None else str(pick("devin_mode"))
            ),
            local_model=(
                None if pick("local_model") is None else str(pick("local_model"))
            ),
            thought_level=(
                None
                if pick("thought_level") is None
                else str(pick("thought_level"))
            ),
            repos=None if pick("repos") is None else str(pick("repos")),
            platform=(
                None if pick("platform") is None else str(pick("platform"))
            ),
            tags=None if pick("tags") is None else str(pick("tags")),
            secret_ids=(
                None if pick("secret_ids") is None else str(pick("secret_ids"))
            ),
            knowledge_ids=(
                None
                if pick("knowledge_ids") is None
                else str(pick("knowledge_ids"))
            ),
            snapshot_id=(
                None if pick("snapshot_id") is None else str(pick("snapshot_id"))
            ),
            acu_limit=(
                None if pick("acu_limit") is None else int(pick("acu_limit"))
            ),
            unlisted=(
                None if pick("unlisted") is None else bool(pick("unlisted"))
            ),
            idempotent=(
                None if pick("idempotent") is None else bool(pick("idempotent"))
            ),
            rate_limit_policy=(
                None
                if pick("rate_limit_policy") is None
                else str(pick("rate_limit_policy"))
            ),
            fallback_model=(
                None
                if pick("fallback_model") is None
                else str(pick("fallback_model"))
            ),
        )

    def update_chat_settings(self, conv_key: str, **fields: object) -> None:
        """Write settings chat-wide and clear the same fields on the invoking
        topic's row, so a stale per-topic override can't shadow the change."""
        self.update_settings(Store.settings_key(conv_key), **fields)
        if ":" in conv_key:
            self.update_settings(conv_key, **{field: None for field in fields})

    def update_settings(self, conv_key: str, **fields: object) -> None:
        allowed = {
            "silent",
            "drafts",
            "status_timer",
            "default_playbook",
            "devin_mode",
            "local_model",
            "thought_level",
            "repos",
            "platform",
            "tags",
            "secret_ids",
            "knowledge_ids",
            "snapshot_id",
            "acu_limit",
            "unlisted",
            "idempotent",
            "rate_limit_policy",
            "fallback_model",
        }
        if not fields or any(key not in allowed for key in fields):
            raise ValueError("Unknown conversation setting")
        # Write only the supplied columns so concurrent single-field updates
        # (a settings callback vs /repos) can't clobber each other's reads.
        with self.lock, self.connection:
            self.connection.execute(
                "INSERT OR IGNORE INTO conversation_settings(conv_key, silent) "
                "VALUES (?, 0)",
                (conv_key,),
            )
            assignments = ", ".join(f"{key} = ?" for key in fields)
            params = [
                int(value) if isinstance(value, bool) else value
                for value in fields.values()
            ]
            self.connection.execute(
                f"UPDATE conversation_settings SET {assignments} "
                "WHERE conv_key = ?",
                (*params, conv_key),
            )

    def get_access_request(self, user_id: int) -> AccessRequest | None:
        with self.lock:
            row = self.connection.execute(
                "SELECT * FROM access_requests WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None:
            return None
        return AccessRequest(
            user_id=int(row["user_id"]),
            username=None if row["username"] is None else str(row["username"]),
            first_name=None if row["first_name"] is None else str(row["first_name"]),
            status=str(row["status"]),
            requested_at=float(row["requested_at"]),
            decided_at=None if row["decided_at"] is None else float(row["decided_at"]),
            decided_by=None if row["decided_by"] is None else int(row["decided_by"]),
        )

    def save_access_request(
        self,
        user_id: int,
        username: str | None,
        first_name: str | None,
    ) -> AccessRequest:
        timestamp = time.time()
        with self.lock, self.connection:
            self.connection.execute(
                """
                INSERT INTO access_requests(
                    user_id, username, first_name, status, requested_at,
                    decided_at, decided_by
                ) VALUES (?, ?, ?, 'requested', ?, NULL, NULL)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    first_name = excluded.first_name,
                    status = 'requested',
                    requested_at = excluded.requested_at,
                    decided_at = NULL,
                    decided_by = NULL
                """,
                (user_id, username, first_name, timestamp),
            )
        return self.get_access_request(user_id) or AccessRequest(
            user_id, username, first_name, "requested", timestamp, None, None
        )

    def decide_access_request(
        self,
        user_id: int,
        status: str,
        decided_by: int,
    ) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                """
                UPDATE access_requests
                SET status = ?, decided_at = ?, decided_by = ?
                WHERE user_id = ?
                """,
                (status, time.time(), decided_by, user_id),
            )

    def bump_user_stats(self, user_id: int, *, messages: int = 0, sessions: int = 0) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                """
                INSERT INTO user_stats(user_id, messages, sessions, last_seen_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    messages = messages + excluded.messages,
                    sessions = sessions + excluded.sessions,
                    last_seen_at = excluded.last_seen_at
                """,
                (user_id, messages, sessions, time.time()),
            )

    def get_user_stats(self, user_id: int) -> UserStats:
        with self.lock:
            row = self.connection.execute(
                "SELECT messages, sessions, last_seen_at FROM user_stats WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None:
            return UserStats()
        return UserStats(int(row["messages"]), int(row["sessions"]), float(row["last_seen_at"]))

    def list_access_requests(self, status: str = "approved") -> list[AccessRequest]:
        with self.lock:
            rows = self.connection.execute(
                "SELECT * FROM access_requests WHERE status = ? ORDER BY user_id",
                (status,),
            ).fetchall()
        return [
            AccessRequest(
                user_id=int(row["user_id"]),
                username=None if row["username"] is None else str(row["username"]),
                first_name=None if row["first_name"] is None else str(row["first_name"]),
                status=str(row["status"]),
                requested_at=float(row["requested_at"]),
                decided_at=(
                    None if row["decided_at"] is None else float(row["decided_at"])
                ),
                decided_by=(
                    None if row["decided_by"] is None else int(row["decided_by"])
                ),
            )
            for row in rows
        ]

    def index_message(self, chat_id: int, message_id: int, conv_key: str) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                """
                INSERT INTO message_index(chat_id, message_id, conv_key, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id, message_id) DO UPDATE SET
                    conv_key = excluded.conv_key,
                    created_at = excluded.created_at
                """,
                (chat_id, message_id, conv_key, time.time()),
            )

    def conv_key_for_message(self, chat_id: int, message_id: int) -> str | None:
        with self.lock:
            row = self.connection.execute(
                """
                SELECT conv_key FROM message_index
                WHERE chat_id = ? AND message_id = ?
                """,
                (chat_id, message_id),
            ).fetchone()
        return None if row is None else str(row["conv_key"])

    def cleanup_message_index(self, max_age_seconds: float = 30 * 86400) -> None:
        cutoff = time.time() - max_age_seconds
        with self.lock, self.connection:
            self.connection.execute(
                "DELETE FROM message_index WHERE created_at < ?",
                (cutoff,),
            )

    def add_history(
        self,
        *,
        conv_key: str,
        session_id: str,
        session_url: str,
        title: str,
        title_pending: bool = False,
        created_at: float | None = None,
    ) -> int:
        timestamp = time.time() if created_at is None else created_at
        with self.lock, self.connection:
            cursor = self.connection.execute(
                """
                INSERT INTO session_history(
                    conv_key, session_id, session_url, title, created_at,
                    title_pending
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    conv_key,
                    session_id,
                    session_url,
                    title,
                    timestamp,
                    int(title_pending),
                ),
            )
            return int(cursor.lastrowid)

    def update_history_title(self, conv_key: str, session_id: str, title: str) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                """
                UPDATE session_history
                SET title = ?, title_pending = 0
                WHERE conv_key = ? AND session_id = ?
                """,
                (title, conv_key, session_id),
            )

    def list_history(self, conv_key: str, limit: int = 10) -> list[HistoryEntry]:
        with self.lock:
            rows = self.connection.execute(
                """
                SELECT id, conv_key, session_id, session_url, title, created_at,
                    title_pending
                FROM session_history
                WHERE conv_key = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (conv_key, limit),
            ).fetchall()
        return [
            HistoryEntry(
                id=int(row["id"]),
                conv_key=str(row["conv_key"]),
                session_id=str(row["session_id"]),
                session_url=str(row["session_url"]),
                title=str(row["title"]),
                created_at=float(row["created_at"]),
                title_pending=bool(row["title_pending"]),
            )
            for row in rows
        ]

    def mark_update_seen(self, update_id: int, payload: str | None = None) -> bool:
        now = time.time()
        with self.lock, self.connection:
            if now - self._last_processed_prune >= 3600:
                self._last_processed_prune = now
                self.connection.execute(
                    "DELETE FROM processed_updates WHERE seen_at < ?",
                    (now - 86400,),
                )
            try:
                self.connection.execute(
                    "INSERT INTO processed_updates(update_id, seen_at) VALUES (?, ?)",
                    (update_id, now),
                )
                if payload is not None:
                    # same transaction as the dedupe marker: a restart
                    # between mark and enqueue can't strand the update
                    self.connection.execute(
                        "INSERT INTO pending_updates(update_id, payload, seen_at)"
                        " VALUES (?, ?, ?)",
                        (update_id, payload, now),
                    )
            except sqlite3.IntegrityError:
                return False
        return True

    def unmark_update_seen(self, update_id: int) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "DELETE FROM processed_updates WHERE update_id = ?",
                (update_id,),
            )
            self.connection.execute(
                "DELETE FROM pending_updates WHERE update_id = ?",
                (update_id,),
            )

    def delete_pending_update(self, update_id: int) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "DELETE FROM pending_updates WHERE update_id = ?",
                (update_id,),
            )

    def list_pending_updates(self) -> list[Mapping[str, object]]:
        now = time.time()
        with self.lock, self.connection:
            # stale pending rows are dropped, not replayed — a day-old
            # update dispatching out of context is worse than losing it
            self.connection.execute(
                "DELETE FROM pending_updates WHERE seen_at < ?",
                (now - 86400,),
            )
            rows = self.connection.execute(
                "SELECT payload FROM pending_updates ORDER BY update_id",
            ).fetchall()
        updates: list[Mapping[str, object]] = []
        for row in rows:
            try:
                value = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            if isinstance(value, dict):
                updates.append(value)
        return updates

    def add_choice(
        self,
        choice_id: str,
        conv_key: str,
        session_id: str,
        chat_id: int,
        option_text: str,
        message_id: int | None = None,
    ) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                """
                INSERT OR REPLACE INTO pending_choices(
                    choice_id, conv_key, session_id, chat_id, option_text,
                    created_at, message_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    choice_id,
                    conv_key,
                    session_id,
                    chat_id,
                    option_text,
                    time.time(),
                    message_id,
                ),
            )

    def get_choice(self, choice_id: str) -> tuple[str, str, int, str] | None:
        with self.lock:
            row = self.connection.execute(
                """
                SELECT conv_key, session_id, chat_id, option_text
                FROM pending_choices WHERE choice_id = ?
                """,
                (choice_id,),
            ).fetchone()
        if row is None:
            return None
        chat_id = row["chat_id"]
        if not isinstance(chat_id, int):
            return None
        return (
            str(row["conv_key"]),
            str(row["session_id"]),
            chat_id,
            str(row["option_text"]),
        )

    def list_choices(
        self,
        conv_key: str,
        message_id: int | None = None,
    ) -> list[tuple[str, str]]:
        where = "conv_key = ?"
        values: tuple[object, ...] = (conv_key,)
        if message_id is not None:
            where += " AND message_id = ?"
            values += (message_id,)
        with self.lock:
            rows = self.connection.execute(
                f"""
                SELECT choice_id, option_text
                FROM pending_choices
                WHERE {where}
                ORDER BY rowid
                """,
                values,
            ).fetchall()
        return [(str(row["choice_id"]), str(row["option_text"])) for row in rows]

    def list_choice_messages(self, conv_key: str) -> list[int]:
        with self.lock:
            rows = self.connection.execute(
                """
                SELECT DISTINCT message_id
                FROM pending_choices
                WHERE conv_key = ? AND message_id IS NOT NULL
                ORDER BY message_id
                """,
                (conv_key,),
            ).fetchall()
        return [int(row["message_id"]) for row in rows]

    def delete_choices(self, conv_key: str) -> None:
        # option-group reset — permission prompts survive: their rows map
        # to live ACP requests that still need an answer
        with self.lock, self.connection:
            self.connection.execute(
                "DELETE FROM pending_choices WHERE conv_key = ? "
                "AND substr(option_text, 1, 11) != '__cmd:perm:'",
                (conv_key,),
            )

    def delete_choices_for_message(
        self, conv_key: str, message_id: int
    ) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "DELETE FROM pending_choices "
                "WHERE conv_key = ? AND message_id = ?",
                (conv_key, message_id),
            )

    def add_long_text(
        self,
        token: str,
        conv_key: str,
        chat_id: int,
        text: str,
    ) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                """
                INSERT OR REPLACE INTO long_texts(
                    token, conv_key, chat_id, text, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (token, conv_key, chat_id, text, time.time()),
            )

    def get_long_text(self, token: str) -> tuple[str, int, str, str] | None:
        with self.lock:
            row = self.connection.execute(
                """
                SELECT conv_key, chat_id, text, token
                FROM long_texts WHERE token = ?
                """,
                (token,),
            ).fetchone()
        if row is None:
            return None
        return str(row["conv_key"]), int(row["chat_id"]), str(row["text"]), str(row["token"])

    def delete_long_text(self, token: str) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "DELETE FROM long_texts WHERE token = ?",
                (token,),
            )

    def cleanup_long_texts(self, max_age_seconds: float = 7 * 86400) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "DELETE FROM long_texts WHERE created_at < ?",
                (time.time() - max_age_seconds,),
            )

    def append_local_event(
        self,
        session_id: str,
        event_id: str,
        timestamp: str | None,
        message: str,
    ) -> None:
        with self.lock:
            # a straggler emit can outlive aclose() during shutdown — the
            # notice is best-effort, drop it instead of crashing on the
            # closed connection
            if self._closed:
                return
            with self.connection:
                self.connection.execute(
                    "INSERT OR REPLACE INTO local_events"
                    " (session_id, event_id, timestamp, message, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (session_id, event_id, timestamp, message, time.time()),
                )

    def local_events(self, session_id: str) -> list[tuple[str, str | None, str]]:
        with self.lock:
            rows = self.connection.execute(
                "SELECT event_id, timestamp, message FROM local_events"
                " WHERE session_id = ? ORDER BY rowid",
                (session_id,),
            ).fetchall()
        return [(str(r[0]), r[1], str(r[2])) for r in rows]

    def count_local_events_since(
        self, session_id: str, last_event_id: str
    ) -> int:
        with self.lock:
            row = self.connection.execute(
                "SELECT COUNT(*) FROM local_events WHERE session_id = ?"
                " AND CAST(event_id AS INTEGER) > CAST(? AS INTEGER)",
                (session_id, last_event_id),
            ).fetchone()
        return int(row[0]) if row else 0

    def delete_local_events(self, session_id: str) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "DELETE FROM local_events WHERE session_id = ?", (session_id,)
            )
            # session/delete is terminal; a later poll must not resurrect it
            self.connection.execute(
                "UPDATE gh_watches SET active = 0 WHERE session_id = ?",
                (session_id,),
            )

    def cleanup_local_events(self, max_age_seconds: float = 7 * 86400) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "DELETE FROM local_events WHERE created_at < ?",
                (time.time() - max_age_seconds,),
            )

    def list_local_events_since(
        self, created_at: float, before: float
    ) -> list[tuple[str, str, float]]:
        with self.lock:
            rows = self.connection.execute(
                "SELECT session_id, message, created_at FROM local_events"
                " WHERE created_at > ? AND created_at <= ? ORDER BY created_at",
                (created_at, before),
            ).fetchall()
        return [(str(r[0]), str(r[1]), float(r[2])) for r in rows]

    def upsert_gh_watch(
        self,
        repo: str,
        pr: int,
        session_id: str,
        created_at: float | None = None,
    ) -> None:
        timestamp = time.time() if created_at is None else created_at
        with self.lock, self.connection:
            # Re-mentioning must not reset the diff baseline or report-time
            # cutoff and fire old state as new events; it only reactivates a
            # lifecycle-stopped row
            self.connection.execute(
                "INSERT INTO gh_watches"
                " (repo, pr, session_id, state_json, active, created_at)"
                " VALUES (?, ?, ?, '{}', 1, ?)"
                " ON CONFLICT(repo, pr, session_id) DO UPDATE SET active = 1",
                (repo, pr, session_id, timestamp),
            )

    def list_gh_watches(self) -> list[dict[str, object]]:
        with self.lock:
            rows = self.connection.execute(
                "SELECT repo, pr, session_id, state_json, active, created_at"
                " FROM gh_watches WHERE active = 1"
            ).fetchall()
        return [
            {
                "repo": str(r[0]),
                "pr": int(r[1]),
                "session_id": str(r[2]),
                "state_json": str(r[3]),
                "active": bool(r[4]),
                "created_at": float(r[5]),
            }
            for r in rows
        ]

    def update_gh_watch(
        self,
        repo: str,
        pr: int,
        session_id: str,
        state_json: str,
        *,
        active: bool = True,
    ) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "UPDATE gh_watches SET state_json = ?, active = ?,"
                " checked_at = ?"
                " WHERE repo = ? AND pr = ? AND session_id = ?",
                (state_json, int(active), time.time(), repo, pr, session_id),
            )

    def deactivate_gh_watch(self, repo: str, pr: int, session_id: str) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "UPDATE gh_watches SET active = 0, checked_at = ?"
                " WHERE repo = ? AND pr = ? AND session_id = ?",
                (time.time(), repo, pr, session_id),
            )

    def add_report(
        self,
        token: str,
        conv_key: str,
        chat_id: int,
        content: bytes,
        content_type: str,
    ) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                """
                INSERT INTO reports(
                    token, conv_key, chat_id, content, content_type, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (token, conv_key, chat_id, content, content_type, time.time()),
            )

    def get_report(self, token: str) -> tuple[bytes, str] | None:
        with self.lock:
            row = self.connection.execute(
                "SELECT content, content_type FROM reports WHERE token = ?", (token,)
            ).fetchone()
        return None if row is None else (bytes(row["content"]), str(row["content_type"]))

    def cleanup_reports(self, max_age_seconds: float = 30 * 86400) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "DELETE FROM reports WHERE created_at < ?",
                (time.time() - max_age_seconds,),
            )

    def get_setting(self, key: str) -> str | None:
        with self.lock:
            row = self.connection.execute(
                "SELECT value FROM settings WHERE key = ?",
                (key,),
            ).fetchone()
        return None if row is None else str(row["value"])

    def set_setting(self, key: str, value: str) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                """
                INSERT INTO settings(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def delete_setting(self, key: str) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "DELETE FROM settings WHERE key = ?",
                (key,),
            )

    @staticmethod
    def _conversation(row: sqlite3.Row | None) -> Conversation | None:
        if row is None:
            return None
        return Conversation(
            conv_key=str(row["conv_key"]),
            chat_id=int(row["chat_id"]),
            thread_id=None if row["thread_id"] is None else int(row["thread_id"]),
            session_id=str(row["session_id"]),
            session_url=str(row["session_url"]),
            title=str(row["title"]),
            title_pending=bool(row["title_pending"]),
            last_event_id=(
                None if row["last_event_id"] is None else str(row["last_event_id"])
            ),
            created_at=float(row["created_at"]),
            last_user_text=(
                None if row["last_user_text"] is None else str(row["last_user_text"])
            ),
            last_user_message_id=(
                None
                if row["last_user_message_id"] is None
                else int(row["last_user_message_id"])
            ),
            last_pr_url=(
                None if row["last_pr_url"] is None else str(row["last_pr_url"])
            ),
            updated_at=float(row["updated_at"] or row["created_at"]),
            pending_prompt=(
                None if row["pending_prompt"] is None
                else str(row["pending_prompt"])
            ),
        )
