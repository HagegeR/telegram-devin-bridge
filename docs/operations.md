# Operations reference

Runtime endpoints, remote control, self-update, and service management. For
environment variables see [configuration.md](configuration.md); for the Alpine
runbook see [deployment-alpine-tailscale.md](deployment-alpine-tailscale.md).

## Endpoints

| Endpoint | Auth | Purpose |
| --- | --- | --- |
| `GET /health` | — | `{"status":"ok"}`; exposes no configuration. |
| `POST /telegram/webhook` | `X-Telegram-Bot-Api-Secret-Token` | Telegram update receiver (webhook mode). |
| `POST /notify` | `Authorization: Bearer $NOTIFY_SECRET` | Push a notification to a chat. |
| `GET /doctor` | `Authorization: Bearer $DOCTOR_SECRET` | Run deployment diagnostics. |
| `POST /admin` | `Authorization: Bearer $ADMIN_SECRET` | Narrow remote control for cloud sessions. |

### `/notify`

When `NOTIFY_SECRET` is set:

```bash
curl -X POST http://localhost:8000/notify \
  -H 'Authorization: Bearer replace-with-notify-secret' \
  -H 'Content-Type: application/json' \
  -d '{"text":"Deployment finished","silent":true}'
```

The target is `chat_id`/`thread_id` in the request, the `/sethome` target, or
`TELEGRAM_HOME_CHANNEL`. Set `markdown` to `false` for plain text.

Add `html` (a self-contained HTML page as a string, optional `html_name`
ending in `.html`) to attach a report: with `PUBLIC_BASE_URL` set the last
message gets an `Open <html_name>` button pointing at `/r/<token>` (kept 30
days); without it the page is sent as a document.

### `/doctor`

`GET /doctor` requires `DOCTOR_SECRET` (Bearer auth, separate from
`NOTIFY_SECRET`, 30 s cooldown between runs) and returns
`{"results": [...], "ok": bool}`.

The same diagnostics run locally:

```bash
python -m app.doctor                # human-readable check list
python -m app.doctor --json         # machine-readable
python -m app.doctor --attempts 10  # more DNS samples
```

The doctor verifies `.env` completeness, DNS reliability, `/etc/resolv.conf`
hijacking, default routes and MTU, Tailscale funnel state, the Telegram and
Devin APIs, the webhook registration, and local/public `/health`. Exit code is
1 when any check fails.

## Admin API

`POST /admin` — a narrow, no-shell remote control for cloud sessions:

| body | effect |
| --- | --- |
| `{"action":"doctor"}` | run the diagnostics, return the check list |
| `{"action":"logs","lines":200}` | tail of the service log (secrets redacted; max 500) |
| `{"action":"get-env"}` | values of the allowlisted non-secret `.env` keys |
| `{"action":"set-env","key":"DEVIN_MAX_ACU_LIMIT","value":"5"}` | rewrite one allowlisted `.env` key (applies after `restart`) |
| `{"action":"restart"}` | restart the service (detached; reply arrives before the restart) |
| `{"action":"update"}` | run the self-updater |
| `{"action":"db-check"}` | SQLite `PRAGMA integrity_check` — `{"ok":true}` when clean |
| `{"action":"backup"}` | online backup of `DATABASE_PATH` to `<name>-backup-<UTC stamp>.sqlite3` beside the database; returns `{"path": …}` |

```bash
curl -X POST https://<host>.<tailnet>.ts.net/admin \
  -H "Authorization: Bearer $ADMIN_SECRET" \
  -H 'Content-Type: application/json' \
  -d '{"action":"doctor"}'
```

Security: separate `ADMIN_SECRET`; `ADMIN_ENV_ALLOWLIST` whitelists only
non-secret keys (tokens/keys are never readable or writable); every call is
audit-logged and posts a Telegram notification; 10 req/min rate limit; log
output is secret-redacted. Failed auth attempts are tarpitted one at a time
(1 s delay); while one is in flight every request gets 429 (≈60 guesses/min
cap), so a flood of bad tokens can temporarily block valid ones — use
Tailscale SSH as fallback. Command and path keys can never be set via the API.

## Self-update

`deploy/self-update.sh` takes a host-wide lock and records a deploy marker,
resolves the configured **update channel** to a revision, checks it out,
then re-execs the checked-out file — a running shell keeps reading the old
inode, so without the hand-off a deploy that changed install mechanics
would execute the previous revision's logic against the new tree. The
re-entered run reinstalls requirements when `pyproject.toml` changed and
restarts the OpenRC/systemd service detached (or exits for a
launchd/Windows supervisor to respawn). It uses `flock` when present and a
`mkdir` lock otherwise, and the lock stays held across the re-exec — the
flock rides in on the inherited descriptor and the `mkdir` lock's pid file
still names the process — so a racing `--check` can't win a release gap
and leave the checkout uninstalled.
The detached restart re-acquires the same lock before running, so
concurrent updates (e.g. `/update` racing the cron pull) can't overlap
stop+start pairs and spawn duplicate `supervise-daemon` processes; the
wait is unbounded — a dead holder's fd releases the lock anyway, while
a live holder should be waited on rather than raced.
`--check` reports without touching anything.
After a deploy lands, the script also refreshes the local-CLI backend:
a best-effort `devin update` run *before* the restart is scheduled,
because a detached child would stay in the service cgroup and systemd
would kill it mid-download. It honors `DEVIN_LOCAL_CLI` (exported or,
falling back, parsed from `.env` — the file is never sourced as shell),
runs as the `telegram-devin` service user on root-invoked updates so the
service's own install is refreshed rather than root's, and is bounded by
`timeout 300` where available (detached otherwise). A missing, failing,
or slow CLI never fails or stalls the deploy.

On OpenRC hosts the bundled updater cron entry also enables daily host
maintenance (`SELF_UPDATE_HOST_MAINTENANCE=1` by default; set it to `0` in
`/etc/conf.d/telegram-devin-bridge` to opt out). Maintenance still uses the
same updater lock, but only when no bridge deploy is pending or incomplete,
at most once every 24 hours, and never for `/update` or `--check` runs. It
refreshes the bridge Python runtime requirements, transcription requirements
when already installed, the Devin CLI, uv tools, npm global tools, Docker
images, and Alpine packages. Docker maintenance is compose-aware: it pulls
and recreates only services whose containers were already running and skips
non-compose containers instead of reconstructing arbitrary `docker run`
invocations. Recreation is deliberately conservative: one-off jobs,
multi-replica or otherwise ambiguous services, and compose files containing
`$` interpolation are skipped because their original runtime context cannot
be reconstructed safely. An existing local `moonshine-asr` image is rebuilt
with `docker build --pull` and a daily cache-busting build argument for its
unpinned Python-package layer; absent images are not built. Alpine packages run
last because kernel upgrades can remove the running kernel's modules. The
updater compares installed `linux-virt`/`linux-lts`/`linux-stable`/`linux-edge`
package versions before and after `apk upgrade --update-cache` and reboots
the host only when that output changes. If a local turn is in flight, Alpine
maintenance or an already-needed reboot is deferred to a later idle
maintenance-enabled updater run rather than interrupting the turn. Pending
reboot markers record the Linux boot ID, so an external reboot clears the
marker instead of causing a redundant second reboot; manual `/update` and
opted-out cron runs do not process them. Other package updates never trigger
a reboot. Deploys refresh both OpenRC cron entries from the checkout so
existing hosts pick up the maintenance-enabled updater wrapper.
The host checkout is deploy-only: local changes are discarded on purpose.
VM installs keep the source git checkout under `BRIDGE_HOME` so `/update`
works; unprivileged services exit and let supervise-daemon or systemd respawn
them.

### Update channels

`SELF_UPDATE_CHANNEL` picks what the updater tracks (falling back to
`SELF_UPDATE_BRANCH`, then `main`):

| Channel | Tracks |
| --- | --- |
| `main` or any branch | `origin/<branch>` head |
| `stable` | newest `vX.Y.Z` tag reachable from `origin/main` |
| `v1` | newest tag within major 1 |
| `v1.2` | newest tag within minor 1.2 |
| `v1.2.3` | that exact tag (pin) |

Tag mode fetches `v*` tags; both modes check out the target revision with a
detached `HEAD` (the host checkout is deploy-only). See
[versioning.md](versioning.md) for the bump rules and release flow.

Admins can run it from Telegram with `/update` or preview with
`/update check` (`TELEGRAM_ADMIN_USER_IDS`, or `TELEGRAM_ALLOWED_USERS` when
no admin list is set). `/update <channel>` (`/update stable`, `/update v1.2`)
runs a one-shot jump to that channel's latest — it does not change the
host's configured channel, so the next cron/service update reverts to it.
`/update` acknowledges immediately with "Checking for updates…", and
after the restart the bridge posts "Bridge updated … and back online" (plus a
short changelog) to the chat that triggered it; cron updates post to the home
chat set with `/sethome`, if any.

On Alpine, install the bundled cron entry to poll every 15 minutes:

```sh
cp deploy/openrc/telegram-devin-bridge-update /etc/periodic/15min/
chmod +x /etc/periodic/15min/telegram-devin-bridge-update
```

### Stuck update on OpenRC (duplicate supervise-daemons)

Symptoms: the checkout moved to the new revision, `rc-service ... status`
says `started`, but the bot never comes back — the log repeats
`error while attempting to bind on address ('127.0.0.1', 8000): address
in use` after every `bridge ready` line.

Cause: each `rc-service` start spawns a fresh `supervise-daemon` writing
the shared pidfile, but only the pidfile-tracked one is managed. Daemons
orphaned by earlier races keep their child `uvicorn` holding the port,
so every respawned process binds, fails, and exits forever.

The OpenRC restart in `self-update.sh` now sweeps orphan supervise-daemons
between stop and start, so new updates can't wedge this way. To recover a
host already stuck:

```sh
# expect exactly one supervisor; more means orphans
pgrep -af 'supervise-daemon telegram-devin-bridge'
# the pidfile names the tracked (keeper) supervisor
cat /run/supervise-telegram-devin-bridge.pid
# kill every other supervise-daemon pid, then the stale uvicorn
# holding :8000 (find it via: pgrep -af 'uvicorn app.main')
kill <orphan-supervisor-pids> <stale-uvicorn-pid>
```

The tracked supervisor respawns a process that binds cleanly and the
pending update lands.

## VM service management

From a checked-out repository, install or upgrade the bridge with:

```bash
sh deploy/vm/install.sh
```

The installer detects `apk`, `apt-get`, `dnf`, `yum`, `pacman`, or `zypper`
(Alpine, Debian/Ubuntu, Fedora/RHEL/Rocky, Arch, openSUSE), creates the
`telegram-devin` service account, installs the bridge under
`/opt/telegram-devin-bridge`, and configures polling with the database at
`/var/lib/telegram-devin-bridge/bridge.sqlite3`. It is safe to rerun: pull the
new revision and run the same command to upgrade in place. Use
`BRIDGE_HOME=/some/path` to choose another installation directory. Inspect the
detected package manager, init system, and Python version without making
changes:

```bash
sh deploy/vm/install.sh --dry-run
```

When run from a git checkout, the installer preserves `.git` under
`BRIDGE_HOME` so `/update` is available; a non-git source prints a note and
does not support `/update`. The OpenRC service uses `supervise-daemon`, and
unprivileged updates restart by exiting so OpenRC or systemd can respawn it.

On Alpine/OpenRC:

```bash
rc-service telegram-devin-bridge status
rc-service telegram-devin-bridge restart
tail -f /var/log/telegram-devin-bridge.log
tail -f /var/log/telegram-devin-bridge.err
```

On systemd Linux:

```bash
systemctl status telegram-devin-bridge
systemctl restart telegram-devin-bridge
journalctl -u telegram-devin-bridge -f
```

The installer creates `.env` from `.env.example` only when it does not exist,
and preserves it during upgrades. Fill in `TELEGRAM_BOT_TOKEN`,
`DEVIN_API_KEY`, and, when used, `DEVIN_SERVICE_USER_API_KEY`, `DEVIN_ORG_ID`,
`TELEGRAM_ADMIN_USER_IDS`, `TELEGRAM_ALLOWED_USERS`,
`TELEGRAM_ALLOWED_CHAT_IDS`, and `NOTIFY_SECRET`. `TELEGRAM_MODE` and
`DATABASE_PATH` are set automatically for VM polling.

To migrate the SQLite database from Fly, download it and install it at the VM
data path before starting the service:

```bash
flyctl ssh sftp get /data/bridge.sqlite3
sudo install -o telegram-devin -g telegram-devin -m 0640 \
  bridge.sqlite3 /var/lib/telegram-devin-bridge/bridge.sqlite3
flyctl scale count 0
```

The bridge needs Python >= 3.12. When the distro `python3` is older (Debian 12,
Ubuntu 22.04), the installer tries a versioned package (`python3.12`) and
otherwise falls back to [uv](https://docs.astral.sh/uv/) if it is on `PATH`,
keeping the uv-managed interpreter under `BRIDGE_HOME/.python`.

### macOS

Run as your normal user from the checkout you want to serve (it stays the
`/update` target):

```bash
sh deploy/macos/install.sh            # --dry-run to inspect
launchctl kickstart -k gui/$(id -u)/telegram-devin-bridge   # restart
tail -f ~/Library/Logs/telegram-devin-bridge.log
```

The per-user launchd agent (`~/Library/LaunchAgents/telegram-devin-bridge.plist`)
runs polling mode with `KeepAlive`, so `/update` and the admin `restart`
action restart the bridge by exiting. Python comes from Homebrew
(`brew install python@3.12`) when no 3.12+ interpreter is found.

### Windows

Needs Python >= 3.12 (`winget install Python.Python.3.12`) and Git for Windows
(`winget install Git.Git`), whose `sh.exe` runs `deploy/self-update.sh`:

```powershell
powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1   # -DryRun, -NoTask
Get-Content logs\bridge.log -Wait
Stop-ScheduledTask telegram-devin-bridge; Start-ScheduledTask telegram-devin-bridge
```

A scheduled task starts `deploy\windows\run.ps1` at logon; it reruns the
bridge 5 s after every exit, which is how `/update` and `restart` take effect.
Windows locks loaded `.pyd` files, so an update that changes compiled
dependencies may need a manual stop, a dependency reinstall from
`pyproject.toml`, and start.

## Devin Knowledge

`docs/devin-knowledge.md` is published to the Devin Knowledge API with:

```bash
python -m app.publish_knowledge            # create or update by name
python -m app.publish_knowledge --dry-run  # print the payload only
```

Host-specific facts (addresses, IDs, NAS paths) do not belong in this public
repo; keep them in a private note. `--file` uploads the whole file to Devin
Knowledge, so it leaves the host: before publishing a private note that way,
review it and redact anything Devin sessions do not need (secrets, user IDs,
addresses). `docs/host-small-alpine-vm.md` holds only the generic small-VM
lessons.
