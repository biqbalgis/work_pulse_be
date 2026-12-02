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

from workspaces.models import Workspace

from .models import LEMReport


class NumberTaken(Exception):
    """A typed number is already used by another ticket in the workspace."""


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
    """Give `lem_report` the next number of the `prefix` series (or `typed_number`, a full "FTF-100235" the user
    entered) and save it, with the workspace locked so no other ticket takes the same number in between."""
    with transaction.atomic():
        _lock_workspace(workspace)
        if typed_number:
            if LEMReport.all_objects.filter(project__workspace=workspace, lem_number=typed_number).exists():
                raise NumberTaken(typed_number)
            lem_report.lem_number = typed_number
        else:
            lem_report.lem_number = f"{prefix}{highest_number(workspace, prefix) + 1:06d}"
        lem_report.save()
    return lem_report
