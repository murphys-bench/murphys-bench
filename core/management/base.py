"""Base for MB's management commands: runs them on the shop's clock.

Pages get the shop's time zone from ShopTimeZoneMiddleware. Commands never pass
through middleware, and the timers run several of them all day, so without this the
inbound email job would date things by .env while the screens go by Settings."""
from django.core.management.base import BaseCommand
from django.utils import timezone

from core.shop_time import shop_timezone


class ShopTimeCommand(BaseCommand):
    def execute(self, *args, **options):
        with timezone.override(shop_timezone()):
            return super().execute(*args, **options)
