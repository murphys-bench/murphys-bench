"""The door every part of MB comes through before it can open the database.

Two jobs, and nothing else:

1. Every process takes a share of logs/maintenance.lock and keeps it for as long as it lives. A
   restore swaps the data only with that lock to itself, after stopping MB (core/restore.py, steps 4
   and 8). So nothing that came through this door can have the database open while a swap is under
   way, whenever it came.
2. With the share held, it looks for logs/restore-swap.json, the record of a restore that has not
   finished. If there is one and nobody alive is seeing to it, the record goes to core/restore.py,
   which finishes it from the step it names.

Standard library only, and no Django: murphys_bench/settings.py calls it before anything else.
"""
import fcntl
import os
from pathlib import Path

from core import restore
from core.restore import RestoreError, read  # noqa: F401  (core/management/base.py reads the record)

SwapError = RestoreError

_SHARES = {}        # this process's share of each install's logs/maintenance.lock, held while it lives


def _let_go(app):
    fd = _SHARES.pop(str(Path(app).resolve()), None)
    if fd is not None:
        os.close(fd)


def _passes(app, rec):
    """Nothing to finish here: none, or somebody alive is seeing to it and what is there is whole. Or
    this is MB itself, starting, on restored data that is whole but not yet checked: it cannot ask
    for its own sign-in page, so the next of its jobs does that."""
    if rec is None or restore.attended(app, rec):
        return True
    return restore.waits_for_a_page_check(rec) and restore.in_the_service() and restore.safe_to_run(app, rec)


def held_share(app, patience=1800):
    """Take this process's share, and keep it. Then look for an unfinished restore, with the share held
    so that none can begin meanwhile."""
    logs, key = Path(app) / 'logs', str(Path(app).resolve())
    if not logs.is_dir():
        return                                   # a checkout that was never installed: nothing to restore
    tried = False
    while True:
        if key not in _SHARES:
            fd = os.open(logs / 'maintenance.lock', os.O_RDONLY | os.O_CREAT, 0o664)
            if not restore._take(fd, patience, fcntl.LOCK_SH):
                os.close(fd)
                raise SwapError('a restore has had the data to itself for too long')
            _SHARES[key] = fd
        rec = read(app)                          # once: a restore finishing can remove it meanwhile
        if _passes(app, rec):
            return
        if tried and restore.safe_to_run(app, rec):
            # It could not be finished (a full disk, say), but what is there is whole: MB runs on it,
            # and the Restore panel says what is wrong. The record stays for the next start.
            return
        # Let go meanwhile: holding it would keep whoever finishes it from ever having the lock alone.
        _let_go(app)
        try:
            restore.recover_if_needed(app)
        except (RestoreError, OSError):
            if not restore.safe_to_run(app, read(app)):
                raise
        tried = True


def before_anything_opens_the_database(app):
    """For settings.py. Refuses to go on with a mix of two databases' worth of files."""
    try:
        held_share(app)
    except Exception as exc:
        try:
            rec = read(app) or {}
        except Exception:
            rec = {}
        where = (f" What was live is in {rec.get('safe')}, and what was being restored in {rec.get('work')}. "
                 'Nothing in either has been deleted.') if rec else ''
        raise SystemExit(f"Murphy's Bench is not starting: a restore was cut off in the middle and could not be "
                         f'put right ({exc}).{where}') from exc
