"""
Dashboard reporting endpoints — GET /api/reports/dashboard/*

Admin widgets (hours-by-project, field-tickets, asset-costs) are filterable
by project / user / date range. Non-admin widgets are always scoped to the
requesting user.

"Field ticket" is not a separate model — it's an `LEMReport` row whose
`lem_number` starts with "FT" (the whole-day "FT-" series from
EnvisionLEMReportView, and the per-submission "FTF-" series from
EnvisionFieldTicketLEMFromPayloadView both represent an actual field ticket;
"CT-" is a Costing Ticket and plain "LEM-" is the generic/non-Envision path,
neither of which counts here). Each LEMReport's `time_entries` M2M is exactly
the entries that ticket covers, so hours/cost are computed from that link
rather than re-deriving it from project/date alone.
"""
from core.utils.envision_time import local_day_range
from datetime import datetime, timedelta
from decimal import Decimal

from django.db.models import Count, Max, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework import permissions
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from approvals.utils import get_week_bounds
from core.utils.workspace_utils import get_user_workspace_ids
from organization_asset.models import AssetUsage
from projects.models import Project
from time_entries.models import TimeEntry
from workspaces.models import WorkspaceMember
from rest_framework.exceptions import PermissionDenied
from user_permissions.access import has_perm

from projects.archive import before_archive, tickets_before_archive
from .models import LEMReport

FIELD_TICKET_LEM_PREFIX = "FT"  # matches both the "FT-" and "FTF-" series


def _resolve_workspace_ids(request, code=None):
    """The workspaces the dashboard covers: the caller's (a superuser picks one with ?workspace=). With `code`,
    only those where they have that permission — 403 if none."""
    user = request.user
    if user.is_superuser:
        workspace_id = request.GET.get("workspace")
        if not workspace_id:
            raise ValidationError({"workspace": "Workspace parameter is required for superusers."})
        return [workspace_id]
    workspace_ids = list(get_user_workspace_ids(user))
    if code:
        workspace_ids = [ws for ws in workspace_ids if has_perm(user, ws, code)]
        if not workspace_ids:
            raise PermissionDenied("You don't have permission to see the whole workspace on the dashboard.")
    return workspace_ids


def _resolve_date_range(request):
    date_from = request.GET.get("date_from")
    date_to = request.GET.get("date_to")
    if date_from and date_to:
        try:
            start = datetime.strptime(date_from, "%Y-%m-%d").date()
            end = datetime.strptime(date_to, "%Y-%m-%d").date()
        except ValueError:
            raise ValidationError({"date_from": "Use YYYY-MM-DD."})
        return start, end
    return get_week_bounds(timezone.localdate())


def _month_bounds(today):
    start = today.replace(day=1)
    next_month = (start + timedelta(days=32)).replace(day=1)
    return start, next_month - timedelta(days=1)


def _minutes_to_hours(minutes):
    return round((minutes or 0) / 60, 1)


class DashboardSummaryView(APIView):
    """GET /api/reports/dashboard/summary/ — role-aware KPI + activity snapshot, no filters."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        workspace_ids = _resolve_workspace_ids(request)
        start, end = get_week_bounds(timezone.localdate())

        # The whole-workspace view where they may see it (dashboard.view_all); otherwise just their own week.
        if not user.is_superuser:
            workspace_ids = [ws for ws in workspace_ids if has_perm(user, ws, "dashboard.view_all")]
        if not workspace_ids:
            return Response(self._member_summary(user, start, end))

        week_qs = before_archive(TimeEntry.objects).filter(
            workspace_id__in=workspace_ids, **local_day_range("start_time", start, end), is_deleted=False,
        )
        week_totals = week_qs.aggregate(total_minutes=Sum("duration"), total_entries=Count("id"))
        total_minutes = week_totals["total_minutes"] or 0
        total_entries = week_totals["total_entries"] or 0
        active_projects = Project.objects.filter(
            workspace_id__in=workspace_ids, is_active=True, is_deleted=False,
        ).count()

        most_active_rows = (
            week_qs.values("user_id", "user__first_name", "user__last_name")
            .annotate(minutes=Sum("duration"))
            .order_by("-minutes")[:5]
        )
        most_active = [
            {
                "user_id": str(r["user_id"]),
                "name": f"{r['user__first_name']} {r['user__last_name']}".strip(),
                "hours": _minutes_to_hours(r["minutes"]),
            }
            for r in most_active_rows
        ]

        fourteen_days_ago = timezone.now() - timedelta(days=14)
        active_recently = set(
            before_archive(TimeEntry.objects).filter(
                workspace_id__in=workspace_ids, start_time__gte=fourteen_days_ago, is_deleted=False,
            ).values_list("user_id", flat=True).distinct()
        )
        members = WorkspaceMember.objects.filter(
            workspace_id__in=workspace_ids, is_deleted=False, user__is_deleted=False, user__is_active=True,
        ).select_related("user")
        inactive_members = [m for m in members if m.user_id not in active_recently]

        # One aggregated query for every inactive member's last entry, instead
        # of one query per member.
        last_entry_by_user = {
            row["user_id"]: row["last"]
            for row in before_archive(TimeEntry.objects).filter(
                user_id__in=[m.user_id for m in inactive_members],
                workspace_id__in=workspace_ids,
                is_deleted=False,
            ).values("user_id").annotate(last=Max("start_time"))
        }

        inactive_users = []
        for m in inactive_members:
            last_start = last_entry_by_user.get(m.user_id)
            if last_start:
                days = (timezone.localdate() - timezone.localtime(last_start).date()).days
                status = f"No entries in {days} days"
            else:
                status = "Never logged time"
            inactive_users.append({"user_id": str(m.user_id), "name": m.user.get_full_name(), "status": status})

        return Response({
            "is_admin": True,
            "total_hours_week": _minutes_to_hours(total_minutes),
            "total_entries_week": total_entries,
            "active_projects": active_projects,
            "most_active": most_active,
            "inactive_users": inactive_users,
        })

    def _member_summary(self, user, start, end):
        # Everyone can log time on every active project of their workspace(s) — no assignment needed.
        project_ids = list(
            Project.objects.filter(
                is_active=True, is_deleted=False,
                workspace_id__in=WorkspaceMember.objects.filter(user=user).values("workspace_id"),
            ).values_list("id", flat=True)
        )
        rows = (
            before_archive(TimeEntry.objects).filter(
                user=user, project_id__in=project_ids, **local_day_range("start_time", start, end), is_deleted=False,
            ).values("project_id").annotate(minutes=Sum("duration"))
        )
        hours_by_project = {str(r["project_id"]): _minutes_to_hours(r["minutes"]) for r in rows}
        projects = Project.objects.filter(id__in=project_ids).values("id", "name")
        my_projects = [
            {
                "project_id": str(p["id"]),
                "project_name": p["name"],
                "hours": hours_by_project.get(str(p["id"]), 0),
            }
            for p in projects
        ]
        return {"is_admin": False, "my_projects_week": my_projects}


class DashboardHoursByProjectView(APIView):
    """GET /api/reports/dashboard/hours-by-project/ — admin only, filterable pie-chart data."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        workspace_ids = _resolve_workspace_ids(request, "dashboard.view_all")
        start, end = _resolve_date_range(request)

        qs = before_archive(TimeEntry.objects).filter(
            workspace_id__in=workspace_ids, **local_day_range("start_time", start, end), is_deleted=False,
        ).exclude(project__isnull=True)

        project_id = request.GET.get("project")
        if project_id:
            qs = qs.filter(project_id=project_id)
        user_id = request.GET.get("user")
        if user_id:
            qs = qs.filter(user_id=user_id)

        rows = (
            qs.values("project_id", "project__name")
            .annotate(minutes=Sum("duration"))
            .order_by("-minutes")
        )
        return Response([
            {
                "project_id": str(r["project_id"]),
                "project_name": r["project__name"],
                "hours": _minutes_to_hours(r["minutes"]),
            }
            for r in rows
        ])


class DashboardFieldTicketsView(APIView):
    """GET /api/reports/dashboard/field-tickets/ — admin only, filterable bar-chart data."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        workspace_ids = _resolve_workspace_ids(request, "dashboard.view_all")
        start, end = _resolve_date_range(request)

        lem_qs = tickets_before_archive(LEMReport.objects).filter(
            project__workspace_id__in=workspace_ids,
            lem_number__startswith=FIELD_TICKET_LEM_PREFIX,
            lem_date__range=[start, end],
            is_deleted=False,
        ).exclude(project__isnull=True).select_related("project").prefetch_related(
            # each entry's project too: is_billable_to_client reads it (was one query per entry)
            "time_entries__asset_usages", "time_entries__project", "ticket_equipment")

        project_id = request.GET.get("project")
        if project_id:
            lem_qs = lem_qs.filter(project_id=project_id)
        user_id = request.GET.get("user")
        if user_id:
            lem_qs = lem_qs.filter(time_entries__user_id=user_id).distinct()

        by_project = {}
        for lem in lem_qs:
            entries = list(lem.time_entries.all())
            if user_id:
                entries = [e for e in entries if str(e.user_id) == str(user_id)]
            if not entries:
                continue

            hours = sum((e.duration or 0) for e in entries) / Decimal(60)
            # Non-billable time shows its hours but no cost.
            billable_entries = [e for e in entries if e.is_billable_to_client]
            labor_cost = sum((e.cost or Decimal(0)) for e in billable_entries)
            asset_cost = sum(
                (au.cost or Decimal(0)) for e in billable_entries for au in e.asset_usages.all()
            )
            # The ticket's own Equipment list (not on anyone's time): on a billable project, under its operator.
            if lem.project.billable:
                asset_cost += sum(
                    (au.cost or Decimal(0)) for au in lem.ticket_equipment.all()
                    if not au.is_deleted and au.time_entry_id is None
                    and (not user_id or str(au.operator_id) == str(user_id))
                )

            bucket = by_project.setdefault(lem.project_id, {
                "project_id": str(lem.project_id),
                "project_name": lem.project.name,
                "tickets": 0,
                "hours": Decimal(0),
                "cost": Decimal(0),
            })
            bucket["tickets"] += 1
            bucket["hours"] += hours
            bucket["cost"] += labor_cost + asset_cost

        result = sorted(by_project.values(), key=lambda b: b["hours"], reverse=True)
        for r in result:
            r["hours"] = round(float(r["hours"]), 1)
            r["cost"] = round(float(r["cost"]), 2)
        return Response(result)


class DashboardAssetCostsView(APIView):
    """GET /api/reports/dashboard/asset-costs/ — admin only, per-project asset cost breakdown."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        workspace_ids = _resolve_workspace_ids(request, "dashboard.view_all")
        start, end = _resolve_date_range(request)

        qs = before_archive(AssetUsage.objects, prefix="time_entry__").filter(
            time_entry__workspace_id__in=workspace_ids,
            **local_day_range("time_entry__start_time", start, end),
            is_deleted=False,
        ).exclude(time_entry__project__isnull=True).select_related("asset", "time_entry__project")

        project_id = request.GET.get("project")
        if project_id:
            qs = qs.filter(time_entry__project_id=project_id)
        user_id = request.GET.get("user")
        if user_id:
            qs = qs.filter(time_entry__user_id=user_id)

        by_project = {}
        for usage in qs:
            if not usage.time_entry.is_billable_to_client:
                continue  # non-billable time carries no cost
            project = usage.time_entry.project
            bucket = by_project.setdefault(project.id, {
                "project_id": str(project.id),
                "project_name": project.name,
                "assets": {},
            })
            bucket["assets"].setdefault(usage.asset.name, Decimal(0))
            bucket["assets"][usage.asset.name] += usage.cost or Decimal(0)

        # Equipment entered in field tickets' Equipment lists (on the ticket, not anyone's time).
        # A line's day: its own (a multi-day ticket's line for one day), else the ticket's (first) day.
        ticket_qs = AssetUsage.objects.annotate(line_day=Coalesce("work_date", "lem_report__lem_date")).filter(
            time_entry__isnull=True, lem_report__isnull=False, lem_report__is_deleted=False,
            lem_report__project__workspace_id__in=workspace_ids, line_day__range=[start, end],
            lem_report__project__billable=True,
        ).select_related("asset", "lem_report__project")
        if project_id:
            ticket_qs = ticket_qs.filter(lem_report__project_id=project_id)
        if user_id:
            ticket_qs = ticket_qs.filter(operator_id=user_id)
        for usage in ticket_qs:
            project = usage.lem_report.project
            bucket = by_project.setdefault(project.id, {
                "project_id": str(project.id),
                "project_name": project.name,
                "assets": {},
            })
            bucket["assets"].setdefault(usage.asset.name, Decimal(0))
            bucket["assets"][usage.asset.name] += usage.cost or Decimal(0)

        result = []
        for bucket in by_project.values():
            items = [
                {"asset": name, "cost": round(float(cost), 2)}
                for name, cost in sorted(bucket["assets"].items(), key=lambda kv: kv[1], reverse=True)
            ]
            subtotal = sum(bucket["assets"].values())
            result.append({
                "project_id": bucket["project_id"],
                "project_name": bucket["project_name"],
                "items": items,
                "subtotal": round(float(subtotal), 2),
            })
        result.sort(key=lambda r: r["subtotal"], reverse=True)
        return Response(result)


class DashboardMyHoursByProjectView(APIView):
    """GET /api/reports/dashboard/my-hours-by-project/?period=week|month — non-admin, own hours per project."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        period = request.GET.get("period", "week")
        today = timezone.localdate()
        if period == "month":
            start, end = _month_bounds(today)
        else:
            start, end = get_week_bounds(today)

        rows = (
            before_archive(TimeEntry.objects).filter(
                user=request.user, **local_day_range("start_time", start, end), is_deleted=False,
            ).exclude(project__isnull=True)
            .values("project_id", "project__name")
            .annotate(minutes=Sum("duration"))
            .order_by("-minutes")
        )
        return Response([
            {
                "project_id": str(r["project_id"]),
                "project_name": r["project__name"],
                "hours": _minutes_to_hours(r["minutes"]),
            }
            for r in rows
        ])


class DashboardMyHoursByTaskView(APIView):
    """GET /api/reports/dashboard/my-hours-by-task/?project=<id> — non-admin, own hours by task this month."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        project_id = request.GET.get("project")
        if not project_id:
            raise ValidationError({"project": "This field is required."})

        today = timezone.localdate()
        start, end = _month_bounds(today)

        rows = (
            before_archive(TimeEntry.objects).filter(
                user=request.user, project_id=project_id, **local_day_range("start_time", start, end), is_deleted=False,
            ).exclude(task__isnull=True)
            .values("task_id", "task__name")
            .annotate(minutes=Sum("duration"))
            .order_by("-minutes")
        )
        return Response([
            {
                "task_id": str(r["task_id"]),
                "task_name": r["task__name"],
                "hours": _minutes_to_hours(r["minutes"]),
            }
            for r in rows
        ])
