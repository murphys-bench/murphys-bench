"""The whole restore, and an update's undo, as one program that writes each step down before it
takes it. The plan behind it is mb-docs/plans/backup-and-restore.md; the numbers below are its steps.

    python -m core.restore run ARCHIVE [--with-env|--keep-env] [--accept-unreadable] [--as NAME]
    python -m core.restore finish [--locked]      put right an unfinished one, if there is one
    python -m core.restore sign-in                what the sign-in page answers

     1  take the one-at-a-time lock               nothing written yet
     2  unpack, check, bring up to date           nothing written: its own folder, MB still running
        ───────────── nothing live has changed above this line ─────────────
     3  about to stop MB                          the record: was MB running, which backup, where things go
     4  stop MB, wait until nothing of MB runs    "stopping"
     5  swap, one rename at a time                "swapping", and each rename before it is made
        (swapped)                                 "in place, not checked"
     6  start MB, ask for the sign-in page        "checking", written BEFORE MB starts
     7  decide                                    the decision and why: keep, or put back
     8  (put back only) stop MB, undo, start MB   "putting back", and each rename
     9  make sure MB runs, ask for its page,      the outcome
        then tell the Restore panel
    10  remove the record                         only now: MB running, the page asked, the panel told

The record, logs/restore-swap.json, is the only memory: nothing that matters lives in a variable.
Whoever finds it carries on from the step it names, with `finish`, which is the table in section 4
of the plan: this program itself after anything goes wrong, or the next part of MB to start
(core/restore_swap.py hands it over). A record is removed only once the panel has been told and, for
every ending where MB should run, MB runs and its page has been asked for (and loads, if the panel is
to say the restore worked); never because a write failed. MB that was down before a restore that
changed nothing is left down, and its page is not asked for. Found at "checking" with nothing decided, a restore is kept: people may
already have worked in it (Mike, Dec 5).

Standard library only, and no Django: it runs before settings are loaded, and it replaces the
database Django would open.
"""
import datetime
import errno
import fcntl
import json
import os
import re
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
NAMES = (*NEEDED, '.env', 'backup-config.env', '.rclone.conf')
# The numbered steps, for the tests that cut each one off.
STEPS = ('1', '2', '3', '4', '5', 'in-place', '6', '7', '8', '9', '10')     # in-place: between 5 and 6
SYSTEMCTL = '/usr/bin/systemctl' if os.path.exists('/usr/bin/systemctl') else '/bin/systemctl'
CUT_OFF = 'A restore was cut off in the middle, by a power cut or by being stopped outright.'
UNDO_CUT_OFF = 'An update that was undoing itself was cut off in the middle, by a power cut or by being stopped outright.'
CHECK_CUT_OFF = ("The restore was cut off while Murphy's Bench was being checked with the restored data, so the "
                 'restored data was kept: someone may already have worked in it.')


class RestoreError(Exception):
    pass


class Interrupted(BaseException):
    """Told to stop (Ctrl-C, systemctl stop). Goes up past everything to `run`, which finishes from the record."""


# ── The record ────────────────────────────────────────────────────────────────

def record_path(app):
    return Path(app) / 'logs' / 'restore-swap.json'


def read(app):
    try:
        return json.loads(record_path(app).read_text())
    except FileNotFoundError:
        return None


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


def _write(app, rec):
    _write_file(record_path(app), json.dumps(rec))


def _remove_record(app):
    record_path(app).unlink(missing_ok=True)
    for left in record_path(app).parent.glob('restore-swap.json.*'):        # a write the power cut short
        left.unlink(missing_ok=True)
    _sync_folder(record_path(app).parent)


def _tell(app, state, message, kept='', note=''):
    """Step 9, for the Restore panel. Not while the Restore button is under way with a newer request
    (MB_RESTORE_PANEL_BUSY=1, set by run_restore.sh when it finishes an earlier one first): the panel is
    that request's, and an end shown even for a moment stops it watching (CodeRabbit on #128). The
    earlier one's end is in logs/restore.log, and printed."""
    if os.environ.get('MB_RESTORE_PANEL_BUSY') == '1':
        return
    _write_file(Path(app) / 'logs' / 'restore-status.json', json.dumps({
        'state': state, 'message': message, 'kept': kept, 'note': note,
        'at': datetime.datetime.now(datetime.timezone.utc).isoformat()}))


def _boot():
    try:
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError:
        return ''


def _started_at(pid):
    """When that process started, in clock ticks since boot (Linux), so that a process id used again
    by another process is not taken for the one that wrote the record."""
    try:
        return Path(f'/proc/{pid}/stat').read_text().rpartition(')')[2].split()[19]
    except (OSError, IndexError):
        return ''


def _owner():
    return [os.getpid(), _boot(), _started_at(os.getpid())]


def _owner_is_alive(rec):
    """Whether whoever wrote this record last is still at it."""
    pid, boot, *started = rec.get('owner') or (0, '')
    if not pid or boot != _boot() or (started and started[0] != _started_at(pid)):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def log(message):
    print(f'{time.strftime("%F %T %z")} restore: {message}', flush=True)


# ── What is on the disk ───────────────────────────────────────────────────────

def _there(path):
    return os.path.lexists(path)


def whole(app, rec):
    """Which data is in place, read from the disk and not from the step: 'live' (what was there before
    the restore), 'restored', or None when it is a mix of the two."""
    app, new, safe = Path(app), Path(rec['work']) / 'new', Path(rec['safe'])
    names = rec.get('names') or []
    cleared = not _there(rec['work'])            # step 10 clears it away just before the record goes
    back = all((not e['old'] or (not _there(safe / e['name']) and _there(app / e['name'])))
               and (not e['new'] or cleared or _there(new / e['name'])) for e in names)
    if back:
        return 'live'
    forward = all((not e['old'] or _there(safe / e['name'])) and (not e['new'] or not _there(new / e['name']))
                  for e in names) and all(_there(app / n) for n in NEEDED)
    return 'restored' if forward else None


def safe_to_run(app, rec):
    """Whether MB may open what is there. Not a mix; not data that is about to be taken back; and not,
    after an update that failed, its data under the code from before it."""
    if rec is None:
        return True
    try:
        data = whole(app, rec)
    except (KeyError, TypeError):
        return False
    if rec.get('kind') == 'update':
        return data == 'restored'
    if rec.get('step') == 'in-place':
        # Swapped, and not yet written down as being checked. Whatever opens it now could be worked in,
        # and a check after that would take its starting point too late: "checking" comes first (Mike, Dec 5).
        return False
    if rec.get('step') == 'swapping' or rec.get('renaming_back'):
        # Committed to going back: whatever was done on the restored data meanwhile would be taken
        # back with it, so MB may run only once it is back (CodeRabbit on #128).
        return data == 'live'
    return data is not None


def left_to_a_job(rec):
    """Whether what is left to do is not renames: checking the sign-in page, telling the panel, removing
    the record. MB itself, starting, does none of that (Mike, Dec 5: "Yes, simplify it"); it only puts
    the data back together, the way the record has committed to. The restore, or the next of MB's
    background jobs, does the rest. Except one word: found "in place, not checked", MB writes "checking"
    before it starts, so that the restore is kept (Mike, Dec 5, decision 5)."""
    step = rec.get('step')
    return (step in ('checking', 'telling') or (step == 'decided' and rec.get('decision') == 'keep')
            or (step in ('about-to-stop', 'stopping') and rec.get('kind') == 'restore'))


def attended(app, rec):
    """Somebody alive is seeing to it, and what is there is whole: nothing to wait for. A swap needs
    every share of the maintenance lock gone, so it waits for whoever goes on."""
    return _owner_is_alive(rec) and safe_to_run(app, rec)


def _contents(app):
    """What the database holds, as one fingerprint: every row of every table. Read through SQLite, so it
    is the same whether the last work is still in the -wal file or has been folded into the main file,
    which happens when MB stops, with or without anyone having done anything. None if it cannot be read."""
    import hashlib
    import sqlite3
    try:
        con = sqlite3.connect(f'{(Path(app) / "db.sqlite3").resolve().as_uri()}?mode=ro', uri=True)
    except sqlite3.Error:
        return None
    try:
        digest = hashlib.sha256()
        for (table,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"):
            digest.update(f'\0{table}\0'.encode())
            for row in con.execute(f'SELECT * FROM "{table.replace(chr(34), chr(34) * 2)}"'):
                digest.update(repr(row).encode())
        return digest.hexdigest()
    except sqlite3.Error:
        return None
    finally:
        con.close()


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


def _invocation():
    """Which run of the service is up now: systemd gives every start its own id, so a restart, asked for
    or not, shows. Read together with whether it is active, in one answer, so that an id kept through a
    restart delay does not pass for a running MB. Empty when it is not active or systemd cannot say
    (CodeRabbit on #128)."""
    try:
        out = subprocess.run(['systemctl', 'show', '-p', 'ActiveState', '-p', 'InvocationID', 'murphys-bench'],
                             capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return ''
    found = dict(line.partition('=')[::2] for line in out.stdout.splitlines())
    return found.get('InvocationID', '').strip() if out.returncode == 0 and found.get('ActiveState') == 'active' else ''


def _is_active():
    try:
        return subprocess.run(['systemctl', 'is-active', '--quiet', 'murphys-bench'], timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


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

_REACHED = set()


def _reached(step):
    """For the tests and the test server only: MB_RESTORE_TEST_CUT=STEP:HOW cuts this run off when it
    reaches that step. kill (or power): gone at once. disk: every write from here on fails. share: a program
    takes a share of the maintenance lock and keeps it. pause: waits, for the power to be cut, or
    goes on once logs/test-paused is removed.
    MB_RESTORE_TEST_STEPS=FILE lists the steps a run reaches, so that the tests cut every one."""
    if step in _REACHED:
        return
    _REACHED.add(step)
    if os.environ.get('MB_RESTORE_TEST_STEPS'):
        with open(os.environ['MB_RESTORE_TEST_STEPS'], 'a') as f:
            f.write(f'{step}\n')
    cut = os.environ.get('MB_RESTORE_TEST_CUT', '')
    at, _, how = cut.partition(':')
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


# ── Steps 5 and 8: the renames ────────────────────────────────────────────────

def _rename(source, target):
    if _there(target):
        raise RestoreError(f'{target} is in the way')
    os.rename(source, target)
    _sync_folder(Path(source).parent)
    _sync_folder(Path(target).parent)


def _whole_database(path):
    """Whether that is an SQLite database whose pages all read back, with MB's tables in it."""
    import sqlite3
    try:
        con = sqlite3.connect(f'{Path(path).resolve().as_uri()}?mode=ro', uri=True)
        try:
            ok = con.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
            return ok and con.execute("SELECT count(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0] >= 50
        finally:
            con.close()
    except sqlite3.DatabaseError:
        return False


def _plan_names(app, rec):
    app, new, safe = Path(app), Path(rec['work']) / 'new', Path(rec['safe'])
    for name in NEEDED:
        if not _there(new / name):
            raise RestoreError(f'{name} is missing from what was prepared')
    if not _whole_database(new / 'db.sqlite3'):
        raise RestoreError(f'the database prepared in {rec["work"]} is damaged, so it was not put in place')
    names = [{'name': n, 'old': _there(app / n), 'new': n not in SIDES and _there(new / n)}
             for n in (*SIDES, *NAMES)
             # .env is replaced only when one was prepared. The schedule's files always are: none
             # prepared means the restored settings have none.
             if n != '.env' or _there(new / n)]
    for entry in names:
        if entry['old'] and _there(safe / entry['name']):
            raise RestoreError(f"{safe / entry['name']} is in the way")
    return names


def _forward(app, rec):
    """What is live goes to the safety folder, what was prepared takes its place. The database's side
    files go first: they hold work that is not in the main file yet, and SQLite would replay them over
    the restored one. Each rename is written down before it is made; safe to run again from wherever
    it stopped, because the disk says which ones were made."""
    app, new, safe = Path(app), Path(rec['work']) / 'new', Path(rec['safe'])
    for entry in rec['names']:
        name = entry['name']
        if entry['old'] and not _there(safe / name):
            _write(app, {**rec, 'renaming': f'{name} to the safety folder'})
            _rename(app / name, safe / name)
        if entry['new'] and _there(new / name):
            _write(app, {**rec, 'renaming': f'{name} into place'})
            _rename(new / name, app / name)
    for name in NEEDED:
        if not _there(app / name):
            raise RestoreError(f'{name} did not get into place')


def _back(app, rec):
    """Every rename that was made, taken back, database before its side files: the reverse of going
    live. Safe to run again from wherever it stopped."""
    app, new, safe = Path(app), Path(rec['work']) / 'new', Path(rec['safe'])
    if not _there(new / 'db.sqlite3') and rec.get('names'):
        # The restored database has been in place, so side files beside it are its own: what was live
        # took its side files with it first.
        for name in SIDES:
            (app / name).unlink(missing_ok=True)
        _sync_folder(app)
    for entry in sorted(rec.get('names') or [], key=lambda e: e['name'] in SIDES):
        name = entry['name']
        if entry['new'] and not _there(new / name) and _there(app / name):
            _write(app, {**rec, 'renaming': f'{name} back out'})
            _rename(app / name, new / name)
        if entry['old'] and _there(safe / name):
            _write(app, {**rec, 'renaming': f'{name} back in'})
            _rename(safe / name, app / name)
    for entry in rec.get('names') or []:
        if entry['old'] and not _there(app / entry['name']):
            raise RestoreError(f"{entry['name']} could not be found to put back")


def _drop_safe(safe):
    """The safety folder, once nothing that was live is in it."""
    (Path(safe) / '.env.copy').unlink(missing_ok=True)
    try:
        os.rmdir(safe)
    except OSError:
        pass


# ── The table: finishing from a record ────────────────────────────────────────

class _Finish:
    """Section 4 of the plan. `by` says who: 'restore' (this program, going on or after something went
    wrong), 'mb' (MB itself starting: it is not running yet, so it never needs stopping, and cannot ask
    itself for its own page), or 'job' (any other part of MB, or update.sh and install.sh)."""

    def __init__(self, app, rec, by, why=''):
        self.app, self.rec, self.by, self.why, self.jobs = Path(app), rec, by, why, None
        self.started = False                     # by this one: MB, once asked to start, is up; None: not to be

    # Steps written down -------------------------------------------------------------------------
    def write(self, **changes):
        self.rec = {k: v for k, v in {**self.rec, **changes}.items() if k != 'renaming'}
        _write(self.app, self.rec)

    def go(self):
        try:
            return self._go()
        except (RestoreError, OSError):
            # Written down as far as it got, and left for the next start. What is there may still be
            # whole: MB is started on it if it should be running, so that it can say what is wrong (a
            # full disk, say).
            self.let_go_of_jobs()
            rec = read(self.app)
            if (rec is not None and self.by != 'mb' and self.mb_should_run(rec) and safe_to_run(self.app, rec)
                    and self.started is False):
                _start_mb()
            raise
        finally:
            self.let_go_of_jobs()

    def mb_should_run(self, rec):
        return rec['step'] not in ('about-to-stop', 'stopping') or rec.get('running_before') or rec['kind'] == 'update'

    def _go(self):
        if self.by != 'restore':
            self.write(owner=_owner())        # it is this one's to finish now
        while True:
            step, kind = self.rec['step'], self.rec['kind']
            if self.by == 'mb' and left_to_a_job(self.rec):
                return self.leave_to_the_next_job()
            if step in ('about-to-stop', 'stopping'):
                if kind == 'update':
                    # The failed update's data is live under the old code. On to the data from before it.
                    self.stop_mb()
                    self.alone()
                    Path(self.rec['safe']).mkdir(parents=True, exist_ok=True)
                    self.swap()
                    continue
                self.telling(False, 'Nothing was changed.', start=self.rec.get('running_before', True))
            elif step == 'swapping':
                # Done already, it goes straight on: nothing to wait for. Not done, MB is stopped first, and
                # only then is it waited for: a running MB would hold its share for good (decision 6).
                if self.data() != ('restored' if kind == 'update' else 'live'):
                    self.renames_ahead()
                    _forward(self.app, self.rec) if kind == 'update' else _back(self.app, self.rec)
                else:
                    self.renames_on_disk()
                if kind == 'update':
                    self.decide('keep', '')
                else:
                    self.telling(False, 'Your data was put back as it was.', undone=True)
            elif step == 'in-place':
                # Written down before MB starts on it: from here, people may work in it (decision 4). If
                # the write fails, even after the new record shows, MB is not started on it (CodeRabbit on #128).
                self.started = None
                self.write(step='checking')
                self.started = False
                if self.by == 'mb':
                    continue                     # MB itself checks nothing: the next job does
                self.let_go_of_jobs()
                _reached('6')
                self.started = _start_mb()
                self.check(_wait_for_sign_in(self.app) if self.started else '000')
            elif step == 'checking':
                # Cut off during the check, before it decided. Someone may already have worked in it, and a
                # check now would measure "work" from too late, so it stays. Never a new starting point.
                self.rec['cut_off_check'] = True
                self.decide('keep', CHECK_CUT_OFF)
            elif step == 'decided':
                if self.rec['decision'] == 'keep':
                    self.keep()
                else:
                    self.write(step='putting-back')
                    _reached('8')
            elif step == 'putting-back':
                self.put_back()
            elif step == 'telling':
                return self.tell()
            else:
                raise RestoreError(f'the record names a step this version does not know: {step}')

    def data(self):
        try:
            return whole(self.app, self.rec)
        except (KeyError, TypeError):
            return None

    def renames_ahead(self):
        """Renames still to make: MB stopped first (MB itself, starting, is not running yet), then the
        maintenance lock to this one alone."""
        if not self.jobs:
            self.stop_mb()
            self.started = False
            self.alone()

    def renames_on_disk(self):
        """Renames found made, by a run that may have stopped before it synced them: on the disk before
        the record can go (CodeRabbit on #128)."""
        for folder in (self.app, Path(self.rec['safe']), Path(self.rec['work']) / 'new'):
            if folder.is_dir():
                _sync_folder(folder)

    def leave_to_the_next_job(self):
        """MB itself has put the data back together; the next of its jobs does the rest. It is no longer
        this one's, so that the job does not wait for MB to end."""
        if self.rec.get('owner', [0])[0] == os.getpid():
            self.write(owner=[0, '', ''])
        return None

    # Step 4 and 8: nothing of MB running -------------------------------------------------------
    def stop_mb(self):
        if self.by == 'mb':
            return True
        log('stopping murphys-bench...')
        if not _service('stop'):
            raise RestoreError("Murphy's Bench could not be stopped.")
        return True

    def alone(self, wait=None):
        """The maintenance lock to this one alone: no part of MB is running, and none can start. Then
        nothing else may have the database open either (a database browser): it would go on using the
        old one by that name, and closing it can delete the new one's -wal file."""
        if self.jobs is None:
            fd = _open_lock(self.app, 'maintenance.lock')
            if not _take(fd, 0):
                log('waiting for a background job to finish...')
                if not _take(fd, float(os.environ.get('RESTORE_JOB_WAIT', 300)) if wait is None else wait):
                    os.close(fd)
                    raise _Busy('A backup or another background job is still running after 5 minutes. '
                                'Try again when it has finished.')
            self.jobs = fd
        holders = []
        for _ in range(6):
            holders = _holders(self.app)
            if not holders:
                return
            time.sleep(1)
        raise _Busy(f'Another program has the database open (process {" ".join(holders)}). Close it and restore again.')

    def let_go_of_jobs(self):
        if self.jobs is not None:
            os.close(self.jobs)
            self.jobs = None

    # Step 5 --------------------------------------------------------------------------------------
    def swap(self):
        names = _plan_names(self.app, self.rec)
        # Everything that was unpacked, on the disk and not just on its way there. A rename can reach
        # it before the contents of what it renames do, and the power going then leaves empty files.
        os.sync()
        self.write(step='swapping', names=names)
        _reached('5')
        _forward(self.app, self.rec)
        log(f'what was live is in {self.rec["safe"]}')
        if self.rec['kind'] == 'update':
            self.decide('keep', '')                        # an update undoing itself never goes back
        else:
            self.write(step='in-place')
            _reached('in-place')

    # Step 7 --------------------------------------------------------------------------------------
    def check(self, code):
        self.rec['checked'] = code
        if code == '200':
            log('the sign-in page loads')
            self.decide('keep', '')
        elif not self.rec.get('loaded_before'):
            # Nothing to go back to that worked, so it stays; but it is not said to have worked.
            self.decide('keep', f'the sign-in page does not load (HTTP {code}). It did not load before the '
                                'restore either, so something else is wrong')
        else:
            # What it holds now, as the check decides: only what is done after this counts as work. What
            # MB wrote while it was being checked (its own error ticket about the failed page) goes back
            # with it (Mike, Dec 5).
            self.rec['contents'] = _contents(self.app)
            self.decide('put-back', 'The service did not start with the restored data.' if not self.started else
                        f'The sign-in page did not load with the restored data (HTTP {code}).')

    def decide(self, decision, why):
        self.write(step='decided', decision=decision, why=why, checked=self.rec.get('checked', ''),
                   cut_off_check=self.rec.get('cut_off_check', False))
        _reached('7')

    def keep(self):
        """The decision is to keep it: written down already, and never taken again. Whether the panel may
        say it worked is settled at step 9, by what the page answers then."""
        why, kind = self.rec.get('why', ''), self.rec['kind']
        if kind == 'update':
            # Worked only if the page loads; if not, it says so and finishes (Mike, Dec 7).
            return self.telling(True, 'The data from before the update is back in place.', failed=False, page='either')
        if self.rec.get('cut_off_check'):
            return self.telling(True, why, failed=True, page='either')
        if not why:
            message = f'restored from {self.rec.get("name") or Path(self.rec.get("archive", "")).name}'
        elif why.startswith('the sign-in page does not load'):
            message = f'The backup is in place, but {why}.'
        else:
            message = why
        self.telling(True, message, failed=bool(why))

    def put_back(self):
        why = self.rec.get('why', '')
        if not self.rec.get('renaming_back'):
            if self.by != 'mb' and not _service('stop'):
                return self.decide('keep', f"{why[:-1]}, and Murphy's Bench could not be stopped to put your data "
                                           'back, so the restored data is live.')
            self.started = False
            try:
                self.alone()
            except _Busy as exc:
                because = ('a background job was still running, so your data could not be put back. The restored '
                           'data is live.' if 'background job' in str(exc) else
                           f'{str(exc)[:1].lower()}{str(exc)[1:-1]}, so your data could not be put back. The restored data is live.')
                return self.decide('keep', f'{why[:-1]}, and {because}')
            now, then = _contents(self.app), self.rec.get('contents')
            if now is None or then is None:
                # Without both, there is no telling whether anyone worked in it: it stays (CodeRabbit on #128).
                return self.decide('keep', f'{why[:-1]}, but whether the restored data was worked on could not be '
                                           'read, so it was kept.')
            if now != then:
                return self.decide('keep', f'{why[:-1]}, but the restored data was already being worked on, so it '
                                           'was kept.')
            self.write(renaming_back=True)
        if self.data() != 'live':
            self.renames_ahead()          # all back already: straight on, without waiting (decision 6)
            _back(self.app, self.rec)
        else:
            self.renames_on_disk()
        self.telling(False, f'{why} Your data was put back as it was.', undone=True)

    # Step 9 and 10 -------------------------------------------------------------------------------
    def telling(self, kept, message, failed=True, start=True, undone=False, page=''):
        """The outcome, written down. `page`: 'must' (it says the restore worked, so the page has to load
        before it is finished), 'either' (it worked if the page loads, and says it did not if not), or
        'say' (any other ending: what the page answers is said, and it finishes). Mike, Dec 7."""
        if not kept and self.by == 'restore' and self.why and message in ('Nothing was changed.',
                                                                         'Your data was put back as it was.'):
            message = f'{self.why} {message}'
        state = 'failed' if failed or not kept else 'succeeded'
        self.write(step='telling', kept=kept, state=state, message=message, start=start, undone=undone,
                   page=page or ('must' if state == 'succeeded' else 'say'))
        _reached('9')

    def mb_is_up(self):
        """Step 9: MB running, started again if it is not, and its page asked for; asked again after any
        restart, and running still once it has answered. What the page answered, or None when MB will
        not run. Nothing is believed that was not just looked at (decision 7)."""
        for _ in range(3):
            if not _is_active():
                log('starting murphys-bench...')
                if not _start_mb():
                    return None
            run = _invocation()
            code = _wait_for_sign_in(self.app)
            if run and _invocation() == run:
                return code
            log('it stopped or started again while its page was asked for; asking again')
        return None

    def not_finished(self, message, because):
        """Said, and the record kept: the next start, or job, finishes it."""
        message += f' {because} Until then, this restore is not finished.'
        if self.rec['kind'] == 'restore' or self.by != 'restore':
            try:
                _tell(self.app, 'failed', message, self.rec['safe'] if self.rec['kept'] else '',
                      ' '.join(self.rec.get('notes') or []))
            except OSError as exc:                     # a full disk: the reason below still goes up
                log(f'the Restore panel could not be told ({exc.strerror or exc})')
        raise RestoreError(because)

    def tell(self):
        rec, app = self.rec, self.app
        self.let_go_of_jobs()
        # A record written before the page rule (an older version, cut off) says only how it ended.
        message, state = rec['message'], rec['state']
        page = rec.get('page') or ('must' if state == 'succeeded' else 'say')
        if rec.get('start'):
            code = self.mb_is_up()
            if code is None:
                self.not_finished(message, "Murphy's Bench could not be started: run "
                                           f'sudo {SYSTEMCTL} start murphys-bench.')
            if code != '200' and page == 'must':
                self.not_finished(message, f'The sign-in page does not load (HTTP {code}); it is asked again '
                                           'within a few minutes.')
            if page == 'either':
                state = 'succeeded' if code == '200' else 'failed'
                if rec.get('cut_off_check') and code == '200':
                    message += ' The sign-in page loads.'
            # Unless it already says so, of the very data that stays (kept with the page known not to load).
            if code != '200' and not (rec['kept'] and f'(HTTP {code})' in message):
                message += f' The sign-in page does not load (HTTP {code}).'
        if rec['kept'] and state == 'failed' and 'What was live before' not in message:
            message = f'{message} What was live before is in {rec["safe"]}.'
        if self.by != 'restore':
            message = f'{UNDO_CUT_OFF if rec["kind"] == "update" else CUT_OFF} {message}'
        kept = rec['safe'] if rec['kept'] else ''
        if rec['kind'] == 'restore' or self.by != 'restore':
            _tell(app, state, message, kept, ' '.join(rec.get('notes') or []))
        with open(app / 'logs' / 'restore.log', 'a') as f:
            f.write(f'{time.strftime("%F %T %z")} restore: {message}\n')
        _reached('10')
        if rec['kept']:
            copy = Path(rec['safe']) / '.env.copy'
            if copy.exists() and not (Path(rec['safe']) / '.env').exists():
                copy.rename(Path(rec['safe']) / '.env')
        else:
            _drop_safe(rec['safe'])
        shutil.rmtree(rec['work'], ignore_errors=True)
        _remove_record(app)
        return state, message


class _Busy(RestoreError):
    """Something still has the data open, so it cannot be moved."""


def finish(app, rec, by, why=''):
    """Carry on from the step the record names, to the end. (state, message), or None when it is left
    for the next job (MB itself, starting, cannot ask for its own sign-in page)."""
    return _Finish(app, rec, by, why).go()


def in_the_service():
    """Whether this is MB itself starting, and not one of its jobs."""
    try:
        return 'murphys-bench.service' in Path('/proc/self/cgroup').read_text()
    except OSError:
        return False


def recover_if_needed(app, locked=False, patience=120):
    """Nothing to do, almost always. Otherwise: with no restore running, finish it; with one running,
    wait while what is there is not whole. `locked`: the caller has the operation lock already."""
    app, by = Path(app), 'mb' if in_the_service() else 'job'
    until = time.monotonic() + patience
    while True:
        rec = read(app)
        if rec is None or attended(app, rec):
            return None
        operation = None
        if not locked:
            operation = _open_lock(app, 'operation.lock')
            if not _take(operation, 0):
                os.close(operation)
                operation = None
        if locked or operation is not None:
            try:
                rec = read(app)                       # again, now that no restore can be writing it
                return None if rec is None else finish(app, rec, by)
            finally:
                if operation is not None:
                    os.close(operation)
        if time.monotonic() >= until:
            raise RestoreError('a restore has been replacing the data for too long')
        time.sleep(0.1)


# ── Steps 1 to 5: the restore itself ──────────────────────────────────────────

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
        return 7, by == 'update'
    fd = _open_lock(app, 'operation.lock')
    if not _take(fd, 0):
        raise _Refused('An update, an install or another restore is running. Try again when it has finished.')
    return fd, False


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
    ready = subprocess.run([str(app / 'venv' / 'bin' / 'python'), str(app / 'scripts' / 'restore_prepare.py'), str(work),
                            with_env, '1' if opts['accept_unreadable'] else '0'], cwd=app)
    if ready.returncode != 0:
        try:
            why = (work / 'why').read_text()
        except OSError:
            why = 'This backup could not be brought up to the installed version (see the log).'
        raise _Refused(why)
    log('the backup is ready')
    try:
        notes = [n for n in (work / 'notes').read_text().split('\n') if n]
    except OSError:
        notes = []
    return with_env == '1', notes, Path((work / 'safe_parent').read_text().strip())


def run(argv):
    app = APP
    for name in ('logs', 'backups'):
        (app / name).mkdir(exist_ok=True)
    told_to_stop = []

    def stop(signum, frame):
        told_to_stop.append(signum)
        raise Interrupted()
    try:
        opts = _parse(argv)
        if not Path(opts['archive']).is_file():
            raise _Refused(f'no such tarball: {opts["archive"]}')
        _op, from_update = _operation_lock(app)
    except _Refused as exc:
        _say_failed(str(exc), 'Nothing was changed.')
        return 1
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, stop)
    work = None
    try:
        # One that was cut off in the middle comes first: what is live may be a mix.
        found = read(app)
        if found is not None:
            try:
                finish(app, found, 'job')
            except (RestoreError, OSError) as exc:
                raise _Refused(f'An earlier restore was cut off in the middle and could not be put right ({exc}).') from exc
        _reached('1')
        # 2. Holding the lock, any other such folder is from a run that was killed outright.
        for left in app.glob('.restore-*'):
            shutil.rmtree(left, ignore_errors=True)
        work = Path(tempfile.mkdtemp(prefix='.restore-', dir=app))
        with_env, notes, safe_parent = _prepare(app, opts, work)
        _reached('2')
        if os.environ.get('RESTORE_YES') != '1':
            print(f'\nThis will REPLACE the live database, protected/ and media/ in {app}')
            if with_env:
                print('and .env, with the bundled copy,')
            print(f'with the contents of: {opts["archive"]}')
            print('(what is live now is moved to a pre-restore folder, so this is reversible)')
            try:
                answer = input('Type RESTORE to proceed: ')
            except EOFError:
                answer = ''
            if answer != 'RESTORE':
                raise _Refused('Cancelled.')
        # 3. Whether to go back if it does not come up: not when it did not load before (that may be
        # why it is being restored), and never in an update's undo, where what is live is what failed.
        loaded_before = not from_update and sign_in_page(app) == '200'
        running_before = loaded_before or _is_active()
        # This run's alone, whatever else was restored in the same second, and for its owner's eyes only.
        safe = Path(tempfile.mkdtemp(prefix=f'pre-restore-{time.strftime("%Y%m%d-%H%M%S%z")}-', dir=safe_parent))
        if not with_env and (app / '.env').is_file():
            shutil.copy2(app / '.env', safe / '.env.copy')
        rec = {'kind': 'update' if from_update else 'restore', 'step': 'about-to-stop',
               'archive': str(Path(opts['archive']).resolve()), 'name': opts['name'] or Path(opts['archive']).name,
               'work': str(work), 'safe': str(safe), 'running_before': running_before, 'loaded_before': loaded_before,
               'names': [], 'notes': notes, 'owner': _owner()}
        # What the record names, on the disk before the record is: after a power cut, recovery may swap
        # in what was prepared, and a copy still on its way to the disk comes back empty (found on the
        # test server, an update's undo cut off at step 4).
        os.sync()
        try:
            _write(app, rec)
        except OSError as exc:
            # The record may be there even so: the write can fail after it is in place (syncing its
            # folder). Nothing has moved yet and this run holds the lock, so it goes, and so does what
            # it names; if it cannot go, both stay for the next start, which finds nothing changed.
            try:
                _remove_record(app)
            except OSError:
                work = None
                raise _Refused(f'The restore could not be written down before it began ({exc.strerror}).') from exc
            _drop_safe(safe)
            raise _Refused(f'The restore could not be written down before it began ({exc.strerror}). Is the disk full?') from exc
    except (_Refused, Interrupted, OSError) as exc:
        why = {_Refused: str(exc), Interrupted: 'It was told to stop.'}.get(type(exc), f'It could not get ready ({exc}).')
        _say_failed(why, 'Nothing was changed.')
        if not from_update:
            try:
                _tell(app, 'failed', f'{why} Nothing was changed.')
            except OSError:
                pass
        try:
            recorded = read(app) is not None
        except (OSError, ValueError):
            recorded = True
        if work is not None and not recorded:
            # A record that got written although its write was cut off names this folder: it stays for the
            # next start, which finds nothing changed (CodeRabbit on #128).
            shutil.rmtree(work, ignore_errors=True)
        return 1
    _reached('3')
    why = ''
    step = _Finish(app, rec, 'restore')
    try:
        step.write(step='stopping')
        _reached('4')
        step.stop_mb()
        step.alone()
        step.swap()
    except Interrupted:
        why = 'It was told to stop.'
    except (RestoreError, OSError) as exc:
        why = str(exc) if isinstance(exc, RestoreError) else f'{exc.strerror or exc}.'
        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            why = 'The disk is full.'
        elif isinstance(exc, RestoreError) and not isinstance(exc, _Busy) and 'stopped' not in why:
            why = f'The restored data could not be put in place ({why}).'
    # From here it finishes from the record, as anyone who found it would. Not stopped by being told to.
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, signal.SIG_IGN)
    step.let_go_of_jobs()
    rec = read(app) or rec
    try:
        state, message = _Finish(app, rec, 'restore', why).go()
    except (RestoreError, OSError) as exc:
        full = isinstance(exc, OSError) and exc.errno == errno.ENOSPC
        try:
            known = (read(app) or {}).get('message', '')     # what it had come to, if it got that far
        except (OSError, ValueError):
            known = ''
        why = why or known
        detail = '' if str(exc) == why else f' ({exc})'
        _say_failed(why or 'It did not finish.', f"{'The disk is full, so it' if full else 'It'} could not be finished"
                    f"{detail}, and is left written down: the next start of Murphy's Bench, or one of its background "
                    'jobs, finishes it.')
        return 1
    if state == 'succeeded':
        log('DONE.')
        print(f'  Restored from: {opts["archive"]}')
        print(f'  What was live: {rec["safe"]}  (delete it once you have confirmed everything is good)')
    if Path(rec['safe']).is_dir() and any(Path(rec['safe']).iterdir()):
        print(f'RESTORE KEPT: {rec["safe"]}')
    for note in rec.get('notes') or []:
        print(f'RESTORE NOTE: {note}')
    if state != 'succeeded':
        _say_failed(message)
        return 1
    return 0


def main(argv):
    try:
        if argv[:1] == ['run']:
            return run(argv[1:])
        if argv[:1] == ['sign-in']:
            print(sign_in_page(APP))
            return 0
        if argv[:1] == ['finish']:
            rec = read(APP)
            if rec is None:
                return 0
            if '--locked' in argv:
                done = finish(APP, rec, 'job')
            else:
                done = recover_if_needed(APP)
            if done:
                print(done[1])
            return 0
    except (RestoreError, OSError) as exc:
        print(f'restore: {exc}', file=sys.stderr)
        return 1
    print(__doc__.split('\n\n')[1], file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
