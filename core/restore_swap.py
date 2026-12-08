"""The door every part of MB comes through before it can open the database.

Two jobs, and nothing else:

1. Every process takes a share of logs/maintenance.lock and keeps it for as long as it lives. A
   restore replaces the data only with that lock to itself, after stopping MB (core/restore.py,
   steps 4 and 5). So nothing that came through this door has the database open while it does.
2. With the share held, it looks for logs/restore-in-progress, the marker of a restore that was
   interrupted. While it is there, nothing starts, and all it says is "Restore failed.": the data may be half
   the backup's and half the old one's. Running the same restore again finishes the job (Mike, Dec 7,
   decision A; the user docs say how).

Standard library only, and no Django: murphys_bench/settings.py calls it before anything else.
"""
import fcntl
import os
from pathlib import Path

from core import restore
from core.restore import RestoreError

SwapError = RestoreError

_SHARES = {}        # this process's share of each install's logs/maintenance.lock, held while it lives


def refusal(app):
    """'Restore failed.' while an interrupted restore's marker is there, else None. Only that (Mike, Dec 7): what
    to do is in the user docs."""
    if not restore.marker_path(app).exists() or os.environ.get('MB_RESTORE_PREPARING') == '1':
        # The restore's own preparation step is let through: it is what finishes the job.
        return None
    return 'Restore failed.'


def held_share(app, patience=1800):
    """Take this process's share, and keep it. Then look for an interrupted restore, with the share
    held, so that none can be replacing the data meanwhile."""
    logs, key = Path(app) / 'logs', str(Path(app).resolve())
    if not logs.is_dir():
        return                                   # a checkout that was never installed: nothing to restore
    if key not in _SHARES:
        fd = os.open(logs / 'maintenance.lock', os.O_RDONLY | os.O_CREAT, 0o664)
        if not restore._take(fd, patience, fcntl.LOCK_SH):
            os.close(fd)
            raise SwapError('a restore has had the data to itself for too long')
        _SHARES[key] = fd
    why = refusal(app)
    if why:
        raise SwapError(why)


def before_anything_opens_the_database(app):
    """For settings.py. MB and its jobs do not start on what an interrupted restore left."""
    try:
        held_share(app)
    except SwapError as exc:
        raise SystemExit(str(exc)) from exc
