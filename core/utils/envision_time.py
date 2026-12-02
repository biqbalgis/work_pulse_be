"""
Envision GEO time handling.

The Envision APIs (field-ticket entry, Envision LEM reports, Envision payroll
report) always work in Mountain Time from the frontend's point of view:
  - Field Ticket start time is a fixed 6:00 AM MST/MDT.
  - Timesheet entries default to 9:00 AM MST/MDT but can be changed.
  - Report date ranges (date_from/date_to) are Mountain calendar days.

The DB always stores UTC (Django's USE_TZ=True). These helpers are the single
place that does the MST <-> UTC conversion for those Envision-specific flows —
other (non-Envision) workspaces/endpoints are unaffected.
"""

import datetime as dt
from zoneinfo import ZoneInfo

import holidays as holidays_lib
from django.utils import timezone as dj_timezone

ENVISION_TZ = ZoneInfo("America/Edmonton")


def envision_local_to_utc(date_val, time_val):
    """Combine a date + time-of-day, treating it as Mountain Time wall-clock,
    and return the equivalent UTC-aware datetime for storage."""
    naive = dt.datetime.combine(date_val, time_val)
    return dj_timezone.make_aware(naive, ENVISION_TZ).astimezone(dt.timezone.utc)


def envision_day_bounds_utc(date_val):
    """Return (start, end) UTC-aware datetimes spanning one Mountain-Time
    calendar day — i.e. 00:00:00 to 23:59:59.999999 local, in UTC.
    Use this instead of `start_time__date=` filters, which depend on
    Django's global TIME_ZONE (UTC here), not Mountain Time."""
    start_local = dt.datetime.combine(date_val, dt.time.min)
    end_local = dt.datetime.combine(date_val, dt.time.max)
    start_utc = dj_timezone.make_aware(start_local, ENVISION_TZ).astimezone(dt.timezone.utc)
    end_utc = dj_timezone.make_aware(end_local, ENVISION_TZ).astimezone(dt.timezone.utc)
    return start_utc, end_utc


def local_day_start(day):
    """00:00 Mountain Time on `day` (a date, or a datetime whose date is used), as an aware UTC datetime."""
    if isinstance(day, dt.datetime):
        day = (utc_to_envision_local(day) if dj_timezone.is_aware(day) else day).date()
    return dj_timezone.make_aware(dt.datetime.combine(day, dt.time.min), ENVISION_TZ).astimezone(dt.timezone.utc)


def local_day_range(field, first_day, last_day=None):
    """Filter kwargs for "`field` falls on a Mountain-Time day from `first_day` to `last_day` (inclusive; one day when
    `last_day` is not given)": {field__gte: 00:00 on first_day, field__lt: 00:00 the day after last_day}.

    Same rows as `field__date__range=[first_day, last_day]` (TIME_ZONE is America/Edmonton), but a plain range on
    the stored timestamp, so the (workspace, start_time) / (user, start_time) indexes are used. A `__date` lookup
    converts every row's timestamp to a local date first, which no index can serve: a full scan of the table.

        TimeEntry.objects.filter(user=u, **local_day_range("start_time", monday, sunday))
    """
    last_day = first_day if last_day is None else last_day
    if isinstance(last_day, dt.datetime):
        last_day = (utc_to_envision_local(last_day) if dj_timezone.is_aware(last_day) else last_day).date()
    return {f"{field}__gte": local_day_start(first_day), f"{field}__lt": local_day_start(last_day + dt.timedelta(days=1))}


def utc_to_envision_local(utc_dt):
    """Convert a UTC-aware (or naive-assumed-UTC) datetime to Mountain Time
    for display back to the frontend."""
    if utc_dt is None:
        return None
    if dj_timezone.is_aware(utc_dt):
        return utc_dt.astimezone(ENVISION_TZ)
    return dj_timezone.make_aware(utc_dt, dt.timezone.utc).astimezone(ENVISION_TZ)


def alberta_stat_holidays(years):
    """Return the set of Alberta (Canada) statutory holiday dates for the
    given years — Envision GEO is based in Calgary, AB. Computed on the fly
    via the `holidays` package rather than a hardcoded list, so it stays
    correct for any year without maintenance. Deliberately independent of
    the workspaces.Holiday model, whose seeded data is BC-specific and may
    be used by other (non-Envision) workspaces."""
    return set(holidays_lib.country_holidays("CA", subdiv="AB", years=list(years)).keys())
