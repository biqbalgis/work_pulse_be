from decimal import Decimal

from rest_framework import serializers
from django.utils import timezone

from organization_asset.models import AssetUsage
from user_permissions.access import has_perm
from .models import TimeEntry, entry_delete_block, entry_lock_reason

class AssetUsageOutputSerializer(serializers.ModelSerializer):
    asset_name = serializers.CharField(source="asset.name", read_only=True)
    charge_type = serializers.CharField(source="asset.charge_type", read_only=True)
    rate = serializers.SerializerMethodField()

    class Meta:
        model = AssetUsage
        fields = ["id", "asset", "asset_name", "charge_type", "quantity_used", "cost", "rate"]

    def get_rate(self, obj):
        if obj.asset.charge_type == "hourly":
            return obj.asset.hourly_rate
        return obj.asset.quantity_rate

class AssetUsageInputSerializer(serializers.Serializer):
    asset_id = serializers.UUIDField()
    # hours_used and quantity_used both map to the same AssetUsage.quantity_used
    # column — the frontend sends whichever applies to the asset's charge_type.
    # See resolve_quantity_used() below.
    quantity_used = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True)
    hours_used = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True)
    # Hourly items on a field ticket: regular / overtime / double-time hours typed separately (see AssetUsage).
    rt_quantity = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0"), required=False, allow_null=True)
    ot_quantity = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0"), required=False, allow_null=True)
    dt_quantity = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0"), required=False, allow_null=True)
    # Rates typed on the field ticket line (rt_rate is also a quantity item's per-unit rate).
    rt_rate = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0"), required=False, allow_null=True)
    ot_rate = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0"), required=False, allow_null=True)
    # The person's labour billed as this rate (an hourly rate-sheet item that isn't equipment), e.g. "Forman".
    bills_labour = serializers.BooleanField(required=False, default=False)


def resolve_quantity_used(item):
    """Pick whichever of quantity_used/hours_used was actually sent — both
    are stored in AssetUsage.quantity_used, whichever is present wins."""
    quantity_used = item.get("quantity_used")
    return quantity_used if quantity_used is not None else item.get("hours_used")

class TimeEntrySerializer(serializers.ModelSerializer):
    # Output serializer for GET
    assets = AssetUsageOutputSerializer(source="asset_usages", many=True, read_only=True)

    # Input serializer for POST/PATCH — not a model field, handled in perform_create/perform_update
    asset_inputs = AssetUsageInputSerializer(many=True, write_only=True, required=False)

    # Names for display, so lists (e.g. the Timesheet's "View Activities") don't have to show raw IDs
    task_name = serializers.SerializerMethodField()
    project_name = serializers.SerializerMethodField()
    # The approver's decision on this entry: "pending" | "approved" | "rejected" (and why / by whom when rejected),
    # so the employee sees what to fix and resubmit.
    review = serializers.SerializerMethodField()
    # The field ticket this time is on: {"number", "status"}; such time is only changed by revising the ticket.
    field_ticket = serializers.SerializerMethodField()
    # What the person asking may do with this entry: {"can_edit", "can_delete", "locked_reason"}. Approved time,
    # time on a field ticket and time on an archived project are locked for everyone.
    actions = serializers.SerializerMethodField()

    class Meta:
        model = TimeEntry
        fields = [
            "id","user","workspace","project","project_name","task","task_name","job_title","description",
            "start_time","end_time","duration","hourly_rate","cost","billable",
            "meals","hotels","assets","asset_inputs","created_at","created_by","is_locked","review","field_ticket","actions"
        ]
        read_only_fields = [
            "id","user","workspace","duration","hourly_rate","cost",
            "created_at","created_by","assets","task_name","project_name","is_locked","review","field_ticket","actions"
        ]

    def get_field_ticket(self, obj):
        ticket = obj.field_ticket()
        return ({"number": ticket.ticket_number, "lem_number": ticket.lem_number, "status": ticket.status}
                if ticket else None)

    def _may(self, user, workspace_id, code):
        cache = self.context.setdefault("_perm_cache", {})
        key = (workspace_id, code)
        if key not in cache:
            cache[key] = has_perm(user, workspace_id, code)
        return cache[key]

    def get_actions(self, obj):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return None
        # Editing and deleting have their own rules: time on a waiting / rejected field ticket is edited through the
        # ticket but can be deleted here (its line comes off the ticket), unless it's the ticket's only entry.
        edit_reason = entry_lock_reason(obj)
        delete_reason = entry_delete_block(obj)
        own = obj.user_id == user.id
        can_edit = not edit_reason and (own or self._may(user, obj.workspace_id, "timesheet.edit_all"))
        can_delete = not delete_reason and (own or self._may(user, obj.workspace_id, "timesheet.delete_all"))
        if can_delete and obj.field_ticket() is not None:
            can_delete = self._may(user, obj.workspace_id, "field_tickets.revise")
            if not can_delete:
                delete_reason = 'Deleting time on a field ticket needs "Edit / revise field tickets".'
        no_perm = "You don't have permission to change other people's time."
        return {
            "can_edit": can_edit,
            "can_delete": can_delete,
            "locked_reason": edit_reason or ("" if can_edit or can_delete else no_perm),
            "delete_reason": "" if can_delete else (delete_reason or no_perm),
        }

    def get_review(self, obj):
        items = [item for item in obj.timeentryapprovalitem_set.all() if not item.is_deleted]
        if not items:
            return None
        item = max(items, key=lambda i: i.created_at)
        by = item.decided_by
        return {
            "status": item.status,
            "reason": item.comments if item.status == "rejected" or item.resubmitted_at else "",
            "decided_by": (by.get_full_name() or by.email) if by else "",
            "decided_at": item.decided_at,
            "resubmitted": bool(item.resubmitted_at),
        }

    def get_task_name(self, obj):
        return obj.task.name if obj.task_id else None

    def get_project_name(self, obj):
        return obj.project.name if obj.project_id else None

    def create(self, validated_data):
        # asset_inputs is not a model field — it's consumed by perform_create
        # after save(). Strip it here so objects.create() doesn't choke on it.
        validated_data.pop("asset_inputs", None)
        return super().create(validated_data)

    def update(self, instance, validated_data):
        validated_data.pop("asset_inputs", None)
        return super().update(instance, validated_data)

class BulkTimeEntrySerializer(serializers.Serializer):
    date = serializers.DateField(format="%Y-%m-%d")
    end_date = serializers.DateField(format="%Y-%m-%d", required=False, allow_null=True)
    user = serializers.UUIDField()
    project = serializers.UUIDField()
    job_title = serializers.UUIDField(required=False, allow_null=True)  # defaults to the workspace's default job title
    task = serializers.UUIDField(required=False, allow_null=True)
    start_time = serializers.TimeField(format="%H:%M")
    end_time = serializers.TimeField(format="%H:%M")
    description = serializers.CharField(required=False, allow_blank=True)
    billable = serializers.BooleanField(default=False)
    meals = serializers.BooleanField(default=False)
    hotels = serializers.BooleanField(default=False)


class FieldTicketEntrySerializer(serializers.Serializer):
    """One time entry row for the field-ticket bulk endpoint."""
    user        = serializers.UUIDField()
    project     = serializers.UUIDField()
    job_title   = serializers.UUIDField(required=False, allow_null=True)  # defaults to the workspace's default job title
    task        = serializers.UUIDField(required=False, allow_null=True)
    date        = serializers.DateField(format="%Y-%m-%d")
    end_date    = serializers.DateField(format="%Y-%m-%d", required=False, allow_null=True)
    start_time  = serializers.TimeField(format="%H:%M")
    end_time    = serializers.TimeField(format="%H:%M")
    description = serializers.CharField(required=False, allow_blank=True)
    billable    = serializers.BooleanField(default=False)
    meals       = serializers.BooleanField(default=False)
    hotels      = serializers.BooleanField(default=False)
    # Regular / overtime hours typed on the ticket (add up to end - start). Blank: the 8-hour rule splits them.
    rt_hours    = serializers.DecimalField(max_digits=6, decimal_places=2, min_value=Decimal("0"), required=False, allow_null=True)
    ot_hours    = serializers.DecimalField(max_digits=6, decimal_places=2, min_value=Decimal("0"), required=False, allow_null=True)
    # Regular / overtime hourly rates typed on the line (labour = RT h x RT rate + OT h x OT rate).
    rt_rate     = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0"), required=False, allow_null=True)
    ot_rate     = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0"), required=False, allow_null=True)
    # Travel time and its rate (a rate is needed when there are TT hours); not part of the worked hours.
    tt_hours    = serializers.DecimalField(max_digits=6, decimal_places=2, min_value=Decimal("0"), max_value=Decimal("24"), required=False, allow_null=True)
    tt_rate     = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0"), required=False, allow_null=True)
    assets      = AssetUsageInputSerializer(many=True, required=False, default=list)


class BulkTimeEntryEditSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    date = serializers.DateField(format="%Y-%m-%d", required=False)
    end_date = serializers.DateField(format="%Y-%m-%d", required=False, allow_null=True)
    user = serializers.CharField(required=False, allow_blank=True)
    user_uuid = serializers.UUIDField(required=False)
    project = serializers.UUIDField(required=False, allow_null=True)
    job_title = serializers.UUIDField(required=False, allow_null=True)
    task = serializers.UUIDField(required=False, allow_null=True)
    start_time = serializers.TimeField(format="%H:%M", required=False)
    end_time = serializers.TimeField(format="%H:%M", required=False)
    description = serializers.CharField(required=False, allow_blank=True)
    billable = serializers.BooleanField(required=False)
    meals = serializers.BooleanField(required=False)
    hotels = serializers.BooleanField(required=False)
    # Typed regular / overtime hours: the end time becomes start + RT + OT. Left out: the times as sent.
    rt_hours = serializers.DecimalField(max_digits=5, decimal_places=2, min_value=Decimal("0"),
                                        max_value=Decimal("24"), required=False, allow_null=True)
    ot_hours = serializers.DecimalField(max_digits=5, decimal_places=2, min_value=Decimal("0"),
                                        max_value=Decimal("24"), required=False, allow_null=True)


class BulkTimeEntryOutputSerializer(serializers.ModelSerializer):
    user = serializers.SerializerMethodField()
    user_uuid = serializers.UUIDField(source="user_id", read_only=True)
    project = serializers.UUIDField(source="project_id", read_only=True, allow_null=True)
    job_title = serializers.UUIDField(source="job_title_id", read_only=True, allow_null=True)
    task = serializers.UUIDField(source="task_id", read_only=True, allow_null=True)
    date = serializers.SerializerMethodField()
    end_date = serializers.SerializerMethodField()
    start_time = serializers.SerializerMethodField()
    end_time = serializers.SerializerMethodField()
    # For the Update Time list: names, hours by pay category, approval status, field tickets, and why it's locked.
    project_name = serializers.SerializerMethodField()
    task_name = serializers.SerializerMethodField()
    hours = serializers.SerializerMethodField()
    rt_hours = serializers.SerializerMethodField()
    ot_hours = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()
    lem_numbers = serializers.SerializerMethodField()
    field_ticket = serializers.SerializerMethodField()
    locked_reason = serializers.SerializerMethodField()

    class Meta:
        model = TimeEntry
        fields = [
            "id",
            "user",
            "user_uuid",
            "project_name",
            "task_name",
            "hours",
            "rt_hours",
            "ot_hours",
            "status",
            "lem_numbers",
            "field_ticket",
            "locked_reason",
            "project",
            "job_title",
            "task",
            "description",
            "date",
            "end_date",
            "start_time",
            "end_time",
            "billable",
            "meals",
            "hotels",
        ]

    def get_project_name(self, obj):
        return obj.project.name if obj.project_id else ""

    def get_task_name(self, obj):
        return obj.task.name if obj.task_id else ""

    def get_hours(self, obj):
        return str((Decimal(obj.duration or 0) / 60).quantize(Decimal("0.01")))

    def _split(self, obj):
        """Typed RT / OT when the entry has them; otherwise the pay rules' split (passed in as context)."""
        if obj.rt_hours is not None or obj.ot_hours is not None:
            return obj.rt_hours or Decimal("0"), obj.ot_hours or Decimal("0")
        split = (self.context.get("splits") or {}).get(obj.id)
        if split is None:
            return None, None
        return split.rt, split.ot + split.dt

    def get_rt_hours(self, obj):
        rt, _ = self._split(obj)
        return str(Decimal(rt).quantize(Decimal("0.01"))) if rt is not None else None

    def get_ot_hours(self, obj):
        _, ot = self._split(obj)
        return str(Decimal(ot).quantize(Decimal("0.01"))) if ot is not None else None

    def get_status(self, obj):
        items = [i for i in obj.timeentryapprovalitem_set.all() if not i.is_deleted]
        return max(items, key=lambda i: i.created_at).status if items else ""

    def get_lem_numbers(self, obj):
        return [lem.lem_number for lem in obj.lem_reports.all() if not lem.is_deleted]

    def get_field_ticket(self, obj):
        ticket = obj.field_ticket()
        return ({"number": ticket.ticket_number, "lem_number": ticket.lem_number, "status": ticket.status}
                if ticket else None)

    def get_locked_reason(self, obj):
        return entry_lock_reason(obj)

    def get_user(self, obj):
        full_name = obj.user.get_full_name().strip()
        return full_name or obj.user.username or obj.user.email or str(obj.user_id)

    def _local_dt(self, dt):
        if dt is None:
            return None
        if timezone.is_aware(dt):
            return timezone.localtime(dt)
        return dt

    def get_date(self, obj):
        dt = self._local_dt(obj.start_time)
        return dt.date().isoformat() if dt else None

    def get_end_date(self, obj):
        dt = self._local_dt(obj.end_time)
        return dt.date().isoformat() if dt else None

    def get_start_time(self, obj):
        dt = self._local_dt(obj.start_time)
        if not dt:
            return None
        return dt.time().replace(second=0, microsecond=0, tzinfo=None).strftime("%H:%M")

    def get_end_time(self, obj):
        dt = self._local_dt(obj.end_time)
        if not dt:
            return None
        return dt.time().replace(second=0, microsecond=0, tzinfo=None).strftime("%H:%M")
