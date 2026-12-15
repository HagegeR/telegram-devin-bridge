# Host package maintenance design

Date: 2026-12-15
Status: approved design, implementation in progress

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
- Reboot the host automatically when, and only when, an Alpine kernel package
  changes, because kernel upgrades do not take effect safely without one.
- Preserve the test isolation guarantee: tests must never mutate the host
  bridge, Devin CLI, package manager state, Docker state, or reboot state.
- After deployment, verify whether the current Devin CLI still negotiates
  ACP v1 or supports v2 message boundaries.

## Non-goals

- No automatic Docker daemon restart outside a kernel-triggered host reboot.
- No reboot when the kernel package set is unchanged.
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
   The wrapper keeps an operator escape hatch: a value already set in
   `/etc/conf.d/telegram-devin-bridge` wins, so `0` disables maintenance.
   Manual `/update` invocations do not set the variable, so their behavior is
   unchanged.
2. OpenRC deploys refresh both the updater and watchdog cron entries from the
   checkout. Without this, an old updater wrapper would never gain the
   maintenance flag. `SELF_UPDATE_OPENRC_CRON_DIR` overrides the target in
   tests; production uses `/etc/periodic/15min`.
3. `self-update.sh` keeps its existing host-wide `.self-update.lock`.
   Maintenance shares the lock, so it cannot overlap a deploy or another
   maintenance pass.
4. If a bridge update is available, the checkout is dirty, or the previous
   install is incomplete, the updater performs only deployment work. Package
   maintenance is skipped for that run and happens on a later up-to-date run.
5. When the bridge is up to date and maintenance is enabled, the updater
   checks `.host-maintenance-last`. The file contains a Unix timestamp.
   Missing or invalid content means maintenance is due. A timestamp younger
   than 86,400 seconds means it is not due.
6. The stamp is written before the phases run. This prevents a broken package
   source from restarting the full maintenance pass every 15 minutes. Phase
   failures are still reflected in the log and the updater's exit status.

### Package phases

Each phase is independent. A failure is recorded, later phases still run, and
the final exit status is nonzero if any phase failed. When `timeout` is
available, each phase is bounded to 10 minutes unless a more specific existing
limit applies.

Alpine packages run last. A kernel upgrade can remove the running kernel's
modules and break Docker immediately, so the Docker phase must finish before
`apk` starts.

1. Bridge Python environment:
   - upgrade `pip` inside `.venv`;
   - install runtime requirements with upgrade semantics through
     `deploy/requirements.py`;
   - if `faster_whisper` is already importable, also install the
     transcription requirements.
2. Devin CLI: reuse the existing user-aware `devin update` behavior. On root
   hosts with a `telegram-devin` user, the update runs as that user. A missing
   CLI is skipped like any other absent tool. A failing CLI is counted as a
   maintenance phase failure.
3. uv tools: if `uv` exists, run `uv tool upgrade --all`.
4. npm global tools: if `npm` exists, run `npm update -g`.
5. Docker images and containers, described below.
6. Alpine packages: if `apk` exists and the process is root, compare installed
   kernel package versions before and after `apk upgrade --update-cache`. The
   package set is `linux-virt`, `linux-lts`, `linux-stable`, and `linux-edge`.
   If the installed output changes, write `.host-maintenance-reboot-needed`
   and reboot only while no local turn is busy. If a turn starts before the
   Alpine phase, skip that phase, write `.host-maintenance-apk-pending`, and
   retry it on a later idle up-to-date run even when the 24-hour stamp is
   fresh. If a turn starts after the kernel changed, leave the reboot marker
   in place. The marker records the Linux boot ID; if the host is rebooted
   externally, the next updater clears the stale marker instead of rebooting
   a second time. Otherwise the next idle maintenance-enabled updater run
   reboots before network fetches, deployment, or other maintenance work.
   Manual `/update` and opted-out cron runs do not process the marker. That
   ordering matters because the kernel mismatch can already have broken
   Docker or networking.

Phases whose tool is absent are skipped rather than treated as failures.
Command output must not include secrets. `.env` is parsed only for
`DEVIN_LOCAL_CLI`, using the existing non-evaluating parser.

### Docker behavior

Docker maintenance applies to containers that were running when the scan
started and that carry Docker Compose labels.

For each running compose-managed container:

1. Read the compose project, service, working directory, and config-file
   labels.
2. Skip with a log entry when the container is a Compose one-off job, when
   the working directory or config files are missing, or when any compose
   file contains `$` interpolation. Compose labels do not preserve the
   original `--env-file` or shell interpolation context, so such services
   cannot be recreated reproducibly.
3. Inspect all containers for the same project and service. Unless exactly
   one regular (non-one-off) container exists, skip the service as ambiguous.
   This avoids service-level reconciliation starting a deliberately stopped
   replica or removing replicas created by an operator scale override. It is
   intentionally conservative: multi-replica services are not managed in this
   iteration.
4. Run `docker compose pull <service>` in that project context.
5. If the pull succeeds, run
   `docker compose up -d --no-deps <service>` in the same context. Compose
   decides whether recreation is necessary. This can also apply compose-file
   configuration drift, which is correct for a compose-managed service.
6. Do not start containers that were stopped at scan time.

Running containers without compose labels are logged as skipped and
unmanaged. They are not generically recreated because reconstructing arbitrary
`docker run` configuration is unsafe.

If a local `moonshine-asr` image already exists, refresh it with
`docker build --pull` and a daily `MOONSHINE_PACKAGES_STAMP` build arg. The
stamp invalidates only the unpinned Python-package layer; the large model
layer stays cached. If the image is absent, do not build it; absence means
this deployment has not opted into that sidecar.

### Safety boundaries

- The maintenance pass does not delete Docker containers, images, volumes,
  or host files.
- It does not restart Docker itself. Docker daemon package updates are applied
  by the next normal service restart or by a kernel-triggered host reboot.
- It reboots only after a detected Alpine kernel package change. Other package
  updates do not trigger a reboot. A busy local turn defers kernel work or an
  already-required reboot rather than being interrupted.
- It does not start stopped containers.
- It does not expand beyond compose-aware container recreation in this
  iteration.
- The existing `.bridge-busy` deployment deferral remains unchanged. Since
  maintenance runs only when no deploy is pending, it does not weaken that
  protection.

### OpenRC integration

The existing updater cron entry remains in `/etc/periodic/15min`. Its only
behavioral change is exporting `SELF_UPDATE_HOST_MAINTENANCE=1` by default.
No new cron entry is needed because the timestamp gate turns the 15-minute
trigger into a daily maintenance schedule. Deploys refresh the wrapper so
existing hosts pick up the flag automatically.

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
- non-compose, one-off, interpolated-config, and multi-replica or ambiguous
  compose services are skipped;
- Docker phases run before the Alpine package phase;
- a changed kernel package version triggers exactly one reboot call after the
  other phases, while an unchanged kernel does not;
- a busy marker created before the Alpine phase defers only that phase and a
  fresh maintenance stamp does not prevent its idle retry;
- a busy marker created after a kernel change defers the reboot, and the
  reboot marker takes precedence over later updater work only for
  maintenance-enabled runs once idle;
- a reboot marker stores the boot ID, and a changed boot ID clears the stale
  marker without another reboot;
- OpenRC deploys refresh updater and watchdog cron entries only inside the
  configured test cron directory;
- tests make zero calls to real host package managers, Docker, service
  managers, reboot, or the real Devin CLI.

## Rollout and verification

1. Implement on a branch, run focused tests, the full test suite, and
   CI-pinned ruff.
2. Open a PR and merge only after CI and review pass.
3. Let the normal idle-aware deployment path update the host.
4. Trigger or await the first real maintenance pass. Inspect
   `/var/log/telegram-devin-bridge-update.log` for per-phase results.
5. Verify package state, including the installed Devin CLI version. If the
   host reboots, verify the bridge and Docker services return afterward.
6. Probe `devin acp` with an initialize request for protocol version 2.
   If the negotiated protocol remains 1, the original caveat is confirmed.
   If it negotiates 2, inspect a minimal local session's update notifications
   for semantic message ids before claiming full cloud-style parity.
