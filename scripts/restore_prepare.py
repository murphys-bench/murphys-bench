"""Get a backup ready to go live, without touching anything live.

Run by scripts/restore.sh with the app's own Python, on a folder of the restore's own:

    WORK/new/   the unpacked backup: db.sqlite3, protected/, media/, .env

It checks the database, checks that the encryption key opens the passwords in it, brings it
up to the installed version, and writes the two files the backup schedule runs from. What
it has to say goes in WORK: `why` (the reason it refused), `notes` (one per line, for the
person restoring) and `safe_parent` (where what is live now can be moved to).
"""
import os
import sqlite3
import sys
import zoneinfo
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
WORK, WITH_ENV, ACCEPT_UNREADABLE = Path(sys.argv[1]), sys.argv[2] == '1', sys.argv[3] == '1'
NEW = WORK / 'new'
DB = NEW / 'db.sqlite3'
notes = []


def refuse(why):
    (WORK / 'why').write_text(why)
    sys.exit(1)


def check_database(when):
    con = sqlite3.connect(DB)
    try:
        result = con.execute('PRAGMA integrity_check').fetchone()[0]
        tables = con.execute("SELECT count(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        result, tables = str(exc), 0
    finally:
        con.close()
    if result != 'ok' or tables < 50:
        refuse(f'The database in this backup is damaged ({when}: {result}, {tables} tables).')


# Whole, and what it says it is. A link where a file or folder should be is all the backup has of
# it, and following one could reach live data.
for name, what in (('db.sqlite3', 'database'), ('protected', 'attachments folder (protected/)'),
                   ('media', 'media folder (media/)')):
    path = NEW / name
    if path.is_symlink() or not (path.is_file() if name == 'db.sqlite3' else path.is_dir()):
        refuse(f'This backup does not hold the {what}' + (', only a link to it.' if path.is_symlink() else '.'))
    linked = [] if name == 'db.sqlite3' else [p for p in path.rglob('*') if p.is_symlink()]
    if linked:
        refuse(f'This backup holds only links to some files in {name}/, such as {linked[0].relative_to(NEW)}.')
if (NEW / '.env').is_symlink():
    refuse('This backup does not hold the settings file (.env), only a link to it.')

check_database('as it was unpacked')

# ── Whose settings ──────────────────────────────────────────────────────────
from decouple import RepositoryEnv  # noqa: E402

bundled = RepositoryEnv(str(NEW / '.env')).data if (NEW / '.env').is_file() else {}
if WITH_ENV:
    os.environ.update(bundled)
elif bundled.get('TIMEZONE'):
    # A backup from before the zone was kept in the database: the shop's zone is the one it
    # was backed up with, not whatever this server happens to be on.
    try:
        zoneinfo.ZoneInfo(bundled['TIMEZONE'])
        os.environ['TIMEZONE'] = bundled['TIMEZONE']
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        notes.append(f"This server does not know the backup's time zone ({bundled['TIMEZONE']}). "
                     'Check the time zone in Settings > Company.')

sys.path.insert(0, str(APP))
os.environ['DJANGO_SETTINGS_MODULE'] = 'murphys_bench.settings'
from django.conf import settings  # noqa: E402

settings.DATABASES['default']['NAME'] = str(DB)
import django  # noqa: E402

django.setup()
from django.core.management import call_command  # noqa: E402
from django.db import connection  # noqa: E402
from django.db.migrations.loader import MigrationLoader  # noqa: E402

# ── A backup from a newer version ───────────────────────────────────────────
loader = MigrationLoader(connection)
newer = sorted(name for app, name in loader.applied_migrations
               if app == 'core' and (app, name) not in loader.disk_migrations)
if newer:
    refuse("This backup is from a newer version of Murphy's Bench than the one installed here. "
           f'Update first, then restore it. (Unknown here: {", ".join(newer)}.)')

# ── The key ─────────────────────────────────────────────────────────────────
# Before migrating: a migration that moves a secret reads it and saves it again, and with the
# wrong key that turns it into something no one key opens.
from core.key_check import count_encrypted, encrypted_columns  # noqa: E402

opened, shut = count_encrypted(DB, settings.FIELD_ENCRYPTION_KEY, encrypted_columns(connection))
if shut and not ACCEPT_UNREADABLE:
    how_many = 'The' if not opened else f'{shut} of the {opened + shut}'
    refuse(f'{how_many} passwords and other private details saved in this backup were encrypted with a '
           'different key than the one this server has, and restoring would leave them unreadable. Put '
           "the key they were saved with in .env as FIELD_ENCRYPTION_KEY, or run scripts/restore.sh on "
           "the server with --with-env to use the backup's own .env. If that key is lost for good, "
           '--accept-unreadable restores everything else.')
if shut:
    notes.append(f'{shut} of the {opened + shut} saved passwords and private details cannot be read with '
                 "this server's encryption key. Enter those again.")
elif opened:
    print('the encryption key opens every password saved in this backup')

# ── Up to this version ──────────────────────────────────────────────────────
call_command('migrate', interactive=False)

# ── The backup schedule ─────────────────────────────────────────────────────
# The scripts behind it read two files, not the database. Left as they were, the schedule went
# on using the destinations set up before the restore, and a new server, which has neither
# file, made no backups at all.
from core import backup_ops  # noqa: E402
from core.models import SiteSettings  # noqa: E402

backup_ops.manifest_path = lambda: NEW / 'backup-config.env'
backup_ops.rclone_conf_path = lambda: NEW / '.rclone.conf'
try:
    backup_ops.render_config(SiteSettings.get())
except backup_ops.BackupConfigError as exc:
    notes.append(f'SCHEDULED BACKUPS ARE OFF: the backup settings could not be put in place ({exc}). Open '
                 'Settings > Maintenance, check them, and save.')
connection.close()

# Only the main file goes live, so everything has to be in it.
con = sqlite3.connect(DB)
con.execute('PRAGMA wal_checkpoint(TRUNCATE)')
con.close()
for side in ('-wal', '-shm', '-journal'):
    left = DB.with_name(DB.name + side)
    if left.exists():
        if side != '-shm' and left.stat().st_size:
            refuse('The updated copy of the database was not fully written to disk.')
        left.unlink()
check_database('after being brought up to this version')

if WITH_ENV:
    os.chmod(NEW / '.env', 0o600)
elif (NEW / '.env').exists():
    (NEW / '.env').unlink()      # kept only to read the time zone

# ── Where things can be renamed ─────────────────────────────────────────────
# Everything goes live by rename, which takes no space, no time, and can be undone. That only
# works within one disk.
disk = os.lstat(APP).st_dev
for name in ('protected', 'media'):
    live = APP / name
    if os.path.lexists(live) and os.lstat(live).st_dev != disk:
        refuse(f'{live} is a disk of its own, so a restore cannot put the backup in its place. Unmount it first.')
backups = APP / 'backups'
(WORK / 'safe_parent').write_text(str(backups if backups.is_dir() and os.stat(backups).st_dev == disk else APP))
(WORK / 'notes').write_text(''.join(f'{n}\n' for n in notes))
