#!/usr/bin/env bash
# Murphy's Bench backup: consistent SQLite snapshot + attachments/media + .env
# -> verified tar.gz, fail-loud, shipped off-box to the configured destination(s),
#    then the local staging copy is deleted (the MB VM is never a destination).
#
# The steps (mb-docs/plans/backup-and-restore.md, section 3), marked `step N` below:
#   1 share the maintenance lock (a restore waits for backups; a backup never runs during a swap)
#   2 copy the database     3 copy the files
#   4 check: every file the database lists is in the archive. Missing: take it again, up to 3 times.
#     Missing twice running AND gone from the server: lost earlier; the backup goes through, names
#     it, and is marked incomplete (-incomplete.tar.gz). Anything else still missing: fail.
#   5 finish the archive on this disk     6 send it to each place, confirm it is there
#   7 clear out old ones there: the newest N, plus the newest complete one, are kept
#   8 tell the Backups panel
# Cut off at any step, the half-made archive is in this run's own folder, which the next run
# deletes; and nothing old has been cleared out anywhere the new one was not confirmed.
#
# Modes:
#   mb_backup.sh                       full run: build → ship to all ENABLED dests → prune → delete
#   mb_backup.sh --only onsite,offsite ship only to the listed enabled dest(s) (scheduler uses this
#                                      to honour each destination's independent schedule)
#   mb_backup.sh --staging-only OUT [NAME_FILE]
#                                      build+verify a LOCAL tarball at OUT and stop.
#                                      No ship/prune/delete, no destination required, no
#                                      status/healthcheck. Used by update.sh as its
#                                      pre-migrate rollback point (a same-box safety net,
#                                      distinct from the off-box backup). Marked incomplete
#                                      like any other (OUT then ends -incomplete.tar.gz), and
#                                      the name it really used is written to NAME_FILE.
set -euo pipefail

# APP is overridable (MB_BACKUP_APP) only so the test suite can point this
# script at a scratch directory; every real deploy always runs it unset and
# gets the real path.
CODE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP="${MB_BACKUP_APP:-$CODE}"
DB="$APP/db.sqlite3"
STAGE="$APP/backups"
LOG="$APP/logs/backup.log"
STATUS="$APP/logs/backup-status.json"
# The archive's name carries the server's offset from UTC (…-014500-0700). Without it, 1:45 AM
# happens twice on the night the clocks go back and the second backup overwrites the first,
# and changing the server's time zone makes every older name read wrong.
NOW="$(date +%Y%m%d-%H%M%S%z)"
TS="${NOW:0:15}"
ARCHIVE="$STAGE/mb-backup-$NOW.tar.gz"

# Arg parsing: --staging-only OUT (local rollback tarball) or --only CSV (dest subset).
STAGING_ONLY=0
NAME_FILE=""
ONLY=""   # empty = all enabled destinations
if [ "${1:-}" = "--staging-only" ]; then
    STAGING_ONLY=1
    [ -n "${2:-}" ] || { echo "mb_backup.sh --staging-only requires an output path" >&2; exit 2; }
    ARCHIVE="$2"
    NAME_FILE="${3:-}"
elif [ "${1:-}" = "--only" ]; then
    [ -n "${2:-}" ] || { echo "mb_backup.sh --only requires a dest list (onsite,offsite)" >&2; exit 2; }
    ONLY=",${2},"   # e.g. ",onsite,offsite,"
fi
# want DEST → true if this destination should ship this run (enabled + in --only if given)
want(){ [ -z "$ONLY" ] || case "$ONLY" in *",$1,"*) return 0;; *) return 1;; esac; }

# rclone binary + config. The rclone remote + offsite destination are configured
# in the app (Settings → Maintenance → Backups), which renders backup-config.env
# and .rclone.conf. This script is deliberately dumb — it just reads them.
RCLONE_BIN="$APP/bin/rclone"
RCLONE_CONF=""   # this run's own copy, made below

# App-rendered config (Settings → Maintenance → Backups). Absent on an
# un-configured box → sensible defaults (no destination → the run fails loud).
# The MB VM is NEVER a destination — $STAGE is transient staging only, deleted
# after a successful ship to the configured onsite/offsite destination(s).
BACKUP_ONSITE_ENABLED=0
BACKUP_ONSITE_RCLONE_REMOTE=""
BACKUP_ONSITE_RETENTION_MODE="count"
BACKUP_ONSITE_RETENTION_VALUE=14
BACKUP_OFFSITE_ENABLED=0
BACKUP_RCLONE_REMOTE=""
BACKUP_OFFSITE_RETENTION_MODE="age"
BACKUP_OFFSITE_RETENTION_VALUE=30

# healthchecks.io dead-man's-switch (set HEALTHCHECKS_URL in .env to enable; unset = no-op)
HC_URL="$(grep -E '^HEALTHCHECKS_URL=' "$APP/.env" 2>/dev/null | cut -d= -f2- | tr -d '"' || true)"
hc_ping(){ [ -n "${HC_URL:-}" ] && curl -fsS -m 10 --retry 3 "${HC_URL}${1:-}" >/dev/null 2>&1 || true; }

# Status panel data (read back by the app's Settings → Maintenance → Backups).
# Written via the venv python for correct JSON escaping (mirrors run_update.sh).
DEST_DESC="(none)"
ARCHIVE_SIZE=""
emit_status(){  # $1=state
    local size="$ARCHIVE_SIZE"
    [ -z "$size" ] && [ -f "$ARCHIVE" ] && size="$(du -h "$ARCHIVE" | cut -f1)"
    STATE="$1" SIZE="$size" DEST="$DEST_DESC" LOGFILE="$LOG" STATUS_OUT="$STATUS" WARNINGS_FILE="${RUN:+$RUN/warnings}" \
    INCOMPLETE="${INCOMPLETE:-0}" ARCHIVE_NAME="$(basename "$ARCHIVE")" \
    "$APP/venv/bin/python" - <<'PY' 2>/dev/null || true
import json, os
from datetime import datetime, timezone
state = os.environ["STATE"]
out = {"state": state, "finished_at": datetime.now(timezone.utc).isoformat(),
       "size": os.environ.get("SIZE",""), "destination": os.environ.get("DEST",""),
       "warnings": [], "incomplete": os.environ.get("INCOMPLETE") == "1",
       "archive": os.environ.get("ARCHIVE_NAME", "")}
# From a file: a long list in an environment variable is more than Linux lets a program start with.
try:
    with open(os.environ["WARNINGS_FILE"]) as f:
        out["warnings"] = [w for w in f.read().split("\n") if w]
except Exception:
    pass
try:
    with open(os.environ["LOGFILE"]) as f:
        out["log_tail"] = "".join(f.readlines()[-40:])
except Exception:
    pass
with open(os.environ["STATUS_OUT"], "w") as f:
    json.dump(out, f)
PY
}

# With the offset from UTC, so Settings can show the line in the shop's time.
log(){ echo "$(date "+%F %T %z") $*" | tee -a "$LOG"; }
fail(){ log "BACKUP FAILED: $*"; emit_status failed; hc_ping /fail; exit 1; }
# Worth knowing although the backup worked: in the log, and in the Backups panel.
warn(){ log "WARNING: $*"; if [ -n "${RUN:-}" ]; then printf '%s\n' "$*" >> "$RUN/warnings"; fi; }
# For the tests and the test server only: MB_BACKUP_TEST_CUT=N:kill ends this run outright when it
# reaches step N, and N:fail makes that step fail, as a full disk would. MB_BACKUP_TEST_STEPS=FILE
# lists the steps a run reaches.
step(){
    if [ -n "${MB_BACKUP_TEST_STEPS:-}" ]; then echo "$1" >> "$MB_BACKUP_TEST_STEPS"; fi
    local cut="${MB_BACKUP_TEST_CUT:-}"          # unset on every real server, and this runs under set -u
    [ "${cut%%:*}" = "$1" ] || return 0
    case "${cut#*:}" in
        kill) kill -KILL $$ ;;
        fail) fail "step $1 could not be done (No space left on device)" ;;
    esac
}

mkdir -p "$STAGE"

# This run's own folder. An update's snapshot and a shipped backup can start in the same
# second, and sharing one file name, each deleted the other's.
# A run that was cut off left its folder, half-made archive and all. Each run holds a lock in its own
# folder while it lives, so any folder whose lock can be had is one nobody is using. Sweeping, and
# making a folder and taking its lock, are done one at a time (logs/backup-runs.lock), so a sweep never
# finds a folder whose run has not taken its lock yet (CodeRabbit on #128). Without flock, only a
# folder a day old goes.
command -v flock >/dev/null || fail "flock not found (Ubuntu package util-linux)"
[ -e "$APP/logs/backup-runs.lock" ] || : > "$APP/logs/backup-runs.lock"
exec 5<"$APP/logs/backup-runs.lock"
flock -w 60 5 || fail "another backup was making its work folder for a whole minute"
for left in "$STAGE"/run-*/; do
    [ -d "$left" ] || continue
    if [ -e "$left.lock" ]; then
        ( exec 3<"$left.lock"; flock -n 3 && rm -rf "$left" ) 2>/dev/null || true
    elif [ -n "$(find "$left" -maxdepth 0 -mmin +1440 2>/dev/null)" ]; then
        rm -rf "$left"
    fi
done
RUN="$(mktemp -d "$STAGE/run-XXXXXX")" || fail "could not create a work folder in $STAGE"
trap 'rm -rf "$RUN"' EXIT
: > "$RUN/.lock"
exec 4<"$RUN/.lock"
flock -n 4 || fail "could not lock this run's own work folder"
flock -u 5
exec 5<&-

# One shipped backup at a time. The schedule and "Back up now" are separate services, and
# each run prunes the destination: two overlapping runs that each keep only their own
# archive delete each other's, and both report success. Held from here to exit, pruning
# included; the kernel lets go of it if this script dies. --staging-only ships and prunes
# nothing, so an update never waits for a slow upload.
if [ "$STAGING_ONLY" = "0" ]; then
    command -v flock >/dev/null || fail "flock not found (Ubuntu package util-linux), so backups cannot be kept from overlapping"
    exec 9>"$APP/logs/backup.lock"
    if ! flock -n 9; then
        log "another backup is running; waiting for it to finish"
        flock -w 1200 9 || fail "another backup was still running after 20 minutes"
    fi
    # Never in the same second as the run it waited for.
    sleep 1
fi

# Not while a restore is replacing the files being copied. Let go before the upload, which
# can take far longer than a restore should wait.
command -v flock >/dev/null || fail "flock not found (Ubuntu package util-linux)"
[ -e "$APP/logs/maintenance.lock" ] || : > "$APP/logs/maintenance.lock"
exec 8<"$APP/logs/maintenance.lock"
flock -s -w 1200 8 || fail "a restore was still running after 20 minutes"
step 1
# A restore that was cut off in the middle left a mix. Put it right before copying any of it.
# Looked for with the lock held, and again after taking it again.
while [ -e "$APP/logs/restore-swap.json" ]; do
    flock -u 8
    (cd "$APP" && venv/bin/python -m core.restore finish) || fail "an earlier restore was cut off in the middle and could not be put right"
    sleep 1
    flock -s -w 1200 8 || fail "a restore was still running after 20 minutes"
done

# One copy of where backups go, for the whole run. The settings can be changed, or restored,
# while a long upload is under way, and the old backups would then be cleared out of a place this
# one never went to. Both files together, under the lock the app changes them with.
[ -e "$APP/logs/backup-config.lock" ] || : > "$APP/logs/backup-config.lock"
exec 6<"$APP/logs/backup-config.lock"
flock -s -w 60 6 || fail "the backup settings were being changed for a whole minute"
for file in backup-config.env .rclone.conf; do
    if [ -f "$APP/$file" ]; then (umask 077; cp "$APP/$file" "$RUN/$file") || fail "could not copy $file"; fi
done
flock -u 6
RCLONE_CONF="$RUN/.rclone.conf"
# shellcheck disable=SC1091
if [ -f "$RUN/backup-config.env" ]; then . "$RUN/backup-config.env"; fi

# Named for when it is taken, not for when it started waiting.
NOW="$(date +%Y%m%d-%H%M%S%z)"
TS="${NOW:0:15}"
if [ "$STAGING_ONLY" = "0" ]; then ARCHIVE="$STAGE/mb-backup-$NOW.tar.gz"; fi
SNAP="$RUN/db-$TS.sqlite3"
log "=== backup start $TS ==="

# 1) and 2) The database, then the files. take() does both; the check after it is why it is a
#    function: a file deleted between the two is still listed by the copied database and is not in
#    the archive, and restoring that brings back a record whose file is gone (outside review of
#    #128). Then it is taken again. Only a file missing the same way from two takes running, and
#    not on this server either, was lost before this backup: then the backup is as whole as the
#    server, and says so (Mike, Dec 5). Anything else still missing after three takes fails it.
take() {
step 2
# 1) Consistent online snapshot via Python stdlib (safe while app is live)
"$APP/venv/bin/python" - "$DB" "$SNAP" <<"PY" || fail "snapshot step errored"
import sqlite3, sys
src_path, snap_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(src_path, timeout=30)
dst = sqlite3.connect(snap_path)
with dst:
    src.backup(dst)
ok = src.execute("PRAGMA integrity_check").fetchone()[0]
ntab = dst.execute("SELECT count(*) FROM sqlite_master WHERE type=\"table\"").fetchone()[0]
src.close(); dst.close()
print(f"integrity={ok} tables={ntab}")
if ok != "ok": sys.exit("integrity_check failed: %s" % ok)
if ntab < 50: sys.exit("table count too low: %d" % ntab)
PY

[ -s "$SNAP" ] || fail "snapshot missing/empty"
log "snapshot ok: $(du -h "$SNAP" | cut -f1)"

# 2) Bundle snapshot + attachments + media + .env (turnkey restore)
#    Only what it can hold. tar stores a link as a link, so a folder that is one, or files in it
#    that are, would be missing from every backup, and nobody finds out until the restore.
for d in protected media; do
    if [ -L "$APP/$d" ]; then fail "$d/ is a link to $(readlink "$APP/$d"), so a backup would not hold what is in it. Make $d/ a real folder on this server's own disk."; fi
    [ -d "$APP/$d" ] || fail "there is no $d/ folder to back up"
    linked="$(find "$APP/$d" -type l 2>/dev/null | head -n 1 || true)"
    [ -z "$linked" ] || fail "$linked is a link, so a backup would not hold what it points to. Put the file itself there."
done
if [ -L "$APP/.env" ]; then fail ".env is a link, so a backup would not hold it. Put the file itself there."; fi
#    Built in this run's folder and moved into place whole, so a half-written archive is
#    never offered as a restore.
step 3
tar -czf "$RUN/archive.tar.gz" \
    -C "$APP" .env protected media \
    -C "$RUN" "db-$TS.sqlite3" || fail "tar failed"
}
# What is missing, less what was lost before: gone now, and gone the same way last time.
unsure_of() {
    local line
    while read -r line; do
        [ -n "$line" ] || continue
        # Not through a pipe: grep stops at its first match, and under pipefail the writer's SIGPIPE
        # would make a match look like none.
        if [ "${line#gone }" != "$line" ] && grep -qxF -- "$line" <<< "$2"; then continue; fi
        echo "$line"
    done <<< "$1"
}
attempt=0; before=""; INCOMPLETE=0
while :; do
    attempt=$((attempt + 1))
    rm -f "$SNAP" "$RUN/archive.tar.gz"
    take
    step 4
    tar -tzf "$RUN/archive.tar.gz" >/dev/null 2>&1 || fail "archive verify (tar -t) failed"
    missing="$(cd "$CODE" && "$APP/venv/bin/python" -m core.backup_files "$SNAP" "$RUN/archive.tar.gz" "$APP")" \
        || fail "could not check that the backup holds every file its database lists"
    [ -n "$missing" ] || break
    unsure="$(unsure_of "$missing" "$before")"
    if [ -z "$unsure" ]; then
        while read -r name; do
            warn "$name is listed in the database but was already missing from this server, so the backup cannot hold it either"
        done < <(printf '%s\n' "$missing" | sed 's/^gone //')
        INCOMPLETE=1
        break
    fi
    [ "$attempt" -lt 3 ] || fail "the backup does not hold $(printf '%s\n' "$unsure" | sed 's/^[a-z]* //' | tr '\n' ' ')although the database lists it. Files kept changing while it was copied; try again."
    log "files changed while they were being copied; taking it again"
    before="$missing"
done
flock -u 8
tar -tzf "$RUN/archive.tar.gz" >/dev/null 2>&1 || fail "archive verify (tar -t) failed"
# Confirm the DB snapshot actually landed in the archive by name, rather than
# guessing from total byte size -- a fixed size floor either false-positives
# on a legitimately small/fresh install (near-empty DB compresses to a few
# KB) or, at the other end, would wave through a large DB silently truncated
# to well under the floor. The non-empty/integrity/table-count checks above
# already prove the snapshot itself is sound; this proves it made it into
# the tarball.
tar -tzf "$RUN/archive.tar.gz" | grep -qx "db-$TS.sqlite3" || fail "archive missing DB snapshot member"
step 5
# Marked in its name, where anyone looking at a destination sees it, and clearing out can tell
# without opening it. An update's own snapshot too: the Restore panel offers it like any other, and
# says what it lacks (decision 8). The update is told the name it really has, below.
if [ "$INCOMPLETE" = 1 ]; then
    ARCHIVE="${ARCHIVE%.tar.gz}-incomplete.tar.gz"
    log "the server had already lost files this backup cannot hold, so it is marked incomplete"
fi
# On the disk before it has its name: after a power cut, a name is no use without the contents.
sync "$RUN/archive.tar.gz" 2>/dev/null || sync
mv "$RUN/archive.tar.gz" "$ARCHIVE" || fail "could not move the archive to $ARCHIVE"
ARCHIVE_SIZE="$(du -h "$ARCHIVE" | cut -f1)"
log "archive ok: $ARCHIVE_SIZE ($ARCHIVE)"

# --staging-only: hand the verified local tarball back to the caller and stop.
# No off-box ship, no prune, no delete, no status/healthcheck.
if [ "$STAGING_ONLY" = "1" ]; then
    log "staging-only: kept local rollback tarball at $ARCHIVE"
    if [ -n "$NAME_FILE" ]; then
        # Not fail(): the snapshot itself worked, so the Backups panel and the health ping are left alone,
        # and the archive stays. The update stops, nothing changed (CodeRabbit on #128).
        printf '%s\n' "$ARCHIVE" > "$NAME_FILE" || { log "could not write the archive's name to $NAME_FILE"; exit 1; }
    fi
    exit 0
fi

# 3) Ship to the configured destination(s). Both onsite (SMB) and offsite (S3)
#    are plain rclone remotes now — MB never mounts anything at the OS level.
#    At least one must be enabled, and the staged archive is deleted only after
#    every enabled destination succeeds. A failure keeps the staged file and
#    fails loud (never lose a run's data).
# Which backups to delete: names on stdin, answers on stdout.
#   to_prune count N JUST_MADE    all but JUST_MADE and the newest N-1 of the others
#   to_prune age DAYS JUST_MADE   the ones taken more than DAYS days ago, never JUST_MADE
# Whatever the number, the newest complete backup is kept too: one marked incomplete lacks files
# that an older one may still hold (Mike, Dec 5).
# By the moment in the name, and only names MB makes: a copy someone renamed to keep is theirs.
# A name without an offset is from an older version and goes by this server's clock.
to_prune(){
    "$APP/venv/bin/python" -c '
import re, sys, time
from datetime import datetime
mode, value, just_made = sys.argv[1], int(sys.argv[2]), sys.argv[3]
found = []
for name in sys.stdin.read().split("\n"):
    m = re.fullmatch(r"mb-backup-(\d{8}-\d{6})([+-]\d{4})?(-incomplete)?\.tar\.gz", name)
    if not m or name == just_made:
        continue
    try:
        taken = datetime.strptime(m[1] + (m[2] or ""), "%Y%m%d-%H%M%S" + ("%z" if m[2] else ""))
    except ValueError:
        continue
    found.append((taken.timestamp(), name, bool(m[3])))
found.sort(reverse=True)
if mode == "age":
    old = [name for taken, name, _ in found if taken < time.time() - max(value, 1) * 86400]
else:
    old = [name for taken, name, _ in found[max(value, 1) - 1:]]
# The newest complete one by when it was taken, the one just made included: a clock set back can make
# the new one look older than one already there (CodeRabbit on #128).
m = re.fullmatch(r"mb-backup-(\d{8}-\d{6})([+-]\d{4})?(-incomplete)?\.tar\.gz", just_made)
if m:
    try:
        made = datetime.strptime(m[1] + (m[2] or ""), "%Y%m%d-%H%M%S" + ("%z" if m[2] else "")).timestamp()
        complete = next((name for taken, name, incomplete in sorted(found + [(made, just_made, bool(m[3]))], reverse=True)
                         if not incomplete), None)
        old = [name for name in old if name != complete]
    except ValueError:
        pass
print("\n".join(old))
' "$@"
}

ship_and_prune(){  # $1=label $2=remote $3=mode $4=value
    local label="$1" remote="$2" mode="$3" value="$4" names old name
    [ -n "$remote" ] || fail "$label enabled but no remote configured"
    [ -x "$RCLONE_BIN" ] || fail "$label enabled but rclone not found at $RCLONE_BIN"
    [ -f "$RCLONE_CONF" ] || fail "$label enabled but $RCLONE_CONF missing"
    step 6
    "$RCLONE_BIN" --config "$RCLONE_CONF" copy "$ARCHIVE" "$remote" \
        && log "$label ok -> $remote" || fail "$label rclone copy failed"
    step 7
    # Step 6 is to confirm it is there: a listing that fails confirms nothing, so the run fails and the
    # backup is kept here (CodeRabbit on #128).
    names="$("$RCLONE_BIN" --config "$RCLONE_CONF" lsf --files-only --include 'mb-backup-*.tar.gz' "$remote" 2>>"$LOG")" \
        || fail "$label: could not list $remote to confirm the new backup is there, so nothing old was cleared out"
    # It has to be there before anything older goes.
    grep -qxF "$(basename "$ARCHIVE")" <<< "$names" || fail "$label: the new backup is not at $remote after copying it there, so nothing old was cleared out"
    if ! old="$(printf '%s\n' "$names" | to_prune "$mode" "$value" "$(basename "$ARCHIVE")")"; then
        # Confirmed there; only clearing out is left. Going wrong from here leaves extra copies, never
        # too few, so it is said and does not fail the run.
        warn "could not work out which old $label backups to clear out, so none were"
        return 0
    fi
    while read -r name; do
        [ -n "$name" ] || continue
        "$RCLONE_BIN" --config "$RCLONE_CONF" deletefile "$remote/$name" 2>>"$LOG" \
            || warn "could not delete the old $label backup $name"
    done <<< "$old"
}

DESTS=()

if [ "${BACKUP_ONSITE_ENABLED:-0}" = "1" ] && want onsite; then
    ship_and_prune onsite "$BACKUP_ONSITE_RCLONE_REMOTE" "$BACKUP_ONSITE_RETENTION_MODE" "$BACKUP_ONSITE_RETENTION_VALUE"
    DESTS+=("onsite:$BACKUP_ONSITE_RCLONE_REMOTE")
fi

if [ "${BACKUP_OFFSITE_ENABLED:-0}" = "1" ] && want offsite; then
    ship_and_prune offsite "$BACKUP_RCLONE_REMOTE" "$BACKUP_OFFSITE_RETENTION_MODE" "$BACKUP_OFFSITE_RETENTION_VALUE"
    DESTS+=("offsite:$BACKUP_RCLONE_REMOTE")
fi

[ "${#DESTS[@]}" -gt 0 ] || fail "no backup destination configured (enable onsite and/or offsite in Settings → Maintenance)"
DEST_DESC="$(IFS=' + '; echo "${DESTS[*]}")"

# 4) All enabled destinations succeeded — the VM keeps no copy.
step 8
rm -f "$ARCHIVE"
log "=== backup done; shipped to: $DEST_DESC (no local copy retained) ==="

emit_status succeeded
hc_ping   # signal success to the healthchecks.io dead-man's-switch
