"""
Field ticket dates: a ticket is for one day (lem_date) or for several days (lem_date .. lem_end_date). Each crew
line is a time entry on its own day; Equipment-list lines are for the whole ticket or one day (work_date).
"""

from datetime import date, datetime

from django.utils import timezone

# The longest a multi-day ticket can run, first and last day included.
MAX_TICKET_DAYS = 14


def parse_day(value):
    """A date from "YYYY-MM-DD" (or a date); None when blank. Raises ValueError on anything else."""
    if value in (None, ""):
        return None
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"'{value}' isn't a date (use YYYY-MM-DD).") from None


def ticket_range(date_from, date_to):
    """(first day, last day or None) for a ticket. None as the last day means a one-day ticket (also when both
    dates are the same day). Raises ValueError when the range can't be used."""
    start, end = parse_day(date_from), parse_day(date_to)
    if start is None:
        raise ValueError("Enter the ticket's From date.")
    if end is None or end == start:
        return start, None
    if end < start:
        raise ValueError("The To date can't be before the From date.")
    if end > timezone.localdate():
        raise ValueError("A field ticket can't run into the future. Pick today or an earlier day as the To date.")
    if (end - start).days + 1 > MAX_TICKET_DAYS:
        raise ValueError(f"A field ticket can cover at most {MAX_TICKET_DAYS} days.")
    return start, end


def in_range(day, start, end):
    return start <= day <= (end or start)


def range_label(start, end):
    """"Nov 24, 2026" or "Nov 24 – 28, 2026" (from "YYYY-MM-DD" strings or dates)."""
    start, end = parse_day(start), parse_day(end)
    if start is None:
        return ""
    if end is None or end == start:
        return f"{start:%b} {start.day}, {start.year}"
    if start.year != end.year:
        return f"{start:%b} {start.day}, {start.year} – {end:%b} {end.day}, {end.year}"
    if start.month != end.month:
        return f"{start:%b} {start.day} – {end:%b} {end.day}, {end.year}"
    return f"{start:%b} {start.day} – {end.day}, {end.year}"
