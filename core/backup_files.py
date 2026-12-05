"""Which files a backup's database refers to that the backup does not hold.

The database is copied first and the files after it, while MB keeps running. A file deleted in
between is still listed by the copied database but is not in the archive, and a restore of it
brings back a record whose file is gone. scripts/mb_backup.sh asks this after building an archive.

    python -m core.backup_files SNAPSHOT LISTING APP

LISTING is `tar -tzf` of the archive. One line per file that is referred to and not held:
`here <name>` when it is on this server now, `gone <name>` when it is not there either.
"""
import os
import sqlite3
import sys
from pathlib import Path


def referenced(snapshot):
    """Every file the snapshot's records refer to, as named in the archive (protected/..., media/...).
    Found from MB's own models, so a file field added later is covered without a change here."""
    from django.apps import apps
    from django.db import models
    names = set()
    con = sqlite3.connect(f'file:{snapshot}?mode=ro', uri=True)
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


def main(argv):
    snapshot, listing, app = argv
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'murphys_bench.settings')
    import django
    django.setup()
    with open(listing) as f:
        held = {line.rstrip('\n').removeprefix('./').rstrip('/') for line in f}
    for name in sorted(referenced(snapshot) - held):
        print(f"{'here' if (Path(app) / name).exists() else 'gone'} {name}")
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
