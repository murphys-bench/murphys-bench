"""Where MB keeps the files it saves: on its own disk, each under a name that is never used twice.

Every file saved gets a short random part in its stored name: a file uploaded as price.txt might be
stored as price-k3f9q2ab.txt. Without it, a file deleted and another saved under the same name share
one, and a backup taken in between holds the new file under the old record (outside review of #128).
People still see and download the name it was uploaded as (Attachment.original_filename). Files
saved before this keep the names they have; a new one never takes one of them, because new names
always carry the random part, and a name that is taken is never handed out.

Django's own storage adds a random part only when the plain name is taken, which is exactly the
case that went wrong: the old file had just been deleted, so the name was free again.
"""
import os
import pathlib
import secrets
import string

from django.core.exceptions import SuspiciousFileOperation
from django.core.files.storage import FileSystemStorage
from django.core.files.utils import validate_file_name

_ALPHABET = string.ascii_lowercase + string.digits
RANDOM_PART = 8


class NeverReusedNames:
    def get_available_name(self, name, max_length=None):
        name = str(name).replace('\\', '/')
        folder, file_name = os.path.split(name)
        if '..' in pathlib.PurePath(folder).parts:
            raise SuspiciousFileOperation(f"Detected path traversal attempt in '{folder}'")
        validate_file_name(file_name)
        ext = ''.join(pathlib.PurePath(file_name).suffixes)
        root = file_name.removesuffix(ext)
        for _ in range(100):
            part = ''.join(secrets.choice(_ALPHABET) for _ in range(RANDOM_PART))
            kept = root
            if max_length:
                room = max_length - len(os.path.join(folder, f'-{part}{ext}'))
                if room < 1:
                    raise SuspiciousFileOperation(f'Storage can not find an available filename for "{name}". '
                                                  'Please make sure that the corresponding file field allows '
                                                  'sufficient "max_length".')
                kept = root[:room]
            candidate = os.path.join(folder, f'{kept}-{part}{ext}')
            if not self.exists(candidate):
                return candidate
        raise SuspiciousFileOperation(f'Storage can not find an available filename for "{name}".')


class MediaStorage(NeverReusedNames, FileSystemStorage):
    """media/: logos and the other files MB serves as they are."""
