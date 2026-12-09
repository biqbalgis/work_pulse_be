"""
Ticket numbers (FT-, FTF-, CT-): one past the highest number of that series in the workspace, never reused (voided
tickets count too).

Two tickets saved at the same moment used to read the same "highest" and get the same number (numbers are per
workspace, but the database only enforces them per project), or the second one failed with a 500. Now the
workspace row is locked (SELECT ... FOR UPDATE) while the number is picked and the ticket saved, so ticket saves in
one workspace take their numbers one after another. Saves in other workspaces are not held up.
"""

import re

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from workspaces.models import Workspace

from .models import LEMReport, LEMRevision


class NumberTaken(Exception):
    """A typed number is already used by another ticket in the workspace."""


# Field tickets of both series show the same number on screen ("26-000123" for FT-000123 and FTF-000123), so a
# number typed in must be free in both.
FIELD_TICKET_PREFIXES = ("FT-", "FTF-")


YEAR_AND_SEQUENCE = re.compile(r"^(\d{2})-(\d{6})$")


def ticket_with_number(workspace, number):
    """The field ticket (any series, voided ones included: numbers are never reused) in the workspace that already
    shows this number, else None. Compared the way people read it: typed numbers ignoring upper/lower case, and
    "26-000123" also matches our own FT-/FTF-000123 dated 2026 (shown as 26-000123)."""
    text = (number or "").strip()
    if not text:
        return None
    match = Q()
    for prefix in FIELD_TICKET_PREFIXES:
        match |= Q(lem_number__iexact=f"{prefix}{text}")
    year_and_sequence = YEAR_AND_SEQUENCE.match(text)
    if year_and_sequence:
        yy, sequence = year_and_sequence.groups()
        match |= Q(number_as_typed=False, lem_date__year=2000 + int(yy),
                   lem_number__in=[f"{p}{sequence}" for p in FIELD_TICKET_PREFIXES])
    # A number a ticket had before it was renamed is still its own (old links and e-mails find it).
    match |= Q(pk__in=LEMRevision.objects.filter(ticket_number__iexact=text).values("lem_id"))
    return (LEMReport.all_objects.select_related("project")
            .filter(project__workspace=workspace).filter(match).first())


def lock_workspace(workspace):
    """Hold the workspace's ticket numbers until the surrounding transaction ends (see the module docstring)."""
    _lock_workspace(workspace)


def _lock_workspace(workspace):
    # Evaluated (list) so the row lock is taken now and held until the surrounding transaction ends.
    list(Workspace.all_objects.select_for_update().filter(pk=workspace.pk).values_list("pk", flat=True))


def highest_number(workspace, prefix):
    """The highest 6-digit number used in this series (0 if none). Zero-padded, so text order is number order."""
    top = (
        LEMReport.all_objects
        .filter(project__workspace=workspace, lem_number__regex=rf"^{re.escape(prefix)}\d{{6}}$")
        .order_by("-lem_number")
        .values_list("lem_number", flat=True)
        .first()
    )
    return int(top[len(prefix):]) if top else 0


def save_with_next_number(lem_report, workspace, prefix, typed_number=None):
    """Give `lem_report` the next number of the `prefix` series (or `typed_number`, the stored form "FTF-EA-456" of
    a number the user typed) and save it, with the workspace locked so no other ticket takes the same number in
    between."""
    with transaction.atomic():
        _lock_workspace(workspace)
        if typed_number:
            if ticket_with_number(workspace, typed_number[len(prefix):]) is not None:
                raise NumberTaken(typed_number)
            lem_report.lem_number = typed_number
            lem_report.number_as_typed = True
        else:
            # Our own next number, skipping any a user already typed (e.g. "26-000124" typed by hand).
            day = lem_report.lem_date or timezone.localdate()
            sequence = highest_number(workspace, prefix) + 1
            while LEMReport.all_objects.filter(
                    project__workspace=workspace, number_as_typed=True,
                    lem_number__in=[f"{p}{day:%y}-{sequence:06d}" for p in FIELD_TICKET_PREFIXES]).exists():
                sequence += 1
            lem_report.lem_number = f"{prefix}{sequence:06d}"
        lem_report.save()
    return lem_report
