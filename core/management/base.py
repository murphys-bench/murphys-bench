"""Base for MB's management commands: runs them on the shop's clock, and never during a
restore.

Pages get the shop's time zone from ShopTimeZoneMiddleware. Commands never pass through
middleware, and the timers run several of them all day, so without this the inbound
email job would date things by .env while the screens go by Settings."""
import fcntl
import logging
import os
import time
from contextlib import contextmanager

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from core.shop_time import on_shop_time

log = logging.getLogger('core')

RESTORE_WAIT = 15 * 60  # seconds


@contextmanager
def not_during_a_restore():
    """Hold a shared lock that scripts/restore.sh needs to itself before it copies and
    replaces the database. Stopping the web app doesn't stop the timers, and one that has
    the database open across the swap writes to a file that is no longer there."""
    try:
        fd = os.open(settings.MAINTENANCE_LOCK_PATH, os.O_RDONLY | os.O_CREAT, 0o664)
    except OSError:
        # Better to fetch the mail than to stop over a lock file someone made as root.
        log.exception('Could not open %s; running without it', settings.MAINTENANCE_LOCK_PATH)
        yield
        return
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
        yield
    finally:
        os.close(fd)


class ShopTimeCommand(BaseCommand):
    def execute(self, *args, **options):
        with not_during_a_restore(), on_shop_time():
            return super().execute(*args, **options)
