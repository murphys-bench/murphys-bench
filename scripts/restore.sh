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
# The restore itself is one program, core/restore.py, which writes each step down before it takes
# it; this only starts it. update.sh (undoing itself) and run_restore.sh (the Restore button) hand
# over the lock they hold as file 7 (MB_OPERATION_FD=7), and it goes on under that.
#
# Run as the app user. The only privileged step is the service stop/start (already passwordless
# for this unit). RESTORE_YES=1 skips the confirmation (the Restore button, and update.sh's undo).
set -euo pipefail

APP="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$APP"
exec "$APP/venv/bin/python" -m core.restore run "$@"
