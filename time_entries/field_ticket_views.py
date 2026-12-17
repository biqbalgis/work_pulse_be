from projects.models import Project
from user_permissions.drf import require
"""
Field Ticket Bulk Entry
POST /api/time_entries/field-ticket-entry/

An office user submits time entries on behalf of multiple field users in one
request. Each entry may include one or more assets.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Sum
from rest_framework import permissions, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from approvals.models import TimeEntryApproval, TimeEntryApprovalItem
from approvals.review import resubmit_entry
from approvals.utils import get_week_bounds
from core.utils import request_cache
from core.utils.envision_time import envision_local_to_utc
from core.utils.logger import log_activity
from organization_asset.models import AssetUsage, OrganizationAsset
from projects.role_utils import labour_cost, resolve_entry_role, resolve_project_workspace

from .models import TimeEntry
from .rules import ensure_not_future
from .serializers import FieldTicketEntrySerializer, resolve_quantity_used

User = get_user_model()


def _resolve_entry_values(data, existing_entry=None):
    """Validate one payload row and work out everything a TimeEntry needs from it: the target user and
    workspace, the job title and hourly rate (see projects.role_utils), the UTC start/end and the cost.
    Anyone in the project's workspace can be put on a ticket; no project role is needed. When revising, an
    entry that already has a job title/rate keeps it unless the payload names a different job title.
    Raises ValueError on anything that can't be saved."""

    # 1. Resolve target user
    target_user = User.objects.filter(id=data["user"]).first()
    if not target_user:
        raise ValueError(f"User {data['user']} not found.")

    # 2. Workspace — the project's own; the employee just has to be a member of it
    project_id = data["project"]
    try:
        workspace = resolve_project_workspace(target_user, project_id)

        # 3. Job title + hourly rate (see projects.role_utils); a revised entry keeps what it already has
        job_title_id = data.get("job_title") or (existing_entry.job_title_id if existing_entry else None)
        job_title_id, hourly_rate = resolve_entry_role(
            target_user, project_id, workspace, job_title_id, include_deleted_assignments=existing_entry is not None
        )
    except ValidationError as exc:
        detail = exc.detail
        raise ValueError(str(detail[0]) if isinstance(detail, list) else str(detail)) from exc
    if hourly_rate is None and existing_entry is not None:
        hourly_rate = existing_entry.hourly_rate
    # Rates typed on the ticket line win over the job-title rate.
    rt_rate, ot_rate = data.get("rt_rate"), data.get("ot_rate")
    # Labour billed as a rate (e.g. Forman): that line carries the amount, so the time itself bills nothing.
    if any(item.get("bills_labour") for item in data.get("assets") or []):
        rt_rate, ot_rate = Decimal("0"), Decimal("0")
    if rt_rate is not None:
        hourly_rate = Decimal(rt_rate)

    # 4. Build UTC-aware datetimes — Field Ticket times from the frontend
    # are always Mountain Time (Envision GEO), regardless of server TIME_ZONE.
    entry_date   = data["date"]
    try:
        ensure_not_future(entry_date)  # today or earlier, never a future date
    except ValidationError as exc:
        raise ValueError(str(exc.detail[0])) from exc
    end_date_val = data.get("end_date") or entry_date

    start_dt = envision_local_to_utc(entry_date, data["start_time"])
    end_dt = envision_local_to_utc(end_date_val, data["end_time"])

    # Travel time: its own hours and rate, not part of the time worked.
    tt_hours = Decimal(data.get("tt_hours") or 0)
    tt_rate = data.get("tt_rate")
    if tt_hours > 24:
        raise ValueError("Travel time can't be more than 24 hours.")
    if tt_hours > 0 and tt_rate is None:
        raise ValueError("Enter the TT rate for the travel time.")

    # A travel-only day has no time worked: it starts and ends at the same moment.
    if end_dt < start_dt or (end_dt == start_dt and tt_hours <= 0):
        raise ValueError("end_time must be after start_time." if tt_hours <= 0 or end_dt < start_dt
                         else "Enter the RT, OT or TT hours.")

    duration_secs  = (end_dt - start_dt).total_seconds()
    duration_hours = Decimal(duration_secs / 3600).quantize(Decimal("0.01"))

    # 5. Regular / overtime hours typed on the ticket: they must add up to the time worked.
    rt_hours, ot_hours = data.get("rt_hours"), data.get("ot_hours")
    if rt_hours is not None or ot_hours is not None:
        rt_hours, ot_hours = Decimal(rt_hours or 0), Decimal(ot_hours or 0)
        if abs((rt_hours + ot_hours) - duration_hours) > Decimal("0.01"):
            raise ValueError(f"Regular ({rt_hours}) + overtime ({ot_hours}) hours must add up to the "
                             f"{duration_hours} hours worked.")

    travel = (tt_hours * Decimal(tt_rate or 0)).quantize(Decimal("0.01")) if tt_hours > 0 else Decimal("0")
    return {
        "user": target_user,
        "workspace": workspace,
        "job_title_id": job_title_id,
        "hourly_rate": hourly_rate,
        "start_dt": start_dt,
        "end_dt": end_dt,
        "duration_minutes": int(duration_secs // 60),
        "duration_hours": duration_hours,
        "rt_hours": rt_hours,
        "ot_hours": ot_hours,
        "rt_rate": Decimal(rt_rate) if rt_rate is not None else None,
        "ot_rate": Decimal(ot_rate) if ot_rate is not None else None,
        "tt_hours": tt_hours if tt_hours > 0 else None,
        "tt_rate": Decimal(tt_rate) if tt_hours > 0 else None,
        # Labour (RT x RT rate + OT x OT rate, or the job-title rate) plus the travel time.
        "cost": (
            (Decimal(rt_hours or 0) * Decimal(rt_rate or 0) + Decimal(ot_hours or 0) * Decimal(ot_rate or 0))
            .quantize(Decimal("0.01"))
            if rt_rate is not None or ot_rate is not None
            else labour_cost(duration_hours, hourly_rate)
        ) + travel,
    }


def _create_asset_usages(time_entry, assets, duration_hours):
    labour_lines = [item for item in assets if item.get("bills_labour")]
    if len(labour_lines) > 1:
        raise ValueError("A person's labour can be billed as one rate only.")
    for asset_item in assets:
        asset = OrganizationAsset.objects.filter(id=asset_item["asset_id"], workspace_id=time_entry.workspace_id).first()
        if not asset:
            raise ValueError(f"Asset {asset_item['asset_id']} not found.")
        bills_labour = bool(asset_item.get("bills_labour"))
        if asset.charge_type == "percentage":
            raise ValueError(f"{asset.name} is a percentage: pick it as a one-employee ticket's admin fee, not on a line.")
        if bills_labour and (asset.is_equipment or asset.charge_type != "hourly"):
            raise ValueError(f"{asset.name} can't be used as a labour rate: pick an hourly rate such as a classification.")

        parts = {f"{p}_quantity": asset_item.get(f"{p}_quantity") for p in ("rt", "ot", "dt")}
        typed = asset.charge_type == "hourly" and any(v is not None for v in parts.values())
        usage = AssetUsage.objects.create(
            time_entry=time_entry,
            asset=asset,
            # Typed RT / OT / DT hours: the item's hours are their sum, each part charged at its own rate.
            quantity_used=(sum((Decimal(v or 0) for v in parts.values()), Decimal("0")) if typed
                           else resolve_quantity_used(asset_item)),
            **({k: Decimal(v or 0) for k, v in parts.items()} if typed else {}),
            # Rates typed on the line (blank: the item's own rates).
            **{f"{p}_rate": Decimal(asset_item[f"{p}_rate"]) for p in ("rt", "ot")
               if asset_item.get(f"{p}_rate") is not None},
            bills_labour=bills_labour,
        )
        usage.cost = usage.calculate_cost(duration_hours)
        usage.save()


def sync_approval_total(approval):
    """Recompute an approval's total_hours from its entries that are still active."""
    total_minutes = (
        TimeEntryApprovalItem.objects
        .filter(approval=approval, time_entry__is_deleted=False)
        .aggregate(total=Sum('time_entry__duration'))
        ['total'] or 0
    )
    approval.total_hours = Decimal(total_minutes) / Decimal(60)
    approval.save(update_fields=["total_hours"])


def _approve_entry_in_week(request, time_entry, workspace, user, entry_date):
    """Attach the entry to the user's weekly approval (created if needed) as an approved item."""
    start_week, end_week = get_week_bounds(entry_date)
    approval, _ = TimeEntryApproval.objects.get_or_create(
        workspace=workspace,
        user=user,
        start_date=start_week,
        end_date=end_week,
        defaults={"status": "submitted", "created_by": user},
    )
    TimeEntryApprovalItem.objects.create(
        approval=approval,
        time_entry=time_entry,
        approved=True,
        created_by=request.user,
    )
    return approval


@transaction.atomic
def create_field_ticket_entry(request, data):
    """Validate, create one TimeEntry + its AssetUsages, wire up approval.

    Shared by FieldTicketBulkEntryView and any other endpoint that accepts
    the same per-entry payload shape (e.g. the Envision "field ticket LEM
    from payload" endpoint).
    """
    values = _resolve_entry_values(data)
    entry_date = data["date"]

    # 5. Save TimeEntry. The project is read once per request and handed over as an object, so saving the entry
    # doesn't load it again for every row of a ticket (TimeEntry.save checks the project's billable flag).
    project = request_cache.remember(("field-ticket-project", str(data["project"])),
                                     lambda: Project.objects.get(id=data["project"]))
    time_entry = TimeEntry.objects.create(
        user=values["user"],
        workspace=values["workspace"],
        project=project,
        job_title_id=values["job_title_id"],
        task_id=data.get("task"),
        description=data.get("description", ""),
        start_time=values["start_dt"],
        end_time=values["end_dt"],
        duration=values["duration_minutes"],
        hourly_rate=values["hourly_rate"],
        cost=values["cost"],
        rt_hours=values["rt_hours"],
        ot_hours=values["ot_hours"],
        rt_rate=values["rt_rate"],
        ot_rate=values["ot_rate"],
        tt_hours=values["tt_hours"],
        tt_rate=values["tt_rate"],
        billable=data.get("billable", False),
        meals=data.get("meals", False),
        hotels=data.get("hotels", False),
        created_by=request.user,
    )

    # 6. Save AssetUsages
    _create_asset_usages(time_entry, data.get("assets", []), values["duration_hours"])

    # 7. Activity log
    log_activity(
        request.user,
        action="CREATE",
        model_name="TimeEntry",
        object_id=time_entry.id,
        request=request,
    )

    # 8. Auto-approval, keeping total_hours on the approval in sync
    approval = _approve_entry_in_week(request, time_entry, values["workspace"], values["user"], entry_date)
    sync_approval_total(approval)

    return time_entry


@transaction.atomic
def update_field_ticket_entry(request, time_entry, data):
    """Apply a payload row to an existing field-ticket TimeEntry (a revision edit).

    Admin override: the entry's lock and its approval do not stop the edit — the approval simply gets its
    total recalculated (and the entry moved to another weekly approval if its employee or week changed).
    Asset usages are replaced by the ones in the payload. Returns the approvals whose totals were touched
    (already synced).
    """
    values = _resolve_entry_values(data, existing_entry=time_entry)
    entry_date = data["date"]

    time_entry.user = values["user"]
    time_entry.workspace = values["workspace"]
    time_entry.project_id = data["project"]
    time_entry.job_title_id = values["job_title_id"]
    time_entry.task_id = data.get("task")
    time_entry.description = data.get("description", "")
    time_entry.start_time = values["start_dt"]
    time_entry.end_time = values["end_dt"]
    time_entry.duration = values["duration_minutes"]
    time_entry.hourly_rate = values["hourly_rate"]
    time_entry.cost = values["cost"]
    time_entry.rt_hours = values["rt_hours"]
    time_entry.ot_hours = values["ot_hours"]
    time_entry.rt_rate = values["rt_rate"]
    time_entry.ot_rate = values["ot_rate"]
    time_entry.tt_hours = values["tt_hours"]
    time_entry.tt_rate = values["tt_rate"]
    time_entry.billable = data.get("billable", False)
    time_entry.meals = data.get("meals", False)
    time_entry.hotels = data.get("hotels", False)
    time_entry.save()

    for usage in list(time_entry.asset_usages.all()):
        usage.delete()
    _create_asset_usages(time_entry, data.get("assets", []), values["duration_hours"])

    log_activity(
        request.user,
        action="UPDATE",
        model_name="TimeEntry",
        object_id=time_entry.id,
        request=request,
    )

    # Re-home the entry if the employee or week no longer matches its approval.
    start_week, end_week = get_week_bounds(entry_date)
    touched = []
    keep = None
    for item in TimeEntryApprovalItem.objects.filter(time_entry=time_entry).select_related("approval"):
        approval = item.approval
        if (
            keep is None
            and approval.user_id == values["user"].id
            and approval.start_date == start_week
            and approval.end_date == end_week
        ):
            keep = item
            if item.status == TimeEntryApprovalItem.STATUS_REJECTED:
                resubmit_entry(time_entry)
            touched.append(approval)
        else:
            item.delete()
            touched.append(approval)
    if keep is None:
        touched.append(_approve_entry_in_week(request, time_entry, values["workspace"], values["user"], entry_date))

    synced = {approval.pk: approval for approval in touched}
    for approval in synced.values():
        if TimeEntryApprovalItem.objects.filter(approval=approval).exists():
            sync_approval_total(approval)
        else:
            approval.delete()
    return list(synced.values())


class FieldTicketBulkEntryView(APIView):
    """
    Bulk-create time entries (with optional assets) for multiple field users.

    The authenticated caller must be a workspace member (office user).
    Each item in the array is saved as one TimeEntry for the specified user.

    Request body — array of entry objects:
    [
        {
            "user":        "<uuid>",
            "project":     "<uuid>",
            "job_title":   "<uuid>",
            "task":        "<uuid | null>",          // optional
            "date":        "YYYY-MM-DD",
            "end_date":    "YYYY-MM-DD",             // optional, defaults to date
            "start_time":  "HH:MM",
            "end_time":    "HH:MM",
            "description": "...",                    // optional
            "billable":    false,
            "meals":       false,
            "hotels":      false,
            "assets": [                              // optional
                { "asset_id": "<uuid>", "quantity_used": 2.0 }
            ]
        },
        ...
    ]
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = FieldTicketEntrySerializer(data=request.data, many=True)
        serializer.is_valid(raise_exception=True)

        created_entries = []
        errors = []

        for index, data in enumerate(serializer.validated_data):
            try:
                # Entering crew time on a field ticket needs "Create field tickets" (or "Add time for others") in
                # the project's workspace; your own time needs neither.
                if str(data["user"]) != str(request.user.id):
                    workspace_id = Project.objects.filter(id=data["project"]).values_list("workspace_id", flat=True).first()
                    require(request.user, workspace_id, ("field_tickets.add", "timesheet.add_all"),
                            "You don't have permission to enter time for other people.")
                created = create_field_ticket_entry(request, data)
                created_entries.append(str(created.id))
            except Exception as exc:
                errors.append({"index": index, "error": str(exc)})

        resp_status = 201 if not errors else 207
        return Response(
            {
                "success_count": len(created_entries),
                "created_ids":   created_entries,
                "error_count":   len(errors),
                "errors":        errors,
            },
            status=resp_status,
        )


class FixMissingApprovalsView(APIView):
    """
    POST /api/time_entries/fix-missing-approvals/

    Admin / superuser only.
    Backfills TimeEntryApproval + TimeEntryApprovalItem for every TimeEntry
    that has no approval record.

    Optional body params:
        user_id  (uuid)  — limit fix to one user
        dry_run  (bool)  — if true, returns what WOULD be fixed without saving
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        # People who approve time (approvals.approve) somewhere, or superusers.
        from user_permissions.access import workspaces_with
        if not (request.user.is_superuser or workspaces_with(request.user, "approvals.approve")):
            return Response({"error": "Only people who approve time can run this fix."}, status=403)

        dry_run    = request.data.get("dry_run", False)
        user_id    = request.data.get("user_id")

        orphaned_qs = (
            TimeEntry.objects
            .filter(is_deleted=False)
            .exclude(
                id__in=TimeEntryApprovalItem.objects.values_list("time_entry_id", flat=True)
            )
            .select_related("user", "workspace")
            .order_by("user_id", "start_time")
        )

        if user_id:
            orphaned_qs = orphaned_qs.filter(user_id=user_id)

        fixed   = []
        skipped = []

        for entry in orphaned_qs:
            user      = entry.user
            workspace = entry.workspace

            if not workspace:
                wm = WorkspaceMember.objects.filter(user=user).first()
                if not wm:
                    skipped.append({"entry_id": str(entry.id), "reason": "No workspace membership."})
                    continue
                workspace = wm.workspace

            entry_date           = entry.start_time.date()
            start_week, end_week = get_week_bounds(entry_date)

            record = {
                "entry_id":   str(entry.id),
                "user":       user.get_full_name(),
                "date":       str(entry_date),
                "week_start": str(start_week),
                "week_end":   str(end_week),
            }

            if dry_run:
                fixed.append(record)
                continue

            try:
                with transaction.atomic():
                    approval, created = TimeEntryApproval.objects.get_or_create(
                        workspace=workspace,
                        user=user,
                        start_date=start_week,
                        end_date=end_week,
                        defaults={"status": "submitted", "created_by": user},
                    )
                    TimeEntryApprovalItem.objects.create(
                        approval=approval,
                        time_entry=entry,
                        approved=True,
                        created_by=request.user,
                    )
                    total_minutes = (
                        TimeEntryApprovalItem.objects
                        .filter(approval=approval, time_entry__is_deleted=False)
                        .aggregate(total=Sum("time_entry__duration"))["total"] or 0
                    )
                    approval.total_hours = Decimal(total_minutes) / Decimal(60)
                    approval.save(update_fields=["total_hours"])

                record["approval_id"]      = str(approval.id)
                record["approval_created"] = created
                fixed.append(record)

            except Exception as exc:
                skipped.append({"entry_id": str(entry.id), "reason": str(exc)})

        return Response({
            "dry_run":       dry_run,
            "fixed_count":   len(fixed),
            "skipped_count": len(skipped),
            "fixed":         fixed,
            "skipped":       skipped,
        })
