"""
Bulk timesheet entry (Admin Timesheet -> Bulk entry): someone with "Add time for others" types one person's regular
and overtime hours for several days at once.

  GET  time_entries/bulk-hours/?user=<id>&date_from=YYYY-MM-DD&date_to=YYYY-MM-DD
       -> {"days": {"YYYY-MM-DD": hours already logged}} so the form can warn about days that already have time.
  POST time_entries/bulk-hours/
       {"user": <id>, "project": <id or null>, "task": <id or null>,
        "rows": [{"date": "YYYY-MM-DD", "rt_hours": 8, "ot_hours": 2, "description": ""}, ...]}
       -> 201 {"created": n, "ids": [...]}; all rows are saved, or none (400 {"error", "row"}).

Each row becomes one timesheet entry for that person with exactly the RT / OT typed (the 8-hour rule doesn't
re-split them). No rates, no equipment, not billable, not on a field ticket: the hours count toward the person's
timesheet (payroll, approvals, reports). The project is optional: blank puts the time on the person's timesheet with
no project; with a project, the task defaults to its "General" task. Labour cost comes from the job-title rate as for
any timesheet time (none without a project).
"""

from datetime import date as date_cls, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from approvals.models import TimeEntryApproval, TimeEntryApprovalItem
from approvals.review import refresh_week_status
from approvals.utils import get_week_bounds
from core.utils.envision_time import envision_local_to_utc, local_day_range, utc_to_envision_local
from core.utils.logger import log_activity
from core.utils.pay_rules import entry_day
from core.utils.workspace_utils import resolve_target_user
from tasks.models import Task
from projects.role_utils import labour_cost, resolve_entry_role, resolve_project_workspace
from user_permissions.drf import require
from workspaces.models import WorkspaceMember

from .field_ticket_views import sync_approval_total
from .models import TimeEntry
from .rules import ensure_not_future

PERMISSION = "timesheet.add_all"
NO_PERMISSION = "You don't have permission to add time for other people."
MAX_ROWS = 62
DAY_START = time(7, 0)  # a day's first entry starts at 7:00 Mountain time
ZERO = Decimal("0")
HUNDREDTH = Decimal("0.01")


class BulkHoursError(Exception):
    def __init__(self, message, row=None):
        super().__init__(message)
        self.message, self.row = message, row


def _target(request, user_id):
    """(person, workspace) for the timesheet being filled; the caller needs "Add time for others" there."""
    from rest_framework.exceptions import ValidationError

    if not user_id:
        raise ValidationError("Select the employee first.")
    person, workspace = resolve_target_user(request.user, user_id, PERMISSION, NO_PERMISSION)
    if workspace is None:  # their own timesheet: their first workspace
        member = WorkspaceMember.objects.filter(user=person, workspace__is_deleted=False).first()
        if member is None:
            raise ValidationError("This person isn't in a workspace.")
        workspace = member.workspace
    require(request.user, workspace.pk, PERMISSION, NO_PERMISSION)
    return person, workspace


def _parse_date(value, label="date"):
    try:
        return date_cls.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise BulkHoursError(f"Enter a valid {label} (YYYY-MM-DD).")


def _hours(value, label):
    if value in (None, ""):
        return ZERO
    try:
        hours = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise BulkHoursError(f"{label} must be a number.")
    if not hours.is_finite() or hours < 0:
        raise BulkHoursError(f"{label} can't be negative.")
    if hours > 24:
        raise BulkHoursError(f"{label} can't be more than 24.")
    if hours != hours.quantize(HUNDREDTH):
        raise BulkHoursError(f"{label} can have at most 2 decimals.")
    return hours


def logged_hours(person, date_from, date_to):
    """{date: hours already on the person's timesheet} for the days in [date_from, date_to]."""
    days = {}
    entries = TimeEntry.objects.filter(
        user=person, is_deleted=False, **local_day_range("start_time", date_from, date_to)
    ).only("start_time", "duration")
    for entry in entries:
        day = entry_day(entry)
        days[day] = days.get(day, ZERO) + (Decimal(entry.duration or 0) / 60)
    return days


def _start_for(person, day):
    """Where a new entry on `day` starts: after the person's last entry that day, else 7:00 (Mountain)."""
    last = (TimeEntry.objects.filter(user=person, is_deleted=False, **local_day_range("start_time", day, day))
            .exclude(end_time=None).order_by("-end_time").values_list("end_time", flat=True).first())
    if last is not None and utc_to_envision_local(last).date() == day:
        return last
    return envision_local_to_utc(day, DAY_START)


def _project_and_task(person, workspace, project_id, task_id):
    if not project_id:
        if task_id:
            raise BulkHoursError("Pick a project for that task, or clear the task.")
        return None, None
    project_workspace = resolve_project_workspace(person, project_id)
    if project_workspace.pk != workspace.pk:
        raise BulkHoursError("That project isn't in this person's workspace.")
    tasks = Task.objects.filter(project_id=project_id)
    if task_id:
        task = tasks.filter(id=task_id).first()
        if task is None:
            raise BulkHoursError("That task isn't on the project.")
    else:
        task = tasks.filter(name__iexact="General").first()
    return project_workspace, task


def _rows(raw_rows):
    if not isinstance(raw_rows, list) or not raw_rows:
        raise BulkHoursError("Add at least one day.")
    if len(raw_rows) > MAX_ROWS:
        raise BulkHoursError(f"Enter at most {MAX_ROWS} days at once.")
    rows, seen = [], set()
    for index, raw in enumerate(raw_rows):
        try:
            if not isinstance(raw, dict):
                raise BulkHoursError("Each day needs a date and hours.")
            day = _parse_date(raw.get("date"))
            ensure_not_future(day)
            if day in seen:
                raise BulkHoursError(f"{day:%b %d, %Y} is on the form twice.")
            seen.add(day)
            rt = _hours(raw.get("rt_hours"), "RT hours")
            ot = _hours(raw.get("ot_hours"), "OT hours")
            if rt + ot <= 0:
                raise BulkHoursError("Enter RT or OT hours.")
            if rt + ot > 24:
                raise BulkHoursError("A day can't have more than 24 hours.")
            description = str(raw.get("description") or "").strip()[:1000]
        except BulkHoursError as error:
            error.row = index
            raise
        except Exception as error:  # ensure_not_future's ValidationError
            detail = getattr(error, "detail", None)
            message = detail[0] if isinstance(detail, list) and detail else str(detail or error)
            raise BulkHoursError(str(message), index)
        rows.append({"date": day, "rt": rt, "ot": ot, "description": description})
    return rows


class BulkHoursView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        person, _workspace = _target(request, request.query_params.get("user"))
        try:
            date_from = _parse_date(request.query_params.get("date_from"), "start date")
            date_to = _parse_date(request.query_params.get("date_to"), "end date")
        except BulkHoursError as error:
            return Response({"error": error.message}, status=status.HTTP_400_BAD_REQUEST)
        if date_to < date_from or (date_to - date_from).days > 366:
            return Response({"error": "Pick a range of at most a year."}, status=status.HTTP_400_BAD_REQUEST)
        days = logged_hours(person, date_from, date_to)
        return Response({"days": {d.isoformat(): float(h.quantize(HUNDREDTH)) for d, h in sorted(days.items())}})

    def post(self, request):
        body = request.data if isinstance(request.data, dict) else {}
        person, workspace = _target(request, body.get("user"))
        try:
            rows = _rows(body.get("rows"))
            project_workspace, task = _project_and_task(person, workspace, body.get("project"), body.get("task"))
        except BulkHoursError as error:
            return Response({"error": error.message, "row": error.row}, status=status.HTTP_400_BAD_REQUEST)

        project_id = body.get("project") or None
        job_title_id, hourly_rate = resolve_entry_role(person, project_id, workspace)
        created = []
        weeks = {}
        with transaction.atomic():
            for row in rows:
                hours = row["rt"] + row["ot"]
                start = _start_for(person, row["date"])
                minutes = int((hours * 60).to_integral_value())
                entry = TimeEntry.objects.create(
                    user=person,
                    workspace=workspace,
                    project_id=project_id,
                    task=task,
                    job_title_id=job_title_id,
                    description=row["description"],
                    start_time=start,
                    end_time=start + timedelta(minutes=minutes),
                    duration=minutes,
                    rt_hours=row["rt"],
                    ot_hours=row["ot"],
                    hourly_rate=hourly_rate,
                    cost=labour_cost(hours, hourly_rate),  # repriced with the OT premium by the save signal
                    billable=False,
                    created_by=request.user,
                )
                week_start, week_end = get_week_bounds(row["date"])
                approval, _ = TimeEntryApproval.objects.get_or_create(
                    workspace=workspace, user=person, start_date=week_start, end_date=week_end,
                    defaults={"status": "submitted", "created_by": request.user},
                )
                TimeEntryApprovalItem.objects.create(
                    approval=approval, time_entry=entry, approved=True, created_by=request.user,
                )
                weeks[approval.pk] = approval
                log_activity(request.user, action="CREATE", model_name="TimeEntry", object_id=entry.id,
                             request=request)
                created.append(str(entry.id))
            # Each touched week's hours, and an approved week with new time waits for review again.
            for approval in weeks.values():
                sync_approval_total(approval)
                refresh_week_status(approval)
        return Response({"created": len(created), "ids": created}, status=status.HTTP_201_CREATED)
