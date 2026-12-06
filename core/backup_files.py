"""Which files a backup's database refers to that the backup does not hold.

The database is copied first and the files after it, while MB keeps running. A file deleted in
between is still listed by the copied database but is not in the archive, and a restore of it
brings back a record whose file is gone. scripts/mb_backup.sh asks this after building an archive.

    python -m core.backup_files SNAPSHOT ARCHIVE APP

One line per file that is referred to and not held: `here <name>` when it is on this server now,
`gone <name>` when it is not there either.
"""
import os
import sqlite3
import sys
import tarfile
from pathlib import Path


def referenced(snapshot):
    """Every file the snapshot's records refer to, as named in the archive (protected/..., media/...).
    Found from MB's own models, so a file field added later is covered without a change here."""
    from django.apps import apps
    from django.db import models
    names = set()
    # As a URI, so that a folder name with # or ? in it is not taken for part of the query.
    con = sqlite3.connect(f'{Path(snapshot).resolve().as_uri()}?mode=ro', uri=True)
    try:
        for model in apps.get_models():
            for field in model._meta.get_fields():
                if not isinstance(field, models.FileField):
                    continue
                root = Path(field.storage.location).name
                table, column = model._meta.db_table, field.column
                try:
                    rows = con.execute(f'SELECT "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL AND "{column}" != \'\'')
                except sqlite3.OperationalError:
                    continue                         # not in this database
                names.update(f'{root}/{value}' for (value,) in rows)
    finally:
        con.close()
    return names


def held(archive):
    """The files in the archive, by the names stored in it: tar's own listing escapes some names
    (café.jpg as caf\\303\\251.jpg). Files only: a folder by a file's name holds nothing of it."""
    with tarfile.open(archive) as tar:
        return {member.name.removeprefix('./') for member in tar.getmembers() if member.isfile()}


def main(argv):
    snapshot, archive, app = argv
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'murphys_bench.settings')
    import django
    django.setup()
    names = held(archive)
    for name in sorted(referenced(snapshot) - names):
        print(f"{'here' if (Path(app) / name).is_file() else 'gone'} {name}")
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
