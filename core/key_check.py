"""Does an encryption key open the secrets in a database file?

Reading a field can't answer that. With the wrong key, the encrypted field hands back the
encrypted text without complaint, so a check that reads one always passes, and a
migration that copies a secret from one field to another encrypts the gibberish again.
This looks at the stored text itself. scripts/restore_prepare.py runs it on a backup
before anything is migrated or replaced.
"""
import sqlite3

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.db.migrations.loader import MigrationLoader

# How every Fernet token begins: the version byte and the top of an 8-byte timestamp. A
# value without it was stored before the field was encrypted, and reads as it is.
TOKEN = 'gAAAAA'


def encrypted_columns(connection):
    """(table, column) for every encrypted field this database has, by the migrations it has
    had. Not by today's models: an old backup keeps secrets in columns that are gone now.
    And not by what the text looks like: a ticket note can start like a token."""
    loader = MigrationLoader(connection)
    applied = [node for node in loader.applied_migrations if node in loader.graph.nodes]
    apps = loader.project_state(applied).apps
    return sorted({(model._meta.db_table, field.column) for model in apps.get_models()
                   for field in model._meta.local_fields if type(field).__name__.startswith('Encrypted')})


def count_encrypted(db, key, columns):
    """(opened, not opened) over the encrypted values in those columns of the file."""
    keys = key if isinstance(key, (list, tuple)) else [key]
    crypter = MultiFernet([Fernet(k) for k in keys])

    def quoted(name):
        return '"' + name.replace('"', '""') + '"'
    opened = shut = 0
    con = sqlite3.connect(db)
    try:
        for table, column in columns:
            for (value,) in con.execute(f'SELECT {quoted(column)} FROM {quoted(table)}'):
                if not isinstance(value, str) or not value.startswith(TOKEN):
                    continue
                try:
                    crypter.decrypt(value.encode())
                    opened += 1
                except InvalidToken:
                    shut += 1
    finally:
        con.close()
    return opened, shut
