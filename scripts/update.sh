#!/usr/bin/env bash
# One-command, fail-loud update for Murphy's Bench — with AUTO-ROLLBACK.
#
#   scripts/update.sh              # deploy the latest RELEASE TAG (vX.Y.Z)
#   scripts/update.sh v0.3.0       # deploy a specific tag
#   scripts/update.sh main         # deploy latest on a branch (staging/testing)
#   scripts/update.sh --no-rollback <ref>   # leave a failed update in place (debugging)
#
# It ALWAYS backs up first (snapshot-before-migrate). If anything after that goes
# wrong — bad deps, failed migration, broken restart — it AUTOMATICALLY rolls the
# code AND the database back to where it started and verifies the app is healthy
# again. Run as the app user; the only privileged step is the service
# restart (already passwordless for this unit).
set -euo pipefail

APP="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$APP/venv/bin"
cd "$APP"

# With the offset from UTC, so Settings can show the line in the shop's time.
log()  { echo "$(date '+%F %T %z') update: $*"; }
# Only before anything has changed. Exit 3 says so to the Update panel; 1 is an update that was
# rolled back, 2 one that could not be.
fail() { echo "UPDATE FAILED: $*" >&2; exit 3; }

# manual_abort: rollback itself failed — the worst case. Tell the human exactly
# how to recover by hand, with the backup that can restore the DB.
manual_abort() {
    echo "ROLLBACK FAILED: $1" >&2
    echo "  ⚠ MANUAL RECOVERY NEEDED — the app may be down." >&2
    echo "  Pre-update backup: ${BACKUP_TARBALL:-<none>}" >&2
    echo "  Recover by hand:" >&2
    # The restore before collectstatic: an interrupted one leaves a marker that stops anything of MB's code
    # from starting until it is run again (CodeRabbit on #128).
    echo "    cd $APP && git checkout --force $PREV && $VENV/pip install -r requirements.txt \\" >&2
    echo "      && RESTORE_YES=1 scripts/restore.sh $BACKUP_TARBALL --keep-env --accept-unreadable \\" >&2
    echo "      && $VENV/python manage.py collectstatic --noinput" >&2
    exit 2
}

# rollback: revert code + DB to the pre-update state and confirm health.
rollback() {
    local why="$1"
    if [ "$NO_ROLLBACK" = 1 ]; then
        echo "UPDATE FAILED: $why" >&2
        echo "  Auto-rollback DISABLED (--no-rollback) — the box may be in a broken state." >&2
        echo "  Pre-update backup: $BACKUP_TARBALL ; previous code: $PREV ($PREV_VER)" >&2
        echo "  Recover: cd $APP && git checkout --force $PREV && $VENV/pip install -r requirements.txt \\" >&2
        echo "    && RESTORE_YES=1 scripts/restore.sh $BACKUP_TARBALL --keep-env --accept-unreadable \\" >&2
        echo "    && $VENV/python manage.py collectstatic --noinput" >&2
        exit 1
    fi
    log "UPDATE FAILED ($why) — AUTO-ROLLING BACK to $PREV ($PREV_VER)..."
    git checkout --force --quiet "$PREV"                          || manual_abort "git checkout $PREV"
    "$VENV/pip" install -q -r requirements.txt                    || manual_abort "pip install"
    "$VENV/python" manage.py collectstatic --noinput >/dev/null   || manual_abort "collectstatic"
    # restore.sh restores the DB (+ protected/ + media/), restarts, and health-checks. It is this
    # box's own data from minutes ago: a password that was unreadable then is no reason to stop.
    MB_OPERATION_FD=7 MB_OPERATION_BY=update RESTORE_YES=1 "$APP/scripts/restore.sh" "$BACKUP_TARBALL" --keep-env --accept-unreadable \
        || manual_abort "DB restore"
    log "ROLLED BACK to $PREV ($PREV_VER) and verified healthy. Original failure: $why"
    exit 1
}

[ -f manage.py ] || fail "no manage.py in $APP — wrong directory?"
command -v git >/dev/null || fail "git not installed"

# One update, restore or install at a time, from here until this script ends, a rollback
# included: rollback() hands this open file to restore.sh, which needs the same lock.
command -v flock >/dev/null || fail "flock not found (Ubuntu package util-linux). NOTHING HAS BEEN CHANGED."
mkdir -p logs
[ -e logs/operation.lock ] || : > logs/operation.lock
# exec ends the script outright on a file it cannot open, before fail can say nothing changed.
[ -r logs/operation.lock ] || fail "logs/operation.lock cannot be read. NOTHING HAS BEEN CHANGED. It should belong to the user Murphy's Bench runs as."
exec 7<logs/operation.lock
flock -n 7 || fail "a restore, an install or another update is running. NOTHING HAS BEEN CHANGED. Try again when it has finished."
# A restore that was interrupted comes first: what is live may be a mix (core/restore.py).
if [ -e logs/restore-in-progress ]; then fail "a restore was interrupted. Run it again: $(cat logs/restore-in-progress). NOTHING HAS BEEN CHANGED."; fi


# 0) PRE-FLIGHT: never begin an update we cannot finish OR undo.
#
# Both the finish (step 7, restart) and the undo (rollback → restore.sh, which
# stops and starts the service) need root. If that isn't available without a
# password, the failure does not land at step 7 where it looks survivable — it
# lands twice: the restart fails, auto-rollback starts, and then restore.sh
# cannot stop the service either. The box is left on the OLD code with the NEW
# migrations already applied to its database, printing MANUAL RECOVERY NEEDED at
# someone who did nothing but click a button. A tester hit exactly this.
#
# Checked here, before the snapshot and before a single change, where the only
# cost of saying no is an update that didn't start. -n means "fail rather than
# prompt", which is the condition the systemd one-shot behind the in-app Update
# button always runs under.
# One exception, at the bottom: a human running this by hand from a terminal CAN
# supply a password. We take it once, up front, so the rollback path never stalls
# on a prompt halfway through a restore.
#
# The path is pinned, not taken from PATH: it is compared against the sudoers grant
# scripts/install.sh wrote, and a PATH-derived path would not match it.
SYSTEMCTL=/usr/bin/systemctl
[ -x "$SYSTEMCTL" ] || SYSTEMCTL=/bin/systemctl

# ⚠ DO NOT decide this by matching sudo's refusal text. Round 1 of this fix used
# `sudo -n -l`, which is a false pass (it answers "permitted", true even when a
# password is required). Round 2 read sudo's stderr prose, which is fragile: the
# wording varies by sudo version and is localized, so a non-English box would
# silently pass.
#
# This asks a question with a machine-checkable answer instead. sudo writes its
# refusal to STDERR, so if it refuses, stdout is empty. `systemctl is-active`
# prints a fixed, unlocalized enum. Seeing one of those words means the command
# actually ran with privilege; anything else means it did not. No prose is parsed.
sudo_can_control_service() {
    local out
    out="$(LC_ALL=C sudo -n "$SYSTEMCTL" is-active murphys-bench 2>/dev/null || true)"
    # Deliberately NOT an enum of systemd states. Round 3 of this review pointed
    # out that an enumeration is a false-FAIL waiting to happen: systemd can add a
    # state word (it has before) and a box running it would be told, wrongly, that
    # it has no privilege. What actually matters is only whether systemctl ran at
    # all. sudo writes its refusal to stderr, so a refusal leaves stdout EMPTY;
    # any single lowercase word means the command executed with privilege.
    case "$out" in
        '') return 1 ;;
        *[!a-z-]*) return 1 ;;
        *) return 0 ;;
    esac
}

# Each verb the ROLLBACK needs, not just the one the update needs.
#
# Grepping a flattened `sudo -l` could match a verb from one rule against the
# NOPASSWD of another, so this matches within a single line and against the full
# resolved binary path. It is a secondary check: the authority for stop/start is
# the rollback drill, which actually runs them.
missing_verbs=""
policy="$(LC_ALL=C sudo -n -l 2>/dev/null || true)"
for verb in restart stop start; do
    printf '%s\n' "$policy" | grep -F 'NOPASSWD' | grep -qF "$SYSTEMCTL $verb murphys-bench" \
        || missing_verbs="$missing_verbs $verb"
done

if ! sudo_can_control_service || [ -n "$missing_verbs" ]; then
    if [ -t 0 ]; then
        log "this box lacks the passwordless service-control rule (missing:${missing_verbs:- none});
       asking for your password once so the update (and any rollback) can control
       the service without stalling.
       Run 'scripts/install.sh' to install the rule and stop being asked."
        sudo -v || fail "could not authenticate — nothing has been changed"
    else
        fail "this box cannot control the Murphy's Bench service without a password,
  so an update could neither finish nor safely roll back. NOTHING HAS BEEN CHANGED.
  Missing verbs:${missing_verbs:- (the rule appears absent entirely)}

  Fix it once, then update again:
    cd $APP && scripts/install.sh

  (That writes /etc/sudoers.d/murphys-bench, granting this user passwordless
  restart/stop/start of this one service and nothing else. It will ask for your password
  once, which is why it must be run from a terminal rather than the in-app
  Update button.)"
    fi
fi

# Parse args: one optional ref + an optional --no-rollback flag, any order.
REF=""
NO_ROLLBACK=0
for a in "$@"; do
    case "$a" in
        --no-rollback) NO_ROLLBACK=1 ;;
        -*) fail "unknown flag '$a'" ;;
        *) if [ -z "$REF" ]; then REF="$a"; else fail "unexpected extra argument '$a'"; fi ;;
    esac
done

# 1) Snapshot the current state to a LOCAL rollback tarball BEFORE anything is
#    touched. This is a same-box safety net for auto-rollback and is independent
#    of the off-box backup destinations (which mb_backup.sh ships to and then
#    deletes the local copy). --staging-only builds a verified local tarball and
#    keeps it, needing no configured destination. If this fails, nothing changed.
log "snapshotting before update (rollback point)..."
BACKUP_TARBALL="$APP/backups/preupdate-$(date +%Y%m%d-%H%M%S%z).tar.gz"
# The backup says the name it really used: one that lacks files the server had already lost ends
# -incomplete.tar.gz, like every other backup (decision 8), and the undo below must find it.
SNAPSHOT_NAME="$APP/logs/preupdate-name"
rm -f "$SNAPSHOT_NAME"
"$APP/scripts/mb_backup.sh" --staging-only "$BACKUP_TARBALL" "$SNAPSHOT_NAME" \
    || fail "pre-update snapshot failed — aborting, nothing was changed"
BACKUP_TARBALL="$(cat "$SNAPSHOT_NAME" 2>/dev/null || true)"
rm -f "$SNAPSHOT_NAME"
[ -n "$BACKUP_TARBALL" ] && [ -f "$BACKUP_TARBALL" ] || fail "could not create the pre-update rollback tarball — aborting before any change"
case "$BACKUP_TARBALL" in *-incomplete.tar.gz) log "the server had already lost files this snapshot cannot hold; it is marked incomplete, and the update goes ahead" ;; esac
log "rollback point: $BACKUP_TARBALL"
# Keep only the last 3 pre-update rollback tarballs (this is not the off-box backup).
ls -1t "$APP/backups"/preupdate-*.tar.gz 2>/dev/null | tail -n +4 | xargs -r rm -f

# 2) Remember where we are (commit + human version), for rollback + reporting.
PREV="$(git rev-parse --short HEAD)"
PREV_VER="$(git describe --tags --always 2>/dev/null || echo "$PREV")"

# 3) Fetch and resolve the target: no arg = latest release tag; arg = that ref.
git fetch --all --tags --quiet || fail "git fetch failed"
if [ -n "$REF" ]; then
    # A BRANCH name must deploy the freshly-fetched REMOTE tip, not the box's stale
    # local branch ref. `git checkout main` lands on the LOCAL `main`, which fetch does
    # NOT fast-forward — so a plain checkout could silently deploy an OLD commit (it once
    # downgraded mb-test). When the ref resolves to a remote branch, check out the
    # remote-tracking ref (detached) so we always land on origin/<branch>. Tags and SHAs
    # are absolute refs — they resolve to the same commit locally or remote — so they're
    # checked out exactly as given.
    if git show-ref --verify --quiet "refs/remotes/origin/$REF"; then
        TARGET="origin/$REF"
    else
        TARGET="$REF"
    fi
else
    # ONLY strict vX.Y.Z release tags. Both `sort -V` and git's own `-v:refname`
    # rank a prerelease ABOVE the release it precedes: with v0.10.0 and
    # v0.10.0-rc1 both present, each of them picks v0.10.0-rc1. Since this is what
    # the in-app Update button deploys, pushing a single release-candidate tag
    # would hand every install in the field a prerelease as "the latest release",
    # and a pushed tag cannot be withdrawn once boxes have seen it.
    # `|| true` is load-bearing. This script runs under `set -euo pipefail`, and
    # grep exits 1 when nothing matches — which is exactly the "only prerelease
    # tags exist" case. Without it the script dies HERE, silently, and the
    # explanatory failure on the next line never runs. It still fails closed
    # either way; the cost is the diagnostic, which is the whole reason that line
    # exists.
    TARGET="$(git tag -l 'v*' | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | sort -V | tail -1 || true)"
    [ -n "$TARGET" ] || fail "no release tags exist yet. Create one with scripts/release.sh \
(on your dev machine, after CI is green), or pass an explicit ref to deploy untagged \
code, e.g.: scripts/update.sh main"
fi

# Checkout is the boundary: it's atomic (a failure leaves the tree at PREV), so a
# plain fail here is safe — nothing has been mutated yet. `--detach` keeps branch
# deploys on the exact origin/<branch> commit (we never track a local branch on the box).
git checkout --quiet --detach "$TARGET" || fail "could not check out '$TARGET' (local changes on the box? resolve them, then re-run)"
NEW="$(git rev-parse --short HEAD)"
NEW_VER="$(git describe --tags --always 2>/dev/null || echo "$NEW")"
log "code: $PREV_VER ($PREV) -> $NEW_VER ($NEW)"

# ── From here on, any failure AUTO-ROLLS-BACK code + DB. ─────────────────────

# 4) Dependencies (fast no-op when unchanged).
"$VENV/pip" install -q -r requirements.txt || rollback "pip install failed"

# 5) Database migrations.
"$VENV/python" manage.py migrate --noinput || rollback "migrate failed"

# 6) Collect static. (Until v0.13.4 a Tailwind build ran first; the frame is
#    Tabler now, vendored, nothing to compile.)
"$VENV/python" manage.py collectstatic --noinput >/dev/null || rollback "collectstatic failed"
# collectstatic writes new files with the app user's umask; nginx serves them as
# www-data. Without this, an update can leave freshly-added assets unreadable and
# the UI renders unstyled — the same failure install.sh guards against at install
# time, reintroduced one release later.
chmod -R o+rX "$APP/staticfiles" 2>/dev/null || true

# Post-update health of the DEPLOYMENT layer, not just the app. An install made
# before the July 2026 portability fix has no background-job units at all and may
# have an unreadable static directory; updating the code does not repair either,
# because both need sudo that this script deliberately does not have (prod grants
# it NOPASSWD for `systemctl restart` and nothing else). So: detect, and say so
# loudly with the exact command. Never silent, never fatal — a good update must
# not roll back over this.
#
# The check itself lives in scripts/check_install.sh, because install_units.sh and
# install.sh have to run the SAME check when they finish. It used to live here,
# and only here, so the fix this warning tells you to run could repair the box
# and not clear the warning — see that script's header.
#
# ⚠ The tree has already been checked out to the target by this point, so on a
# rollback to any release older than this one the script is simply not there.
# Say so rather than passing silently: a completeness check that quietly does
# nothing is the exact failure mode it exists to prevent.
if [ -f "$APP/scripts/check_install.sh" ]; then
    bash "$APP/scripts/check_install.sh" || true
else
    log "note: this release has no scripts/check_install.sh, so the install-completeness"
    log "      check did not run. Any existing warning in the app is left as it was."
fi

# 6b) Regenerate the backup destination files from SiteSettings, so a fresh box /
# post-restore never silently loses its configured offsite target. Non-fatal —
# an un-configured box just stays local-only.
"$VENV/python" manage.py render_backup_config >/dev/null 2>&1 || log "render_backup_config skipped (non-fatal)"

# 7) Restart the app.
# Absolute path, matching the sudoers grant — see the pre-flight note above.
sudo "$SYSTEMCTL" restart murphys-bench || rollback "service restart failed"

# 8) Health check — poll until the app finishes warming up after the restart, then
#    confirm it answers. We probe nginx on :80 (works whether gunicorn is on a unix
#    socket or a TCP port — nginx fronts both); we do NOT assume a specific socket
#    path. We connect to 127.0.0.1 (no dependency on LAN routing/DNS) but send the
#    real Host header from ALLOWED_HOSTS, so the probe exercises the same
#    Django ALLOWED_HOSTS check real traffic hits — previously this probed with
#    Host: 127.0.0.1, which prod's ALLOWED_HOSTS omitted, so it always got a 400
#    that was then excused as "still healthy." That masked the check rather than
#    passing it: a real ALLOWED_HOSTS misconfiguration would have reported
#    healthy too. Now a 2xx/3xx means genuinely healthy; a 4xx or 5xx (or no
#    connection) after the grace window is a real failure and triggers rollback.
PROBE_HOST="$(grep -E '^ALLOWED_HOSTS=' .env 2>/dev/null | cut -d= -f2- | cut -d, -f1)"
PROBE_HOST="${PROBE_HOST:-127.0.0.1}"
code=000
for _ in $(seq 1 15); do
    if systemctl is-active --quiet murphys-bench; then
        code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -H "Host: $PROBE_HOST" http://127.0.0.1/ || echo 000)"
        case "$code" in 2*|3*) break ;; esac
    fi
    sleep 1
done
case "$code" in
    2*|3*) log "app healthy (HTTP $code, Host: $PROBE_HOST)" ;;
    *)     rollback "app not healthy after restart (HTTP $code, Host: $PROBE_HOST)" ;;
esac

log "DONE: $PREV_VER ($PREV) -> $NEW_VER ($NEW)."
