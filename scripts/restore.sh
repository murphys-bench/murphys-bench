#!/usr/bin/env bash
# One-command restore for Murphy's Bench, from a backup tarball produced by mb_backup.sh.
#
#   scripts/restore.sh backups/mb-backup-YYYYMMDD-HHMMSS.tar.gz
#   scripts/restore.sh <tarball> --with-env     # also restore the bundled .env (fresh-box DR)
#   scripts/restore.sh <tarball> --without-key  # the backup's encryption key is lost for good:
#                                               # restore the rest, saved passwords unreadable
#
# Restores the SQLite database + protected/ (attachments) + media/. By DEFAULT it does
# NOT touch your live .env, so a same-box rollback keeps the current secrets (incl. the
# FIELD_ENCRYPTION_KEY). Pass --with-env to also restore the bundled .env when rebuilding
# on a fresh machine.
#
# Before swapping anything in, it (1) integrity-checks the restored DB, (2) checks that the
# encryption key opens the passwords saved in it, (3) runs this version's migrations on that
# copy, so a backup from before an update works with the code that is here now, (4) waits for
# background jobs and keeps new ones out, and (5) snapshots the CURRENT db/protected/media/.env
# to backups/pre-restore-<ts>/ — so the restore is itself reversible. Run as the app user. The only privileged step is the
# service stop/start (already passwordless for this unit).
#
# Automation hook: set RESTORE_YES=1 to skip the interactive confirmation (used by
# update.sh's rollback path).
set -euo pipefail

# ⚠ Use the SAME absolute path the sudoers rule names. A bare `sudo systemctl`
# is resolved by sudo's own secure_path, which is not guaranteed to land on the
# path the grant was written for — so the gate could prove the grant for one
# binary while production depended on a lookup finding another. That is the exact
# PATH-derived-privilege gap this change exists to close; leaving it in the real
# commands while fixing it only in the checks would be closing half of it.
SYSTEMCTL=/usr/bin/systemctl
[ -x "$SYSTEMCTL" ] || SYSTEMCTL=/bin/systemctl


APP="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP"

log()  { echo "$(date '+%F %T') restore: $*"; }
fail() { echo "RESTORE FAILED: $*" >&2; exit 1; }

ARCHIVE="${1:-}"
# WITH_ENV: 1 = restore the bundled .env, 0 = keep the live one, auto = decide below.
WITH_ENV=auto
WITHOUT_KEY=0
for opt in "${@:2}"; do
    case "$opt" in
        --with-env)    WITH_ENV=1 ;;
        --keep-env)    WITH_ENV=0 ;;
        --without-key) WITHOUT_KEY=1 ;;
        *)             fail "unknown option: $opt" ;;
    esac
done

[ -n "$ARCHIVE" ] || fail "usage: scripts/restore.sh <backup.tar.gz> [--with-env|--keep-env] [--without-key]"
[ -f "$ARCHIVE" ]  || fail "no such tarball: $ARCHIVE"
[ -f manage.py ]   || fail "no manage.py in $APP — wrong directory?"

# 1) Verify the archive is readable and locate the DB snapshot inside it.
log "verifying archive: $ARCHIVE"
tar -tzf "$ARCHIVE" >/dev/null 2>&1 || fail "archive is unreadable/corrupt (tar -t failed)"
SNAPNAME="$(tar -tzf "$ARCHIVE" | grep -E '^db-[0-9]+-[0-9]+\.sqlite3$' | head -n1 || true)"
[ -n "$SNAPNAME" ] || fail "no db-*.sqlite3 snapshot found inside the archive"
log "found DB snapshot: $SNAPNAME"

# 2) Extract to a temp staging dir and integrity-check the DB BEFORE touching anything live.
WORK="$(mktemp -d "$APP/backups/restore-stage-XXXXXX")"
STOPPED=0; SWAPPING=0
cleanup() {
    local rc=$?
    rm -rf "$WORK" "$APP/db.sqlite3.restoring" "$APP/protected.restoring" "$APP/media.restoring"
    # Failed after stopping the app but before replacing anything: what was live is intact,
    # so put it back in service.
    if [ "$STOPPED" = 1 ] && [ "$SWAPPING" = 0 ]; then
        log "nothing was replaced; starting murphys-bench again"
        sudo "$SYSTEMCTL" start murphys-bench || echo "  could not start it: sudo $SYSTEMCTL start murphys-bench" >&2
    fi
    exit "$rc"
}
trap cleanup EXIT
tar -xzf "$ARCHIVE" -C "$WORK" || fail "extract failed"
[ -s "$WORK/$SNAPNAME" ] || fail "extracted DB snapshot missing/empty"

"$APP/venv/bin/python" - "$WORK/$SNAPNAME" <<"PY" || fail "restored DB failed integrity check — aborting, nothing changed"
import sqlite3, sys
db = sys.argv[1]
con = sqlite3.connect(db)
ok = con.execute("PRAGMA integrity_check").fetchone()[0]
ntab = con.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
con.close()
print(f"integrity={ok} tables={ntab}")
if ok != "ok": sys.exit("integrity_check failed: %s" % ok)
if ntab < 50: sys.exit("table count too low: %d" % ntab)
PY
log "restored DB verified (integrity ok)"

#    .env: automatic unless the caller forced it either way.
#
#    Rebuilding on a fresh box has no live .env, so the bundled one is the only
#    key that can decrypt what was just restored — requiring a flag there meant a
#    disaster recovery failed on a forgotten argument. Rolling back on the SAME
#    box is the opposite: the live .env is current and overwriting it with an old
#    one would replace working secrets. So "automatic" means adopt the bundled
#    .env only when there is nothing to lose, never silently over a live file.
if [ "$WITH_ENV" = auto ]; then
    if [ ! -f "$APP/.env" ] && [ -f "$WORK/.env" ]; then
        WITH_ENV=1
        log "no live .env on this box — using the one bundled in the archive (fresh-box restore)"
    else
        WITH_ENV=0
    fi
fi
if [ "$WITH_ENV" = 1 ] && [ ! -f "$WORK/.env" ]; then
    fail "--with-env given but there is no .env in the archive. Nothing was changed."
fi

# 2b) Bring the STAGED copy up to this version. A backup from before an update lacks the
#     columns the code here reads, so swapping it in as it was took every page down with a
#     500, the login page included. Done on the copy while the app is still up: if it
#     fails, nothing live has been touched.
log "bringing the restored database up to this version..."
"$APP/venv/bin/python" - "$WORK/$SNAPNAME" "$WORK/.env" "$WITH_ENV" "$WITHOUT_KEY" "$WORK" <<"PY" || fail "$(cat "$WORK/why" 2>/dev/null || echo "This backup could not be brought up to the installed version.") Nothing was changed."
import os, sqlite3, sys, zoneinfo
from pathlib import Path
db, bundled_env, with_env, without_key, work = sys.argv[1:6]


def refuse(why):
    # Kept in a file as well: the Restore panel shows this sentence.
    Path(work, "why").write_text(why)
    sys.exit(1)


from decouple import RepositoryEnv
bundled = RepositoryEnv(bundled_env).data if Path(bundled_env).is_file() else {}
if with_env == "1":
    os.environ.update(bundled)
elif bundled.get("TIMEZONE"):
    # A backup from before the zone was kept in the database: the shop's zone is the one
    # it was backed up with, not whatever this server happens to be on.
    try:
        zoneinfo.ZoneInfo(bundled["TIMEZONE"])
        os.environ["TIMEZONE"] = bundled["TIMEZONE"]
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        print("the backup's time zone is not one this server knows; using this server's .env")

os.environ["DJANGO_SETTINGS_MODULE"] = "murphys_bench.settings"
from django.conf import settings
settings.DATABASES["default"]["NAME"] = db
import django
django.setup()
from django.core.management import call_command
from django.db import connection
from django.db.migrations.loader import MigrationLoader

loader = MigrationLoader(connection)
newer = sorted(name for app, name in loader.applied_migrations
               if app == "core" and (app, name) not in loader.disk_migrations)
if newer:
    refuse("This backup is from a newer version of Murphy's Bench than the one installed "
           "here. Update first, then restore it. (Unknown here: %s.)" % ", ".join(newer))

# Before migrating: a migration that moves a secret reads it and saves it again, and with
# the wrong key that turns it into something neither key opens in one step.
from core.key_check import count_secrets
opened, shut = count_secrets(db, settings.FIELD_ENCRYPTION_KEY)
verdict = "none" if not opened + shut else "wrong" if not opened else "some" if shut else "ok"
if verdict == "wrong" and without_key != "1":
    refuse("The passwords saved in this backup were encrypted with a different key than the "
           "one this server has. Put that key in .env as FIELD_ENCRYPTION_KEY and restore "
           "again, or run scripts/restore.sh on the server with --with-env to use the "
           "backup's own .env. If that key is lost for good, --without-key restores "
           "everything else.")
Path(work, "key").write_text("%s %d" % (verdict, shut))

call_command("migrate", interactive=False)
connection.close()

# Only the main file is copied into place, so everything has to be in it.
con = sqlite3.connect(db)
con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
ok = con.execute("PRAGMA integrity_check").fetchone()[0]
con.close()
if ok != "ok":
    refuse("The database failed its integrity check after being updated (%s)." % ok)
wal = Path(db + "-wal")
if wal.exists() and wal.stat().st_size:
    refuse("The updated copy of the database was not fully written to disk.")
PY
log "restored database is up to this version"

# 3) Destructive-action gate. Skip with RESTORE_YES=1 (automation / update.sh rollback).
if [ "${RESTORE_YES:-0}" != "1" ]; then
    echo
    echo "This will REPLACE the live database, protected/ and media/ in $APP"
    [ "$WITH_ENV" = 1 ] && echo "and OVERWRITE .env with the bundled copy"
    echo "with the contents of: $ARCHIVE"
    echo "(the current state is saved to backups/pre-restore-<ts>/ first, so this is reversible)"
    read -r -p "Type RESTORE to proceed: " ans
    [ "$ans" = "RESTORE" ] || fail "cancelled by user"
fi

# 4) Nothing may write from here until the swap is done. Stopping the app leaves the timers
#    (inbound email, SLA checks, disk check), which open the database on their own. Every
#    management command holds this lock shared, and so does a backup while it takes its
#    snapshot, so having it alone means none is running and none can start.
MLOCK="$APP/logs/maintenance.lock"
command -v flock >/dev/null || fail "flock not found (Ubuntu package util-linux). Nothing was changed."
[ -e "$MLOCK" ] || : > "$MLOCK"
exec 8<"$MLOCK"
if ! flock -n 8; then
    log "waiting for a background job to finish..."
    flock -w 300 8 || fail "A backup or another background job is still running after 5 minutes. Try again when it has finished. Nothing was changed."
fi
log "stopping murphys-bench..."
sudo "$SYSTEMCTL" stop murphys-bench || fail "could not stop the service. Nothing was changed."
STOPPED=1

# 5) Preserve the CURRENT state so this restore is itself reversible.
SAFE="$APP/backups/pre-restore-$(date +%Y%m%d-%H%M%S%z)"
mkdir "$SAFE" || fail "could not create $SAFE. Nothing was changed."
#    Through SQLite, not cp: committed work can still be in the -wal file beside the database,
#    and a copy of the database file alone leaves it behind. A database too damaged for SQLite
#    to copy is a reason to be restoring, so that falls back to every one of its files.
if [ -f "$APP/db.sqlite3" ]; then
    if ! "$APP/venv/bin/python" - "$APP/db.sqlite3" "$SAFE/db.sqlite3" <<"PY"
import sqlite3, sys
src, dst = sqlite3.connect(sys.argv[1], timeout=30), sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
src.close(); dst.close()
PY
    then
        log "the live database could not be copied through SQLite; keeping its files as they are"
        rm -f "$SAFE/db.sqlite3"
        cp -p "$APP"/db.sqlite3 "$SAFE/"
        for side in wal shm journal; do
            if [ -f "$APP/db.sqlite3-$side" ]; then cp -p "$APP/db.sqlite3-$side" "$SAFE/"; fi
        done
    fi
fi
[ -d "$APP/protected" ]  && cp -a "$APP/protected"  "$SAFE/"
[ -d "$APP/media" ]      && cp -a "$APP/media"      "$SAFE/"
[ -f "$APP/.env" ]       && cp -p "$APP/.env"       "$SAFE/"
log "current state saved to $SAFE"

# 6) Swap in the restored data.
#    DB: copied in beside the live one and then renamed over it, so there is never half a
#    database. The old one's side files go first, or SQLite would replay them over this one.
cp -p "$WORK/$SNAPNAME" "$APP/db.sqlite3.restoring" || fail "DB copy-in failed. Nothing was changed."
#    Attachments and media the same way: anything that can run out of disk happens first, and
#    what is left is renames.
for d in protected media; do
    rm -rf "$APP/$d.restoring"
    if [ -d "$WORK/$d" ]; then mv "$WORK/$d" "$APP/$d.restoring" || fail "$d/ copy-in failed. Nothing was changed."; fi
done
SWAPPING=1
rm -f "$APP/db.sqlite3-wal" "$APP/db.sqlite3-shm" "$APP/db.sqlite3-journal"
mv -f "$APP/db.sqlite3.restoring" "$APP/db.sqlite3" || fail "DB swap failed (current state preserved in $SAFE)"
log "database restored"

#    Attachments + media: replace wholesale.
for d in protected media; do
    if [ -d "$APP/$d.restoring" ]; then
        rm -rf "${APP:?}/$d"
        mv "$APP/$d.restoring" "$APP/$d" || fail "$d/ swap failed (current state preserved in $SAFE)"
        log "$d/ restored"
    fi
done

if [ "$WITH_ENV" = 1 ]; then
    cp -p "$WORK/.env" "$APP/.env"
    chmod 600 "$APP/.env"
    log ".env restored (chmod 600)"
fi

# 7) Restart and health-check (same logic as update.sh: real Host header, 2xx/3xx = alive).
log "starting murphys-bench..."
sudo "$SYSTEMCTL" start murphys-bench || fail "service start failed (current state preserved in $SAFE)"

PROBE_HOST="$(grep -E '^ALLOWED_HOSTS=' .env 2>/dev/null | cut -d= -f2- | cut -d, -f1)"
PROBE_HOST="${PROBE_HOST#.}"     # .example.com allows example.com
if [ "$PROBE_HOST" = "*" ]; then PROBE_HOST=""; fi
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
    *)     fail "app not healthy after restore (HTTP $code, Host: $PROBE_HOST). Pre-restore state is in $SAFE — to revert: scripts/restore.sh of that copy, or copy it back by hand and restart." ;;
esac
#    That says the service answers, not that a page works: / redirects to the login page
#    without reading much, and with SECURE_SSL_REDIRECT on, everything answers 301. So load
#    the login page itself, as a visitor over HTTPS would get it.
"$APP/venv/bin/python" - "$PROBE_HOST" <<"PY" || fail "the app started, but its login page does not load. Pre-restore state is in $SAFE — copy it back by hand and restart."
import os, sys
os.environ["DJANGO_SETTINGS_MODULE"] = "murphys_bench.settings"
import django
django.setup()
from django.test import Client
page = Client(raise_request_exception=False).get("/account/login/", secure=True, headers={"host": sys.argv[1]})
print("login page: HTTP %s" % page.status_code)
sys.exit(0 if page.status_code == 200 else 1)
PY
log "login page loads"

# 8) The encryption key, checked against this backup's own secrets in step 2b. (This used to
#    read one encrypted field back and call it a match. The wrong key does not raise there, so
#    it said "matches" every time.)
read -r KEYCHECK SHUT < "$WORK/key" || true
echo
log "DONE."
echo "  Restored from   : $ARCHIVE"
echo "  Pre-restore copy: $SAFE  (delete once you've confirmed everything is good)"
echo
case "$KEYCHECK" in
    ok)   echo "  ✅ The encryption key opens every password saved in this backup." ;;
    none) echo "  ℹ No passwords are saved in this backup, so there was no key to check." ;;
    some) echo "  ⚠ The encryption key opens this backup's passwords, except $SHUT saved with some"
          echo "    other key. Those were unreadable before this restore too." ;;
    *)    echo "  ⛔ RESTORED WITHOUT ITS KEY (--without-key). Saved passwords cannot be read: device"
          echo "    and shop passwords, the Invoice Ninja token, mailbox passwords. Enter them again." ;;
esac
