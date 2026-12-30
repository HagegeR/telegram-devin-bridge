import os
import re
import shlex
import shutil
from functools import lru_cache
from types import NoneType
from typing import get_args

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_DOCKER_IMAGE_RE = re.compile(
    r"^(?:[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]+)?/)?"
    r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9._-]{0,127})?"
    r"(?:@sha256:[a-f0-9]{64})?$"
)
_DOCKER_MEMORY_RE = re.compile(r"^([0-9]+)([bkmg]?)$")
_DOCKER_MEMORY_UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}
_DOCKER_MEMORY_MIN = 6 * 1024**2  # docker rejects limits below 6 MiB


def _default_restart_command() -> str:
    # empty means: exit and let the supervisor (OpenRC, systemd, launchd,
    # deploy/windows/run.ps1, Docker) respawn the process
    if (
        os.name == "posix"
        and os.geteuid() == 0
        and os.path.isdir("/run/openrc")
        and shutil.which("rc-service")
    ):
        return (
            "nohup sh -c 'sleep 1; rc-service telegram-devin-bridge restart' "
            ">/dev/null 2>&1 &"
        )
    return ""


class Settings(BaseSettings):
    telegram_bot_token: str
    telegram_webhook_secret: str | None = None
    devin_api_key: str
    devin_service_user_api_key: str | None = None
    devin_org_id: str | None = None
    public_base_url: str | None = None
    database_path: str = "./bridge.sqlite3"
    devin_api_base_url: str = "https://api.devin.ai"
    devin_max_acu_limit: int = 3
    devin_poll_seconds: float = 5
    devin_poll_fast_seconds: float = 1
    devin_watch_timeout_seconds: float = 1800
    devin_active_watch_timeout_seconds: float = 86400
    devin_settle_seconds: float = 30
    devin_status_after_seconds: float = 8
    devin_session_instructions: str = ""
    devin_local_cli: str = "devin"
    devin_local_cwd: str | None = None
    telegram_debounce_seconds: float = 1.5
    telegram_queue_while_busy: bool = True
    telegram_long_reply_chars: int = 3500
    telegram_rate_limit_per_minute: int = 20
    telegram_mode: str = "webhook"
    telegram_rich_messages: bool = True
    telegram_drafts: bool = False
    telegram_images_as_documents: str = "auto"
    telegram_allowed_chat_ids: str = ""
    telegram_allowed_users: str = ""
    telegram_allow_all_users: bool = False
    telegram_free_response_chats: str = ""
    telegram_home_channel: int | None = None
    telegram_notification_mode: str = "important"
    notify_secret: str | None = None
    doctor_secret: str | None = None
    admin_secret: str | None = None
    admin_env_allowlist: str = (
        "DEVIN_SESSION_INSTRUCTIONS,DEVIN_MAX_ACU_LIMIT,DEVIN_POLL_SECONDS,"
        "DEVIN_POLL_FAST_SECONDS,DEVIN_WATCH_TIMEOUT_SECONDS,"
        "DEVIN_SETTLE_SECONDS,DEVIN_STATUS_AFTER_SECONDS,"
        "TELEGRAM_RICH_MESSAGES,TELEGRAM_DRAFTS,TELEGRAM_IMAGES_AS_DOCUMENTS,"
        # TRANSCRIPTION_COMMAND, TRANSCRIPTION_DOCKER_IMAGE, WHISPER_CPP_BIN,
        # WHISPER_CPP_MODEL and DEVIN_LOCAL_CLI are deliberately excluded: each
        # picks the program that runs (exec vector). Root-only, never settable.
        "TRANSCRIPTION_BACKEND,TRANSCRIPTION_MODEL,TRANSCRIPTION_LANGUAGE,"
        "TRANSCRIPTION_ALLOWED_LANGUAGES,TRANSCRIPTION_DOCKER_MEMORY,"
        "WHISPER_CPP_FAST,WHISPER_CPP_EXTRA_ARGS,"
        "TELEGRAM_NOTIFICATION_MODE,"
        "TELEGRAM_FREE_RESPONSE_CHATS,TELEGRAM_ALLOWED_CHAT_IDS,"
        "TELEGRAM_ALLOWED_USERS,TELEGRAM_DEBOUNCE_SECONDS,"
        "TELEGRAM_QUEUE_WHILE_BUSY,TELEGRAM_LONG_REPLY_CHARS,"
        "TELEGRAM_RATE_LIMIT_PER_MINUTE,BOT_USERNAME,"
        "CRAWL_SITES"
    )
    admin_log_path: str = "/var/log/telegram-devin-bridge.log"
    admin_restart_command: str = Field(default_factory=_default_restart_command)
    admin_env_path: str = ".env"
    bot_username: str | None = None
    telegram_admin_user_ids: str = ""
    telegram_local_user_ids: str = ""
    transcription_api_key: str | None = None
    transcription_base_url: str = "https://api.openai.com/v1"
    transcription_backend: str = "api"
    transcription_model: str = "whisper-1"
    transcription_language: str | None = None
    transcription_allowed_languages: str = ""
    whisper_cpp_bin: str = "whisper-cli"
    whisper_cpp_model: str = "/opt/whisper.cpp/models/ggml-base.en.bin"
    transcription_command: str = ""
    transcription_docker_image: str = ""
    transcription_docker_memory: str = "400m"
    whisper_cpp_fast: bool = True
    whisper_cpp_extra_args: str = ""
    telegram_attach_voice: bool = False
    crawl_sites: str = ""
    github_token: str | None = None
    gh_watch_enabled: bool = True
    gh_watch_interval_seconds: float = 180
    gh_watch_bin: str = "gh"
    self_update_command: str = "sh deploy/self-update.sh"

    model_config = SettingsConfigDict(env_file=".env", env_prefix="", extra="ignore")

    @model_validator(mode="before")
    @classmethod
    def empty_string_means_unset(cls, values: object) -> object:
        # an empty `KEY=` in .env or the environment reads as unset for every
        # optional variable, never as the empty string
        if not isinstance(values, dict):
            return values
        optional = {
            name
            for name, field in cls.model_fields.items()
            if NoneType in get_args(field.annotation)
        }
        return {
            key: None if value == "" and key in optional else value
            for key, value in values.items()
        }

    @model_validator(mode="after")
    def validate_transport(self) -> "Settings":
        if self.telegram_mode not in {"webhook", "polling"}:
            raise ValueError("telegram_mode must be webhook or polling")
        if self.telegram_mode == "webhook":
            if not self.public_base_url:
                raise ValueError("public_base_url is required in webhook mode")
            if not self.telegram_webhook_secret:
                raise ValueError(
                    "telegram_webhook_secret is required in webhook mode"
                )
        return self

    @model_validator(mode="after")
    def validate_image_delivery_mode(self) -> "Settings":
        self.telegram_images_as_documents = self.telegram_images_as_documents.casefold()
        if self.telegram_images_as_documents not in {"auto", "true", "false"}:
            raise ValueError(
                "telegram_images_as_documents must be auto, true, or false"
            )
        self.transcription_backend = self.transcription_backend.casefold()
        if self.transcription_backend not in {
            "api",
            "local",
            "whispercpp",
            "command",
            "docker",
        }:
            raise ValueError(
                "transcription_backend must be api, local, whispercpp, "
                "command, or docker"
            )
        if self.transcription_backend == "command":
            try:
                argv = shlex.split(self.transcription_command)
            except ValueError as exc:
                raise ValueError(f"transcription_command is malformed: {exc}") from exc
            if not argv:
                raise ValueError(
                    "transcription_command must be set when "
                    "transcription_backend=command"
                )
        if (
            self.transcription_backend == "docker"
            and not self.transcription_docker_image.strip()
        ):
            raise ValueError(
                "transcription_docker_image must be set when "
                "transcription_backend=docker"
            )
        image = self.transcription_docker_image = self.transcription_docker_image.strip()
        if image and not _DOCKER_IMAGE_RE.fullmatch(image):
            raise ValueError(
                "transcription_docker_image is not a valid image reference: "
                f"{image!r}"
            )
        memory = self.transcription_docker_memory = (
            self.transcription_docker_memory.strip()
        )
        match = _DOCKER_MEMORY_RE.fullmatch(memory)
        if match is None:
            raise ValueError(
                "transcription_docker_memory must look like docker's "
                f"<number>[b|k|m|g], got {memory!r}"
            )
        if int(match[1]) * _DOCKER_MEMORY_UNITS[match[2]] < _DOCKER_MEMORY_MIN:
            raise ValueError(
                f"transcription_docker_memory must be at least 6m, got {memory!r}"
            )
        return self

    @model_validator(mode="after")
    def validate_id_lists(self) -> "Settings":
        for field_name, property_name in (
            ("telegram_allowed_chat_ids", "allowed_chat_ids"),
            ("telegram_allowed_users", "allowed_users"),
            ("telegram_free_response_chats", "free_response_chats"),
            ("telegram_admin_user_ids", "admin_user_ids"),
            ("telegram_local_user_ids", "local_user_ids"),
        ):
            try:
                getattr(self, property_name)
            except ValueError as exc:
                raise ValueError(
                    f"{field_name} must be a comma-separated list of integers "
                    "(optionally id:label)"
                ) from exc
        return self

    @model_validator(mode="after")
    def validate_crawl_sites(self) -> "Settings":
        from app.crawlers import CRAWLER_NAMES

        unknown = self.crawl_site_set - frozenset(CRAWLER_NAMES)
        if unknown:
            raise ValueError(
                "crawl_sites has unknown crawlers: "
                f"{', '.join(sorted(unknown))} "
                f"(available: {', '.join(CRAWLER_NAMES)})"
            )
        return self

    @model_validator(mode="after")
    def validate_transcription_allowed_languages(self) -> "Settings":
        from app.transcription import WHISPER_LANGUAGE_CODES

        unknown = self.transcription_allowed_language_set - WHISPER_LANGUAGE_CODES
        if unknown:
            raise ValueError(
                "transcription_allowed_languages has unknown Whisper language "
                f"codes: {', '.join(sorted(unknown))}"
            )
        return self

    @model_validator(mode="after")
    def validate_whisper_cpp_extra_args(self) -> "Settings":
        try:
            tokens = shlex.split(self.whisper_cpp_extra_args)
        except ValueError:
            raise ValueError("whisper_cpp_extra_args has unbalanced quotes")
        for token in tokens:
            if (
                token in {"-f", "--file", "-m", "--model"}
                or token.startswith(("-o", "--output"))
            ):
                raise ValueError(
                    f"whisper_cpp_extra_args may not contain {token}"
                )
        return self

    @staticmethod
    def _csv_labels(value: str) -> dict[int, str]:
        labels: dict[int, str] = {}
        for item in value.split(","):
            if item.strip():
                user_id, _, label = item.partition(":")
                labels[int(user_id.strip())] = label.strip()
        return labels

    @classmethod
    def _csv_ints(cls, value: str) -> frozenset[int]:
        return frozenset(cls._csv_labels(value))

    @property
    def allowed_user_labels(self) -> dict[int, str]:
        return self._csv_labels(self.telegram_allowed_users)

    @property
    def allowed_chat_ids(self) -> frozenset[int]:
        return self._csv_ints(self.telegram_allowed_chat_ids)

    @property
    def allowed_users(self) -> frozenset[int]:
        return self._csv_ints(self.telegram_allowed_users)

    @property
    def free_response_chats(self) -> frozenset[int]:
        return self._csv_ints(self.telegram_free_response_chats)

    @property
    def admin_user_ids(self) -> frozenset[int]:
        return self._csv_ints(self.telegram_admin_user_ids) or self.allowed_users

    @property
    def local_user_ids(self) -> frozenset[int]:
        return self._csv_ints(self.telegram_local_user_ids)

    @property
    def local_operator_ids(self) -> frozenset[int]:
        return self.local_user_ids | self.admin_user_ids

    @property
    def admin_env_keys(self) -> frozenset[str]:
        return frozenset(
            item.strip().upper()
            for item in self.admin_env_allowlist.split(",")
            if item.strip()
        )

    @property
    def whisper_cpp_extra_argv(self) -> list[str]:
        return shlex.split(self.whisper_cpp_extra_args)

    @property
    def crawl_site_set(self) -> frozenset[str]:
        return frozenset(
            site.strip().casefold()
            for site in self.crawl_sites.split(",")
            if site.strip()
        )

    @property
    def transcription_allowed_language_set(self) -> frozenset[str]:
        return frozenset(
            code.strip().casefold()
            for code in self.transcription_allowed_languages.split(",")
            if code.strip()
        )

    @property
    def transcription_enabled(self) -> bool:
        return self.transcription_backend in {
            "local",
            "whispercpp",
            "command",
            "docker",
        } or bool(self.transcription_api_key)


@lru_cache
def get_settings() -> Settings:
    return Settings()
