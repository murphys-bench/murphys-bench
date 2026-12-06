"""Read/trigger helpers for the in-app restore.

Same shape as ``core.backup_ops`` and ``core.update_ops``: the web process may
NOT restore in-process. ``scripts/restore.sh`` stops and starts the service, and
a gunicorn worker cannot stop the server that is running it. So the view writes a
trigger file, a systemd ``.path`` unit notices it and launches a one-shot
(``scripts/run_restore.sh``) outside gunicorn's cgroup, and the page polls a
status file. No new sudo: the service stop/start is already in the passwordless
grant that ``update.sh`` uses, and the web process only writes a file.

``scripts/restore.sh`` stays the single source of restore logic — this module
never restores anything itself.

⚠ SECURITY: the trigger names an archive that a shell script then acts on, so the
name is validated HERE, at the boundary, and again in the wrapper. Only a bare
filename matching the backup naming pattern is ever accepted — no directories,
no traversal, no shell metacharacters. An admin who can reach this view can
already replace the database, but they must not be able to turn a filename into
an arbitrary path.
"""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import re
import secrets
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path

from . import backup_ops

# mb_backup.sh writes mb-backup-YYYYMMDD-HHMMSS-0800.tar.gz, the server's offset from UTC
# last (older versions left it out), and -incomplete before .tar.gz when the server had already
# lost a file the database lists; update.sh writes preupdate-<ts>.tar.gz. The restore's own safety
# copies live in a directory, not a tarball, so they are not offered here.
ARCHIVE_RE = re.compile(r'^(mb-backup|preupdate)-(\d{8}-\d{6})([+-]\d{4})?(-incomplete)?\.tar\.gz\Z')

SOURCES = ('local', 'onsite', 'offsite')


def _base_dir() -> Path:
    return backup_ops._base_dir()


def backups_dir() -> Path:
    return _base_dir() / 'backups'


def trigger_path() -> Path:
    return backup_ops._logs_dir() / 'restore-trigger'


def status_path() -> Path:
    return backup_ops._logs_dir() / 'restore-status.json'


def is_valid_archive_name(name: str) -> bool:
    """True only for a bare backup filename. Everything else is rejected."""
    return bool(name) and '/' not in name and ARCHIVE_RE.match(name) is not None


def taken_at(name: str):
    """When the backup was taken, read from its own filename.

    Deliberately parsed from the name rather than the file's mtime or rclone's
    ModTime: a copy to a NAS or S3 rewrites those, so the timestamp a user needs
    ("how much work am I about to lose?") is the one mb_backup.sh baked into the
    name. Returns an aware datetime, or None if it cannot be read.
    """
    from django.utils import timezone

    from .shop_time import server_timezone
    m = ARCHIVE_RE.match(name or '')
    if not m:
        return None
    try:
        if m[3]:
            return datetime.datetime.strptime(m[2] + m[3], '%Y%m%d-%H%M%S%z')
        naive = datetime.datetime.strptime(m[2], '%Y%m%d-%H%M%S')
    except ValueError:
        return None
    # An older version's name: the server's clock, whatever zone the shop picked in Settings.
    return timezone.make_aware(naive, server_timezone())


def is_incomplete(name: str) -> bool:
    """Marked so by the backup that made it: the server had already lost a file its database lists."""
    m = ARCHIVE_RE.match(name or '')
    return bool(m and m[4])


def has_offset(name: str) -> bool:
    """Whether the name says which zone its time is in. One that doesn't reads wrong if the
    server's clock has been changed since."""
    m = ARCHIVE_RE.match(name or '')
    return bool(m and m[3])


FULL = 50 * 1024 * 1024        # free bytes under which the disk is said to be nearly full


def _disk_full() -> bool:
    try:
        return shutil.disk_usage(_base_dir()).free < FULL
    except OSError:
        return False


def read_status() -> dict:
    try:
        status = json.loads(status_path().read_text())
    except Exception:
        status = {}
    # The lock first: a restore that is finishing removes its record before it lets go, so a record
    # still there once nobody holds the lock is one that was cut off (CodeRabbit on #128).
    if not operation_running():
        record_file = _base_dir() / 'logs' / 'restore-swap.json'
        try:
            record = json.loads(record_file.read_text())
        except FileNotFoundError:
            record = None
        except Exception:
            record = {}
        if record is not None:
            # Not finished, and nobody is at it now: MB finishes it at its next start (core/restore.py).
            # What the record already says, if anything, and where what was live is, if it was kept.
            full = (' The disk has almost no free space left: free some, and it is finished then.'
                    if _disk_full() else '')
            known = record.get('message') or record.get('why') or ''
            try:
                if status.get('state') == 'failed' and status_path().stat().st_mtime >= record_file.stat().st_mtime:
                    # Told after the record was last written (MB could not be started, say): that is newer.
                    return {**status, 'message': f"{status.get('message', '')}{full}"}
            except OSError:
                pass
            return {'state': 'failed', 'kept': record.get('safe', '') if record.get('kept') else '', 'note': '',
                    'at': status.get('at', ''),
                    'message': (f'{known} ' if known else '') + "This restore has not finished. Murphy's Bench "
                               f'finishes it the next time it or one of its background jobs starts.{full}'}
    if not status:
        return {}
    if status.get('state') == 'running' and not is_running():
        try:
            again = json.loads(status_path().read_text())
        except Exception:
            again = status
        if again.get('state') != 'running':
            return again                        # it ended between the two reads (CodeRabbit on #128)
        if (_base_dir() / 'logs' / 'restore-swap.json').exists():
            # It wrote its record between the reads, and was cut off: not "nothing was changed".
            return read_status()
        # Cut off while it was still getting ready: had it begun to replace anything, its record would
        # still be there (above).
        full = ' The disk has almost no free space left.' if _disk_full() else ''
        status.update(state='failed', kept='', note='', message='It was stopped before it finished getting ready. '
                                                                f'Nothing was changed.{full}')
    return status


def is_running() -> bool:
    """Asked for, or under way. The lock and not the status file says which: a restore that is
    killed leaves the file saying "running" for good, and the button stayed shut with it."""
    if trigger_path().exists():
        return True
    try:
        state = json.loads(status_path().read_text()).get('state')
    except Exception:
        return False
    return state == 'running' and operation_running()


def operation_running() -> bool:
    """Whether an update, a restore or an install is under way, by the lock their scripts hold
    from start to finish. Not by a status file, which a crash leaves saying "running"."""
    try:
        fd = os.open(backup_ops._logs_dir() / 'operation.lock', os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def _remote_for(site, source: str) -> str:
    if source == 'onsite':
        return backup_ops.onsite_remote_target(site)
    if source == 'offsite':
        return backup_ops.rclone_remote_target(site)
    return ''


def _list_local() -> list[dict]:
    d = backups_dir()
    if not d.is_dir():
        return []
    out = []
    for p in d.iterdir():
        if p.is_file() and is_valid_archive_name(p.name):
            out.append({'source': 'local', 'name': p.name, 'size': p.stat().st_size, 'incomplete': is_incomplete(p.name),
                        'taken_at': taken_at(p.name), 'has_offset': has_offset(p.name)})
    return out


def _list_remote(site, source: str) -> tuple[list[dict], str]:
    """(archives, error). An unreachable destination is reported, not raised —
    one dead remote must not hide the archives on the other one."""
    remote = _remote_for(site, source)
    if not remote:
        return [], ''
    binary = backup_ops.rclone_bin()
    if not binary.exists():
        return [], 'rclone is not installed on the server (expected at bin/rclone).'
    try:
        proc = subprocess.run(
            [str(binary), '--config', str(backup_ops.rclone_conf_path()),
             'lsjson', '--files-only', remote],
            capture_output=True, text=True, timeout=60,
        )
    except Exception as exc:
        return [], f'Could not list {source}: {exc}'
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or '').strip().splitlines()
        return [], f'Could not list {source}: {detail[-1] if detail else proc.returncode}'
    try:
        rows = json.loads(proc.stdout or '[]')
    except Exception:
        return [], f'Could not read the {source} listing.'
    out = []
    for row in rows:
        name = row.get('Name') or ''
        if is_valid_archive_name(name):
            out.append({'source': source, 'name': name, 'size': row.get('Size') or 0, 'incomplete': is_incomplete(name),
                        'taken_at': taken_at(name), 'has_offset': has_offset(name)})
    return out, ''


def list_archives(site) -> tuple[list[dict], list[str]]:
    """Every restorable archive, newest first, plus any per-destination errors.

    Local staging copies are included because `update.sh` leaves a pre-update
    rollback tarball there, but they are usually absent: a real backup is shipped
    off-box and deleted, so the configured destination is where the archives
    actually live. Listing only local files would ship a restore screen that is
    empty on a healthy box.
    """
    archives = _list_local()
    errors = []
    for source in ('onsite', 'offsite'):
        found, err = _list_remote(site, source)
        archives.extend(found)
        if err:
            errors.append(err)
    # By the moment, not the name: names from either side of a clock change don't sort.
    archives.sort(key=lambda a: (a['taken_at'].timestamp() if a['taken_at'] else 0, a['name']), reverse=True)
    return archives, errors


def request_restore(source: str, name: str) -> None:
    """Write the trigger the .path unit is watching. Raises ValueError if the
    request is not something we are willing to hand to a shell script."""
    if source not in SOURCES:
        raise ValueError(f'unknown source: {source!r}')
    if not is_valid_archive_name(name):
        raise ValueError(f'not a backup archive name: {name!r}')
    with _claiming():
        if is_running() or operation_running():
            raise ValueError('an update, an install or another restore is already running')
        status_path().write_text(json.dumps({'state': 'requested', 'source': source, 'archive': name}))
        # Last, and all at once: its appearance is what starts the one-shot, which read an empty
        # request when the file was created first and filled in after.
        ready = trigger_path().with_name(f'restore-trigger.{secrets.token_hex(8)}')
        ready.write_text(json.dumps({'source': source, 'archive': name}))
        os.replace(ready, trigger_path())


@contextmanager
def _claiming():
    """Looking whether one is running and asking for one, as a single step. Two requests in the
    same moment both saw nothing running, both were written, and either could win."""
    _logs = backup_ops._logs_dir()
    _logs.mkdir(parents=True, exist_ok=True)
    fd = os.open(_logs / 'restore-request.lock', os.O_RDONLY | os.O_CREAT, 0o664)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)
