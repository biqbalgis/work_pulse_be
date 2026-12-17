"""
Equipment entered in a field ticket's Equipment list: on the ticket itself (AssetUsage.lem_report), not on anyone's
time entry, with an optional operator. It bills on the ticket (PDF, totals, invoice) and counts in the Expert Report
and dashboard equipment costs, but not in payroll or approvals (it isn't anyone's time).

Equipment added inside a person's card stays on that person's time entry, as before.
"""

from decimal import Decimal

from rest_framework import serializers

from organization_asset.models import AssetUsage, OrganizationAsset
from workspaces.models import WorkspaceMember

ZERO = Decimal("0")
_NUMBER = dict(max_digits=10, decimal_places=2, min_value=ZERO, required=False, allow_null=True)


class TicketEquipmentSerializer(serializers.Serializer):
    """One line of the Equipment list. Hourly items: RT / OT hours and their rates; quantity items: quantity_used
    (e.g. days) and rt_rate as the rate per unit."""

    asset_id = serializers.UUIDField()
    operator = serializers.UUIDField(required=False, allow_null=True)
    quantity_used = serializers.DecimalField(**_NUMBER)
    rt_quantity = serializers.DecimalField(**_NUMBER)
    ot_quantity = serializers.DecimalField(**_NUMBER)
    rt_rate = serializers.DecimalField(**_NUMBER)
    ot_rate = serializers.DecimalField(**_NUMBER)
    # Multi-day tickets: the one day this line is for; blank for the whole ticket.
    work_date = serializers.DateField(required=False, allow_null=True)


def check_ticket_equipment(rows, workspace_id, first_day=None, last_day=None):
    """[(asset, operator user or None, row)] for the lines, or raises ValueError with what is wrong (checked before
    anything is saved). On a multi-day ticket (first_day .. last_day) a line's work_date must be one of its days; on
    a one-day ticket (no last_day) lines are always for the whole ticket."""
    from django.contrib.auth import get_user_model

    User = get_user_model()
    checked = []
    for index, row in enumerate(rows, start=1):
        asset = OrganizationAsset.objects.filter(id=row["asset_id"], workspace_id=workspace_id).first()
        if asset is None:
            raise ValueError(f"Equipment line {index}: that item isn't on this organization's rate sheet.")
        if asset.charge_type == "percentage":
            raise ValueError(f"Equipment line {index} ({asset.name}): a percentage can't be an equipment line.")
        operator = None
        if row.get("operator"):
            operator = User.objects.filter(
                id=row["operator"], memberships__workspace_id=workspace_id, memberships__is_active=True,
            ).first()
            if operator is None:
                raise ValueError(f"Equipment line {index} ({asset.name}): the operator isn't in this organization.")
        if asset.charge_type == "hourly":
            hours = Decimal(row.get("rt_quantity") or 0) + Decimal(row.get("ot_quantity") or 0)
            if hours <= 0 and not row.get("quantity_used"):
                raise ValueError(f"Equipment line {index} ({asset.name}): enter the RT and/or OT hours.")
        elif not row.get("quantity_used"):
            raise ValueError(f"Equipment line {index} ({asset.name}): enter the quantity.")
        if row.get("work_date") and not last_day:
            row = {**row, "work_date": None}
        elif row.get("work_date") and not (first_day <= row["work_date"] <= last_day):
            raise ValueError(f"Equipment line {index} ({asset.name}): its day isn't one of the ticket's days.")
        checked.append((asset, operator, row))
    return checked


def replace_ticket_equipment(lem, checked):
    """Make the ticket's Equipment list exactly these lines (from check_ticket_equipment)."""
    AssetUsage.all_objects.filter(lem_report=lem, time_entry__isnull=True).delete()
    for asset, operator, row in checked:
        usage = AssetUsage(lem_report=lem, asset=asset, operator=operator, work_date=row.get("work_date"),
                           rt_rate=row.get("rt_rate"), ot_rate=row.get("ot_rate"))
        if asset.charge_type == "hourly" and (row.get("rt_quantity") is not None or row.get("ot_quantity") is not None):
            usage.rt_quantity = Decimal(row.get("rt_quantity") or 0)
            usage.ot_quantity = Decimal(row.get("ot_quantity") or 0)
            usage.dt_quantity = ZERO
            usage.quantity_used = usage.rt_quantity + usage.ot_quantity
        else:
            usage.quantity_used = Decimal(row.get("quantity_used") or 0)
        usage.cost = usage.calculate_cost(usage.quantity_used or ZERO).quantize(Decimal("0.01"))
        usage.save()


def ticket_equipment_of(lem):
    """The ticket's Equipment-list lines, with their item and operator."""
    return list(AssetUsage.objects.filter(lem_report=lem, time_entry__isnull=True).select_related("asset", "operator"))


def _text(value):
    return str(value) if value is not None else None


def ticket_equipment_json(lem):
    """The Equipment list for the edit (revise) form."""
    return [
        {
            "id": str(u.id),
            "asset_id": str(u.asset_id),
            "name": u.asset.name,
            "charge_type": u.asset.charge_type,
            "is_equipment": u.asset.is_equipment,
            "operator": str(u.operator_id) if u.operator_id else None,
            "operator_name": (u.operator.get_full_name() or u.operator.email) if u.operator_id else "",
            "quantity_used": _text(u.quantity_used),
            "rt_quantity": _text(u.rt_quantity),
            "ot_quantity": _text(u.ot_quantity),
            "rt_rate": _text(u.rt_rate),
            "ot_rate": _text(u.ot_rate),
            "item_rt_rate": _text(u.asset.rate_for("rt") if u.asset.charge_type == "hourly" else u.asset.quantity_rate),
            "item_ot_rate": _text(u.asset.rate_for("ot")) if u.asset.charge_type == "hourly" else None,
            "cost": _text(u.cost),
            "work_date": u.work_date.isoformat() if u.work_date else None,
        }
        for u in ticket_equipment_of(lem)
    ]
