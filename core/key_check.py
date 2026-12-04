"""Does an encryption key open the secrets in a database file?

Reading a field can't answer that. With the wrong key, the encrypted field hands back the
encrypted text without complaint, so a check that reads one always passes, and a
migration that copies a secret from one field to another encrypts the gibberish again.
This looks at the stored text itself. scripts/restore.sh runs it on a backup before
anything is migrated or replaced.
"""
import sqlite3

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

# How every Fernet token begins: the version byte and the top of an 8-byte timestamp.
TOKEN = 'gAAAAA'


def count_secrets(db, key):
    """(opened, not opened) over every encrypted value in the file, in any table: an old
    backup keeps them in columns this version no longer has."""
    keys = key if isinstance(key, (list, tuple)) else [key]
    crypter = MultiFernet([Fernet(k) for k in keys])
    opened = shut = 0
    con = sqlite3.connect(db)
    try:
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        for table in tables:
            for column in [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]:
                rows = con.execute(f'SELECT "{column}" FROM "{table}" WHERE typeof("{column}") = \'text\' '
                                   f'AND "{column}" GLOB \'{TOKEN}*\'')
                for (value,) in rows:
                    try:
                        crypter.decrypt(value.encode())
                        opened += 1
                    except InvalidToken:
                        shut += 1
    finally:
        con.close()
    return opened, shut
