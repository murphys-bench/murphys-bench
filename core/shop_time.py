"""The shop's own time zone: which one it is, and the choices Settings offers.

The zone lives in the database and is changed in Settings > Company. TIMEZONE in .env
is only where it starts: the update that added the setting copied it in for existing
shops, and a new install's first settings row does the same. One place, and it goes
with the backup, so a restore onto another server can't move the shop.

⚠ Nothing in MB may ask "what is today?" with `timezone.now().date()` (that is the
date in London) or `date.today()` (that is .env's zone, not the one picked in
Settings). Use `timezone.localdate()`, and `timezone.localdate(stamp)` for the day a
stored time fell on. Both follow whatever zone is active, and two places make it
active: ShopTimeZoneMiddleware for every page, ShopTimeCommand for every timer job.

The server has a clock of its own, which Linux's logs, the shell scripts and the backup
schedule go by. The installer sets it to the shop's zone and clock_mismatch() speaks up
when the two differ, so that nobody has to convert times to read a log.
"""
import logging
import os
import re
import time
import zoneinfo
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone as dt_timezone
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import DateTimeField
from django.utils import timezone
from django.utils.dateformat import format as date_format

log = logging.getLogger('core')

# Plain names for the zones a US shop knows by name rather than by city.
US_ZONES = (
    ('America/New_York', 'Eastern (New York)'),
    ('America/Chicago', 'Central (Chicago)'),
    ('America/Denver', 'Mountain (Denver)'),
    ('America/Phoenix', 'Arizona (Phoenix, no daylight saving)'),
    ('America/Los_Angeles', 'Pacific (Los Angeles)'),
    ('America/Anchorage', 'Alaska (Anchorage)'),
    ('Pacific/Honolulu', 'Hawaii (Honolulu)'),
)

_REGIONS = ('Africa', 'America', 'Antarctica', 'Arctic', 'Asia', 'Atlantic',
            'Australia', 'Europe', 'Indian', 'Pacific')

LOCALTIME = Path('/etc/localtime')


def _load(name):
    """The zone called `name`, or None if this server has no such zone."""
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        # ValueError: not a zone name at all ('../x'). OSError: a folder ('America').
        return None


def default_time_zone():
    return settings.TIME_ZONE


def validate_time_zone(value):
    if value and _load(value) is None:
        raise ValidationError('"%(value)s" is not a time zone this server knows.',
                              params={'value': value})


@lru_cache(maxsize=32)
def _warn_unknown(name, fallback):
    """Once per process and name, not once per page."""
    log.error('The time zone saved in Settings (%s) is not one this server knows. Using %s '
              'instead. Pick it again in Settings > Company.', name, fallback)


def shop_timezone():
    """The zone the shop works in. Never raises over a bad saved name: a restore onto
    a server with a different zone list must not take every page down with it."""
    from .models import SiteSettings
    name = SiteSettings.objects.filter(pk=1).values_list('time_zone', flat=True).first()
    fallback = timezone.get_default_timezone()
    if not name:
        return fallback
    zone = _load(name)
    if zone is None:
        _warn_unknown(name, str(fallback))
        return fallback
    return zone


@contextmanager
def on_shop_time():
    """Run on the shop's clock: Django's dates and times, and the process clock that the
    app log and gunicorn's log stamp their lines with. Django points that second one at
    .env's TIMEZONE at startup, so a zone changed in Settings has to move it too. It is
    left there afterwards on purpose: a line logged between requests belongs to the same
    shop."""
    zone = shop_timezone()
    if os.environ.get('TZ') != str(zone):
        os.environ['TZ'] = str(zone)
        time.tzset()
    with timezone.override(zone):
        yield


def server_timezone():
    """The zone of the server's own clock, which the shell scripts stamp with.

    Not the same question as shop_timezone(), and Python's idea of local time can't
    answer it either: Django points the whole process at .env's TIMEZONE at startup."""
    try:
        with LOCALTIME.open('rb') as fh:
            return zoneinfo.ZoneInfo.from_file(fh)
    except (OSError, ValueError):
        # No /etc/localtime means the system clock runs on UTC.
        return zoneinfo.ZoneInfo('UTC')


def clock_mismatch():
    """None when the server's clock keeps the shop's time. Otherwise what it reads now
    and the command that puts it right. Compares every hour of a year, not the names:
    Tijuana and Los Angeles agree, Phoenix and Denver only do in winter."""
    shop, server, now = shop_timezone(), server_timezone(), timezone.now()
    hours = (now + timedelta(hours=n) for n in range(366 * 24))
    if all(h.astimezone(shop).utcoffset() == h.astimezone(server).utcoffset() for h in hours):
        return None
    there = now.astimezone(server)
    return {'reads': f'{date_format(there, "g:i A")} {there.tzname()}',
            'shop_reads': date_format(now.astimezone(shop), 'g:i A'),
            'command': f'sudo timedatectl set-timezone {shop}'}


def day_start(day):
    """The first moment of a shop day."""
    try:
        return timezone.make_aware(datetime(day.year, day.month, day.day)).astimezone(dt_timezone.utc)
    except OverflowError:                        # year 1, in a zone ahead of UTC
        return datetime.min.replace(tzinfo=dt_timezone.utc)


def day_end(day):
    """The last moment of a shop day, for a range that includes both ends. Worked back
    from the next midnight: 23:59:59 leaves out the day's last second."""
    try:
        return day_start(day + timedelta(days=1)) - timedelta(microseconds=1)
    except OverflowError:                        # 9999-12-31 has no next day
        return datetime.max.replace(tzinfo=dt_timezone.utc)


def stored_time(value):
    """A time that was stored as UTC TEXT, as the shop reads it: 'Dec 3, 2026 6:30 PM'.

    The change history and the backup, update and restore status files keep times as
    text, so the template date filter can't convert them. Anything that isn't a time
    ('None', '', a hand-edited file) comes back unchanged."""
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return value
    if timezone.is_naive(stamp):
        stamp = stamp.replace(tzinfo=dt_timezone.utc)
    return date_format(timezone.localtime(stamp), 'M j, Y g:i A')


_LOG_STAMP = re.compile(r'(?m)^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)( [+-]\d{4}\b)?')


def server_log(text):
    """The end of a script's log as the shop reads it. The shell scripts stamp their lines with
    the server's clock and its offset from UTC, and each stamp is moved to the shop's time. Lines
    from before the offset was written go by the server's clock as it is now, and one from the
    hour that comes twice when the clocks go back can't be told from its double."""
    if not text:
        return text
    server = server_timezone()

    def moved(match):
        try:
            if match[2]:
                stamp = datetime.strptime(match[1] + match[2], '%Y-%m-%d %H:%M:%S %z')
            else:
                stamp = datetime.strptime(match[1], '%Y-%m-%d %H:%M:%S').replace(tzinfo=server)
        except ValueError:
            return match[0]
        shown = timezone.localtime(stamp)
        # In the hour that comes twice, the time alone does not say which.
        twice = shown.replace(fold=0).utcoffset() != shown.replace(fold=1).utcoffset()
        return f'{shown:%Y-%m-%d %H:%M:%S}' + (f' {shown:%z}' if twice else '')
    return _LOG_STAMP.sub(moved, text)


def local_changes(model, changes):
    """A change-log entry's changes with its times on the shop's clock. By the field's
    type, never by how the text looks: a subject can look like a time."""
    if model is None:
        return changes
    times = {f.name for f in model._meta.get_fields() if isinstance(f, DateTimeField)}
    return {field: [stored_time(v) for v in values] if field in times and isinstance(values, list) else values
            for field, values in (changes or {}).items()}


def time_zone_choices(current=None):
    """Grouped choices for the Settings list: US zones by name, then the world by
    region. `current` is always offered, even a name the groups leave out (Etc/UTC,
    US/Pacific), so opening and saving the page can't change the zone by accident."""
    us = dict(US_ZONES)
    regions = {region: [] for region in _REGIONS}
    for name in sorted(zoneinfo.available_timezones()):
        region, _, place = name.partition('/')
        if place and region in regions and name not in us:
            regions[region].append((name, place.replace('_', ' ')))
    groups = [('United States', list(US_ZONES))]
    groups += [(region, zones) for region, zones in regions.items() if zones]
    other = [('UTC', 'UTC')]
    listed = {name for _, zones in groups for name, _ in zones} | {'UTC'}
    if current and current not in listed:
        other.append((current, current))
    return groups + [('Other', other)]
