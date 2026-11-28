import re
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from rest_framework import serializers

from projects.models import Project

from . import services
from .models import DEFAULT_GST_RATE, Equipment, POEvent, POInvoice, PurchaseOrder, PurchaseOrderLine, Vendor

EQUIPMENT_ID = re.compile(r"^[A-Z0-9][A-Z0-9-]{0,29}$")
VENDOR_DETAIL_FIELDS = Vendor.SNAPSHOT_FIELDS


def person(user):
    if user is None:
        return None
    return {"id": str(user.pk), "name": user.get_full_name() or user.email, "email": user.email}


def _workspace_id(serializer):
    if serializer.instance is not None and getattr(serializer.instance, "workspace_id", None):
        return serializer.instance.workspace_id
    return serializer.context.get("workspace_id")


# ── Equipment ─────────────────────────────────────────────────────────────────
class EquipmentSerializer(serializers.ModelSerializer):
    po_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Equipment
        fields = [
            "id", "workspace", "equipment_id", "name", "category", "make", "model", "serial_number", "year", "notes",
            "is_active", "po_count", "created_at", "updated_at",
        ]
        read_only_fields = ["workspace", "created_at", "updated_at"]

    def validate_equipment_id(self, value):
        value = (value or "").strip().upper()
        if not EQUIPMENT_ID.match(value):
            raise serializers.ValidationError(
                "Use up to 30 letters, digits and dashes for the Equipment ID, e.g. 24530023.")
        if self.instance is not None and value != self.instance.equipment_id and \
                PurchaseOrder.all_objects.filter(Q(primary_equipment=self.instance) | Q(lines__equipment=self.instance))\
                .exclude(po_number="").exists():
            raise serializers.ValidationError(
                f"Equipment ID {self.instance.equipment_id} is in approved PO numbers, so it can't be changed.")
        workspace_id = _workspace_id(self)
        other = Equipment.all_objects.filter(workspace_id=workspace_id, equipment_id=value)
        if self.instance is not None:
            other = other.exclude(pk=self.instance.pk)
        other = other.first()
        if other:
            deleted = " (deleted)" if other.is_deleted else ""
            raise serializers.ValidationError(f"Equipment ID {value} is already used by {other.name}{deleted}.")
        return value

    def validate_year(self, value):
        if value is not None and not 1900 <= value <= date.today().year + 1:
            raise serializers.ValidationError("Enter a year between 1900 and next year.")
        return value


# ── Vendors ───────────────────────────────────────────────────────────────────
class VendorSerializer(serializers.ModelSerializer):
    po_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Vendor
        fields = [
            "id", "workspace", "name", "contact_name", "email", "phone", "address", "gst_number", "notes",
            "is_active", "po_count", "created_at", "updated_at",
        ]
        read_only_fields = ["workspace", "created_at", "updated_at"]

    def validate_name(self, value):
        value = (value or "").strip()
        if not value:
            raise serializers.ValidationError("Enter the vendor's name.")
        other = Vendor.objects.filter(workspace_id=_workspace_id(self), name__iexact=value)
        if self.instance is not None:
            other = other.exclude(pk=self.instance.pk)
        if other.exists():
            raise serializers.ValidationError(f"There's already a vendor called {value}.")
        return value


# ── Purchase orders ───────────────────────────────────────────────────────────
class EquipmentBriefSerializer(serializers.ModelSerializer):
    class Meta:
        model = Equipment
        fields = ["id", "equipment_id", "name", "category", "make", "model", "serial_number", "is_active"]


class PurchaseOrderLineSerializer(serializers.ModelSerializer):
    equipment = serializers.PrimaryKeyRelatedField(queryset=Equipment.objects.all(), required=False, allow_null=True)
    equipment_detail = EquipmentBriefSerializer(source="equipment", read_only=True)
    quantity = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"))
    rate = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0"))

    class Meta:
        model = PurchaseOrderLine
        fields = ["id", "position", "equipment", "equipment_detail", "description", "quantity", "unit", "rate", "total"]
        read_only_fields = ["id", "position", "total"]


class PurchaseOrderListSerializer(serializers.ModelSerializer):
    """The list: one row per PO, no lines."""

    display_number = serializers.CharField(read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    project_name = serializers.SerializerMethodField()
    client_name = serializers.SerializerMethodField()
    equipment = serializers.SerializerMethodField()
    vendor_name = serializers.SerializerMethodField()
    requested_by = serializers.SerializerMethodField()
    line_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = PurchaseOrder
        fields = [
            "id", "workspace", "kind", "status", "status_label", "po_number", "display_number", "title",
            "project", "project_name", "client_name", "equipment", "vendor_name", "subtotal", "gst_amount", "total",
            "requested_by", "line_count", "needed_by", "submitted_at", "approved_at", "created_at", "updated_at",
        ]

    def get_project_name(self, obj):
        return obj.project.name if obj.project_id else None

    def get_client_name(self, obj):
        return obj.project.client.name if obj.project_id and obj.project.client_id else None

    def get_equipment(self, obj):
        equipment = obj.primary_equipment
        return {"id": str(equipment.id), "equipment_id": equipment.equipment_id, "name": equipment.name} \
            if equipment else None

    def get_vendor_name(self, obj):
        return obj.vendor.name if obj.vendor_id else (obj.vendor_snapshot or {}).get("name") or None

    def get_requested_by(self, obj):
        return person(obj.requested_by)


class PurchaseOrderSerializer(serializers.ModelSerializer):
    """One PO: read (with lines, vendor, who did what, and the actions the caller may take) and write (a draft
    with its lines). Totals are always worked out here, never taken from the request."""

    lines = PurchaseOrderLineSerializer(many=True, required=False)
    project = serializers.PrimaryKeyRelatedField(queryset=Project.objects.all(), required=False, allow_null=True)
    primary_equipment = serializers.PrimaryKeyRelatedField(queryset=Equipment.objects.all(), required=False,
                                                           allow_null=True)
    vendor = serializers.PrimaryKeyRelatedField(queryset=Vendor.objects.all(), required=False, allow_null=True)
    # A one-off vendor typed on the PO (when no saved vendor is picked): name, contact_name, email, phone, address,
    # gst_number. Reading it gives the details that print on the PO.
    vendor_details = serializers.JSONField(required=False, write_only=True)
    gst_rate = serializers.DecimalField(max_digits=5, decimal_places=2, min_value=Decimal("0"),
                                       max_value=Decimal("100"), required=False)

    display_number = serializers.CharField(read_only=True)
    reference = serializers.CharField(read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    project_detail = serializers.SerializerMethodField()
    primary_equipment_detail = EquipmentBriefSerializer(source="primary_equipment", read_only=True)
    people = serializers.SerializerMethodField()
    allowed_actions = serializers.SerializerMethodField()

    FINANCE_FIELDS = ("invoiced_total", "paid_total", "balance")

    class Meta:
        model = PurchaseOrder
        fields = [
            "id", "workspace", "kind", "status", "status_label", "po_number", "display_number", "reference",
            "number_year", "number_key", "number_sequence",
            "project", "project_detail", "primary_equipment", "primary_equipment_detail", "title",
            "vendor", "vendor_details", "needed_by", "delivery_address", "notes",
            "apply_gst", "gst_rate", "subtotal", "gst_amount", "total", "lines",
            "people", "submitted_at", "approved_at", "rejected_at", "rejection_reason",
            "cancelled_at", "cancel_reason", "closed_at", "created_at", "updated_at", "allowed_actions",
        ]
        read_only_fields = [
            "workspace", "status", "po_number", "number_year", "number_key", "number_sequence",
            "subtotal", "gst_amount", "total", "submitted_at", "approved_at", "rejected_at", "rejection_reason",
            "cancelled_at", "cancel_reason", "closed_at", "created_at", "updated_at",
        ]

    # ── reading ──
    def get_project_detail(self, obj):
        project = obj.project
        if project is None:
            return None
        client = project.client
        return {
            "id": str(project.id), "name": project.name, "job_code": project.job_code or "",
            "client": {"id": str(client.id), "name": client.name, "code": client.code} if client else None,
        }

    def get_people(self, obj):
        return {
            "requested_by": person(obj.requested_by),
            "approved_by": person(obj.approved_by), "rejected_by": person(obj.rejected_by),
            "cancelled_by": person(obj.cancelled_by), "closed_by": person(obj.closed_by),
        }

    def get_allowed_actions(self, obj):
        request = self.context.get("request")
        return services.allowed_actions(obj, request.user) if request else {}

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # The vendor details on the PO: as printed once approved, else the saved vendor's (or the one-off typed).
        if instance.vendor_id and instance.status in PurchaseOrder.EDITABLE + (PurchaseOrder.SUBMITTED,):
            data["vendor_details"] = instance.vendor.snapshot()
        else:
            data["vendor_details"] = instance.vendor_snapshot or None
        request = self.context.get("request")
        # Invoices, payments and balances: finance only (they aren't sent to anyone else at all).
        if request and services.is_finance(request.user, instance.workspace_id):
            invoices = POInvoice.objects.filter(purchase_order=instance)
            invoiced = services.money(invoices.aggregate(s=Sum("total"))["s"])
            paid = services.money(invoices.filter(status=POInvoice.PAID).aggregate(s=Sum("total"))["s"])
            data["invoiced_total"] = str(invoiced)
            data["paid_total"] = str(paid)
            data["balance"] = str(services.money(instance.total - invoiced))
        return data

    # ── writing ──
    def _resolve_workspace(self, attrs):
        if self.instance is not None:
            return self.instance.workspace_id
        project = attrs.get("project")
        if project is not None:
            return project.workspace_id
        equipment = next((line.get("equipment") for line in attrs.get("lines") or [] if line.get("equipment")), None)
        if equipment is not None:
            return equipment.workspace_id
        return self.context.get("workspace_id")

    def validate_vendor_details(self, value):
        if value in (None, "", {}):
            return {}
        if not isinstance(value, dict):
            raise serializers.ValidationError("Send the vendor's details as an object.")
        details = {key: str(value.get(key) or "").strip() for key in VENDOR_DETAIL_FIELDS}
        if not details["name"] and any(details.values()):
            raise serializers.ValidationError("Enter the vendor's name.")
        return details if details["name"] else {}

    def validate(self, attrs):
        instance = self.instance
        kind = attrs.get("kind") or (instance.kind if instance else None)
        if instance is not None and "kind" in attrs and attrs["kind"] != instance.kind:
            raise serializers.ValidationError({"kind": "A PO can't change between equipment and project."})
        if kind not in dict(PurchaseOrder.KIND_CHOICES):
            raise serializers.ValidationError({"kind": "Choose an equipment PO or a project PO."})

        workspace_id = self._resolve_workspace(attrs)
        if not workspace_id:
            raise serializers.ValidationError("You are not in a workspace.")
        attrs["_workspace_id"] = workspace_id
        errors = {}

        project = attrs["project"] if "project" in attrs else (instance.project if instance else None)
        if kind == PurchaseOrder.KIND_PROJECT:
            if project is None:
                errors["project"] = "Choose the project this PO is for."
            elif project.workspace_id != workspace_id:
                errors["project"] = "That project is in another workspace."
        elif project is not None:
            errors["project"] = "An equipment PO isn't for a project."

        lines = attrs.get("lines")
        if lines is not None:
            current = set(instance.lines.values_list("equipment_id", flat=True)) if instance else set()
            line_errors = []
            for line in lines:
                problem = {}
                equipment = line.get("equipment")
                if kind == PurchaseOrder.KIND_EQUIPMENT:
                    if equipment is None:
                        problem["equipment"] = "Choose the equipment."
                    elif equipment.workspace_id != workspace_id:
                        problem["equipment"] = "That equipment is in another workspace."
                    elif not equipment.is_active and equipment.pk not in current:
                        problem["equipment"] = f"{equipment} is no longer in use."
                else:
                    if equipment is not None:
                        problem["equipment"] = "Project PO lines aren't for equipment."
                    if not (line.get("description") or "").strip():
                        problem["description"] = "Describe what is being bought."
                line_errors.append(problem)
            if any(line_errors):
                errors["lines"] = line_errors

        if kind == PurchaseOrder.KIND_EQUIPMENT and "lines" not in errors:
            line_equipment = [line["equipment"] for line in lines or [] if line.get("equipment")] if lines is not None \
                else [line.equipment for line in instance.lines.select_related("equipment")] if instance else []
            primary = attrs.get("primary_equipment") if "primary_equipment" in attrs else \
                (instance.primary_equipment if instance else None)
            if primary is not None and primary not in line_equipment:
                if "primary_equipment" in attrs:
                    errors["primary_equipment"] = "The primary equipment must be one of the PO's lines."
                primary = None
            attrs["primary_equipment"] = primary or (line_equipment[0] if line_equipment else None)
        elif kind == PurchaseOrder.KIND_PROJECT:
            if attrs.get("primary_equipment"):
                errors["primary_equipment"] = "A project PO isn't for equipment."
            attrs["primary_equipment"] = None

        vendor = attrs.get("vendor")
        if vendor is not None and (vendor.workspace_id != workspace_id or
                                   (not vendor.is_active and (instance is None or instance.vendor_id != vendor.pk))):
            errors["vendor"] = "Choose an active vendor from this workspace."

        if errors:
            raise serializers.ValidationError(errors)

        if instance is None and "gst_rate" not in attrs:
            attrs["gst_rate"] = project.gst_rate if project is not None else DEFAULT_GST_RATE
        return attrs

    def _apply_vendor(self, po, validated_data):
        if "vendor" in validated_data or "vendor_details" in validated_data:
            vendor = validated_data.get("vendor", po.vendor if po.pk else None)
            details = validated_data.get("vendor_details")
            po.vendor = vendor
            # A saved vendor wins; the snapshot is taken from it on approval. Otherwise the one-off details typed.
            if vendor is not None:
                po.vendor_snapshot = {}
            elif details is not None:
                po.vendor_snapshot = details

    def _write_lines(self, po, lines):
        po.lines.all().delete()
        rows = [
            PurchaseOrderLine(
                purchase_order=po, position=index, equipment=line.get("equipment"),
                description=(line.get("description") or "").strip(), quantity=line["quantity"],
                unit=(line.get("unit") or "").strip(), rate=line["rate"],
                total=services.line_total(line["quantity"], line["rate"]),
            )
            for index, line in enumerate(lines, start=1)
        ]
        PurchaseOrderLine.objects.bulk_create(rows)
        return rows

    SIMPLE_FIELDS = ("title", "needed_by", "delivery_address", "notes", "apply_gst", "gst_rate",
                     "project", "primary_equipment")

    @transaction.atomic
    def create(self, validated_data):
        user = self.context["request"].user
        lines = validated_data.pop("lines", [])
        po = PurchaseOrder(
            workspace_id=validated_data.pop("_workspace_id"), kind=validated_data["kind"], requested_by=user,
            **{field: validated_data[field] for field in self.SIMPLE_FIELDS if field in validated_data},
        )
        self._apply_vendor(po, validated_data)
        po.save()
        rows = self._write_lines(po, lines)
        services.calculate_totals(po, rows)
        services.log_event(po, user, POEvent.CREATED, to_status=po.status)
        return po

    @transaction.atomic
    def update(self, po, validated_data):
        user = self.context["request"].user
        validated_data.pop("_workspace_id", None)
        before = services.snapshot_for_history(po)
        for field in self.SIMPLE_FIELDS:
            if field in validated_data:
                setattr(po, field, validated_data[field])
        self._apply_vendor(po, validated_data)
        po.save()
        if "lines" in validated_data:
            rows = self._write_lines(po, validated_data["lines"])
        else:
            rows = list(po.lines.all())
        services.calculate_totals(po, rows)
        changes = services.diff_for_history(before, services.snapshot_for_history(po))
        if changes:
            services.log_event(po, user, POEvent.EDITED, from_status=po.status, to_status=po.status, changes=changes)
        return po


class POEventSerializer(serializers.ModelSerializer):
    actor = serializers.SerializerMethodField()
    kind_label = serializers.CharField(source="get_kind_display", read_only=True)

    class Meta:
        model = POEvent
        fields = ["id", "kind", "kind_label", "from_status", "to_status", "note", "changes", "is_finance", "actor",
                  "created_at"]

    def get_actor(self, obj):
        return person(obj.actor)
