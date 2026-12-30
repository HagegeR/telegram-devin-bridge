<div align="center">

![Telegram–Devin Bridge](docs/assets/banner.jpg)

# Telegram–Devin Bridge

**Run Devin AI sessions from a Telegram chat.**
Each DM or forum topic gets its own Devin session; replies stream back as rich Telegram messages.

[![Python](https://img.shields.io/badge/python-%E2%89%A5%203.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Code style: Ruff](https://img.shields.io/badge/code%20style-Ruff-261230?logo=ruff&logoColor=white)](https://docs.astral.sh/ruff/)
[![CI](https://github.com/HagegeR/telegram-devin-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/HagegeR/telegram-devin-bridge/actions/workflows/ci.yml)

</div>

---

## Features

- **Session per conversation** — every DM or forum topic maps to an active Devin session, with SQLite history to `/resume` older ones.
- **Rich replies** — Devin's answers arrive as Telegram rich Markdown with inline `OPTIONS:` buttons, PR cards, and image/document attachments.
- **Media in both directions** — photos, documents, voice, audio, and video up to 20 MB are uploaded to Devin; artifacts come back as photos or files.
- **Voice transcription** — Whisper API, faster-whisper, whisper.cpp, an external command, or a bounded Docker sidecar (e.g. Moonshine).
- **Chat-app behavior** — turn debounce, per-user rate limiting, typing indicators and drafts, queued turns while Devin is busy.
- **Access control** — user/chat allowlists, admin approval flow, a narrower local-session operator role, per-chat free-response mode.
- **Ops built in** — diagnostics endpoint, narrow HTTP admin API, notifications webhook, and `/update` self-updates from Telegram.
- **Deploy anywhere** — webhook behind Tailscale Funnel/HTTPS, or long polling with no public URL at all; OpenRC, systemd, launchd (macOS), Windows, Docker, and Fly.io supported.

## How it works

```mermaid
flowchart LR
    U([Telegram user]) -->|message| B[FastAPI bridge]
    B -->|"create / message session"| D[(Devin API)]
    D -->|"status + replies"| B
    B -->|"rich Markdown + buttons"| U
    B <--> S[("SQLite store")]
```

A single FastAPI process receives Telegram updates (webhook or long polling),
creates or resumes the Devin session for that conversation, and a per-session
watcher streams each new `devin_message` back to Telegram while it works.

It feels like this:

> **You:** `/new` fix the flaky login test in my repo
> **Bot:** Started session `devin-…` — *fix the flaky login test*
> **Bot:** _(streams)_ Found it: `wait_for` races the async store. Fixing.
> **Bot:** PR opened: [fix: serialize login writes](https://github.com/…) — CI green
> [ `OPTIONS:` Merge it ] [ Explain the fix ] [ Close ]

## Quick start

Requires Python ≥ 3.12, a Telegram bot token, and a Devin **v1** API key
(`apk_user_…` or `apk_…` — see [docs/configuration.md](docs/configuration.md)).

```bash
python -m venv .venv
source .venv/bin/activate
python deploy/requirements.py | pip install -r /dev/stdin   # or: uv pip install -r pyproject.toml
python -m app.setup    # interactive .env writer (or: cp .env.example .env)
```

`app.setup` prompts for the two required keys plus access/mode, generates
the notify/doctor/admin/webhook secrets, and validates the result. New
here? [docs/getting-started.md](docs/getting-started.md) walks through the
BotFather and API-key steps in about five minutes. Prefer containers?
`docker compose up -d` with a filled-in `.env` works too.

Then pick one of two modes:

**Polling** — simplest; no public URL needed:

```bash
# .env: TELEGRAM_MODE=polling
python -m app.poll
# or, to also serve HTTP (/health, /notify, /admin, HTML report links):
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

**Webhook** — needs HTTPS routing your `PUBLIC_BASE_URL` to port 8000:

```bash
# .env: TELEGRAM_MODE=webhook, PUBLIC_BASE_URL=https://<host>
uvicorn app.main:app --host 0.0.0.0 --port 8000
python -m app.set_webhook
```

`GET /health` returns `{"status":"ok"}`; `python -m app.doctor` runs the full
deployment check list.

## Commands

| Command | What it does |
| --- | --- |
| `/new [title]` | Start a fresh session on your next message (history is kept; no Devin call until you send one) |
| `/topic <name>` · `/close` · `/rename <name>` | Create and manage a forum topic with its own session |
| `/sessions` · `/resume <n>` | List recent sessions; switch the active one |
| `/status` | Title, status, and PR link of the active session |
| `/stop` (`/cancel`) | Terminate the active session (asks for confirmation) |
| `/steer <text>` | Inject a message into the running session immediately |
| `/retry` | Resend the last user message |
| `/playbook [n] [text]` | List or start a Devin playbook |
| `/settings` | Notification, draft, status-timer, playbook, mode, repo, and pre-crawl settings |
| `/repos [a/b,c/d]` | Show, set, or clear the repos list for new sessions (`/repos all` resets) |
| `/platform [name]` | Show, set, or clear the platform/outpost pool for new sessions (`/platform default` resets; `/platform local` runs sessions on the bridge host via `devin acp`) |
| `/model [slug]` | Pick the model for local (`/platform local`) sessions, enumerated from the CLI |
| `/think [level]` | Pick the thinking level (medium/high/max) for local sessions (`/think default` resets) |
| `/commands` | Browse and tap-to-run the local CLI's slash commands and skills; any `/foo` that isn't a bridge command is forwarded to a local session too |
| `/mode [name]` | Show, set, or clear the Devin mode for new sessions (`/mode default` resets) |
| `/acu [n]` | Per-chat ACU limit for new sessions (`/acu default` resets) |
| `/tags [a,b]` | Extra session tags (`/tags clear` resets) |
| `/secrets [KEY,KEY2]` | Secrets attached to new sessions (`/secrets clear` resets) |
| `/knowledge [id,id]` | Knowledge entries attached to new sessions (`/knowledge clear` resets) |
| `/snapshot [id]` | Environment snapshot for new sessions (`/snapshot clear` resets) |
| `/crawl` | Show which sites get pre-crawled (toggle in `/settings`; `CRAWL_SITES` is the env default); extracted text + media are attached to the Devin prompt |
| `/usage` | Devin ACU usage (needs `DEVIN_ORG_ID` + service-user key) |
| `/lang [code]` | Per-user voice-transcription language (`auto`, `off`) |
| `/whoami` · `/sethome` | Show IDs; set the notification target chat |
| `/users` · `/revoke <id>` | Admin: manage approved users |
| `/update [check] [channel]` | Admin: pull latest for the channel (default `main`) and restart, or preview |
| `/metrics` | Admin: bridge counters since boot (private chat only) |

Reactions work too: 🔁 on your message retries it, 🛑 stops the session. Topics
are renamed to the Devin session title once generated.

## Configuration

Only a handful of variables are required; the rest tune behavior. The full,
grouped reference — including transcription backends, access control, and
message-formatting knobs — lives in
[docs/configuration.md](docs/configuration.md).

| Variable | Required | Purpose |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | yes | Bot token from @BotFather |
| `DEVIN_API_KEY` | yes | Devin **v1** API key |
| `TELEGRAM_MODE` | no | `webhook` (default) or `polling` |
| `PUBLIC_BASE_URL` | webhook | Public HTTPS base URL; when set (and the app runs under uvicorn, which also polls in polling mode), `.html` attachments from Devin are served at `/r/<token>` (30 days) behind an `Open <file>` button instead of being sent as documents |
| `TELEGRAM_WEBHOOK_SECRET` | webhook | Random token verifying updates |
| `DATABASE_PATH` | no | SQLite path (default `./bridge.sqlite3`) |

With allow-all disabled and empty allowlists, the bot denies access and replies
once with the requester's user ID for easy onboarding.

## HTTP API

| Endpoint | Auth | Purpose |
| --- | --- | --- |
| `GET /health` | — | Liveness probe |
| `POST /telegram/webhook` | secret header | Telegram update receiver |
| `POST /notify` | `NOTIFY_SECRET` | Push a message to a chat (used by Devin sessions) |
| `GET /doctor` | `DOCTOR_SECRET` | Deployment diagnostics report |
| `POST /admin` | `ADMIN_SECRET` | Narrow remote control: `doctor`, `logs`, `get-env`, `set-env`, `restart`, `update` |

Details and curl examples: [docs/operations.md](docs/operations.md).

## Deployment

| Style | When to pick it | Guide |
| --- | --- | --- |
| Webhook + Tailscale Funnel | Dedicated host, production | [docs/deployment-alpine-tailscale.md](docs/deployment-alpine-tailscale.md) + `deploy/openrc/` |
| Polling service | No public URL available | `deploy/vm/install.sh` (OpenRC/systemd; apk, apt, dnf/yum, pacman, zypper) |
| macOS | Always-on Mac | `deploy/macos/install.sh` (per-user launchd agent) |
| Windows | Always-on PC | `deploy\windows\install.ps1` (scheduled task + restart loop) |
| Docker Compose | Single-host container | `docker-compose.yml`, named volume at `/data` |
| Fly.io | Managed container | `fly.toml`, SQLite volume at `/data` |

Self-updates: `deploy/self-update.sh` resolves your release channel — `main`,
`stable`, `v1`, `v1.2`, or an exact tag — reinstalls requirements when they
changed, and restarts; triggerable by cron or `/update`. See
[docs/versioning.md](docs/versioning.md). If an update pulls but the bot
never comes back on OpenRC (repeated `address in use` in the log), see
[Stuck update on OpenRC](docs/operations.md#stuck-update-on-openrc-duplicate-supervise-daemons).

**Scaling note.** The bridge is deliberately one process with one SQLite
database — in-memory queues and watchers don't survive a second replica, and
SQLite is a single-writer store. Run one instance per deployment; see
[ROADMAP.md](ROADMAP.md) for the scaling work ahead.

## Development

```bash
python deploy/requirements.py dev | pip install -r /dev/stdin   # or: uv pip install -r pyproject.toml --group dev
pytest          # test suite
ruff check .    # lint
```

## Community

- [Contributing](CONTRIBUTING.md) — dev setup, checks, and PR conventions.
- [Security policy](SECURITY.md) — report vulnerabilities privately.
- [Code of Conduct](CODE_OF_CONDUCT.md) — the Contributor Covenant.
- Bugs and features: use the [issue templates](https://github.com/HagegeR/telegram-devin-bridge/issues/new/choose).

## Safety

- Never commit `.env`, tokens, API keys, or real user/chat identifiers.
- Keep the webhook behind HTTPS and use a random webhook secret.
- Use a dedicated Devin API key with the smallest available scope.
- Before going to production, walk [docs/hardening.md](docs/hardening.md).

## Documentation

- [docs/getting-started.md](docs/getting-started.md) — five-minute polling-first setup from zero to first session.
- [docs/configuration.md](docs/configuration.md) — every environment variable, grouped by domain; access control; transcription backends; message-format behavior.
- [docs/hardening.md](docs/hardening.md) — production checklist: access, secrets, host, and operations.
- [docs/operations.md](docs/operations.md) — `/notify`, `/doctor`, `/admin`, self-update, VM service management, Fly DB migration, Devin Knowledge publishing.
- [docs/deployment-alpine-tailscale.md](docs/deployment-alpine-tailscale.md) — full Alpine + Tailscale Funnel runbook with real-world network pitfalls.
- [docs/host-small-alpine-vm.md](docs/host-small-alpine-vm.md) — running on a small (< 4 cores, < 2 GB) Alpine VM: boot services, post-reboot checks, pitfalls.
- [docs/transcription-design.md](docs/transcription-design.md) — why the transcription backends are what they are, with CPU benchmarks.
- [docs/versioning.md](docs/versioning.md) — release channels, semver bump rules, and how to cut a release; changes are logged in [CHANGELOG.md](CHANGELOG.md).
- [docs/v2-design.md](docs/v2-design.md) — architecture and implementation brief (module map, inbound flow, watcher).
- [docs/devin-knowledge.md](docs/devin-knowledge.md) — the knowledge note published to Devin itself.
- [ROADMAP.md](ROADMAP.md) — what's shipped, what's next, what's later.

## `OPTIONS:` convention

To offer the user buttons, Devin ends a reply with exactly one line:

```text
OPTIONS: Run it | Explain it | Cancel
```

The bridge strips that line and renders one button per choice (max 8, ≤ 100
chars each); the picked text is sent back into the same Devin session.
`OPTIONS+:` renders a multi-select keyboard instead: option taps toggle a ✅
and a Done button submits the checked set as one answer.
