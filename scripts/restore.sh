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
#   3. Going live is renames on one disk: what is live moves to backups/pre-restore-<ts>/, the
#      prepared files take its place. Each rename is written down before it is made, so a
#      failure or a kill at any point is undone in reverse and the app started again.
#   4. It counts as restored only when the running app serves its sign-in page. If it did before
#      and does not now, what was live is put back.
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
FROM=(); TO=()  # every rename, written down before it is made
STOPPED=0; STARTED=0; ACCEPTED=0

log()  { echo "$(date '+%F %T') restore: $*"; }
fail() { WHY="$*"; exit 1; }
there() { [ -e "$1" ] || [ -L "$1" ]; }

# systemd refuses a service more than 5 starts in 10 seconds, whoever asked for them. Wait that
# out and ask once more before giving up.
start_mb() {
    sudo "$SYSTEMCTL" start murphys-bench && return 0
    echo "  it did not start; trying once more in ${RESTORE_PAUSE:-11} seconds" >&2
    sleep "${RESTORE_PAUSE:-11}"
    sudo "$SYSTEMCTL" start murphys-bench
}

# Rename $1 to $2, which must not exist (mv would move it INTO an existing folder).
place() {
    if there "$2"; then fail "$2 is in the way."; fi
    FROM+=("$1"); TO+=("$2")
    mv "$1" "$2"
}

# Take the renames back, last first, going by what is on disk: one that was written down and
# never made is left alone.
undo() {
    local i ok=0
    # Once the restored database has been in place, any side files beside it are its own (the
    # ones that were live went first). Left there, SQLite would replay them over the old one.
    if [ ! -e "$NEW/db.sqlite3" ]; then
        rm -f "$APP/db.sqlite3-wal" "$APP/db.sqlite3-shm" "$APP/db.sqlite3-journal" || ok=1
    fi
    for (( i=${#FROM[@]}-1; i>=0; i-- )); do
        if there "${TO[$i]}" && ! there "${FROM[$i]}"; then
            mv "${TO[$i]}" "${FROM[$i]}" || ok=1
        elif ! there "${FROM[$i]}"; then
            echo "  missing: ${FROM[$i]}" >&2; ok=1
        fi
    done
    return "$ok"
}

finish() {
    local rc=$? outcome=""
    trap - EXIT
    trap '' INT TERM HUP
    set +e
    if [ "$rc" -ne 0 ] && [ "$ACCEPTED" = 0 ]; then
        outcome="Nothing was changed."
        if [ "$STARTED" = 1 ]; then sudo "$SYSTEMCTL" stop murphys-bench; fi
        if [ "${#FROM[@]}" -gt 0 ]; then
            if undo; then
                outcome="Your data was put back as it was."
            else
                outcome="It could NOT all be put back, and Murphy's Bench is stopped. What was live is in $SAFE."
                STOPPED=0
            fi
        fi
        if [ -n "$SAFE" ] && [ -d "$SAFE" ]; then
            rm -f "$SAFE/.env.copy"
            rmdir "$SAFE" 2>/dev/null || echo "RESTORE KEPT: $SAFE"
        fi
        if [ "$STOPPED" = 1 ]; then
            start_mb \
                || outcome="$outcome Murphy's Bench could not be started: run sudo $SYSTEMCTL start murphys-bench"
        fi
    fi
    if [ "$rc" -ne 0 ]; then
        echo "RESTORE FAILED: ${WHY:-It was interrupted, or a step failed (see the log).}${outcome:+ $outcome}" >&2
    fi
    if [ -n "$WORK" ]; then rm -rf "$WORK"; fi
    exit "$rc"
}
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

# 1) One restore, update or install at a time. update.sh holds the lock already when it rolls
#    back, and hands its own open file over: locking that again succeeds only if it really holds it.
FROM_UPDATE=0
if [ "${MB_OPERATION_FD:-}" = 7 ] && flock -n 7 2>/dev/null; then
    FROM_UPDATE=1
else
    mkdir -p logs backups
    [ -e logs/operation.lock ] || : > logs/operation.lock
    exec 7<logs/operation.lock
    flock -n 7 || fail "An update or another restore is running. Try again when it has finished."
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

# What has to be in place at the end. protected/ and media/ are in every backup MB makes.
ITEMS=(db.sqlite3)
for item in protected media .env; do
    if there "$NEW/$item"; then ITEMS+=("$item"); fi
done
# The schedule's files: always replaced, and gone if the restored settings have none.
CONFIG=(backup-config.env .rclone.conf)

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

# 4) Nothing may write from here until it is done. Stopping the app leaves the timers (inbound
#    email, SLA checks, disk check), which open the database on their own. Every management
#    command holds this lock shared, and so does a backup while it takes its snapshot, so having
#    it alone means none is running and none can start.
[ -e logs/maintenance.lock ] || : > logs/maintenance.lock
exec 8<logs/maintenance.lock
if ! flock -n 8; then
    log "waiting for a background job to finish..."
    flock -w 300 8 || fail "A backup or another background job is still running after 5 minutes. Try again when it has finished."
fi

# The sign-in page as the running app serves it: 200, or whatever came back instead. Through the
# web server first. With HTTPS forced that answers 301 before any page is made, so then straight
# to the app, as the HTTPS proxy in front of it would ask.
sign_in_page() {
    local host code bind
    host="$(grep -E '^ALLOWED_HOSTS=' "$APP/.env" 2>/dev/null | head -n1 | cut -d= -f2- | cut -d, -f1 | tr -d "\"' " || true)"
    host="${host#.}"                                  # .example.com allows example.com
    case "$host" in ''|'*') host=127.0.0.1 ;; esac
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 -H "Host: $host" http://127.0.0.1/account/login/ || true)"
    if [ "$code" != 200 ]; then
        bind="$(systemctl show -p ExecStart --value murphys-bench 2>/dev/null | grep -oE -- '--bind[ =][^ ;]+' | head -n1 | cut -c8- || true)"
        bind="${bind:-127.0.0.1:8001}"
        case "$bind" in
            unix:*) set -- --unix-socket "${bind#unix:}" http://localhost/account/login/ ;;
            *)      set -- "http://$bind/account/login/" ;;
        esac
        code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 -H "Host: $host" -H 'X-Forwarded-Proto: https' "$@" || true)"
    fi
    echo "${code:-000}"
}

# Whether to go back if it does not come up. Not when it was down already (that may be why it is
# being restored), and never in a rollback, where what is live is what failed.
WAS_UP=0
if [ "$FROM_UPDATE" = 0 ] && [ "$(sign_in_page)" = 200 ]; then WAS_UP=1; fi

# This run's alone, whatever else was restored in the same second, and for its owner's eyes only.
SAFE="$(mktemp -d "$(cat "$WORK/safe_parent")/pre-restore-$(date +%Y%m%d-%H%M%S%z)-XXXXXX")"
if [ "$WITH_ENV" = 0 ] && [ -f "$APP/.env" ]; then cp -p "$APP/.env" "$SAFE/.env.copy"; fi

log "stopping murphys-bench..."
STOPPED=1
sudo "$SYSTEMCTL" stop murphys-bench || fail "The service could not be stopped."

#    Anything else that has the database open (a manage.py shell, a database browser) would go on
#    using the old one by this name, and closing it can delete the new one's -wal file.
for _ in 1 2 3 4 5 6; do
    holders="$(find /proc/[0-9]*/fd -lname "$APP/db.sqlite3*" 2>/dev/null | cut -d/ -f3 | sort -u | tr '\n' ' ' || true)"
    if [ -z "$holders" ]; then break; fi
    sleep 1
done
[ -z "$holders" ] || fail "Another program has the database open (process ${holders% }). Close it and restore again."

# 5) Go live. The database's side files go with it: they hold work that is not in the main file
#    yet, and SQLite would replay them over the restored one.
for side in -wal -shm -journal; do
    if there "$APP/db.sqlite3$side"; then place "$APP/db.sqlite3$side" "$SAFE/db.sqlite3$side"; fi
done
for item in "${ITEMS[@]}" "${CONFIG[@]}"; do
    if there "$APP/$item"; then place "$APP/$item" "$SAFE/$item"; fi
    if there "$NEW/$item"; then place "$NEW/$item" "$APP/$item"; fi
done
for item in "${ITEMS[@]}"; do
    there "$APP/$item" || fail "$item did not get into place."
done
log "what was live is in $SAFE"

# 6) Start it and ask for the sign-in page.
log "starting murphys-bench..."
STARTED=1
start_mb || fail "The service did not start with the restored data."
code=000
for _ in $(seq 1 "${RESTORE_TRIES:-30}"); do
    code="$(sign_in_page)"
    if [ "$code" = 200 ]; then break; fi
    sleep 1
done
if [ "$code" != 200 ]; then
    if [ "$WAS_UP" = 1 ]; then fail "The sign-in page did not load with the restored data (HTTP $code)."; fi
    ACCEPTED=1
    echo "RESTORE KEPT: $SAFE"
    if [ "$FROM_UPDATE" = 0 ]; then also=" It did not load before the restore either, so something else is wrong."; else also=""; fi
    fail "The backup is in place, but the sign-in page does not load (HTTP $code).$also What was live before is in $SAFE."
fi
ACCEPTED=1
log "the sign-in page loads"
if [ -f "$SAFE/.env.copy" ]; then mv "$SAFE/.env.copy" "$SAFE/.env" || true; fi

echo
log "DONE."
echo "  Restored from: $ARCHIVE"
echo "  What was live: $SAFE  (delete it once you've confirmed everything is good)"
echo "RESTORE KEPT: $SAFE"
while read -r note; do echo "RESTORE NOTE: $note"; done < "$WORK/notes"
