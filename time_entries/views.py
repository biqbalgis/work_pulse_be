from core.utils.envision_time import local_day_range
from django.db import transaction
from django.db.models import Q
from user_permissions.access import has_perm, workspaces_with
from user_permissions.drf import require
from rest_framework import viewsets, permissions, status
from rest_framework.response import Response
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError, PermissionDenied
from rest_framework.views import APIView
from django.db.models import Count, Prefetch, Sum
from django.db.models.functions import TruncDate
from zoneinfo import ZoneInfo
from collections import defaultdict
from decimal import Decimal
from datetime import datetime, date, timedelta
from uuid import UUID
from django.utils import timezone
from django.contrib.auth import get_user_model


from approvals.models import TimeEntryApprovalItem, TimeEntryApproval
from approvals.review import refresh_week_status, resubmit_entry
from core.utils.pay_rules import split_entries
from approvals.utils import get_week_bounds
from reports.models import LEMReport
from .models import APPROVED_LOCK_MESSAGE, TimeEntry, entry_delete_block
from .serializers import (
    TimeEntrySerializer,
    BulkTimeEntrySerializer,
    BulkTimeEntryEditSerializer,
    BulkTimeEntryOutputSerializer,
    resolve_quantity_used,
)
from projects.archive import ensure_open
from .rules import ensure_not_future
from projects.role_utils import labour_cost, resolve_entry_role, resolve_project_workspace
from workspaces.models import WorkspaceMember
from core.utils.logger import log_activity
from core.utils.workspace_utils import resolve_target_user


class TimeEntryViewSet(viewsets.ModelViewSet):
    serializer_class = TimeEntrySerializer
    permission_classes = [permissions.IsAuthenticated]

    # ?pagination=false returns every matching entry in one response. Time entries are the biggest table, so that
    # is only allowed for a bounded date range (the timesheet asks for one week); without one, or for a longer
    # range, the list is paged as usual instead of returning everything.
    MAX_UNPAGED_DAYS = 62

    def paginate_queryset(self, queryset):
        if self.request.query_params.get('pagination') == 'false' and self._unpaged_range_ok():
            return None
        return super().paginate_queryset(queryset)

    def _unpaged_range_ok(self):
        params = self.request.query_params
        try:
            start = datetime.strptime(str(params.get("start_date") or "").split("T")[0], "%Y-%m-%d").date()
            end = datetime.strptime(str(params.get("end_date") or "").split("T")[0], "%Y-%m-%d").date()
        except ValueError:
            return False
        return 0 <= (end - start).days < self.MAX_UNPAGED_DAYS

    # -----------------------------------------------------
    # ✔ FILTER BY WORKSPACE FOR SECURITY
    # -----------------------------------------------------
    def get_queryset(self):
        user = self.request.user
        user_id_param = self.request.query_params.get("user")

        if user.is_superuser:
            queryset = TimeEntry.objects.filter(is_deleted=False)
        else:
            # Everyone sees their own time; other people's only in workspaces where they may view everyone's time
            # (timesheet.view_all).
            workspace_ids = WorkspaceMember.objects.filter(user=user, is_active=True).values_list("workspace_id", flat=True)
            view_all = workspaces_with(user, "timesheet.view_all") or set()
            queryset = TimeEntry.objects.filter(workspace_id__in=workspace_ids, is_deleted=False).filter(
                Q(user=user) | Q(workspace_id__in=view_all)
            )
            if not view_all and user_id_param and str(user_id_param) != str(user.id):
                # A ?user=<uuid> for someone else is refused, not silently swapped in.
                raise PermissionDenied("You don't have permission to view other people's time.")

        if user_id_param:
            queryset = queryset.filter(user_id=user_id_param)

        queryset = self._filter_by_date_range(queryset).select_related("task", "project")
        if getattr(self, "action", None) == "list":
            # the list serializer reads each entry's asset usages and each usage's asset; fetching them in two
            # queries for the whole page replaces one-or-more queries per entry (writes/retrieve are unaffected)
            queryset = queryset.prefetch_related(
                "asset_usages__asset",
                Prefetch(
                    "timeentryapprovalitem_set",
                    queryset=TimeEntryApprovalItem.objects.select_related("decided_by"),
                ),
                "lem_reports__time_entries",
            )
        return queryset

    def _filter_by_date_range(self, queryset):
        """Apply ?start_date=&end_date= as an inclusive range on start_time's date.
        Accepts plain YYYY-MM-DD or a full ISO datetime (any time component is ignored).
        """
        start_date_param = self.request.query_params.get("start_date")
        end_date_param = self.request.query_params.get("end_date")

        if not start_date_param and not end_date_param:
            return queryset

        if not start_date_param:
            start_date_param = end_date_param
        if not end_date_param:
            end_date_param = start_date_param

        try:
            start_date = datetime.strptime(str(start_date_param).split("T")[0], "%Y-%m-%d").date()
            end_date = datetime.strptime(str(end_date_param).split("T")[0], "%Y-%m-%d").date()
        except ValueError:
            raise ValidationError("start_date/end_date must be in YYYY-MM-DD format.")

        return queryset.filter(**local_day_range("start_time", start_date, end_date))

    # -----------------------------------------------------
    # ✔ OVERRIDE CREATE — CALCULATE RATE, COST, DURATION
    # -----------------------------------------------------

    def perform_create(self, serializer):
        # An admin may add time to another employee's timesheet by sending "for_user"; the entry then
        # belongs to that employee (rate, approval week, 24h checks) and records the admin as its creator.
        actor = self.request.user
        user, target_workspace = resolve_target_user(actor, self.request.data.get("for_user"))

        # -------------  EXISTING CODE (untouched) --------------
        if target_workspace is not None:
            workspace = target_workspace
        else:
            wm = WorkspaceMember.objects.filter(user=user).first()
            if not wm:
                raise ValidationError("You are not a member of any workspace.")
            workspace = wm.workspace

        project = serializer.validated_data.get("project")
        job_title = serializer.validated_data.get("job_title")
        if project is None:
            raise ValidationError("project is required.")

        # Everyone in the project's workspace may log time on it; no assignment or project role is needed.
        workspace = resolve_project_workspace(user, project.id)
        job_title_id, hourly_rate = resolve_entry_role(
            user, project.id, workspace, job_title.id if job_title else None
        )

        start_time = serializer.validated_data["start_time"]
        end_time = serializer.validated_data["end_time"]
        ensure_not_future(timezone.localtime(start_time).date())

        if end_time <= start_time:
            raise ValidationError("end_time must be after start_time.")

        duration_seconds = (end_time - start_time).total_seconds()
        duration_hours = Decimal(duration_seconds / 3600).quantize(Decimal("0.01"))
        cost = labour_cost(duration_hours, hourly_rate)

        # Save time entry (the default job title is filled in when the form sent none)
        extra_fields = {} if job_title else {"job_title_id": job_title_id}
        time_entry = serializer.save(
            user=user,
            workspace=workspace,
            created_by=actor,
            hourly_rate=hourly_rate,
            cost=cost,
            duration=int(duration_seconds // 60),
            **extra_fields,
        )

        # Log activity
        log_activity(
            actor,
            action="CREATE",
            model_name="TimeEntry",
            object_id=time_entry.id,
            request=self.request
        )

        # -------------  ✓ ADD THIS BLOCK (ASSET SAVE) --------------
        from organization_asset.models import OrganizationAsset, AssetUsage
        assets_data = serializer.validated_data.get("asset_inputs", [])


        for item in assets_data:
            asset = OrganizationAsset.objects.get(id=item["asset_id"], workspace_id=time_entry.workspace_id)  # own organization only

            usage = AssetUsage.objects.create(
                time_entry=time_entry,
                asset=asset,
                quantity_used=resolve_quantity_used(item)  # optional
            )
            usage.cost = usage.calculate_cost(duration_hours)  # cost based on duration or qty
            usage.save()
        # -------------  ✓ END OF ASSET BLOCK --------------

        # -------------  NEW AUTO-APPROVAL CODE --------------
        entry_date = timezone.localtime(time_entry.start_time).date()  # Mountain-time day
        start_week, end_week = get_week_bounds(entry_date)

        approval, created = TimeEntryApproval.objects.get_or_create(
            workspace=workspace,
            user=user,
            start_date=start_week,
            end_date=end_week,
            defaults={
                "status": "submitted",
                "created_by": actor,
            }
        )

        TimeEntryApprovalItem.objects.create(
            approval=approval,
            time_entry=time_entry,
            approved=True,
            created_by=actor
        )

        return time_entry

    def perform_update(self, serializer):
        entry = self.get_object()
        if entry.user_id != self.request.user.id:
            require(self.request.user, entry.workspace_id, "timesheet.edit_all",
                    "You don't have permission to edit other people's time.")
        old_start_time = entry.start_time

        reason = entry.timesheet_lock_reason()
        if reason:
            raise ValidationError(reason)
        ensure_open(entry.project)  # time on an archived project stays as it was
        # Approved time is locked (an approver rejects it first to unlock it).
        if entry.is_locked:
            raise ValidationError(APPROVED_LOCK_MESSAGE)

        validated_data = serializer.validated_data
        project = validated_data.get("project", entry.project)
        job_title = validated_data.get("job_title", entry.job_title)
        start_time = validated_data.get("start_time", entry.start_time)
        if "start_time" in validated_data:
            ensure_not_future(timezone.localtime(start_time).date())
        end_time = validated_data.get("end_time", entry.end_time)

        if end_time and end_time <= start_time:
            raise ValidationError("end_time must be after start_time.")

        hourly_rate = entry.hourly_rate
        cost = entry.cost
        duration_minutes = entry.duration
        duration_hours_decimal = Decimal(duration_minutes) / Decimal("60")

        if end_time:
            duration_seconds = (end_time - start_time).total_seconds()
            duration_minutes = int(duration_seconds // 60)
            duration_hours_decimal = Decimal(duration_seconds / 3600).quantize(Decimal("0.01"))

        job_title_id = job_title.id if job_title else None
        if project and end_time:
            if validated_data.get("project") is not None and validated_data["project"] != entry.project:
                resolve_project_workspace(entry.user, project.id)  # moving it to another project: same workspace rule
            # include_deleted_assignments: editing an old entry must still resolve the rate that was actually in
            # effect even if that assignment has since been soft-deleted. With no rate found anywhere the entry
            # simply keeps the rate it was recorded with.
            job_title_id, resolved_rate = resolve_entry_role(
                entry.user, project.id, entry.workspace, job_title_id, include_deleted_assignments=True
            )
            if resolved_rate is not None:
                hourly_rate = resolved_rate
            cost = labour_cost(duration_hours_decimal, hourly_rate)

        # Save editable fields first, then force derived fields onto the model.
        updated_entry = serializer.save()
        resubmit_entry(updated_entry)
        updated_entry.duration = duration_minutes
        updated_entry.hourly_rate = hourly_rate
        updated_entry.cost = cost
        update_fields = ["duration", "hourly_rate", "cost"]
        if updated_entry.job_title_id is None and job_title_id is not None:
            updated_entry.job_title_id = job_title_id
            update_fields.append("job_title")
        updated_entry.save(update_fields=update_fields)

        # ---- Handle asset update ----
        assets_data = validated_data.get("asset_inputs", None)

        if assets_data is not None:
            from organization_asset.models import OrganizationAsset, AssetUsage

            # Delete existing usage to replace with new one
            AssetUsage.objects.filter(time_entry=entry).delete()

            for item in assets_data:
                asset = OrganizationAsset.objects.get(id=item["asset_id"], workspace_id=entry.workspace_id)  # own organization only

                usage = AssetUsage.objects.create(
                    time_entry=entry,
                    asset=asset,
                    quantity_used=resolve_quantity_used(item)
                )
                usage.cost = usage.calculate_cost(duration_hours_decimal)
                usage.save()

        old_week = get_week_bounds(timezone.localtime(old_start_time).date())
        new_week = get_week_bounds(timezone.localtime(updated_entry.start_time).date())

        if old_week != new_week:
            old_approval = (
                TimeEntryApproval.objects.filter(
                    user=entry.user,
                    workspace=entry.workspace,
                    start_date=old_week[0],
                    end_date=old_week[1],
                ).first()
            )
            if old_approval:
                TimeEntryApprovalItem.objects.filter(
                    approval=old_approval,
                    time_entry=updated_entry,
                ).delete()
                self._sync_approval_after_delete(old_approval)

            new_approval, _ = TimeEntryApproval.objects.get_or_create(
                workspace=entry.workspace,
                user=entry.user,
                start_date=new_week[0],
                end_date=new_week[1],
                defaults={
                    "status": "submitted",
                    "created_by": entry.user,
                }
            )
            TimeEntryApprovalItem.objects.get_or_create(
                approval=new_approval,
                time_entry=updated_entry,
                defaults={
                    "approved": True,
                    "created_by": entry.user,
                }
            )
            self._sync_approval_after_delete(new_approval)
        else:
            approval_ids = TimeEntryApprovalItem.objects.filter(time_entry=updated_entry).values_list("approval_id", flat=True)
            for approval in TimeEntryApproval.objects.filter(id__in=approval_ids):
                self._sync_approval_after_delete(approval)

        return updated_entry

    def _sync_approval_after_delete(self, approval):
        active_items = TimeEntryApprovalItem.objects.filter(approval=approval)

        if not active_items.exists():
            approval.delete()
            return

        total_minutes = (
            active_items.filter(time_entry__is_deleted=False)
            .aggregate(total_minutes=Sum("time_entry__duration"))
            .get("total_minutes")
            or 0
        )
        approval.total_hours = Decimal(total_minutes) / Decimal("60")
        approval.save(update_fields=["total_hours"])

    def _entry_dates(self, instance):
        start_date = timezone.localtime(instance.start_time).date() if timezone.is_aware(instance.start_time) else instance.start_time.date()
        end_dt = instance.end_time or instance.start_time
        end_date = timezone.localtime(end_dt).date() if timezone.is_aware(end_dt) else end_dt.date()

        current_date = start_date
        dates = set()
        while current_date <= end_date:
            dates.add(current_date.isoformat())
            current_date += timedelta(days=1)
        return dates

    def _normalize_text(self, value):
        return " ".join(str(value or "").strip().lower().split())

    def _lem_contains_entry(self, report_data, entry_dates, employee_name, job_title):
        if not isinstance(report_data, dict):
            return False

        report_date = report_data.get("date")
        if report_date in entry_dates:
            for row in report_data.get("rows", []):
                row_name = self._normalize_text(row.get("name") or row.get("employee_name"))
                row_role = self._normalize_text(row.get("role") or row.get("job_title"))
                if row_name == employee_name and (not row_role or row_role == job_title):
                    return True

        from_date = report_data.get("from_date")
        to_date = report_data.get("to_date")
        if from_date and to_date:
            for report_day in report_data.get("daily_reports", []):
                if report_day.get("date") not in entry_dates:
                    continue
                for employee in report_day.get("employees", []):
                    row_name = self._normalize_text(employee.get("name"))
                    if row_name == employee_name:
                        return True

        nested_report_data = report_data.get("report_data")
        if isinstance(nested_report_data, dict):
            for report_day_key, report_day in nested_report_data.items():
                if report_day_key not in entry_dates:
                    continue
                for row in report_day.get("time_entries", []):
                    row_name = self._normalize_text(row.get("name"))
                    row_role = self._normalize_text(row.get("role"))
                    if row_name == employee_name and (not row_role or row_role == job_title):
                        return True

        return False

    def perform_destroy(self, instance):
        can_delete_all = has_perm(self.request.user, instance.workspace_id, "timesheet.delete_all")
        if instance.user_id != self.request.user.id and not can_delete_all:
            raise PermissionDenied("You don't have permission to delete other people's time.")
        # Approved time stays (an approver rejects it first to unlock it), for everyone; so does time on an invoiced
        # ticket, a ticket's only entry and time on an archived project.
        reason = entry_delete_block(instance)
        if reason:
            raise ValidationError(reason)
        ensure_open(instance.project)

        # Time on a waiting or rejected field ticket: the person's line comes off the ticket, which is reissued as a
        # new revision (this needs "Edit / revise field tickets" too).
        if instance.field_ticket() is not None:
            from reports.envision_views import remove_entry_from_ticket  # reports imports this app
            approvals = list(TimeEntryApproval.objects.filter(items__time_entry=instance).distinct())
            entry_id = instance.id
            try:
                with transaction.atomic():
                    remove_entry_from_ticket(self.request, instance)
            except PermissionError as exc:
                raise PermissionDenied(str(exc))
            except ValueError as exc:
                raise ValidationError(str(exc))
            for approval in approvals:
                if TimeEntryApproval.objects.filter(pk=approval.pk).exists():
                    refresh_week_status(approval)
            log_activity(self.request.user, action="DELETE", model_name="TimeEntry", object_id=entry_id,
                         request=self.request)
            return

        # Older LEMs list their people by name only (no linked entries): someone deleting their own time can't take
        # away time such a LEM shows. People who may delete anyone's time can.
        if not can_delete_all and instance.project_id:
            employee_full_name = instance.user.get_full_name().strip() or f"{instance.user.first_name} {instance.user.last_name}".strip() or getattr(instance.user, "username", "")
            employee_name = self._normalize_text(employee_full_name)
            job_title = self._normalize_text(instance.job_title.name if instance.job_title else "")
            entry_dates = self._entry_dates(instance)
            lem_reports = (LEMReport.objects.filter(project=instance.project, is_deleted=False)
                           .annotate(linked=Count("time_entries")).filter(linked=0))
            if any(self._lem_contains_entry(lem_report.report_data, entry_dates, employee_name, job_title) for lem_report in lem_reports):
                raise ValidationError("This time entry is already part of a LEM and cannot be deleted.")

        approvals = list(
            TimeEntryApproval.objects.filter(items__time_entry=instance).distinct()
        )

        for asset_usage in instance.asset_usages.all():
            asset_usage.delete()

        for approval_item in TimeEntryApprovalItem.objects.filter(time_entry=instance):
            approval_item.delete()

        instance.delete()

        for approval in approvals:
            self._sync_approval_after_delete(approval)
            if TimeEntryApproval.objects.filter(pk=approval.pk).exists():
                refresh_week_status(approval)

        log_activity(
            self.request.user,
            action="DELETE",
            model_name="TimeEntry",
            object_id=instance.id,
            request=self.request
        )


class BulkTimeEntryViewSet(viewsets.ViewSet):
    permission_classes = [permissions.IsAuthenticated]

    def create(self, request):
        serializer = BulkTimeEntrySerializer(data=request.data, many=True)
        serializer.is_valid(raise_exception=True)
        
        created_entries = []
        errors = []
        
        User = get_user_model()
        
        for index, data in enumerate(serializer.validated_data):
            try:
                # 1. Prepare User
                user_id = data['user']
                try:
                    target_user = User.objects.get(id=user_id)
                except User.DoesNotExist:
                    raise ValidationError(f"User {user_id} not found.")

                # 2. Workspace Check
                wm = WorkspaceMember.objects.filter(user=target_user).first()
                if not wm:
                    raise ValidationError(f"User {target_user} is not a member of any workspace.")
                workspace = wm.workspace

                # 3. Project check — anyone in the project's workspace may log time on it; logging it for someone
                # else needs "Add time for others" there.
                project_id = data['project']
                workspace = resolve_project_workspace(target_user, project_id)
                if target_user.pk != request.user.pk:
                    require(request.user, workspace.pk, "timesheet.add_all",
                            "You don't have permission to add time for other people.")
                job_title_id, hourly_rate = resolve_entry_role(
                    target_user, project_id, workspace, data.get('job_title')
                )

                # 4. Dates & Duration
                entry_date = data['date'] # date object
                ensure_not_future(entry_date)
                end_date_val = data.get('end_date') or entry_date
                start_time_obj = data['start_time'] # time object
                end_time_obj = data['end_time'] # time object
                
                # Combine
                start_dt_naive = datetime.combine(entry_date, start_time_obj)
                end_dt_naive = datetime.combine(end_date_val, end_time_obj)
                
                # Make aware
                # Assuming simple case: use current timezone or default
                current_tz = timezone.get_current_timezone()
                start_dt = timezone.make_aware(start_dt_naive, current_tz)
                end_dt = timezone.make_aware(end_dt_naive, current_tz)
                
                if end_dt <= start_dt:
                    raise ValidationError("End time must be after start time.")
                
                duration_seconds = (end_dt - start_dt).total_seconds()
                duration_hours = Decimal(duration_seconds / 3600).quantize(Decimal("0.01"))
                cost = labour_cost(duration_hours, hourly_rate)

                # 5. Create Time Entry
                time_entry = TimeEntry.objects.create(
                    user=target_user,
                    workspace=workspace,
                    project_id=project_id,
                    job_title_id=job_title_id,
                    task_id=data.get('task'), # handle None
                    description=data.get('description', ''),
                    start_time=start_dt,
                    end_time=end_dt,
                    duration=int(duration_seconds // 60),
                    hourly_rate=hourly_rate,
                    cost=cost,
                    billable=data.get('billable', False),
                    meals=data.get('meals', False),
                    hotels=data.get('hotels', False),
                    created_by=request.user # The caller created it
                )
                
                # 6. Log Activity
                log_activity(
                    request.user,
                    action="CREATE",
                    model_name="TimeEntry",
                    object_id=time_entry.id,
                    request=request
                )

                # 7. Auto Approval
                start_week, end_week = get_week_bounds(entry_date)
                
                approval, _ = TimeEntryApproval.objects.get_or_create(
                    workspace=workspace,
                    user=target_user,
                    start_date=start_week,
                    end_date=end_week,
                    defaults={
                        "status": "submitted",
                        "created_by": target_user # or request.user? Logic in views.py says user
                    }
                )
                
                TimeEntryApprovalItem.objects.create(
                    approval=approval,
                    time_entry=time_entry,
                    approved=True,
                    created_by=request.user
                )

                created_entries.append(time_entry.id)

            except Exception as e:
                errors.append({"index": index, "data": data, "error": str(e)})

        response_status = status.HTTP_201_CREATED
        if errors:
            response_status = status.HTTP_207_MULTI_STATUS if hasattr(status, 'HTTP_207_MULTI_STATUS') else status.HTTP_400_BAD_REQUEST
            # DRF doesn't have 207 by default maybe?
            response_status = 207

        return Response({
            "success_count": len(created_entries),
            "created_ids": created_entries,
            "errors": errors
        }, status=response_status)


# The Update Time list covers at most this many days at once.
MAX_LIST_DAYS = 62
# Bulk delete takes at most this many entries at once.
MAX_BULK_DELETE = 500


def rehome_entry_approval(request, entry, old_approval_ids=()):
    """Keep an edited entry in its person's Sun-Sat approval week: moved there if its date left the week, and
    every week it touched gets its total (and status) worked out again; a week left empty goes."""
    from .field_ticket_views import sync_approval_total

    week_start, week_end = get_week_bounds(timezone.localtime(entry.start_time).date())
    touched = set(old_approval_ids)
    for item in TimeEntryApprovalItem.objects.filter(time_entry=entry).select_related("approval"):
        approval = item.approval
        if approval.user_id != entry.user_id or approval.start_date != week_start:
            approval, _ = TimeEntryApproval.objects.get_or_create(
                workspace=entry.workspace, user=entry.user, start_date=week_start, end_date=week_end,
                defaults={"status": "submitted", "created_by": request.user},
            )
            item.approval = approval
            item.save(update_fields=["approval"])
        touched.add(approval.pk)
    for approval in TimeEntryApproval.objects.filter(pk__in=touched):
        if TimeEntryApprovalItem.objects.filter(approval=approval, time_entry__is_deleted=False).exists():
            sync_approval_total(approval)
            refresh_week_status(approval)
        else:
            approval.delete()


class BulkTimeEntryDeleteView(APIView):
    """
    POST /api/time_entries/bulk-delete/   Body: {"ids": ["<time entry id>", ...]}

    Deletes each entry by the same rules as deleting one (own time, or anyone's with "Delete others' time"; never
    approved time, time on an invoiced ticket, a ticket's only entry, or time on an archived project; time on a
    waiting / rejected ticket comes off the ticket as a new revision). Locked or refused entries are skipped with
    their reason; the rest go, and their weeks' totals are worked out again.
    Responds {"deleted": [ids], "skipped": [{"id", "error"}]}.
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        ids = request.data.get("ids") if isinstance(request.data, dict) else None
        if not isinstance(ids, list) or not ids:
            return Response({"error": "Give the ids of the entries to delete."}, status=400)
        if len(ids) > MAX_BULK_DELETE:
            return Response({"error": f"Delete at most {MAX_BULK_DELETE} entries at once."}, status=400)
        try:
            ids = list(dict.fromkeys(str(UUID(str(i))) for i in ids))
        except (TypeError, ValueError, AttributeError):
            return Response({"error": "ids must be time entry ids."}, status=400)

        lister = BulkTimeEntryEditViewSet()
        lister.request = request
        visible = {str(e.id): e for e in lister.get_queryset().filter(id__in=ids)}
        deleter = TimeEntryViewSet()
        deleter.request = request
        deleter.format_kwarg = None

        deleted, skipped = [], []
        for entry_id in ids:
            entry = visible.get(entry_id)
            if entry is None:
                skipped.append({"id": entry_id, "error": "Not found, or not yours to change."})
                continue
            try:
                with transaction.atomic():
                    # Fresh each time: an earlier delete may have changed the same field ticket.
                    deleter.perform_destroy(TimeEntry.objects.get(pk=entry.pk))
                deleted.append(entry_id)
            except (ValidationError, PermissionDenied) as exc:
                detail = exc.detail
                if isinstance(detail, list):
                    detail = " ".join(str(d) for d in detail)
                skipped.append({"id": entry_id, "error": str(detail)})
        return Response({"deleted": deleted, "skipped": skipped})


class BulkTimeEntryEditViewSet(viewsets.ViewSet):
    permission_classes = [permissions.IsAuthenticated]

    def _as_uuid_string(self, value):
        if value in (None, ""):
            return None
        try:
            return str(UUID(str(value)))
        except (TypeError, ValueError, AttributeError):
            return None

    def get_queryset(self):
        user = self.request.user

        base = (TimeEntry.objects.select_related("user", "project", "task")
                .prefetch_related("lem_reports", "timeentryapprovalitem_set"))
        if user.is_superuser:
            return base.filter(is_deleted=False)

        workspace_ids = WorkspaceMember.objects.filter(
            user=user, is_active=True, is_deleted=False,
        ).values_list("workspace_id", flat=True)
        # Their own time, plus everyone's in workspaces where they may edit other people's time.
        edit_all = workspaces_with(user, "timesheet.edit_all") or set()
        return base.filter(
            workspace_id__in=workspace_ids, is_deleted=False,
        ).filter(Q(user=user) | Q(workspace_id__in=edit_all))

    def _filter_queryset(self, queryset, params):
        def _get(key):
            if hasattr(params, "get"):
                return params.get(key)
            return None

        ids_param = _get("ids")
        date_param = _get("date")
        project_id_param = _get("projects_id") or _get("project_id")
        start_date_param = _get("start_date")
        end_date_param = _get("end_date")
        user_param = _get("user_id") or _get("user")

        if ids_param:
            if isinstance(ids_param, (list, tuple)):
                ids = [str(item) for item in ids_param if item]
            else:
                ids = [item.strip() for item in str(ids_param).split(",") if item.strip()]
            queryset = queryset.filter(id__in=ids)

        if date_param:
            if isinstance(date_param, date):
                target_date = date_param
            else:
                try:
                    target_date = datetime.strptime(str(date_param), "%Y-%m-%d").date()
                except ValueError:
                    raise ValidationError("date must be in YYYY-MM-DD format.")
            queryset = queryset.filter(**local_day_range("start_time", target_date))
        elif start_date_param or end_date_param:
            if not start_date_param:
                start_date_param = end_date_param
            if not end_date_param:
                end_date_param = start_date_param
            try:
                start_date = datetime.strptime(str(start_date_param), "%Y-%m-%d").date()
                end_date = datetime.strptime(str(end_date_param), "%Y-%m-%d").date()
            except ValueError:
                raise ValidationError("start_date/end_date must be in YYYY-MM-DD format.")
            if end_date < start_date:
                raise ValidationError("The To date can't be before the From date.")
            if (end_date - start_date).days + 1 > MAX_LIST_DAYS:
                raise ValidationError(f"Pick at most {MAX_LIST_DAYS} days.")
            queryset = queryset.filter(**local_day_range("start_time", start_date, end_date))

        if user_param:
            user_id = self._as_uuid_string(user_param)
            if not user_id:
                raise ValidationError("user must be a user id.")
            queryset = queryset.filter(user_id=user_id)

        if project_id_param:
            queryset = queryset.filter(project_id=project_id_param)

        return queryset.order_by("start_time")

    def _rows(self, queryset):
        entries = list(queryset)
        return BulkTimeEntryOutputSerializer(entries, many=True, context={"splits": split_entries(entries)}).data

    def list(self, request):
        # Never the whole table: a filter is required (this list has no pages).
        params = request.query_params
        if not any(params.get(key) for key in ("ids", "date", "start_date", "end_date")):
            return Response({"error": "Give ids, a date, or start_date / end_date."}, status=400)
        return Response(self._rows(self._filter_queryset(self.get_queryset(), params)))

    def _local_dt(self, dt):
        if dt is None:
            return None
        if timezone.is_aware(dt):
            return timezone.localtime(dt)
        return dt

    def _local_time(self, dt):
        local_dt = self._local_dt(dt)
        if not local_dt:
            return None
        return local_dt.time().replace(second=0, microsecond=0, tzinfo=None)

    def create(self, request):
        if isinstance(request.data, dict):
            return Response(self._rows(self._filter_queryset(self.get_queryset(), request.data)))

        serializer = BulkTimeEntryEditSerializer(data=request.data, many=True)
        serializer.is_valid(raise_exception=True)

        updated_entries = []
        errors = []

        for index, data in enumerate(serializer.validated_data):
            try:
                entry_id = data["id"]
                entry = self.get_queryset().filter(id=entry_id).first()
                if not entry:
                    raise ValidationError(f"Time entry {entry_id} not found.")

                reason = entry.timesheet_lock_reason()
                if reason:
                    raise ValidationError(reason)
                if entry.is_locked:
                    raise ValidationError(APPROVED_LOCK_MESSAGE)
                old_approvals = {item.approval_id for item in TimeEntryApprovalItem.objects.filter(time_entry=entry)}

                local_start_dt = self._local_dt(entry.start_time)
                local_end_dt = self._local_dt(entry.end_time) if entry.end_time else None

                entry_date = data.get("date") or local_start_dt.date()
                if data.get("date"):
                    ensure_not_future(entry_date)
                start_time_val = data.get("start_time") or self._local_time(entry.start_time)
                if start_time_val is None:
                    raise ValidationError("start_time is required.")

                if "end_date" in data:
                    end_date_val = data.get("end_date") or entry_date
                else:
                    end_date_val = local_end_dt.date() if local_end_dt else entry_date

                end_time_val = data.get("end_time") or self._local_time(entry.end_time)
                if end_time_val is None:
                    raise ValidationError("end_time is required.")

                start_dt_naive = datetime.combine(entry_date, start_time_val)
                end_dt_naive = datetime.combine(end_date_val, end_time_val)

                current_tz = timezone.get_current_timezone()
                start_dt = timezone.make_aware(start_dt_naive, current_tz)
                end_dt = timezone.make_aware(end_dt_naive, current_tz)

                # Typed RT / OT: kept as typed, and the entry runs start + RT + OT.
                typed = "rt_hours" in data or "ot_hours" in data
                if typed:
                    rt = data.get("rt_hours") if data.get("rt_hours") is not None else Decimal("0")
                    ot = data.get("ot_hours") if data.get("ot_hours") is not None else Decimal("0")
                    if rt + ot <= 0:
                        raise ValidationError("Enter RT or OT hours.")
                    if rt + ot > 24:
                        raise ValidationError("RT + OT can't be more than 24 hours.")
                    end_dt = start_dt + timedelta(minutes=int((rt + ot) * 60))

                if end_dt <= start_dt:
                    raise ValidationError("End time must be after start time.")

                submitted_user_id = self._as_uuid_string(data.get("user_uuid")) or self._as_uuid_string(data.get("user"))
                if submitted_user_id and submitted_user_id != str(entry.user_id):
                    raise ValidationError("user does not match the time entry owner.")

                if "project" in data:
                    project_id = data.get("project")
                else:
                    project_id = entry.project_id

                ensure_open(entry.project)  # time on an archived project stays as it was
                if project_id and project_id != entry.project_id:
                    resolve_project_workspace(entry.user, project_id)

                job_title_id = data.get("job_title") if "job_title" in data else entry.job_title_id
                # include_deleted_assignments: preserve the historical rate even if an assignment was soft-deleted;
                # with no rate found anywhere the entry keeps the rate it was recorded with.
                job_title_id, resolved_rate = resolve_entry_role(
                    entry.user, project_id, entry.workspace, job_title_id, include_deleted_assignments=True
                )
                hourly_rate = resolved_rate if resolved_rate is not None else entry.hourly_rate

                duration_seconds = (end_dt - start_dt).total_seconds()
                duration_hours = Decimal(duration_seconds / 3600).quantize(Decimal("0.01"))
                cost = labour_cost(duration_hours, hourly_rate)

                entry.project_id = project_id
                entry.job_title_id = job_title_id
                if "task" in data:
                    entry.task_id = data.get("task")
                if "description" in data:
                    entry.description = data.get("description", "")
                if "billable" in data:
                    entry.billable = data.get("billable")
                if "meals" in data:
                    entry.meals = data.get("meals")
                if "hotels" in data:
                    entry.hotels = data.get("hotels")

                if typed:
                    entry.rt_hours, entry.ot_hours = rt, ot
                elif entry.start_time != start_dt or entry.end_time != end_dt:
                    # New times without typed hours: the pay rules split them again.
                    entry.rt_hours = entry.ot_hours = None
                entry.start_time = start_dt
                entry.end_time = end_dt
                entry.duration = int(duration_seconds // 60)
                entry.hourly_rate = hourly_rate
                entry.cost = cost
                entry.save()
                resubmit_entry(entry)
                rehome_entry_approval(request, entry, old_approvals)

                log_activity(
                    request.user,
                    action="UPDATE",
                    model_name="TimeEntry",
                    object_id=entry.id,
                    request=request
                )

                updated_entries.append(str(entry.id))

            except Exception as e:
                errors.append({"index": index, "id": str(data.get("id")), "error": str(e)})

        response_status = status.HTTP_200_OK
        if errors:
            response_status = 207

        return Response({
            "success_count": len(updated_entries),
            "updated_ids": updated_entries,
            "errors": errors
        }, status=response_status)


class WeeklyHoursSummaryView(APIView):
    """
    POST /api/time_entries/weekly-hours-summary/

    Body params:
        start_date  (YYYY-MM-DD)  — first day of the week  [required]
        end_date    (YYYY-MM-DD)  — last day of the week   [required]
        project_id  (uuid)        — filter to one project  [optional]
        user_id     (uuid)        — another employee's week (admins / superusers only) [optional]
        timezone    (IANA name)   — group hours by days in this time zone (the viewer's), so each grid
                                    cell matches the entries the page lists for that day. Default: UTC.

    Returns day-by-day hours per project, a weekly total per project,
    and a grand total across all projects.
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        data = request.data

        start_str = data.get("start_date")
        end_str   = data.get("end_date")

        if not start_str or not end_str:
            return Response(
                {"error": "start_date and end_date are required (YYYY-MM-DD)"},
                status=400,
            )

        try:
            start_date = datetime.strptime(start_str, "%Y-%m-%d").date()
            end_date   = datetime.strptime(end_str,   "%Y-%m-%d").date()
        except ValueError:
            return Response({"error": "Invalid date format. Use YYYY-MM-DD"}, status=400)

        if end_date < start_date:
            return Response({"error": "end_date must be >= start_date"}, status=400)

        tz = None
        tz_name = data.get("timezone")
        if tz_name:
            try:
                tz = ZoneInfo(str(tz_name))
            except Exception:
                return Response({"error": "Invalid timezone"}, status=400)

        # Build ordered list of dates in the requested range
        week_days = []
        cursor = start_date
        while cursor <= end_date:
            week_days.append(cursor)
            cursor += timedelta(days=1)

        # Base queryset — the authenticated user's, or the employee an admin is viewing
        target_user, _workspace = resolve_target_user(
            request.user, data.get("user_id"), "timesheet.view_all", "You don't have permission to view other people's time.",
        )
        qs = TimeEntry.objects.filter(user=target_user, is_deleted=False).select_related("project")
        if tz is not None:
            # Whole local days: [start of start_date, start of the day after end_date) in the viewer's zone
            qs = qs.filter(
                start_time__gte=datetime.combine(start_date, datetime.min.time(), tzinfo=tz),
                start_time__lt=datetime.combine(end_date + timedelta(days=1), datetime.min.time(), tzinfo=tz),
            )
        else:
            qs = qs.filter(**local_day_range("start_time", start_date, end_date))

        # Optional single-project filter
        project_id = data.get("project_id")
        if project_id:
            qs = qs.filter(project_id=project_id)

        # Aggregate: total duration (minutes) per project per day
        rows = (
            qs
            .annotate(entry_day=TruncDate("start_time", tzinfo=tz))
            .values("project_id", "project__name", "entry_day")
            .annotate(total_minutes=Sum("duration"))
            .order_by("project__name", "entry_day")
        )

        # Shape into {project_id: {day: hours, ...}}
        day_strings  = [d.isoformat() for d in week_days]
        project_meta = {}   # project_id → name
        project_days = defaultdict(lambda: defaultdict(float))

        for row in rows:
            pid   = str(row["project_id"]) if row["project_id"] else "__no_project__"
            pname = row["project__name"]   or "No Project"
            day   = row["entry_day"].isoformat()
            hrs   = round((row["total_minutes"] or 0) / 60, 2)

            project_meta[pid] = pname
            project_days[pid][day] += hrs

        # Build response projects list
        projects_out = []
        grand_total  = 0.0

        for pid, pname in project_meta.items():
            daily = {d: round(project_days[pid].get(d, 0.0), 2) for d in day_strings}
            weekly_total = round(sum(daily.values()), 2)
            grand_total += weekly_total

            projects_out.append({
                "project_id":    pid,
                "project_name":  pname,
                "daily_hours":   daily,
                "weekly_total":  weekly_total,
            })

        # Sort alphabetically by project name
        projects_out.sort(key=lambda x: x["project_name"])

        return Response({
            "week":        day_strings,
            "projects":    projects_out,
            "grand_total": round(grand_total, 2),
        })
