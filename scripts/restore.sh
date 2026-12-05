#!/usr/bin/env bash
# One-command restore for Murphy's Bench, from a backup tarball produced by mb_backup.sh.
#
#   scripts/restore.sh backups/mb-backup-YYYYMMDD-HHMMSS-0800.tar.gz
#   scripts/restore.sh <tarball> --with-env           # also restore the bundled .env (fresh-box DR)
#   scripts/restore.sh <tarball> --accept-unreadable  # some or all saved passwords were encrypted
#                                                     # with a key that is lost: restore the rest
#
# Restores the SQLite database + protected/ (attachments) + media/, and rewrites the backup
# schedule's files from the restored settings. By DEFAULT it does NOT touch your live .env, so
# a same-box rollback keeps the current secrets (incl. the FIELD_ENCRYPTION_KEY). Pass
# --with-env to also restore the bundled .env when rebuilding on a fresh machine.
#
# HOW IT WORKS, and what to keep true when changing it:
#
#   1. One at a time. A restore, an update and an install hold the same lock from start to finish.
#   2. Everything is made ready first, in a folder of this run's own, while the app is up:
#      unpacked, checked, migrated. Nothing live is touched, so any failure changes nothing.
#   3. Going live is renames on one disk (core/restore_swap.py): what is live moves to
#      backups/pre-restore-<ts>/, the prepared files take its place. It is written to disk before
#      the first rename, so a failure, a kill or a power cut at any point can be put right: here,
#      or by the next part of MB to start.
#   4. It counts as restored only when the running app serves its sign-in page. If it did before
#      and does not now, what was live is put back. An update undoing itself never goes back: what
#      is live then is what failed.
#
# test_a_restore_that_fails_at_any_step_leaves_mb_as_it_was fails every step in turn.
#
# Run as the app user. The only privileged step is the service stop/start (already
# passwordless for this unit). RESTORE_YES=1 skips the confirmation (the Restore button, and
# update.sh's rollback).
set -euo pipefail

# ⚠ Use the SAME absolute path the sudoers rule names. A bare `sudo systemctl`
# is resolved by sudo's own secure_path, which is not guaranteed to land on the
# path the grant was written for — so the gate could prove the grant for one
# binary while production depended on a lookup finding another. That is the exact
# PATH-derived-privilege gap this change exists to close; leaving it in the real
# commands while fixing it only in the checks would be closing half of it.
SYSTEMCTL=/usr/bin/systemctl
[ -x "$SYSTEMCTL" ] || SYSTEMCTL=/bin/systemctl

APP="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$APP"

WHY=""          # the reason, for the last line and the Restore panel
WORK=""; SAFE=""
BEGUN=0; STOPPED=0; STARTED=0; ACCEPTED=0
JOBS=0          # the maintenance lock: 1 held alone, 2 let go so that MB could start

# With the offset from UTC, so Settings can show the line in the shop's time.
log()  { echo "$(date '+%F %T %z') restore: $*"; }
fail() { WHY="$*"; exit 1; }
there() { [ -e "$1" ] || [ -L "$1" ]; }
swap() { "$APP/venv/bin/python" -m core.restore_swap "$@"; }

# systemd refuses a service more than 5 starts in 10 seconds, whoever asked for them. Wait that
# out and ask once more before giving up. MB waits at its door while this holds the maintenance
# lock alone, so it is let go first: every move is done by the time MB is started.
start_mb() {
    # Whether or not JOBS says so yet: it can be held a moment before it is written down.
    flock -u 8 2>/dev/null || true
    JOBS=2
    sudo "$SYSTEMCTL" start murphys-bench && return 0
    echo "  it did not start; trying once more in ${RESTORE_PAUSE:-11} seconds" >&2
    sleep "${RESTORE_PAUSE:-11}"
    sudo "$SYSTEMCTL" start murphys-bench
}

finish() {
    local rc=$? outcome=""
    trap - EXIT
    trap '' INT TERM HUP
    set +e
    if [ "$rc" -ne 0 ] && [ "$ACCEPTED" = 0 ]; then
        outcome="Nothing was changed."
        if [ "$STARTED" = 1 ] && ! sudo "$SYSTEMCTL" stop murphys-bench; then
            # It may have the restored database open. Moving that away under it loses work.
            outcome="Murphy's Bench could not be stopped to put your data back, so the restored data is live."
            BEGUN=0; STOPPED=0
            # Written down with why, before the record goes: cut off after this, it is still known.
            accept "Murphy's Bench could not be stopped to put your data back"
            echo "RESTORE KEPT: $SAFE"
        elif [ "$BEGUN" = 1 ] && [ "$JOBS" = 2 ] && ! flock -w "${RESTORE_JOB_WAIT:-300}" 8; then
            # A job came in while MB was being checked, and is still at it.
            outcome="A background job was still running, so your data could not be put back. The restored data is live."
            BEGUN=0; STOPPED=0
            accept "a background job was still running, so your data could not be put back"
            start_mb || outcome="$outcome Murphy's Bench could not be started: run sudo $SYSTEMCTL start murphys-bench"
            echo "RESTORE KEPT: $SAFE"
        elif [ "$BEGUN" = 1 ]; then
            case "$(phase)" in swapping|swapped) outcome="Your data was put back as it was." ;; esac
            if ! swap undo 2>"$WORK/undo"; then
                if grep -q "used since it went in" "$WORK/undo"; then
                    outcome="The restored data was already being worked on, so it was kept. What was live before is in $SAFE."
                    STOPPED=0
                    accept "it was already being worked on, so it was kept"
                    start_mb || outcome="$outcome Murphy's Bench could not be started: run sudo $SYSTEMCTL start murphys-bench"
                    echo "RESTORE KEPT: $SAFE"
                else
                outcome="It could NOT all be put back, and Murphy's Bench is stopped. What was live is in $SAFE. Starting Murphy's Bench tries again to put it back."
                STOPPED=0; WORK=""
                echo "RESTORE KEPT: $SAFE"
                fi
            else
                if [ "$FROM_UPDATE" = 1 ] && [ "$STOPPED" = 1 ]; then
                    # What is live is what the update left behind, under the code from before it.
                    outcome="The data from before the update could not be put in place, and Murphy's Bench is stopped."
                elif [ "$STOPPED" = 1 ]; then
                    start_mb || outcome="$outcome Murphy's Bench could not be started: run sudo $SYSTEMCTL start murphys-bench"
                fi
                swap end
            fi
        fi
        if [ -n "$SAFE" ] && [ -d "$SAFE" ] && [ "$(ls -A "$SAFE")" = ".env.copy" ]; then rm -f "$SAFE/.env.copy"; fi
        if [ -n "$SAFE" ]; then rmdir "$SAFE" 2>/dev/null; fi
    fi
    if [ "$rc" -ne 0 ]; then
        echo "RESTORE FAILED: ${WHY:-It was interrupted, or a step failed (see the log).}${outcome:+ $outcome}" >&2
    fi
    if [ -n "$WORK" ]; then rm -rf "$WORK"; fi
    exit "$rc"
}
# It is settled. Nothing after this can make a failure of it, not even being told to stop.
accept() {
    ACCEPTED=1
    trap '' INT TERM HUP
    swap accept "$@" || log "could not clear logs/restore-swap.json; the next start of Murphy's Bench will"
}
phase() { sed -n 's/.*"phase": "\([a-z]*\)".*/\1/p' "$APP/logs/restore-swap.json" 2>/dev/null; }
trap finish EXIT
trap 'exit 143' INT TERM HUP

ARCHIVE="${1:-}"
# WITH_ENV: 1 = restore the bundled .env, 0 = keep the live one, auto = decide below.
WITH_ENV=auto
ACCEPT_UNREADABLE=0
for opt in "${@:2}"; do
    case "$opt" in
        --with-env)          WITH_ENV=1 ;;
        --keep-env)          WITH_ENV=0 ;;
        --accept-unreadable) ACCEPT_UNREADABLE=1 ;;
        *)                   fail "unknown option: $opt" ;;
    esac
done
[ -n "$ARCHIVE" ] || fail "usage: scripts/restore.sh <backup.tar.gz> [--with-env|--keep-env] [--accept-unreadable]"
[ -f "$ARCHIVE" ]  || fail "no such tarball: $ARCHIVE"
[ -f manage.py ]   || fail "no manage.py in $APP — wrong directory?"
command -v flock >/dev/null || fail "flock not found (Ubuntu package util-linux)."

# 1) One restore, update or install at a time. update.sh (undoing itself) and run_restore.sh (the
#    button) hold the lock already and hand over their own open file. Only that very file will do:
#    it has to be this install's lock, and locking it again has to succeed.
FROM_UPDATE=0
mkdir -p logs backups
[ -e logs/operation.lock ] || : > logs/operation.lock
if [ "${MB_OPERATION_FD:-}" = 7 ] && swap holds 7; then
    if [ "${MB_OPERATION_BY:-}" = update ]; then FROM_UPDATE=1; fi
    log "going on under the lock of the ${MB_OPERATION_BY:-restore} that started this"
else
    exec 7<logs/operation.lock
    flock -n 7 || fail "An update, an install or another restore is running. Try again when it has finished."
fi
#    One that was cut off in the middle comes first: what is live may be a mix.
if [ -e logs/restore-swap.json ]; then
    swap recover --locked || fail "An earlier restore was cut off in the middle and could not be put right (see the log)."
fi

# 2) Make everything ready, in a folder of this run's own on the app's own disk.
#    Holding the lock, any other such folder is from a run that was killed outright.
rm -rf "$APP"/.restore-*
WORK="$(mktemp -d "$APP/.restore-XXXXXX")"
NEW="$WORK/new"
mkdir "$NEW"
log "unpacking $ARCHIVE"
tar -tzf "$ARCHIVE" > "$WORK/list" 2>/dev/null || fail "The backup file is damaged or incomplete."
SNAPNAME="$(grep -E '^db-[0-9]+-[0-9]+\.sqlite3$' "$WORK/list" | head -n1 || true)"
[ -n "$SNAPNAME" ] || fail "There is no database in this backup file."
tar -xzf "$ARCHIVE" -C "$NEW" || fail "The backup could not be unpacked. Is the disk full?"
mv "$NEW/$SNAPNAME" "$NEW/db.sqlite3"

#    .env: automatic unless the caller forced it either way.
#
#    Rebuilding on a fresh box has no live .env, so the bundled one is the only
#    key that can decrypt what was just restored — requiring a flag there meant a
#    disaster recovery failed on a forgotten argument. Rolling back on the SAME
#    box is the opposite: the live .env is current and overwriting it with an old
#    one would replace working secrets. So "automatic" means adopt the bundled
#    .env only when there is nothing to lose, never silently over a live file.
if [ "$WITH_ENV" = auto ]; then
    if [ ! -f "$APP/.env" ] && [ -f "$NEW/.env" ]; then
        WITH_ENV=1
        log "no live .env on this box — using the one bundled in the archive (fresh-box restore)"
    else
        WITH_ENV=0
    fi
fi
if [ "$WITH_ENV" = 1 ] && [ ! -f "$NEW/.env" ]; then
    fail "--with-env was given, but there is no .env in this backup."
fi

log "checking the backup and bringing it up to this version..."
"$APP/venv/bin/python" "$APP/scripts/restore_prepare.py" "$WORK" "$WITH_ENV" "$ACCEPT_UNREADABLE" \
    || fail "$(cat "$WORK/why" 2>/dev/null || echo "This backup could not be brought up to the installed version (see the log).")"
log "the backup is ready"

# 3) Destructive-action gate. Skip with RESTORE_YES=1 (automation / update.sh rollback).
if [ "${RESTORE_YES:-0}" != "1" ]; then
    echo
    echo "This will REPLACE the live database, protected/ and media/ in $APP"
    if [ "$WITH_ENV" = 1 ]; then echo "and .env, with the bundled copy,"; fi
    echo "with the contents of: $ARCHIVE"
    echo "(what is live now is moved to a pre-restore folder, so this is reversible)"
    read -r -p "Type RESTORE to proceed: " ans || true
    [ "${ans:-}" = "RESTORE" ] || fail "Cancelled."
fi

# Whether to go back if it does not come up. Not when it was down already (that may be why it is
# being restored), and never in a rollback, where what is live is what failed.
WAS_UP=0
if [ "$FROM_UPDATE" = 0 ] && [ "$(swap sign-in)" = 200 ]; then WAS_UP=1; fi

# This run's alone, whatever else was restored in the same second, and for its owner's eyes only.
SAFE="$(mktemp -d "$(cat "$WORK/safe_parent")/pre-restore-$(date +%Y%m%d-%H%M%S%z)-XXXXXX")"
if [ "$WITH_ENV" = 0 ] && [ -f "$APP/.env" ]; then cp -p "$APP/.env" "$SAFE/.env.copy"; fi

#    Written down before MB is stopped: killed outright from here on, it is started again by the
#    next of its own jobs to run.
BEGUN=1
swap begin "$([ "$FROM_UPDATE" = 1 ] && echo update || echo restore)" "$WORK" "$SAFE" "$WAS_UP"

log "stopping murphys-bench..."
STOPPED=1
sudo "$SYSTEMCTL" stop murphys-bench || fail "The service could not be stopped."

# 4) Nothing may have the database open from here until it is in place. Every part of MB holds this
#    lock shared for as long as it runs (core/restore_swap.py), the web app included, so MB is
#    stopped first, and then having it alone means nothing else is running and nothing can start.
[ -e logs/maintenance.lock ] || : > logs/maintenance.lock
exec 8<logs/maintenance.lock
if ! flock -n 8; then
    log "waiting for a background job to finish..."
    flock -w 300 8 || fail "A backup or another background job is still running after 5 minutes. Try again when it has finished."
fi
JOBS=1


#    Anything else that has the database open (a manage.py shell, a database browser) would go on
#    using the old one by this name, and closing it can delete the new one's -wal file.
for _ in 1 2 3 4 5 6; do
    holders="$(find /proc/[0-9]*/fd -lname "$APP/db.sqlite3*" 2>/dev/null | cut -d/ -f3 | sort -u | tr '\n' ' ' || true)"
    if [ -z "$holders" ]; then break; fi
    sleep 1
done
[ -z "$holders" ] || fail "Another program has the database open (process ${holders% }). Close it and restore again."

# 5) Go live.
swap swap || fail "The restored data could not be put in place."
# MB has to come through the door to be asked for its sign-in page.
flock -u 8
JOBS=2
log "what was live is in $SAFE"
if [ "$FROM_UPDATE" = 1 ]; then
    # The data from before the update is back and whole. Whatever happens now, it stays.
    accept
fi

# 6) Start it and ask for the sign-in page.
log "starting murphys-bench..."
STARTED=1
if ! start_mb; then
    [ "$FROM_UPDATE" = 0 ] || fail "The data from before the update is back in place, but Murphy's Bench did not start. Run: sudo $SYSTEMCTL start murphys-bench"
    fail "The service did not start with the restored data."
fi
code=000
for _ in $(seq 1 "${RESTORE_TRIES:-30}"); do
    code="$(swap sign-in)"
    if [ "$code" = 200 ]; then break; fi
    sleep 1
done
if [ "$code" != 200 ]; then
    if [ "$FROM_UPDATE" = 1 ]; then
        fail "The data from before the update is back in place, but the sign-in page does not load (HTTP $code)."
    elif [ "$WAS_UP" = 1 ]; then
        fail "The sign-in page did not load with the restored data (HTTP $code)."
    fi
    accept "the sign-in page does not load (HTTP $code). It did not load before the restore either"
    echo "RESTORE KEPT: $SAFE"
    fail "The backup is in place, but the sign-in page does not load (HTTP $code). It did not load before the restore either, so something else is wrong. What was live before is in $SAFE."
fi
accept
set +e
log "the sign-in page loads"
if [ -f "$SAFE/.env.copy" ]; then mv "$SAFE/.env.copy" "$SAFE/.env" || true; fi

echo
log "DONE."
echo "  Restored from: $ARCHIVE"
echo "  What was live: $SAFE  (delete it once you've confirmed everything is good)"
echo "RESTORE KEPT: $SAFE"
while read -r note; do echo "RESTORE NOTE: $note"; done < "$WORK/notes"
exit 0
