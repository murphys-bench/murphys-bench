"""Base for MB's management commands: runs them on the shop's clock, and never during a
restore.

Pages get the shop's time zone from ShopTimeZoneMiddleware. Commands never pass through
middleware, and the timers run several of them all day, so without this the inbound
email job would date things by .env while the screens go by Settings."""
import fcntl
import os
import time
from contextlib import contextmanager

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from core import restore_swap
from core.shop_time import on_shop_time

RESTORE_WAIT = 15 * 60  # seconds


@contextmanager
def not_during_a_restore():
    """Hold a shared lock that a restore (core/restore.py) needs to itself before it copies and
    replaces the database. Stopping the web app doesn't stop the timers, and one that has
    the database open across the swap writes to a file that is no longer there."""
    try:
        fd = os.open(settings.MAINTENANCE_LOCK_PATH, os.O_RDONLY | os.O_CREAT, 0o664)
    except OSError as exc:
        # Not run without it: the next timer run tries again, and a write in the middle of a
        # restore can't be taken back.
        raise CommandError(f'Could not open {settings.MAINTENANCE_LOCK_PATH} ({exc.strerror}), so this cannot '
                           'tell whether a restore is running. Not starting. That file should belong to the '
                           "user Murphy's Bench runs as.") from exc
    try:
        end = time.monotonic() + RESTORE_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise CommandError('A restore has been running for 15 minutes. Not starting.') from None
                time.sleep(0.5)
        # A restore that was killed outright let go of this lock with its work half done, and
        # this command may have been waiting for it since before that began.
        # Looked at with the lock held. Once held_share returns, this process keeps a share of the
        # lock for good, so no swap can begin while it runs and there is no need to look again.
        if restore_swap.read(settings.BASE_DIR) is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
            try:
                restore_swap.held_share(settings.BASE_DIR)
            except restore_swap.SwapError as exc:
                raise CommandError(f'A restore was cut off in the middle ({exc}). Not starting.') from exc
            fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


class ShopTimeCommand(BaseCommand):
    def execute(self, *args, **options):
        with not_during_a_restore(), on_shop_time():
            return super().execute(*args, **options)
