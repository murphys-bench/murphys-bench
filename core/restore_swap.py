"""The moment a restore goes live, and how it survives being cut off.

A restore prepares everything in a folder of its own, then swaps it with what is live by
renaming, one name at a time. Stopped outright in the middle (a power cut, kill -9), that
leaves restored data beside live attachments. So the swap is written to logs/restore-swap.json
before the first rename, and every part of MB looks for that file before it can open the
database: murphys_bench/settings.py for the web app and every command, the scripts for
themselves. Whoever finds it, with no restore running, puts things right and starts MB.

Standard library only, and no Django: it runs before settings are loaded.

    python -m core.restore_swap begin restore|update WORK SAFE    MB is about to be stopped
    python -m core.restore_swap swap                              the restored data goes live
    python -m core.restore_swap undo                              what was live comes back
    python -m core.restore_swap accept                            the restored data stays
    python -m core.restore_swap end                               what was live is live; forget it
    python -m core.restore_swap recover [--locked]                if there is an unfinished one
    python -m core.restore_swap holds FD                          is it the operation lock, held?

Phases: `stopped`, nothing renamed, MB not running. `swapping`, anywhere in between. `swapped`,
all of it in place. Only `swapping` is a mix, and then nothing may open the database.
"""
import datetime
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

SIDES = ('db.sqlite3-wal', 'db.sqlite3-shm', 'db.sqlite3-journal')
NEEDED = ('db.sqlite3', 'protected', 'media')
NAMES = (*NEEDED, '.env', 'backup-config.env', '.rclone.conf')
PUT_BACK = 'Your data was put back as it was.'


class SwapError(Exception):
    pass


def journal_path(app):
    return Path(app) / 'logs' / 'restore-swap.json'


def read(app):
    try:
        return json.loads(journal_path(app).read_text())
    except FileNotFoundError:
        return None


def _there(path):
    return os.path.lexists(path)


def _sync_folder(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_file(path, text):
    """On disk, whole, before this returns."""
    new = path.with_name(f'{path.name}.{os.getpid()}')
    with open(new, 'w') as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(new, path)
    _sync_folder(path.parent)


def _write(app, data):
    _write_file(journal_path(app), json.dumps(data))


def _tell(app, state, message, kept=''):
    """For the Restore panel. Before the journal goes: with neither, nobody knows what happened."""
    _write_file(Path(app) / 'logs' / 'restore-status.json', json.dumps({
        'state': state, 'message': message, 'kept': kept, 'note': '',
        'at': datetime.datetime.now(datetime.timezone.utc).isoformat()}))


def _rename(source, target):
    if _there(target):
        raise SwapError(f'{target} is in the way')
    os.rename(source, target)
    _sync_folder(Path(source).parent)
    _sync_folder(Path(target).parent)


def begin(app, kind, work, safe):
    _write(app, {'phase': 'stopped', 'kind': kind, 'work': str(work), 'safe': str(safe), 'names': []})


def swap(app):
    """What is live goes to the safety folder, what was prepared takes its place. The database's
    side files go first: they hold work that is not in the main file yet, and SQLite would replay
    them over the restored one."""
    app, plan = Path(app), read(app)
    new, safe = Path(plan['work']) / 'new', Path(plan['safe'])
    for name in NEEDED:
        if not _there(new / name):
            raise SwapError(f'{name} is missing from what was prepared')
    plan['names'] = [{'name': n, 'old': _there(app / n), 'new': n not in SIDES and _there(new / n)}
                     for n in (*SIDES, *NAMES)
                     # .env is replaced only when one was prepared. The schedule's files always
                     # are: none prepared means the restored settings have none.
                     if n != '.env' or _there(new / n)]
    for entry in plan['names']:
        if entry['old'] and _there(safe / entry['name']):
            raise SwapError(f"{safe / entry['name']} is in the way")
    # Everything that was unpacked, on the disk and not just on its way there. A rename can reach
    # it before the contents of what it renames do, and the power going then leaves empty files.
    os.sync()
    plan['phase'] = 'swapping'
    _write(app, plan)
    _go_forward(app, plan)


def _go_forward(app, plan):
    """Every rename that has not been made. Safe to run again from wherever it stopped."""
    app, new, safe = Path(app), Path(plan['work']) / 'new', Path(plan['safe'])
    for entry in plan['names']:
        name = entry['name']
        if entry['old'] and not _there(safe / name):
            _rename(app / name, safe / name)
        if entry['new'] and _there(new / name):
            _rename(new / name, app / name)
    for name in NEEDED:
        if not _there(app / name):
            raise SwapError(f'{name} did not get into place')
    plan['phase'] = 'swapped'
    _write(app, plan)


def undo(app):
    """Every rename that was made, taken back. Safe to run again from wherever it stopped."""
    app, plan = Path(app), read(app)
    if plan is None or plan['phase'] == 'stopped':
        return
    new, safe = Path(plan['work']) / 'new', Path(plan['safe'])
    if plan['phase'] != 'swapping':
        plan['phase'] = 'swapping'
        _write(app, plan)
    if not _there(new / 'db.sqlite3'):
        # The restored database has been in place, so side files beside it are its own: what was
        # live took its side files with it first.
        for name in SIDES:
            (app / name).unlink(missing_ok=True)
        _sync_folder(app)
    # The database before its side files, the reverse of going live.
    for entry in sorted(plan['names'], key=lambda e: e['name'] in SIDES):
        name = entry['name']
        if entry['new'] and not _there(new / name) and _there(app / name):
            _rename(app / name, new / name)
        if entry['old'] and _there(safe / name):
            _rename(safe / name, app / name)
    for entry in plan['names']:
        if entry['old'] and not _there(app / entry['name']):
            raise SwapError(f"{entry['name']} could not be found to put back")
    plan.update(phase='stopped', names=[])
    _write(app, plan)
    _drop_safe(safe)


def _drop_safe(safe):
    """The safety folder, once nothing that was live is in it."""
    (safe / '.env.copy').unlink(missing_ok=True)
    try:
        os.rmdir(safe)
    except OSError:
        pass


def accept(app):
    """The restored data stays. run_restore.sh says more when it gets to; this is what is known
    if it never does."""
    plan = read(app)
    if plan['kind'] == 'restore':
        _tell(app, 'succeeded', 'restored', plan['safe'])
    end(app)


def end(app):
    journal_path(app).unlink(missing_ok=True)
    _sync_folder(journal_path(app).parent)


def _start_mb():
    """The one thing that needs root, by the same rule the scripts use. systemd turns down a
    sixth start within 10 seconds, so ask twice."""
    systemctl = '/usr/bin/systemctl' if os.path.exists('/usr/bin/systemctl') else '/bin/systemctl'
    for wait in (float(os.environ.get('RESTORE_PAUSE', 11)), None):
        try:
            if subprocess.run(['sudo', '-n', systemctl, 'start', 'murphys-bench'], capture_output=True,
                              timeout=60).returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass
        if wait is not None:
            time.sleep(wait)
    return False


def recover(app):
    """Put an unfinished one right. Only with the operation lock held."""
    app, plan = Path(app), read(app)
    if plan is None:
        return None
    kept = ''
    if plan['phase'] == 'swapping' and plan['kind'] == 'update':
        # An update was undoing itself. What is live is what failed, so go on to the data from
        # before it, which goes with the code that is already back.
        _go_forward(app, plan)
    elif plan['phase'] == 'swapping':
        undo(app)
    if read(app)['phase'] == 'swapped':
        outcome, kept = 'The restored data is in place.', plan['safe']
    else:
        outcome = PUT_BACK if plan['phase'] == 'swapping' else 'Nothing was changed.'
        _drop_safe(Path(plan['safe']))
    shutil.rmtree(plan['work'], ignore_errors=True)
    if not _start_mb():
        outcome += " Murphy's Bench could not be started: run sudo systemctl start murphys-bench"
    message = f'A restore was cut off in the middle, by a power cut or by being stopped outright. {outcome}'
    with open(app / 'logs' / 'restore.log', 'a') as f:
        f.write(f'{time.strftime("%F %T %z")} restore: {message}\n')
    _tell(app, 'succeeded' if kept else 'failed', message, kept)
    end(app)
    return message


def holds(app, fd):
    """Whether that open file, handed down by whoever started this, is this install's operation
    lock, held. Locking it again succeeds only through the open file that holds it."""
    try:
        ours, theirs = os.stat(Path(app) / 'logs' / 'operation.lock'), os.fstat(fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return (ours.st_dev, ours.st_ino) == (theirs.st_dev, theirs.st_ino)


def _lock(app, name, wait):
    """The open file holding logs/<name> alone, or None if it stayed taken."""
    fd, until = os.open(Path(app) / 'logs' / name, os.O_RDONLY | os.O_CREAT, 0o664), time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= until:
                os.close(fd)
                return None
            time.sleep(0.1)


def recover_if_needed(app, locked=False, patience=120):
    """Nothing to do, almost always. Otherwise: with no restore running, put it right; with one
    running, wait out the moment in which its data is mixed. `locked`: the caller has the
    operation lock already."""
    until = time.monotonic() + patience
    while True:
        plan = read(app)
        if plan is None:
            return None
        operation = None if locked else _lock(app, 'operation.lock', 0)
        if locked or operation is not None:
            # Jobs that were already waiting when it was cut off are let go at the same moment.
            jobs = _lock(app, 'maintenance.lock', patience)
            if jobs is None:
                raise SwapError('a background job did not finish')
            try:
                return recover(app)
            finally:
                os.close(jobs)
                if operation is not None:
                    os.close(operation)
        if plan['phase'] != 'swapping':
            return None
        if time.monotonic() >= until:
            raise SwapError('a restore has been replacing the data for too long')
        time.sleep(0.1)


def before_anything_opens_the_database(app):
    """For settings.py. Refuses to go on with a mix of two databases' worth of files."""
    if not journal_path(app).exists():
        return
    try:
        recover_if_needed(app)
    except Exception as exc:
        plan = read(app) or {}
        raise SystemExit(
            f"Murphy's Bench is not starting: a restore was cut off in the middle and could not be put right "
            f"({exc}). What was live is in {plan.get('safe')}, and what was being restored in {plan.get('work')}. "
            f'Nothing in either has been deleted.') from exc


def main(args):
    app = Path(__file__).resolve().parent.parent
    try:
        if args[0] == 'begin':
            begin(app, *args[1:4])
        elif args[0] == 'holds':
            return 0 if holds(app, int(args[1])) else 1
        elif args[0] == 'recover':
            message = recover_if_needed(app, locked='--locked' in args)
            if message:
                print(message)
        else:
            {'swap': swap, 'undo': undo, 'accept': accept, 'end': end}[args[0]](app)
    except (SwapError, OSError) as exc:
        print(f'restore: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
