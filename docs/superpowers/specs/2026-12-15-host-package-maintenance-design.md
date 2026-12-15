# Host package maintenance design

Date: 2026-12-15
Status: approved design, not yet implemented

## Problem

The bridge host has several independently managed package layers: Alpine
system packages, the bridge Python environment, the Devin CLI, uv tools,
npm global tools, and Docker images. Some are refreshed only when a bridge
revision deploys, while others are never refreshed automatically. This leaves
the local Devin environment stale and requires manual intervention.

The local-message formatting caveat is related: the currently installed CLI,
`devin 3000.17.16`, negotiates ACP protocol version 1 even when version 2 is
requested. ACP v1 does not expose semantic assistant-message ids, so the
bridge approximates cloud-style boundaries at tool calls. Regular CLI updates
make it possible to re-check whether that caveat still applies.

## Goals

- Regularly update managed packages without manual host access.
- Keep bridge deployment reliability ahead of host maintenance.
- Recreate affected running compose-managed containers after image updates.
- Preserve the test isolation guarantee: tests must never mutate the host
  bridge, Devin CLI, package manager state, or Docker state.
- After deployment, verify whether the current Devin CLI still negotiates
  ACP v1 or supports v2 message boundaries.

## Non-goals

- No automatic host reboot.
- No automatic Docker daemon restart.
- No deletion of containers, volumes, or images.
- No generic recreation of non-compose containers.
- No updates to stopped containers that would leave them running afterward.
- No bridge development dependency updates in the production venv.

## Approved approach

Extend `deploy/self-update.sh` rather than adding a separate maintenance
daemon. Maintenance remains host automation inside the existing updater, but
bridge deployment work is sequenced first and maintenance is gated so it runs
at most once per day.

## Detailed design

### Trigger and ordering

1. `deploy/openrc/telegram-devin-bridge-update` exports
   `SELF_UPDATE_HOST_MAINTENANCE=1` before invoking `deploy/self-update.sh`.
   Manual `/update` invocations do not set the variable, so their behavior is
   unchanged.
2. `self-update.sh` keeps its existing host-wide `.self-update.lock`.
   Maintenance shares the lock, so it cannot overlap a deploy or another
   maintenance pass.
3. If a bridge update is available, the checkout is dirty, or the previous
   install is incomplete, the updater performs only deployment work. Package
   maintenance is skipped for that run and happens on a later up-to-date run.
4. When the bridge is up to date and maintenance is enabled, the updater
   checks `.host-maintenance-last`. The file contains a Unix timestamp.
   Missing or invalid content means maintenance is due. A timestamp younger
   than 86,400 seconds means it is not due.
5. The stamp is written before the phases run. This prevents a broken package
   source from restarting the full maintenance pass every 15 minutes. Phase
   failures are still reflected in the log and the updater's exit status.

### Package phases

Each phase is independent. A failure is recorded, later phases still run, and
the final exit status is nonzero if any phase failed. When `timeout` is
available, each phase is bounded to 10 minutes unless a more specific existing
limit applies.

1. Alpine packages: if `apk` exists and the process is root, run
   `apk upgrade --update-cache`.
2. Bridge Python environment:
   - upgrade `pip` inside `.venv`;
   - install runtime requirements with upgrade semantics through
     `deploy/requirements.py`;
   - if `faster_whisper` is already importable, also install the
     transcription requirements.
3. Devin CLI: reuse the existing user-aware `devin update` behavior. On root
   hosts with a `telegram-devin` user, the update runs as that user. A
   missing or failing CLI does not fail bridge deployment, but it is counted
   as a maintenance phase failure when maintenance itself is the operation
   being run.
4. uv tools: if `uv` exists, run `uv tool upgrade --all`.
5. npm global tools: if `npm` exists, run `npm update -g`.
6. Docker images and containers, described below.

Phases whose tool is absent are skipped rather than treated as failures.
Command output must not include secrets. `.env` is parsed only for
`DEVIN_LOCAL_CLI`, using the existing non-evaluating parser.

### Docker behavior

Docker maintenance applies to containers that were running when the scan
started and that carry Docker Compose labels.

For each running compose-managed container:

1. Read the compose project, service, working directory, and config-file
   labels.
2. Skip with a log entry when the working directory or config files are
   missing.
3. Run `docker compose pull <service>` in that project context.
4. If the pull succeeds, run
   `docker compose up -d --no-deps <service>` in the same context. Compose
   decides whether recreation is necessary. This can also apply compose-file
   configuration drift, which is correct for a compose-managed service.
5. Do not start containers that were stopped at scan time.

Running containers without compose labels are logged as skipped and
unmanaged. They are not generically recreated because reconstructing arbitrary
`docker run` configuration is unsafe.

If a local `moonshine-asr` image already exists, refresh it with
`docker build --pull -q -t moonshine-asr deploy/moonshine`. If the image is
absent, do not build it; absence means this deployment has not opted into
that sidecar.

### Safety boundaries

- The maintenance pass does not delete Docker containers, images, volumes,
  or host files.
- It does not reboot the host or restart Docker itself. Kernel and system
  daemon updates can therefore require normal operator restarts before the
  running process uses the new binary.
- It does not start stopped containers.
- It does not expand beyond compose-aware container recreation in this
  iteration.
- The existing `.bridge-busy` deployment deferral remains unchanged. Since
  maintenance runs only when no deploy is pending, it does not weaken that
  protection.

### OpenRC integration

The existing updater cron entry remains in `/etc/periodic/15min`. Its only
change is exporting `SELF_UPDATE_HOST_MAINTENANCE=1`. No new cron entry is
needed because the timestamp gate turns the 15-minute trigger into a daily
maintenance schedule.

## Testing

Shell-level tests follow the existing `tests/test_self_update_channels.py`
pattern: temporary git remotes, throwaway deploy clones, and PATH stubs. New
coverage must verify:

- maintenance does not run when the enable variable is absent;
- maintenance is skipped when a deploy is pending or incomplete;
- maintenance runs when the stamp is missing or older than 24 hours;
- maintenance is skipped when the stamp is fresh;
- the stamp is written before phases run;
- `apk`, pip, Devin CLI, uv, npm, and Docker commands are invoked with the
  intended arguments;
- a failing phase does not prevent later phases;
- the final exit status reflects phase failure without failing an actual
  bridge deploy path;
- compose-managed running containers are pulled and recreated through their
  service names;
- containers stopped at scan time are not started;
- non-compose containers are skipped;
- tests make zero calls to real host package managers, Docker, service
  managers, or the real Devin CLI.

## Rollout and verification

1. Implement on a branch, run focused tests, the full test suite, and
   CI-pinned ruff.
2. Open a PR and merge only after CI and review pass.
3. Let the normal idle-aware deployment path update the host.
4. Trigger or await the first real maintenance pass. Inspect
   `/var/log/telegram-devin-bridge-update.log` for per-phase results.
5. Verify package state, including the installed Devin CLI version.
6. Probe `devin acp` with an initialize request for protocol version 2.
   If the negotiated protocol remains 1, the original caveat is confirmed.
   If it negotiates 2, inspect a minimal local session's update notifications
   for semantic message ids before claiming full cloud-style parity.
