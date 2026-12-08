"""The restore, and an update's undo: the live data is replaced with a backup's. The plan behind it is
section 0 of mb-docs/plans/backup-and-restore.md (Mike, Dec 7); the numbers below are its steps.

    python -m core.restore run ARCHIVE [--with-env|--keep-env] [--accept-unreadable] [--as NAME]
    python -m core.restore sign-in                what the sign-in page answers

     1  one at a time (the operation lock)        nothing changed
     2  unpack the backup beside the live data    nothing changed (a leftover folder is cleared next time)
        ───────────── the live data is untouched above this line ─────────────
     3  write the marker, logs/restore-in-progress
     4  stop MB, wait for its background jobs (the maintenance lock)
     5  replace the live data with the backup's
     6  remove the marker, start MB, check the sign-in page, say the result

The live data is not kept: a shop restores because it no longer trusts it. Cut off at 3, 4 or 5, the
marker stays, and MB and its jobs refuse to start while it is there (core/restore_swap.py). Running
the same restore again goes through every step from 1 and finishes the job. Nothing is undone
automatically.

Standard library only, and no Django: it replaces the database Django would open.
"""
import datetime
import errno
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
SIDES = ('db.sqlite3-wal', 'db.sqlite3-shm', 'db.sqlite3-journal')
NEEDED = ('db.sqlite3', 'protected', 'media')
# What a restore replaces. The database's side files go first: SQLite would replay them over the
# restored database. .env only when one was prepared (--with-env); the backup schedule's files always:
# none prepared means the restored settings have none.
REPLACED = (*SIDES, *NEEDED, '.env', 'backup-config.env', '.rclone.conf')
SYSTEMCTL = '/usr/bin/systemctl' if os.path.exists('/usr/bin/systemctl') else '/bin/systemctl'


class RestoreError(Exception):
    pass


class Interrupted(BaseException):
    """Told to stop (Ctrl-C, systemctl stop)."""


def marker_path(app):
    return Path(app) / 'logs' / 'restore-in-progress'


def interrupted(app):
    """The command that finishes an interrupted restore, or None when there is none."""
    try:
        return marker_path(app).read_text().strip() or 'scripts/restore.sh <the same backup>'
    except FileNotFoundError:
        return None


def log(message):
    print(f'{time.strftime("%F %T %z")} restore: {message}', flush=True)


_DISK_FULL = False      # set only by a test cut, to play a full disk from that step on


def _sync_folder(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_file(path, text):
    """On disk, whole, before this returns; or not at all, and an OSError."""
    if _DISK_FULL:
        raise OSError(errno.ENOSPC, 'No space left on device')
    path = Path(path)
    new = path.with_name(f'{path.name}.{os.getpid()}')
    try:
        with open(new, 'w') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(new, path)
    except Exception:
        try:
            os.unlink(new)
        except OSError:
            pass
        raise
    _sync_folder(path.parent)


def _tell(app, state, message, note=''):
    """For the Restore panel. Not in an update's undo: the Update panel is told by update.sh."""
    _write_file(Path(app) / 'logs' / 'restore-status.json', json.dumps({
        'state': state, 'message': message, 'kept': '', 'note': note,
        'at': datetime.datetime.now(datetime.timezone.utc).isoformat()}))


# ── MB, the service ───────────────────────────────────────────────────────────

def _service(verb):
    """Needs root, by the rule scripts/install.sh writes. Asked without a password unless a person
    is at the keyboard."""
    sudo = ['sudo'] if sys.stdin.isatty() else ['sudo', '-n']
    try:
        return subprocess.run([*sudo, SYSTEMCTL, verb, 'murphys-bench'], capture_output=True,
                              timeout=120).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _was_running():
    """Whether MB is running, before a restore stops it. When systemd cannot say, it is taken as running:
    started again after a refusal is better than left down by mistake (CodeRabbit on #128)."""
    try:
        return subprocess.run(['systemctl', 'is-active', '--quiet', 'murphys-bench'], timeout=20).returncode != 3
    except (OSError, subprocess.TimeoutExpired):
        return True


def _start_mb():
    """systemd turns down a sixth start within 10 seconds, whoever asked for them, so ask twice."""
    if _service('start'):
        return True
    pause = float(os.environ.get('RESTORE_PAUSE', 11))
    log(f'it did not start; trying once more in {pause:g} seconds')
    time.sleep(pause)
    return _service('start')


def sign_in_page(app):
    """The sign-in page as the running app serves it: '200', or whatever came back instead. Through
    the web server first. With HTTPS forced that answers a redirect before any page is made, and a server
    may have no web server in front at all; only then straight to the app, as the HTTPS proxy in front
    of it would ask."""
    def ask(*args):
        try:
            got = subprocess.run(['curl', '-s', '-o', '/dev/null', '-w', '%{http_code}', '--max-time', '10', *args],
                                 capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            return '000'
        code = got.stdout.strip()[-3:] or '000'
        # A page cut off on its way is not a page that loads, and not "no answer" either (CodeRabbit on #128).
        return f'{code}, cut off' if got.returncode != 0 and code != '000' else code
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
    if code == '200' or not (code.startswith('3') or code == '000'):
        # Only a redirect (HTTPS forced) or no web server at all is a reason to ask the app directly. A web
        # server that answers 502 or 503 is what people get, whatever the app says (CodeRabbit on #128).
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
    """One check, given the time MB takes to come up."""
    code = '000'
    for _ in range(int(os.environ.get('RESTORE_TRIES', 30))):
        code = sign_in_page(app)
        if code == '200':
            break
        time.sleep(1)
    return code


# ── Locks ─────────────────────────────────────────────────────────────────────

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


def _open_lock(app, name):
    return os.open(Path(app) / 'logs' / name, os.O_RDONLY | os.O_CREAT, 0o664)


def holds(app, fd):
    """Whether that open file, handed down by whoever started this, is this install's operation
    lock, held. Locking it again succeeds only through the open file that holds it."""
    try:
        ours, theirs = os.stat(Path(app) / 'logs' / 'operation.lock'), os.fstat(fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return (ours.st_dev, ours.st_ino) == (theirs.st_dev, theirs.st_ino)


def _holders(app):
    """Other programs with the database open (a database browser, say). Linux only."""
    found = set()
    for fd in Path('/proc').glob('[0-9]*/fd/*'):
        try:
            if os.readlink(fd).startswith(f'{Path(app) / "db.sqlite3"}') and fd.parts[2] != str(os.getpid()):
                found.add(fd.parts[2])
        except OSError:
            continue
    return sorted(found, key=int)


# ── A test cut ────────────────────────────────────────────────────────────────

STEPS = ('1', '2', '3', '4', '5', '6')
_REACHED = set()


def _reached(step):
    """For the tests and the test server only: MB_RESTORE_TEST_CUT=STEP:HOW cuts this run off when it
    reaches that step. kill (or power): gone at once. disk: every write from here on fails. share: a
    program takes a share of the maintenance lock and keeps it. pause: waits, for the power to be cut,
    or goes on once logs/test-paused is removed. Step 5 is reached halfway through the replacing: the
    database is the backup's, the attachments are still the old ones.
    MB_RESTORE_TEST_STEPS=FILE lists the steps a run reaches, so that the tests cut every one."""
    if step in _REACHED:
        return
    _REACHED.add(step)
    if os.environ.get('MB_RESTORE_TEST_STEPS'):
        with open(os.environ['MB_RESTORE_TEST_STEPS'], 'a') as f:
            f.write(f'{step}\n')
    at, _, how = os.environ.get('MB_RESTORE_TEST_CUT', '').partition(':')
    if at != step:
        return
    if how in ('kill', 'power'):
        os.kill(os.getpid(), signal.SIGKILL)
    elif how == 'disk':
        global _DISK_FULL
        _DISK_FULL = True
    elif how == 'share':
        ready = APP / 'logs' / 'test-share.ready'
        ready.unlink(missing_ok=True)
        holder = subprocess.Popen([sys.executable, '-c', (
            'import fcntl, os, sys, time; fd = os.open(sys.argv[1], os.O_RDONLY | os.O_CREAT); '
            'fcntl.flock(fd, fcntl.LOCK_SH); open(sys.argv[2], "w").close(); time.sleep(600)'),
            str(APP / 'logs' / 'maintenance.lock'), str(ready)], start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (APP / 'logs' / 'test-share.pid').write_text(str(holder.pid))
        until = time.monotonic() + 2
        while not ready.exists() and time.monotonic() < until:
            time.sleep(0.05)
    elif how == 'pause':
        paused, until = APP / 'logs' / 'test-paused', time.monotonic() + 3600
        paused.write_text(step)
        while paused.exists() and time.monotonic() < until:         # removed: it goes on
            time.sleep(0.2)


# ── Steps 1 and 2 ─────────────────────────────────────────────────────────────

class _Refused(Exception):
    """Before anything live has changed."""


def _parse(argv):
    opts = {'archive': '', 'with_env': 'auto', 'accept_unreadable': False, 'name': ''}
    args = list(argv)
    while args:
        arg = args.pop(0)
        if arg == '--with-env':
            opts['with_env'] = '1'
        elif arg == '--keep-env':
            opts['with_env'] = '0'
        elif arg == '--accept-unreadable':
            opts['accept_unreadable'] = True
        elif arg == '--as' and args:
            opts['name'] = args.pop(0)
        elif not arg.startswith('-') and not opts['archive']:
            opts['archive'] = arg
        else:
            raise _Refused(f'unknown option: {arg}')
    if not opts['archive']:
        raise _Refused('usage: scripts/restore.sh <backup.tar.gz> [--with-env|--keep-env] [--accept-unreadable]')
    return opts


def _say_failed(why, outcome=''):
    print(f'RESTORE FAILED: {why}{" " + outcome if outcome else ""}', file=sys.stderr, flush=True)


def _operation_lock(app):
    """Step 1. One restore, update or install at a time. update.sh (undoing itself) and run_restore.sh
    (the button) hold the lock already and hand over their own open file. Only that very file will do:
    it has to be this install's lock, and locking it again has to succeed."""
    by = os.environ.get('MB_OPERATION_BY') or 'restore'
    if os.environ.get('MB_OPERATION_FD') == '7' and holds(app, 7):
        log(f'going on under the lock of the {by} that started this')
        return by == 'update'
    fd = _open_lock(app, 'operation.lock')
    if not _take(fd, 0):
        raise _Refused('An update, an install or another restore is running. Try again when it has finished.')
    return False


def _prepare(app, opts, work):
    """Step 2, in a folder of this run's own on the app's own disk, while MB runs: unpack, check,
    bring up to this version (scripts/restore_prepare.py). Nothing live is touched."""
    new = work / 'new'
    new.mkdir()
    archive = opts['archive']
    log(f'unpacking {archive}')
    listed = subprocess.run(['tar', '-tzf', archive], capture_output=True, text=True)
    if listed.returncode != 0:
        raise _Refused('The backup file is damaged or incomplete.')
    database = next((n for n in listed.stdout.split('\n') if re.fullmatch(r'db-\d+-\d+\.sqlite3', n)), '')
    if not database:
        raise _Refused('There is no database in this backup file.')
    if subprocess.run(['tar', '-xzf', archive, '-C', str(new)]).returncode != 0:
        raise _Refused('The backup could not be unpacked. Is the disk full?')
    os.rename(new / database, new / 'db.sqlite3')
    # .env: automatic unless the caller forced it either way. Rebuilding on a fresh box has no live
    # .env, so the bundled one is the only key that can open what was just restored. Rolling back on
    # the same box is the opposite: the live .env is current, and an old one would replace working
    # secrets. So "automatic" means the bundled .env only when there is nothing to lose.
    with_env = opts['with_env']
    if with_env == 'auto':
        with_env = '1' if not (app / '.env').is_file() and (new / '.env').is_file() else '0'
        if with_env == '1':
            log('no live .env on this box; using the one bundled in the archive (fresh-box restore)')
    if with_env == '1' and not (new / '.env').is_file():
        raise _Refused('--with-env was given, but there is no .env in this backup.')
    log('checking the backup and bringing it up to this version...')
    # The restore's own preparation may start while an interrupted restore's marker is there: it is
    # what finishes it (core/restore_swap.py lets it through).
    ready = subprocess.run([str(app / 'venv' / 'bin' / 'python'), str(app / 'scripts' / 'restore_prepare.py'), str(work),
                            with_env, '1' if opts['accept_unreadable'] else '0'], cwd=app,
                           env={**os.environ, 'MB_RESTORE_PREPARING': '1'})
    if ready.returncode != 0:
        try:
            why = (work / 'why').read_text()
        except OSError:
            why = 'This backup could not be brought up to the installed version (see the log).'
        raise _Refused(why)
    log('the backup is ready')
    for name in NEEDED:
        if not (new / name).exists():
            raise _Refused(f'{name} is missing from what was prepared.')
    try:
        notes = [n for n in (work / 'notes').read_text().split('\n') if n]
    except OSError:
        notes = []
    return with_env == '1', notes


def _not_in_the_way(app, archive):
    """A backup kept inside what a restore replaces or clears would go with it, and the command that finishes
    an interrupted restore would name a file that is gone (outside review of #128)."""
    folders = [app / name for name in REPLACED] + list(app.glob('.restore-*'))
    for folder in folders:
        if folder.resolve() in archive.parents:
            raise _Refused(f'The backup is inside {folder}, which a restore replaces. Move it into '
                           f'{app / "backups"} and restore it from there.')


def _again(opts, with_env):
    """Step 3: the marker says how to finish the job, with the same backup and the same choices."""
    args = [str(APP / 'scripts' / 'restore.sh'), opts['archive'], '--with-env' if with_env else '--keep-env']
    if opts['accept_unreadable']:
        args.append('--accept-unreadable')
    return shlex.join(args)


# ── Steps 4 and 5 ─────────────────────────────────────────────────────────────

def _stop_and_wait(app):
    """Step 4. MB stopped, then the maintenance lock to this run alone: none of MB's background jobs is
    running, and none can start. Then nothing else may have the database open (a database browser): it
    would go on using the old one by that name, and closing it can delete the new one's -wal file."""
    log('stopping murphys-bench...')
    if not _service('stop'):
        raise RestoreError("Murphy's Bench could not be stopped.")
    fd = _open_lock(app, 'maintenance.lock')
    try:
        if not _take(fd, 0):
            log('waiting for a background job to finish...')
            if not _take(fd, float(os.environ.get('RESTORE_JOB_WAIT', 300))):
                raise RestoreError('A backup or another background job is still running after 5 minutes.')
        holders = []
        for _ in range(6):
            holders = _holders(app)
            if not holders:
                return fd
            time.sleep(1)
        raise RestoreError(f'Another program has the database open (process {" ".join(holders)}). Close it.')
    except BaseException:
        # Let go, whatever ended it (told to stop included), before MB is started again (CodeRabbit on #128).
        os.close(fd)
        raise


def _replace(app, work):
    """Step 5. Each name: what is live goes into this run's folder (cleared at the end, or by the next
    run), and the backup's takes its place. Safe to run again from scratch: every run unpacks its own."""
    new, old = work / 'new', work / 'old'
    old.mkdir(exist_ok=True)
    for name in REPLACED:
        if name == '.env' and not os.path.lexists(new / name):
            continue
        if os.path.lexists(app / name):
            os.rename(app / name, old / name)
        if os.path.lexists(new / name):
            os.rename(new / name, app / name)
        if name == 'db.sqlite3':
            _sync_folder(app)
            _reached('5')
    _sync_folder(app)


# ── The restore ───────────────────────────────────────────────────────────────

def run(argv):
    app = APP
    for name in ('logs', 'backups'):
        (app / name).mkdir(exist_ok=True)

    def stop(signum, frame):
        raise Interrupted()
    work, marked, stopping, replacing, from_update, jobs, again, before = None, False, False, False, False, None, '', None
    try:
        opts = _parse(argv)
        if not Path(opts['archive']).is_file():
            raise _Refused(f'no such tarball: {opts["archive"]}')
        opts['archive'] = str(Path(opts['archive']).resolve())
        _not_in_the_way(app, Path(opts['archive']))
        from_update = _operation_lock(app)
    except _Refused as exc:
        _say_failed(str(exc), 'Nothing was changed.')
        return 1
    tell = (lambda *a: None) if from_update else (lambda *a: _tell(app, *a))
    name = opts['name'] or Path(opts['archive']).name
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, stop)
    try:
        # Read under the lock: an interrupted restore's marker, from before this run. Its data may be half of
        # each, so whatever happens to this run, the marker stays until one finishes (CodeRabbit on #128).
        before = interrupted(app)
        _reached('1')
        # 2. Holding the lock, any other such folder is from a run that was cut off.
        for left in app.glob('.restore-*'):
            shutil.rmtree(left, ignore_errors=True)
        work = Path(tempfile.mkdtemp(prefix='.restore-', dir=app))
        with_env, notes = _prepare(app, opts, work)
        _reached('2')
        if os.environ.get('RESTORE_YES') != '1':
            print(f'\nThis will REPLACE the live database, protected/ and media/ in {app}')
            if with_env:
                print('and .env, with the bundled copy,')
            print(f'with the contents of: {opts["archive"]}')
            print('What is live now is NOT kept.')
            try:
                answer = input('Type RESTORE to proceed: ')
            except EOFError:
                answer = ''
            if answer != 'RESTORE':
                raise _Refused('Cancelled.')
        # What was unpacked, on the disk before anything live is replaced with it: a power cut after a
        # rename and before the contents reach the disk leaves empty files.
        os.sync()
        # 3. From here, MB does not start until a restore has finished.
        marked, again = True, _again(opts, with_env)
        _write_file(marker_path(app), again + '\n')
        _reached('3')
        # 4 and 5.
        stopping = _was_running()        # MB that was down before is left down if nothing is replaced
        jobs = _stop_and_wait(app)
        _reached('4')
        replacing = True
        _replace(app, work)
        os.sync()
    except BaseException as exc:
        if jobs is not None:
            os.close(jobs)
        if isinstance(exc, _Refused):
            why = str(exc)
        elif isinstance(exc, Interrupted):
            why = 'It was told to stop.'
        elif isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            why = 'The disk is full.'
        elif isinstance(exc, (RestoreError, OSError)):
            why = str(exc) if isinstance(exc, RestoreError) else f'{exc.strerror or exc}.'
        else:
            raise
        outcome = 'Nothing was changed.'
        if replacing or before:
            outcome = (f"Murphy's Bench will not start until it is run again: {again or before}" if replacing else
                       "An earlier restore was interrupted, so Murphy's Bench cannot start again until a restore "
                       f'finishes: {before}')
            if work is not None and not replacing:
                shutil.rmtree(work, ignore_errors=True)
        else:
            # Refused before anything live was replaced (a background job still running, say): MB goes on
            # with the data it had. A cut here (power, killed) leaves the marker, and running it again
            # finishes the job.
            if work is not None:
                shutil.rmtree(work, ignore_errors=True)
            if marked:
                try:
                    marker_path(app).unlink(missing_ok=True)
                    _sync_folder(marker_path(app).parent)
                except OSError as gone:
                    outcome = (f'Nothing was changed, but the marker {marker_path(app)} could not be removed '
                               f"({gone.strerror}), so Murphy's Bench will not start until it is.")
            if stopping and not _start_mb():
                outcome += f" Murphy's Bench could not be started again: run sudo {SYSTEMCTL} start murphys-bench."
        _say_failed(why, outcome)
        try:
            tell('failed', f'{why} {outcome}')
        except OSError:
            pass
        return 1
    # 6. The data is the backup's.
    os.close(jobs)
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, signal.SIG_IGN)
    shutil.rmtree(work, ignore_errors=True)
    # Said before the marker goes: cut off from here, the data is restored and starting MB is all that is
    # left, and the panel says so (plan section 0, step 6; CodeRabbit on #128).
    try:
        tell('failed', f"The data is restored from {name}, but Murphy's Bench may not have been started: "
                       f'run sudo {SYSTEMCTL} start murphys-bench. If it says a restore was interrupted, run {again}')
    except OSError:
        pass
    try:
        marker_path(app).unlink(missing_ok=True)
        _sync_folder(marker_path(app).parent)
    except OSError as exc:
        why = (f'The data is restored from {name}, but the marker {marker_path(app)} could not be removed '
               f"({exc.strerror or exc}), so Murphy's Bench will not start. Remove it, then start Murphy's Bench.")
        _say_failed(why)
        try:
            tell('failed', why)
        except OSError:
            pass
        return 1
    _reached('6')
    # A copy the Restore button downloaded, kept only so that an interrupted restore could be run again
    # (scripts/run_restore.sh): no longer needed (outside review of #128).
    archive = Path(opts['archive'])
    if archive.parent == app / 'backups' and archive.name.startswith('.download-'):
        try:
            archive.unlink(missing_ok=True)
        except OSError as exc:              # never in the way of starting MB (CodeRabbit CLI)
            log(f'the downloaded copy {archive} could not be removed ({exc.strerror or exc}); delete it by hand')
    log('starting murphys-bench...')
    code = _wait_for_sign_in(app) if _start_mb() else None
    if code == '200':
        state, message = 'succeeded', f'restored from {name}'
    elif code is None:
        state, message = 'failed', (f"The data is restored from {name}, but Murphy's Bench could not be started: "
                                    f'run sudo {SYSTEMCTL} start murphys-bench.')
    else:
        state, message = 'failed', f'The data is restored from {name}, but the sign-in page does not load (HTTP {code}).'
    try:
        tell(state, message, ' '.join(notes))
    except OSError as exc:
        log(f'the Restore panel could not be told ({exc.strerror or exc})')
    try:
        with open(app / 'logs' / 'restore.log', 'a') as f:
            f.write(f'{time.strftime("%F %T %z")} restore: {message}\n')
    except OSError:
        pass
    for note in notes:
        print(f'RESTORE NOTE: {note}')
    if state != 'succeeded':
        _say_failed(message)
        return 1
    log('DONE.')
    print(f'  Restored from: {opts["archive"]}')
    return 0


def main(argv):
    if argv[:1] == ['run']:
        return run(argv[1:])
    if argv[:1] == ['sign-in']:
        print(sign_in_page(APP))
        return 0
    print(__doc__.split('\n\n')[1], file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
