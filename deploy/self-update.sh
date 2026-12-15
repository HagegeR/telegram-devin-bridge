#!/bin/sh
# Update the bridge checkout to the latest revision for its update channel and
# restart the service if anything changed; supervised unprivileged services
# exit for their supervisor to respawn because they cannot invoke the service
# manager directly.
# Usage: self-update.sh [--check] [channel] (uses a host-wide lock and deploy marker)
#   channel default: $SELF_UPDATE_CHANNEL or $SELF_UPDATE_BRANCH or main
#   channels:
#     <branch>   track origin/<branch> head (e.g. main) — the classic behavior
#     stable     newest semver release tag (vX.Y.Z) reachable from origin/main
#     vX         newest tag within major X      (e.g. v1  -> v1.*.*)
#     vX.Y       newest tag within minor X.Y    (e.g. v1.2 -> v1.2.*)
#     vX.Y.Z     pin that exact tag             (e.g. v1.2.3)
# NOTE: `git reset --hard` + `git checkout -f` discards local commits/changes on
# purpose — the host checkout is deploy-only and must track the remote exactly.
# `git clean` is deliberately NOT run: it could delete .env/.venv/bridge.sqlite3
# if they are ever un-ignored.
set -eu
cd "$(dirname "$0")/.."
LOCK="${SELF_UPDATE_LOCK:-.self-update.lock}"
if [ -n "${_SELF_UPDATE_RESTARTED:-}" ]; then
  # re-exec after checkout: the lock travels with this process — a held
  # flock rides in on the inherited fd 9, and the mkdir lock's pid file
  # still names us because exec keeps the pid. Skipping acquisition here
  # means the lock is never released mid-update, so no other run can win
  # it in a release/re-acquire gap. Traps reset on exec — re-arm the
  # fallback lock's cleanup (the flock side needs nothing).
  if ! command -v flock >/dev/null 2>&1; then
    trap '[ "$(cat "$LOCK.d/pid" 2>/dev/null)" = "$$" ] && rm -f "$LOCK.d/pid" && rmdir "$LOCK.d" 2>/dev/null' EXIT
  fi
elif command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCK"
  flock -n 9 || { echo "another update is running"; exit 0; }
else
  # macOS and Git Bash on Windows ship no flock: mkdir is atomic everywhere.
  # The lock dir holds the owner pid (none yet = still being taken, for a
  # minute). A run whose owner died takes the dir over in place; the inner
  # claim mkdir makes that takeover single-winner.
  owner_alive() {
    OWNER=$(cat "$LOCK.d/pid" 2>/dev/null || true)
    if [ -n "$OWNER" ]; then
      kill -0 "$OWNER" 2>/dev/null
    else
      [ -z "$(find "$LOCK.d" -maxdepth 0 -mmin +1 2>/dev/null)" ]
    fi
  }
  busy() { echo "another update is running"; exit 0; }
  if ! mkdir "$LOCK.d" 2>/dev/null; then
    owner_alive && busy
    find "$LOCK.d/claim" -maxdepth 0 -mmin +1 -exec rmdir {} \; 2>/dev/null || true
    mkdir "$LOCK.d/claim" 2>/dev/null || busy
    if owner_alive; then rmdir "$LOCK.d/claim"; busy; fi
    echo $$ > "$LOCK.d/pid"
    rmdir "$LOCK.d/claim"
  else
    echo $$ > "$LOCK.d/pid"
  fi
  # only ever remove our own lock, and never anything but the pid file + dir
  trap '[ "$(cat "$LOCK.d/pid" 2>/dev/null)" = "$$" ] && rm -f "$LOCK.d/pid" && rmdir "$LOCK.d" 2>/dev/null' EXIT
fi
VENV_BIN=.venv/bin; [ -d .venv/Scripts ] && VENV_BIN=.venv/Scripts
CHECK=0; [ "${1:-}" = "--check" ] && { CHECK=1; shift; }
CHANNEL="${1:-${SELF_UPDATE_CHANNEL:-${SELF_UPDATE_BRANCH:-main}}}"
HOST_MAINTENANCE_STAMP=.host-maintenance-last
HOST_MAINTENANCE_APK_PENDING=.host-maintenance-apk-pending
HOST_MAINTENANCE_REBOOT=.host-maintenance-reboot-needed
HOST_MAINTENANCE_BOOT_ID_FILE="${SELF_UPDATE_HOST_MAINTENANCE_BOOT_ID_FILE:-/proc/sys/kernel/random/boot_id}"
busy_deferred() {
  [ "$CHECK" = 0 ] \
    && [ -z "${SELF_UPDATE_FORCE:-}" ] \
    && [ -f .bridge-busy ] \
    && [ -z "$(find .bridge-busy -mmin +120)" ]
}

record_reboot_needed() {
  RRN_BOOT_ID=$(cat "$HOST_MAINTENANCE_BOOT_ID_FILE" 2>/dev/null || true)
  if [ -n "$RRN_BOOT_ID" ]; then
    printf '%s\n' "$RRN_BOOT_ID" > "$HOST_MAINTENANCE_REBOOT"
  else
    : > "$HOST_MAINTENANCE_REBOOT"
  fi
}

reboot_if_needed() {
  [ -f "$HOST_MAINTENANCE_REBOOT" ] || return 0
  RIN_SAVED_BOOT_ID=$(cat "$HOST_MAINTENANCE_REBOOT" 2>/dev/null || true)
  RIN_CURRENT_BOOT_ID=$(cat "$HOST_MAINTENANCE_BOOT_ID_FILE" 2>/dev/null || true)
  if [ -n "$RIN_SAVED_BOOT_ID" ] && [ -n "$RIN_CURRENT_BOOT_ID" ] \
    && [ "$RIN_SAVED_BOOT_ID" != "$RIN_CURRENT_BOOT_ID" ]; then
    echo "host maintenance: clearing stale reboot marker from previous boot"
    rm -f "$HOST_MAINTENANCE_REBOOT"
    return 0
  fi
  if busy_deferred; then
    echo "host maintenance: reboot deferred: a local turn is in flight"
    return 2
  fi
  echo "host maintenance: kernel updated; rebooting"
  if ! command -v reboot >/dev/null 2>&1; then
    echo "host maintenance: reboot command unavailable"
    return 1
  fi
  rm -f "$HOST_MAINTENANCE_REBOOT"
  if reboot; then
    return 2
  fi
  record_reboot_needed
  echo "host maintenance: reboot failed"
  return 1
}

if busy_deferred; then
  echo "deferring update: a local turn is in flight"
  exit 0
fi
if [ "$CHECK" = 0 ] \
  && [ "${SELF_UPDATE_HOST_MAINTENANCE:-}" = "1" ] \
  && [ -f "$HOST_MAINTENANCE_REBOOT" ]; then
  REBOOT_STATUS=0
  reboot_if_needed || REBOOT_STATUS=$?
  if [ "$REBOOT_STATUS" -eq 2 ]; then
    exit 0
  fi
  if [ "$REBOOT_STATUS" -ne 0 ]; then
    exit "$REBOOT_STATUS"
  fi
fi
SERVICE="${SELF_UPDATE_SERVICE:-telegram-devin-bridge}"
MARKER=.self-update-rev
PREV=$(cat "$MARKER" 2>/dev/null || true)

DOCKER_PS_FORMAT='{{.ID}}|{{.Names}}|{{.Label "com.docker.compose.project"}}|{{.Label "com.docker.compose.service"}}|{{.Label "com.docker.compose.project.working_dir"}}|{{.Label "com.docker.compose.project.config_files"}}|{{.Label "com.docker.compose.oneoff"}}'
host_maintenance_due() {
  [ -f "$HOST_MAINTENANCE_STAMP" ] || return 0
  HM_LAST=$(cat "$HOST_MAINTENANCE_STAMP" 2>/dev/null || true)
  case "$HM_LAST" in
    ''|*[!0-9]*) return 0 ;;
  esac
  HM_NOW=$(date +%s)
  HM_AGE=$((HM_NOW - HM_LAST))
  [ "$HM_AGE" -lt 0 ] || [ "$HM_AGE" -ge 86400 ]
}

run_maintenance_phase() {
  RP_NAME=$1
  RP_TIMEOUT=$2
  shift 2
  echo "host maintenance: $RP_NAME"
  if command -v timeout >/dev/null 2>&1; then
    timeout "$RP_TIMEOUT" "$@" </dev/null 9>&-
  else
    "$@" </dev/null 9>&-
  fi
}

compose_config_valid() {
  CCV_WORKDIR=$1
  CCV_CONFIGS=$2
  [ -d "$CCV_WORKDIR" ] || return 1
  [ -n "$CCV_CONFIGS" ] || return 1
  CCV_ANY=0
  CCV_MISSING=0
  CCV_OLD_IFS=$IFS
  IFS=','
  for CCV_FILE in $CCV_CONFIGS; do
    [ -n "$CCV_FILE" ] || continue
    CCV_ANY=1
    [ -f "$CCV_FILE" ] || CCV_MISSING=1
  done
  IFS=$CCV_OLD_IFS
  [ "$CCV_ANY" -eq 1 ] && [ "$CCV_MISSING" -eq 0 ]
}

compose_config_uses_interpolation() {
  CCUI_CONFIGS=$1
  CCUI_FOUND=0
  CCUI_OLD_IFS=$IFS
  IFS=','
  for CCUI_FILE in $CCUI_CONFIGS; do
    [ -n "$CCUI_FILE" ] || continue
    if grep -Fq '$' "$CCUI_FILE"; then
      CCUI_FOUND=1
    fi
  done
  IFS=$CCUI_OLD_IFS
  [ "$CCUI_FOUND" -eq 1 ]
}

compose_regular_container_count() {
  CRC_PROJECT=$1
  CRC_SERVICE=$2
  CRC_OUT=$(docker ps -a \
    --filter "label=com.docker.compose.project=$CRC_PROJECT" \
    --filter "label=com.docker.compose.service=$CRC_SERVICE" \
    --format '{{.Label "com.docker.compose.oneoff"}}' 2>/dev/null </dev/null) || return 1
  printf '%s\n' "$CRC_OUT" | awk 'NF && tolower($1) != "true" {n++} END{print n+0}'
}

compose_project_command() {
  CPC_WORKDIR=$1
  CPC_PROJECT=$2
  CPC_CONFIGS=$3
  CPC_SERVICE=$4
  CPC_MODE=$5
  set --
  CPC_OLD_IFS=$IFS
  IFS=','
  for CPC_FILE in $CPC_CONFIGS; do
    [ -n "$CPC_FILE" ] || continue
    set -- "$@" -f "$CPC_FILE"
  done
  IFS=$CPC_OLD_IFS
  if [ "$CPC_MODE" = pull ]; then
    run_maintenance_phase "docker compose pull $CPC_PROJECT/$CPC_SERVICE" 600 \
      docker compose --project-directory "$CPC_WORKDIR" \
      --project-name "$CPC_PROJECT" "$@" pull "$CPC_SERVICE"
  else
    run_maintenance_phase "docker compose recreate $CPC_PROJECT/$CPC_SERVICE" 600 \
      docker compose --project-directory "$CPC_WORKDIR" \
      --project-name "$CPC_PROJECT" "$@" up -d --no-deps "$CPC_SERVICE"
  fi
}

docker_host_maintenance() {
  echo "host maintenance: Docker containers"
  DH_FAILURES=0
  DH_SCAN=$(mktemp "${TMPDIR:-/tmp}/telegram-devin-maintenance-docker.XXXXXX") || return 1
  if command -v timeout >/dev/null 2>&1; then
    if timeout 600 docker ps --format "$DOCKER_PS_FORMAT" \
      > "$DH_SCAN" 2>/dev/null; then
      DH_SCAN_STATUS=0
    else
      DH_SCAN_STATUS=1
    fi
  else
    if docker ps --format "$DOCKER_PS_FORMAT" \
      > "$DH_SCAN" 2>/dev/null; then
      DH_SCAN_STATUS=0
    else
      DH_SCAN_STATUS=1
    fi
  fi
  if [ "$DH_SCAN_STATUS" -ne 0 ]; then
    echo "host maintenance: Docker scan unavailable; skipping Docker"
    rm -f "$DH_SCAN"
    return 0
  fi
  while IFS='|' read -r DH_ID DH_NAME DH_PROJECT DH_SERVICE DH_WORKDIR DH_CONFIGS DH_ONEOFF; do
    [ -n "$DH_ID" ] || continue
    if [ -z "$DH_PROJECT" ] || [ -z "$DH_SERVICE" ]; then
      echo "host maintenance: skipping unmanaged Docker container $DH_NAME"
      continue
    fi
    if [ "$DH_ONEOFF" = "True" ] || [ "$DH_ONEOFF" = "true" ]; then
      echo "host maintenance: skipping one-off Compose container $DH_NAME"
      continue
    fi
    if ! compose_config_valid "$DH_WORKDIR" "$DH_CONFIGS"; then
      echo "host maintenance: skipping $DH_NAME; compose config unavailable"
      continue
    fi
    if compose_config_uses_interpolation "$DH_CONFIGS"; then
      echo "host maintenance: skipping $DH_NAME; compose config uses environment interpolation"
      continue
    fi
    if ! DH_REGULAR_COUNT=$(compose_regular_container_count "$DH_PROJECT" "$DH_SERVICE"); then
      echo "host maintenance: skipping $DH_NAME; compose container inventory unavailable"
      continue
    fi
    if [ "$DH_REGULAR_COUNT" -ne 1 ]; then
      echo "host maintenance: skipping $DH_NAME; multiple Compose replicas or ambiguous state"
      continue
    fi
    if compose_project_command \
      "$DH_WORKDIR" "$DH_PROJECT" "$DH_CONFIGS" "$DH_SERVICE" pull; then
      compose_project_command \
        "$DH_WORKDIR" "$DH_PROJECT" "$DH_CONFIGS" "$DH_SERVICE" up \
        || DH_FAILURES=$((DH_FAILURES + 1))
    else
      DH_FAILURES=$((DH_FAILURES + 1))
    fi
  done < "$DH_SCAN"
  rm -f "$DH_SCAN"
  if docker image inspect moonshine-asr >/dev/null 2>&1 \
    && [ -f deploy/moonshine/Dockerfile ]; then
    run_maintenance_phase "moonshine-asr image" 600 \
      docker build --pull -q \
      --build-arg "MOONSHINE_PACKAGES_STAMP=$(date -u +%F)" \
      -t moonshine-asr deploy/moonshine \
      || DH_FAILURES=$((DH_FAILURES + 1))
  fi
  [ "$DH_FAILURES" -eq 0 ]
}

run_apk_host_maintenance() {
  if ! command -v apk >/dev/null 2>&1 || [ "$(id -u)" -ne 0 ]; then
    return 0
  fi
  RAH_STATUS=0
  RAH_KERNEL_BEFORE=$(apk list --installed linux-virt linux-lts linux-stable linux-edge 2>/dev/null || true)
  run_maintenance_phase "apk upgrade" 600 apk upgrade --update-cache \
    || RAH_STATUS=1
  RAH_KERNEL_AFTER=$(apk list --installed linux-virt linux-lts linux-stable linux-edge 2>/dev/null || true)
  if [ "$RAH_KERNEL_BEFORE" != "$RAH_KERNEL_AFTER" ]; then
    record_reboot_needed
    echo "host maintenance: kernel updated; reboot required"
  fi
  return "$RAH_STATUS"
}

run_host_maintenance() {
  if ! host_maintenance_due; then
    echo "host maintenance not due"
    return 0
  fi
  date +%s > "$HOST_MAINTENANCE_STAMP"
  HM_FAILURES=0
  if [ -x "$VENV_BIN/python" ] && [ -x "$VENV_BIN/pip" ]; then
    run_maintenance_phase "bridge pip" 600 \
      "$VENV_BIN/python" -m pip install -q --upgrade pip \
      || HM_FAILURES=$((HM_FAILURES + 1))
    # shellcheck disable=SC2046
    run_maintenance_phase "bridge Python dependencies" 600 \
      "$VENV_BIN/pip" install -q --upgrade $("$VENV_BIN/python" deploy/requirements.py) \
      || HM_FAILURES=$((HM_FAILURES + 1))
    if "$VENV_BIN/python" -c "import faster_whisper" >/dev/null 2>&1; then
      # shellcheck disable=SC2046
      run_maintenance_phase "transcription Python dependencies" 600 \
        "$VENV_BIN/pip" install -q --upgrade $("$VENV_BIN/python" deploy/requirements.py transcription) \
        || HM_FAILURES=$((HM_FAILURES + 1))
    fi
  fi
  HM_DEVIN_CLI="${DEVIN_LOCAL_CLI:-}"
  if [ -z "$HM_DEVIN_CLI" ] && [ -f .env ]; then
    HM_DEVIN_CLI=$(sed -n 's/^DEVIN_LOCAL_CLI=//p' .env | tail -n 1 | tr -d "'\"")
  fi
  HM_DEVIN_CLI="${HM_DEVIN_CLI:-devin}"
  if [ "$(id -u)" -eq 0 ] && id telegram-devin >/dev/null 2>&1; then
    HM_DEVIN_UPDATE="su -s /bin/sh - telegram-devin -c 'exec \"$HM_DEVIN_CLI\" update'"
  else
    HM_DEVIN_UPDATE="exec \"$HM_DEVIN_CLI\" update"
  fi
  if command -v "$HM_DEVIN_CLI" >/dev/null 2>&1 \
    || { [ "$(id -u)" -eq 0 ] && id telegram-devin >/dev/null 2>&1; }; then
    run_maintenance_phase "Devin CLI" 300 sh -c "$HM_DEVIN_UPDATE" \
      </dev/null 9>&- || HM_FAILURES=$((HM_FAILURES + 1))
  fi
  if command -v uv >/dev/null 2>&1; then
    run_maintenance_phase "uv tools" 600 uv tool upgrade --all \
      || HM_FAILURES=$((HM_FAILURES + 1))
  fi
  if command -v npm >/dev/null 2>&1; then
    run_maintenance_phase "npm global tools" 600 npm update -g \
      || HM_FAILURES=$((HM_FAILURES + 1))
  fi
  if command -v docker >/dev/null 2>&1; then
    docker_host_maintenance || HM_FAILURES=$((HM_FAILURES + 1))
  fi
  if command -v apk >/dev/null 2>&1 && [ "$(id -u)" -eq 0 ]; then
    if busy_deferred; then
      echo "host maintenance: Alpine package maintenance deferred: a local turn is in flight"
      : > "$HOST_MAINTENANCE_APK_PENDING"
    else
      rm -f "$HOST_MAINTENANCE_APK_PENDING"
      run_apk_host_maintenance || HM_FAILURES=$((HM_FAILURES + 1))
    fi
  fi
  REBOOT_STATUS=0
  reboot_if_needed || REBOOT_STATUS=$?
  if [ "$REBOOT_STATUS" -ne 0 ] && [ "$REBOOT_STATUS" -ne 2 ]; then
    HM_FAILURES=$((HM_FAILURES + 1))
  fi
  if [ "$HM_FAILURES" -eq 0 ]; then
    echo "host maintenance complete"
    return 0
  fi
  echo "host maintenance finished with $HM_FAILURES failed phase(s)"
  return 1
}

# semver numeric component: no leading zeroes
NUM='0|[1-9][0-9]*'
MODE=branch; PATTERN=
if [ "$CHANNEL" = stable ]; then
  MODE=tag; PATTERN='v*'
elif printf '%s\n' "$CHANNEL" | grep -qE "^v($NUM)(\\.($NUM)){0,2}$"; then
  MODE=tag
  V="${CHANNEL#v}"
  case "$V" in
    *.*.*) PATTERN="v$V" ;;     # exact pin   v1.2.3
    *.*)   PATTERN="v$V.*" ;;   # minor line  v1.2.*
    *)     PATTERN="v$V.*.*" ;; # major line  v1.*.*
  esac
fi

TAG=
if [ "$MODE" = tag ]; then
  git fetch -q --prune origin '+refs/tags/v*:refs/tags/v*'
  # tag channels only ever deploy commits merged into main; fail closed if
  # origin/main cannot be resolved rather than admitting unmerged tags
  git fetch -q origin '+refs/heads/main:refs/remotes/origin/main' || \
    { echo "release channels require fetching origin/main"; exit 1; }
  TAG=$(git tag -l "$PATTERN" --sort=-v:refname --merged origin/main | \
    grep -E "^v($NUM)\\.($NUM)\\.($NUM)$" | head -n 1)
  [ -n "$TAG" ] || { echo "no release tag matches channel '$CHANNEL'"; exit 1; }
  REMOTE=$(git rev-parse "$TAG^{commit}")
  TRACK="$TAG"
else
  # drop stale remote refs first: a deleted origin/release would otherwise
  # block creating refs/remotes/origin/release/v2 on a channel switch
  git remote prune origin >/dev/null 2>&1 || true
  # explicit refspec: branch names like +canary or @ must not be read as
  # refspec syntax or HEAD shorthand
  git fetch -q origin "+refs/heads/$CHANNEL:refs/remotes/origin/$CHANNEL"
  REMOTE=$(git rev-parse "origin/$CHANNEL")
  TRACK="$CHANNEL"
fi

LOCAL=$(git rev-parse HEAD)
if [ "$LOCAL" = "$REMOTE" ] && git diff --quiet && git diff --cached --quiet && [ "$PREV" = "$REMOTE" ]; then
  echo "up to date at $(git rev-parse --short HEAD) ($TRACK)"
  HOST_MAINTENANCE_STATUS=0
  if [ "$CHECK" = 0 ] && [ "${SELF_UPDATE_HOST_MAINTENANCE:-}" = "1" ]; then
    if [ -f "$HOST_MAINTENANCE_APK_PENDING" ] && ! host_maintenance_due; then
      echo "host maintenance: retrying deferred Alpine package maintenance"
      rm -f "$HOST_MAINTENANCE_APK_PENDING"
      run_apk_host_maintenance || HOST_MAINTENANCE_STATUS=$((HOST_MAINTENANCE_STATUS + 1))
      REBOOT_STATUS=0
      reboot_if_needed || REBOOT_STATUS=$?
      if [ "$REBOOT_STATUS" -ne 0 ] && [ "$REBOOT_STATUS" -ne 2 ]; then
        HOST_MAINTENANCE_STATUS=$((HOST_MAINTENANCE_STATUS + 1))
      fi
    else
      run_host_maintenance || HOST_MAINTENANCE_STATUS=$?
    fi
  fi
  exit "$HOST_MAINTENANCE_STATUS"
fi
if [ "$LOCAL" = "$REMOTE" ]; then
  if ! git diff --quiet || ! git diff --cached --quiet; then
    echo "local changes detected; resetting to $TRACK"
  elif [ -z "$PREV" ]; then
    echo "no deploy marker; installing"
  else
    echo "previous update of $(git rev-parse --short "$REMOTE") incomplete; retrying install"
  fi
else
  echo "update available: $(git rev-parse --short "$LOCAL") -> $(git rev-parse --short "$REMOTE") ($TRACK)"
  git log --oneline "$LOCAL..$REMOTE" | head -20
fi
[ "$CHECK" = 1 ] && exit 0
git reset -q --hard
# deploy-only checkout: detached HEAD in both modes — creating local branch
# refs only buys name/dir conflicts when channels switch nesting
git checkout -q -f --detach "$REMOTE"
[ "$(git rev-parse HEAD)" = "$REMOTE" ] || { echo "checkout failed"; exit 1; }
# a checkout that replaced this script leaves the running shell reading
# the old inode — every line from here on would be the OLD revision's
# logic applied to the NEW tree (the requirements.txt -> pyproject.toml
# switch broke an update exactly that way). Hand install + restart to the
# new revision's own text. The update lock is kept through the exec —
# flock stays held on inherited fd 9 and the mkdir lock's pid file still
# names this pid — so a racing --check can't take it in a release gap and
# strand the checkout uninstalled. Detached children spawned below close
# fd 9 themselves (9>&-). _SELF_UPDATE_RESTARTED bounds to one re-exec.
if [ -z "${_SELF_UPDATE_RESTARTED:-}" ]; then
  _SELF_UPDATE_RESTARTED=1 _SELF_UPDATE_FROM="$LOCAL" \
    exec sh deploy/self-update.sh "$@"
fi
if [ -z "$PREV" ] || ! git cat-file -e "$PREV^{commit}" 2>/dev/null; then
  # shellcheck disable=SC2046
  "$VENV_BIN/pip" install -q $("$VENV_BIN/python" deploy/requirements.py)
elif ! git diff --quiet "$PREV" "$REMOTE" -- pyproject.toml; then
  # shellcheck disable=SC2046
  "$VENV_BIN/pip" install -q $("$VENV_BIN/python" deploy/requirements.py)
fi
if [ -f pyproject.toml ] \
  && "$VENV_BIN/python" -c "import faster_whisper" >/dev/null 2>&1 \
  && [ -n "$PREV" ] \
  && git cat-file -e "$PREV^{commit}" 2>/dev/null \
  && ! git diff --quiet "$PREV" "$REMOTE" -- pyproject.toml; then
  # shellcheck disable=SC2046
  "$VENV_BIN/pip" install -q $("$VENV_BIN/python" deploy/requirements.py transcription)
fi
# the local backend runs `devin acp` — keep the CLI itself current on the
# same cadence. Best-effort: a missing, failing or slow `devin update`
# must never stall or fail a bridge deploy. It runs here, before the
# restart is scheduled, because a detached child stays in the service
# cgroup and systemd kills it mid-download when the bridge restarts.
DEVIN_CLI="${DEVIN_LOCAL_CLI:-}"
# the bridge reads DEVIN_LOCAL_CLI from .env via Settings; this shell only
# sees exported vars, so fall back to the file (parsed, never sourced —
# .env can hold secrets and must not be eval'd as shell)
if [ -z "$DEVIN_CLI" ] && [ -f .env ]; then
  DEVIN_CLI=$(sed -n 's/^DEVIN_LOCAL_CLI=//p' .env | tail -n 1 | tr -d "'\"")
fi
DEVIN_CLI="${DEVIN_CLI:-devin}"
# the service runs as telegram-devin; a root cron hitting `devin update`
# would refresh root's install while the service's own goes stale
if [ "$(id -u)" -eq 0 ] && id telegram-devin >/dev/null 2>&1; then
  DEVIN_UPDATE="su -s /bin/sh - telegram-devin -c 'exec \"$DEVIN_CLI\" update'"
else
  DEVIN_UPDATE="exec \"$DEVIN_CLI\" update"
fi
if command -v "$DEVIN_CLI" >/dev/null 2>&1 \
  || { [ "$(id -u)" -eq 0 ] && id telegram-devin >/dev/null 2>&1; }; then
  if command -v timeout >/dev/null 2>&1; then
    # bounded foreground: done before the restart no matter how it ends
    timeout 300 sh -c "$DEVIN_UPDATE" >/dev/null 2>&1 </dev/null 9>&- || true
  else
    # no timeout (macOS): detach; fd 9 closed so the child can't inherit
    # the update lock (same hazard as the restart wrapper)
    nohup sh -c "$DEVIN_UPDATE" >/dev/null 2>&1 </dev/null 9>&- &
  fi
fi
# shortcut: a turn starting in the ~2s before the detached restart can still be interrupted.
if busy_deferred; then
  echo "update installed; restart deferred: a local turn is in flight"
  exit 0
fi
echo "$REMOTE" > "$MARKER"
# restart detached so a caller running inside the service (the /update
# command) can still reply before the process is recycled. Close the lock fd
# (9>&-) so the restarted service does not inherit the flock and block every
# later update with "another update is running".
# leave a pending-notification marker for the restarted process: old rev,
# new rev, an optional chat target ($SELF_UPDATE_NOTIFY, empty for cron); the
# bridge appends a delivery attempt count and removes the file once announced
write_pending() { printf '%s\n%s\n%s\n' "${_SELF_UPDATE_FROM:-$LOCAL}" "$REMOTE" "${SELF_UPDATE_NOTIFY:-}" > .self-update-pending; }
restart_after() {
  write_pending
  if command -v flock >/dev/null 2>&1; then
    # serialize concurrent detached restarts on the update lock: two
    # stop+start pairs racing (e.g. /update + cron) can leave a start
    # outliving the other's stop and spawn duplicate supervise-daemons.
    # flock with no -w is safe here: the lock releases when the holder's
    # fd closes, even on death — a live-but-hung updater should block the
    # restart rather than race it. The lock path travels as $0 so an
    # apostrophe in SELF_UPDATE_LOCK can't break the inner shell.
    # the lock is held only while the restart command runs — fd 9 must be
    # closed inside it (9>&-) or the service it starts inherits the flock
    # and every later update reports "another update is running" forever
    nohup sh -c "sleep 2; exec 9>\"\$0\"; flock 9; ( $1 ) 9>&-" "$LOCK" >/dev/null 2>&1 9>&- &
  else
    nohup sh -c "sleep 2; $1" >/dev/null 2>&1 9>&- &
  fi
  echo "restarting $SERVICE${2:+ ($2)}"
}
# the bridge exports BRIDGE_PID to the commands it runs; a Windows-native
# parent is invisible to $PPID under Git Bash, so it needs taskkill
BRIDGE_PID="${BRIDGE_PID:-$PPID}"
case "$(uname -s)" in
  MINGW*|MSYS*|CYGWIN*) KILL="taskkill //F //PID $BRIDGE_PID" ;;
  *) KILL="kill -TERM $BRIDGE_PID" ;;
esac
if [ "$(id -u)" -eq 0 ] && command -v rc-service >/dev/null 2>&1; then
  # keep the poll-loop watchdog and updater cron entries current with the
  # checkout; hosts installed before either existed gain it on their next
  # update. The target is configurable so tests never touch /etc.
  OPENRC_CRON_DIR="${SELF_UPDATE_OPENRC_CRON_DIR:-/etc/periodic/15min}"
  if [ -d "$OPENRC_CRON_DIR" ] && [ -f deploy/openrc/telegram-devin-bridge-watchdog ]; then
    install -m 0755 deploy/openrc/telegram-devin-bridge-watchdog \
      "$OPENRC_CRON_DIR/telegram-devin-bridge-watchdog"
  fi
  if [ -d "$OPENRC_CRON_DIR" ] && [ -f deploy/openrc/telegram-devin-bridge-update ]; then
    install -m 0755 deploy/openrc/telegram-devin-bridge-update \
      "$OPENRC_CRON_DIR/telegram-devin-bridge-update"
  fi
  # rc-service only stops the pidfile-tracked supervise-daemon — orphans
  # from earlier races keep their child holding the port, so the new
  # process dies on EADDRINUSE forever (the "stuck update" loop). Sweep
  # every supervise-daemon for this service before starting.
  # d[a]emon: pkill -f matches against every cmdline, including this
  # restart shell's own (the pattern text lives in its arguments). The
  # bracket keeps the regex from matching its literal self.
  restart_after "rc-service $SERVICE stop; pkill -f 'supervise-d[a]emon $SERVICE --start' 2>/dev/null; sleep 1; rc-service $SERVICE start"
elif [ "$(id -u)" -eq 0 ] && command -v systemctl >/dev/null 2>&1; then
  restart_after "systemctl restart $SERVICE"
elif [ -n "${RC_SVCNAME:-}" ] || [ -n "${BRIDGE_SUPERVISED:-}" ]; then
  # OpenRC, launchd (deploy/macos) and deploy/windows/run.ps1 respawn us
  restart_after "$KILL" "supervisor respawn"
elif [ -n "${INVOCATION_ID:-}" ]; then
  # only TERM the caller when it is the service's own main process:
  # INVOCATION_ID leaks into every shell on systemd hosts, so a manual
  # run (or a test subprocess) would otherwise kill the caller's shell
  SYSTEM_MAINPID=$(systemctl show -p MainPID --value "$SERVICE" 2>/dev/null || true)
  USER_MAINPID=$(systemctl --user show -p MainPID --value "$SERVICE" 2>/dev/null || true)
  if [ "${SYSTEM_MAINPID:-0}" = "$BRIDGE_PID" ] || [ "${USER_MAINPID:-0}" = "$BRIDGE_PID" ]; then
    restart_after "$KILL" "supervisor respawn"
  else
    echo "restart $SERVICE manually to load the update"
  fi
else
  echo "restart $SERVICE manually to load the update"
fi
echo "updated to $(git rev-parse --short "$REMOTE") ($TRACK)"
