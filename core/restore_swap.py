"""The moment a restore goes live, and how it survives being cut off.

A restore prepares everything in a folder of its own, then swaps it with what is live by
renaming, one name at a time. Stopped outright in the middle (a power cut, kill -9), that
leaves restored data beside live attachments. So the swap is written to logs/restore-swap.json
before the first rename, and every part of MB looks for that file before it can open the
database: murphys_bench/settings.py for the web app and every command, the scripts for
themselves. Whoever finds it, with no restore running, puts things right and starts MB.

Every such process also holds logs/maintenance.lock shared for as long as it lives (held_share
below), and a restore swaps only with that lock to itself, after stopping MB. So nothing that has
come through that door can have the database open while the swap is under way, whenever it came.

Standard library only, and no Django: it runs before settings are loaded.

    python -m core.restore_swap begin restore|update WORK SAFE WAS_UP   MB is about to be stopped
    python -m core.restore_swap swap                              the restored data goes live
    python -m core.restore_swap undo                              what was live comes back
    python -m core.restore_swap accept                            the restored data stays
    python -m core.restore_swap end                               what was live is live; forget it
    python -m core.restore_swap recover [--locked]                if there is an unfinished one
    python -m core.restore_swap holds FD                          is it the operation lock, held?
    python -m core.restore_swap sign-in                           what the sign-in page answers

Phases: `stopped`, nothing renamed, MB not running. `swapping`, anywhere in between. `swapped`,
all of it in place, and not yet known to work. `accepted`, it stays. Only `swapping` is a mix, and
then nothing may open the database.

A restore counts when the sign-in page loads, cut off or not. So one that was cut off as `swapped`
is finished the way it would have been: MB is started, the page is asked for, and what was live comes
back if it loaded before and doesn't now. MB can't do that to itself while it starts, so then the
next timer job does.
"""
import datetime
import fcntl
import json
import os
import re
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


def _boot():
    try:
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError:
        return ''


def begin(app, kind, work, safe, was_up=False, owner=None):
    _write(app, {'phase': 'stopped', 'kind': kind, 'work': str(work), 'safe': str(safe), 'names': [],
                 'was_up': bool(was_up), 'owner': [owner or os.getpid(), _boot()]})


def _owner_is_alive(plan):
    """Whether the restore that wrote this is still at it, and not somebody putting it right."""
    pid, boot = plan.get('owner') or (0, '')
    if not pid or boot != _boot():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _attended(plan):
    """Whole, and somebody is seeing to it, so there is nothing to wait for: in place and being
    finished, or not begun yet (`stopped`: nothing has moved, and the swap waits for this
    process's share)."""
    if plan['phase'] in ('swapped', 'accepted'):
        return in_the_service() or _owner_is_alive(plan)
    return plan['phase'] == 'stopped' and _owner_is_alive(plan)


def in_the_service():
    """Whether this is MB itself starting, and not one of its jobs."""
    try:
        return 'murphys-bench.service' in Path('/proc/self/cgroup').read_text()
    except OSError:
        return False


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
    plan['stamp'] = _stamp(app)
    _write(app, plan)


def _stamp(app):
    """What the database looks like on disk. Anything that writes to it changes this."""
    db, wal = Path(app) / 'db.sqlite3', Path(app) / 'db.sqlite3-wal'
    return [db.stat().st_size, db.stat().st_mtime_ns, wal.stat().st_size if wal.exists() else 0]


class InUse(SwapError):
    """The restored data has been worked on since it went in. Taking it back would lose that."""


def undo(app):
    """Every rename that was made, taken back. Safe to run again from wherever it stopped."""
    app, plan = Path(app), read(app)
    if plan is None or plan['phase'] in ('stopped', 'accepted'):
        return
    if plan['phase'] == 'swapped' and plan.get('stamp') and _stamp(app) != plan['stamp']:
        raise InUse('the restored data has been used since it went in')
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
    plan.update(phase='stopped', names=[], undone=True)
    _write(app, plan)
    _drop_safe(safe)


def _drop_safe(safe):
    """The safety folder, once nothing that was live is in it."""
    (safe / '.env.copy').unlink(missing_ok=True)
    try:
        os.rmdir(safe)
    except OSError:
        pass


def accept(app, failed=''):
    """The restored data stays. Written down first: from here on people work on it, and nothing may
    ever take it back. run_restore.sh says more when it gets to; this is what is known if it never
    does. `failed`: what is wrong with it although it stays, kept in the record with the decision, so
    that whoever finishes this says the same."""
    plan = read(app)
    try:
        plan['phase'] = 'accepted'
        if failed:
            plan['failed'] = failed
        _write(app, plan)
    except OSError:
        end(app)                                 # a full disk: removing the record still works
        return
    if plan['kind'] == 'restore':
        try:
            _tell(app, 'failed' if failed else 'succeeded',
                  f'The restored data is in place, but {failed}.' if failed else 'restored', plan['safe'])
        except OSError:
            # Kept, saying it stays and what went wrong: the next part of MB to start tells the panel.
            raise SwapError('the Restore panel could not be told; it will be when Murphy\'s Bench next starts')
    end(app)


def end(app):
    journal_path(app).unlink(missing_ok=True)
    _sync_folder(journal_path(app).parent)


def _service(verb):
    """Needs root, by the same rule the scripts use."""
    systemctl = '/usr/bin/systemctl' if os.path.exists('/usr/bin/systemctl') else '/bin/systemctl'
    try:
        return subprocess.run(['sudo', '-n', systemctl, verb, 'murphys-bench'], capture_output=True,
                              timeout=120).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _start_mb():
    """systemd turns down a sixth start within 10 seconds, so ask twice."""
    if _service('start'):
        return True
    time.sleep(float(os.environ.get('RESTORE_PAUSE', 11)))
    return _service('start')


def sign_in_page(app):
    """The sign-in page as the running app serves it: '200', or whatever came back instead. Through
    the web server first. With HTTPS forced that answers 301 before any page is made, so then straight
    to the app, as the HTTPS proxy in front of it would ask."""
    def ask(*args):
        try:
            return subprocess.run(['curl', '-s', '-o', '/dev/null', '-w', '%{http_code}', '--max-time', '10', *args],
                                  capture_output=True, text=True, timeout=20).stdout.strip()[-3:] or '000'
        except (OSError, subprocess.TimeoutExpired):
            return '000'
    host = ''
    try:
        for line in (Path(app) / '.env').read_text().splitlines():
            if line.startswith('ALLOWED_HOSTS='):
                host = line.partition('=')[2].split(',')[0].strip('"\' ').removeprefix('.')    # .example.com allows example.com
                break
    except OSError:
        pass
    host = ['-H', f"Host: {host if host not in ('', '*') else '127.0.0.1'}"]
    code = ask(*host, 'http://127.0.0.1/account/login/')
    if code == '200':
        return code
    try:
        unit = subprocess.run(['systemctl', 'show', '-p', 'ExecStart', '--value', 'murphys-bench'],
                              capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        unit = ''
    found = re.search(r'--bind[ =]([^ ;]+)', unit)
    bind = found[1] if found else '127.0.0.1:8001'
    where = (['--unix-socket', bind[5:], 'http://localhost/account/login/'] if bind.startswith('unix:')
             else [f'http://{bind}/account/login/'])
    return ask(*host, '-H', 'X-Forwarded-Proto: https', *where)


def _wait_for_sign_in(app):
    for _ in range(int(os.environ.get('RESTORE_TRIES', 30))):
        if sign_in_page(app) == '200':
            return True
        time.sleep(1)
    return False


def recover(app, jobs=None):
    """Put an unfinished one right. Only with the operation lock held, and `jobs`, the maintenance
    lock, held alone. Its record goes last, after MB is started: cut off again anywhere in here, it
    is put right again from where it got to."""
    app, plan = Path(app), read(app)
    if plan is None:
        return None
    started, failed, own_jobs = False, plan.get('failed', ''), False
    if plan['phase'] in ('stopped', 'swapping') and plan['kind'] == 'update':
        # An update was undoing itself. What is live is what failed, so go on to the data from
        # before it, which goes with the code that is already back: from the start if it was cut
        # off before the first rename (outside review of #128 found MB started on the failed data).
        if plan['phase'] == 'stopped':
            Path(plan['safe']).mkdir(parents=True, exist_ok=True)
            swap(app)
        else:
            _go_forward(app, plan)
    elif plan['phase'] == 'swapping':
        undo(app)
    elif plan['phase'] == 'swapped' and plan['kind'] == 'restore' and plan.get('was_up'):
        # Finish it the way the restore would have: start MB and ask for the page. The data is whole,
        # and MB, which may be running already (it starts at boot), holds its share of the lock, so
        # this is done without the lock. It is taken alone only to go back on anything, once MB is
        # stopped.
        plan['owner'] = [os.getpid(), _boot()]
        _write(app, plan)
        started = _start_mb()
        if not _wait_for_sign_in(app):
            own_jobs = jobs is None
            if own_jobs:
                jobs = _lock(app, 'maintenance.lock', 0)
            try:
                if not _service('stop'):
                    failed = "the sign-in page does not load, and Murphy's Bench could not be stopped to put your data back"
                else:
                    started = False                  # so that it is started again, whatever comes next
                    if not _take(jobs, 300):
                        failed = ('the sign-in page does not load, and a background job did not finish in time to '
                                  'put your data back')
                    else:
                        try:
                            undo(app)
                        except InUse:
                            failed = ('the sign-in page does not load, and the restored data was already being '
                                      'worked on, so it was kept')
            except BaseException:
                if own_jobs:
                    os.close(jobs)
                raise
    if jobs is not None and own_jobs:
        os.close(jobs)
        jobs = None
    plan = read(app)
    kept = plan['phase'] in ('swapped', 'accepted')
    if not started:
        # MB waits at its door while the lock is held alone, and nothing is moved from here on.
        if jobs is not None:
            fcntl.flock(jobs, fcntl.LOCK_UN)
        started = _start_mb()
        if started and kept and not failed and not plan.get('was_up') and not _wait_for_sign_in(app):
            # Nothing to go back to that worked, so it stays; but it is not said to have worked.
            failed = 'the sign-in page does not load. It did not before the restore either, so nothing was taken back'
    if failed:
        outcome = f'The restored data is in place, but {failed}. What was live before is in {plan["safe"]}.'
    elif kept:
        outcome = 'The restored data is in place.'
    else:
        outcome = PUT_BACK if plan.get('undone') else 'Nothing was changed.'
        _drop_safe(Path(plan['safe']))
    checked = failed                             # what is wrong with the data itself, if it stays
    if not started:
        outcome += " Murphy's Bench could not be started: run sudo systemctl start murphys-bench"
        failed = failed or 'not started'
    message = f'A restore was cut off in the middle, by a power cut or by being stopped outright. {outcome}'
    with open(app / 'logs' / 'restore.log', 'a') as f:
        f.write(f'{time.strftime("%F %T %z")} restore: {message}\n')
    if kept:
        # With what went wrong: cut off again before the panel is told, the next one says it too.
        plan.update(phase='accepted', failed=checked)
        _write(app, plan)
    _tell(app, 'succeeded' if kept and not failed else 'failed', message, plan['safe'] if kept else '')
    shutil.rmtree(plan['work'], ignore_errors=True)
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


def _take(fd, wait, kind=fcntl.LOCK_EX):
    until = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, kind | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= until:
                return False
            time.sleep(0.1)


def _lock(app, name, wait):
    """The open file holding logs/<name> alone, or None if it stayed taken. With `wait` 0, the open
    file either way, not holding it yet when somebody else does."""
    fd = os.open(Path(app) / 'logs' / name, os.O_RDONLY | os.O_CREAT, 0o664)
    if _take(fd, wait) or wait == 0 and name == 'maintenance.lock':
        return fd
    os.close(fd)
    return None


_SHARES = {}        # this process's share of each install's logs/maintenance.lock, held while it lives


def _let_go(app):
    fd = _SHARES.pop(str(Path(app).resolve()), None)
    if fd is not None:
        os.close(fd)


def recover_if_needed(app, locked=False, patience=120):
    """Nothing to do, almost always. Otherwise: with no restore running, put it right; with one
    running, wait out the moment in which its data is mixed. `locked`: the caller has the
    operation lock already. This process's own share is let go meanwhile: holding it while waiting
    would keep whoever puts it right from ever having the lock alone."""
    _let_go(app)
    until = time.monotonic() + patience
    while True:
        plan = read(app)
        if plan is None or _attended(plan):
            return None
        operation = None if locked else _lock(app, 'operation.lock', 0)
        if locked or operation is not None:
            # Again, now that no restore can be writing it: what it says decides the lock.
            plan = read(app)
            if plan is None:
                if operation is not None:
                    os.close(operation)
                return None
            if plan['phase'] in ('swapped', 'accepted'):
                jobs = None                      # whole: MB may be running on it, with its share
            else:
                # Jobs that were already waiting when it was cut off are let go at the same moment.
                jobs = _lock(app, 'maintenance.lock', patience)
                if jobs is None:
                    raise SwapError('a background job did not finish')
            try:
                return recover(app, jobs)
            finally:
                if jobs is not None:
                    os.close(jobs)
                if operation is not None:
                    os.close(operation)
        if time.monotonic() >= until:
            raise SwapError('a restore has been replacing the data for too long')
        time.sleep(0.1)


def held_share(app, patience=1800):
    """Take this process's share, and keep it: a restore swaps only when it has the lock alone. Then
    look for an unfinished one, with the share held so that none can begin meanwhile."""
    logs, key = Path(app) / 'logs', str(Path(app).resolve())
    if not logs.is_dir():
        return                                   # a checkout that was never installed: nothing to restore
    while True:
        if key not in _SHARES:
            fd = os.open(logs / 'maintenance.lock', os.O_RDONLY | os.O_CREAT, 0o664)
            if not _take(fd, patience, fcntl.LOCK_SH):
                os.close(fd)
                raise SwapError('a restore has had the data to itself for too long')
            _SHARES[key] = fd
        plan = read(app)                         # once: a restore finishing can remove it meanwhile
        if plan is None or _attended(plan):
            return
        recover_if_needed(app)


def before_anything_opens_the_database(app):
    """For settings.py. Refuses to go on with a mix of two databases' worth of files."""
    try:
        held_share(app)
    except Exception as exc:
        plan = read(app) or {}
        where = (f" What was live is in {plan.get('safe')}, and what was being restored in {plan.get('work')}. "
                 'Nothing in either has been deleted.') if plan else ''
        raise SystemExit(f"Murphy's Bench is not starting: a restore was cut off in the middle and could not be "
                         f'put right ({exc}).{where}') from exc


def main(args):
    app = Path(__file__).resolve().parent.parent
    try:
        if args[0] == 'begin':
            begin(app, *args[1:4], was_up=args[4] == '1', owner=os.getppid())
        elif args[0] == 'sign-in':
            print(sign_in_page(app))
        elif args[0] == 'holds':
            return 0 if holds(app, int(args[1])) else 1
        elif args[0] == 'recover':
            message = recover_if_needed(app, locked='--locked' in args)
            if message:
                print(message)
        elif args[0] == 'accept':
            accept(app, ' '.join(args[1:]))
        else:
            {'swap': swap, 'undo': undo, 'end': end}[args[0]](app)
    except (SwapError, OSError) as exc:
        print(f'restore: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
