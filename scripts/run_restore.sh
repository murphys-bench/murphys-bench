#!/usr/bin/env bash
# One-shot launched by murphys-bench-restore.path when the admin UI drops the
# trigger file logs/restore-trigger (core/restore_ops.request_restore). It fetches
# the chosen archive into a file of its own if it lives on a backup destination,
# then starts the restore (scripts/restore.sh, which is core/restore.py).
#
# Runs as the app user under systemd, outside gunicorn's cgroup, because the
# restore STOPS the service: a web request cannot stop the server running it.
# The restore tells the Restore panel how it ended, itself, from its own record
# (step 9); this wrapper says only what happens before the restore begins.
#
# ⚠ The trigger names an archive chosen in a browser. The name is validated in
# core/restore_ops.py before it is written, and AGAIN here, because this is the
# script that turns it into a path. Anything that is not a bare backup filename
# is refused outright rather than sanitized — there is no legitimate request that
# needs a directory component.
set -uo pipefail

APP="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP"
PY="$APP/venv/bin/python"
STATUS="$APP/logs/restore-status.json"
TRIGGER="$APP/logs/restore-trigger"
RCLONE="$APP/bin/rclone"
RCLONE_CONF="$APP/.rclone.conf"

write_status() {  # state, message, kept (folder holding what was live), note
    PY_STATUS="$STATUS" PY_STATE="$1" PY_MSG="${2:-}" PY_KEPT="${3:-}" PY_NOTE="${4:-}" "$PY" - <<'PYEOF' 2>/dev/null || true
import json, os, datetime
with open(os.environ['PY_STATUS'], 'w') as f:
    json.dump({'state': os.environ['PY_STATE'],
               'message': os.environ.get('PY_MSG', ''),
               'kept': os.environ.get('PY_KEPT', ''),
               'note': os.environ.get('PY_NOTE', ''),
               'at': datetime.datetime.now(datetime.timezone.utc).isoformat()}, f)
PYEOF
}

finish() {  # state, message, kept, note
    # systemd stops watching for the button, until someone resets it by hand, when the job
    # runs more than 5 times in 10 seconds. A refusal takes less than one, so stretch it.
    if [ "$SECONDS" -lt 3 ]; then sleep $((3 - SECONDS)); fi
    write_status "$1" "$2" "${3:-}" "${4:-}"
    rm -f "$TRIGGER"
    [ "$1" = "succeeded" ] && exit 0 || exit 1
}

[ -f "$TRIGGER" ] || exit 0

# The lock first, then the request: at every moment either the request file is there or the lock
# is held, which is how the app knows that a restore is on its way. Held through the download too.
mkdir -p logs
[ -e logs/operation.lock ] || : > logs/operation.lock
exec 7<logs/operation.lock
flock -n 7 || finish failed "An update, an install or another restore is running. Try again when it has finished. Nothing was changed."
# Taken, so that a server that goes down during this does not start it over by itself when it is back.
REQUEST="$(mktemp)"
trap 'rm -f "$REQUEST" "${OUT:-}" "${DOWNLOAD:-}"' EXIT
mv "$TRIGGER" "$REQUEST"

SOURCE="$("$PY" -c "import json,sys;print(json.load(open(sys.argv[1])).get('source',''))" "$REQUEST" 2>/dev/null || true)"
NAME="$("$PY"   -c "import json,sys;print(json.load(open(sys.argv[1])).get('archive',''))" "$REQUEST" 2>/dev/null || true)"

case "$SOURCE" in
    local|onsite|offsite) ;;
    *) finish failed "unreadable restore request (source: '${SOURCE}')" ;;
esac

# Re-validate independently of the caller. Same pattern as restore_ops.ARCHIVE_RE.
if ! printf '%s' "$NAME" | grep -Eq '^(mb-backup|preupdate)-[0-9]{8}-[0-9]{6}([+-][0-9]{4})?(-incomplete)?\.tar\.gz$'; then
    finish failed "refused: '${NAME}' is not a backup archive name"
fi

write_status running "preparing"

# One that was cut off in the middle first, under the lock this holds: anything below that starts MB's
# code would otherwise wait on this very lock to finish it (CodeRabbit on #128).
if [ -e "$APP/logs/restore-swap.json" ] && ! WHY="$("$PY" -m core.restore finish --locked 2>&1 >/dev/null)"; then
    # It may have got some way, and told the panel so: that stays (CodeRabbit on #128).
    if [ "$("$PY" -c "import json,sys;print(json.load(open(sys.argv[1])).get('state',''))" "$STATUS" 2>/dev/null)" != running ]; then
        rm -f "$TRIGGER"; exit 1
    fi
    finish failed "An earlier restore was cut off in the middle and could not be finished (${WHY:-see logs/restore.log}). This restore did not start."
fi
# Finishing it told the panel how that one ended; this one is under way (CodeRabbit on #128).
write_status running "preparing"

ARCHIVE="$APP/backups/$NAME"

if [ "$SOURCE" != "local" ]; then
    # Pull it back from the destination it was shipped to. A backup is shipped
    # off-box and the local copy deleted, so on a healthy box this is the normal
    # path, not the exception.
    REMOTE="$("$PY" -c "
import django, os, sys
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'murphys_bench.settings')
django.setup()
from core import backup_ops
from core.models import SiteSettings
site = SiteSettings.get()
which = sys.argv[1]
print(backup_ops.onsite_remote_target(site) if which == 'onsite'
      else backup_ops.rclone_remote_target(site))
" "$SOURCE" 2>/dev/null)"

    [ -n "$REMOTE" ] || finish failed "the $SOURCE destination is not configured"
    [ -x "$RCLONE" ] || finish failed "rclone is not installed at bin/rclone"

    write_status running "downloading $NAME from $SOURCE"
    mkdir -p "$APP/backups"
    # Into a file of its own: a backup by the same name may be here already, and a download that
    # fails partway must not take it with it.
    DOWNLOAD="$(mktemp "$APP/backups/.download-XXXXXX")" || finish failed "could not make room to download $NAME"
    if ! "$RCLONE" --config "$RCLONE_CONF" copyto "$REMOTE/$NAME" "$DOWNLOAD" 2>>"$APP/logs/restore.log"; then
        finish failed "could not download $NAME from $SOURCE (see logs/restore.log)"
    fi
    # Kept under its own name, as before, unless that name is taken; then it goes when this ends.
    if [ ! -e "$ARCHIVE" ] && mv -n "$DOWNLOAD" "$ARCHIVE" && [ ! -e "$DOWNLOAD" ]; then
        DOWNLOAD=""
    else
        ARCHIVE="$DOWNLOAD"
    fi
fi

[ -f "$ARCHIVE" ] || finish failed "archive not found: $NAME"

write_status running "restoring from $NAME"

# RESTORE_YES skips the interactive confirmation; the UI already gated it.
# The restore decides for itself whether the bundled .env is needed.
OUT="$(mktemp)"
MB_OPERATION_FD=7 MB_OPERATION_BY=restore RESTORE_YES=1 "$APP/scripts/restore.sh" "$ARCHIVE" --as "$NAME" > "$OUT" 2>&1
rc=$?
cat "$OUT" >> "$APP/logs/restore.log"
rm -f "$TRIGGER"
# It told the panel itself. Only if it never got as far as that (it was killed while getting ready,
# say) does the panel still say "running"; core/restore_ops.read_status then says what it can.
if [ "$rc" -ne 0 ] && [ "$("$PY" -c "import json,sys;print(json.load(open(sys.argv[1])).get('state',''))" "$STATUS" 2>/dev/null)" = running ]; then
    WHY="$(sed -n 's/^RESTORE FAILED: //p' "$OUT" | tail -n 1)"
    [ -e "$APP/logs/restore-swap.json" ] || finish failed "${WHY:-The restore stopped without saying why. See logs/restore.log.}"
fi
[ "$rc" -eq 0 ]
