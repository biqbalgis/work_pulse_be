"""
Purchase order rules in one place: who sees which POs, what each person may do with one, the totals, and the
history. Views stay thin and call these.
"""

from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Q

from user_permissions.access import has_perm, permissions_for
from workspaces.models import WorkspaceMember

from .models import POEvent, PurchaseOrder

CENT = Decimal("0.01")

# Seeing every PO in a workspace (not only their own).
SEE_ALL = ("purchase_orders.view_all", "purchase_orders.approve", "purchase_orders.finance")


def money(value):
    return Decimal(value or 0).quantize(CENT, rounding=ROUND_HALF_UP)


# ── Who sees what ─────────────────────────────────────────────────────────────
def visible_purchase_orders(user):
    """Every PO `user` may see: their own (purchase_orders.view), plus all of a workspace where they may see
    everyone's (view_all / approve / finance). Superusers see all."""
    queryset = PurchaseOrder.objects.all()
    if user.is_superuser:
        return queryset
    see_all, own = [], []
    for workspace_id in WorkspaceMember.objects.filter(user=user, is_active=True).values_list("workspace_id", flat=True):
        codes = permissions_for(user, workspace_id)
        if any(code in codes for code in SEE_ALL):
            see_all.append(workspace_id)
        elif "purchase_orders.view" in codes or "purchase_orders.add" in codes:
            own.append(workspace_id)
    return queryset.filter(Q(workspace_id__in=see_all) | Q(workspace_id__in=own, requested_by=user))


def can(user, workspace_id, code):
    return bool(user.is_superuser or has_perm(user, workspace_id, code))


def is_finance(user, workspace_id):
    return can(user, workspace_id, "purchase_orders.finance")


def may_decide(po, user):
    """May `user` approve / reject `po` (whatever its status)? The approvers are the people given "Approve / reject
    purchase orders" (Permissions page); any one of them may decide. Never on their own PO, except administrators
    (who can manage permissions) and superusers."""
    ws = po.workspace_id
    if user.is_superuser:
        return True
    if not has_perm(user, ws, "purchase_orders.approve"):
        return False
    return po.requested_by_id != user.pk or has_perm(user, ws, "team.manage_permissions")


def approves_own(po, user):
    """Is `user` an approver submitting their own PO? Then it is approved as it is submitted (no approval step)."""
    return po.requested_by_id == user.pk and can(user, po.workspace_id, "purchase_orders.approve")


def approve_refusal(po, user, verb="approve"):
    """Why `user` may not approve / reject `po`, in words."""
    if not can(user, po.workspace_id, "purchase_orders.approve"):
        return f"You don't have permission to {verb} purchase orders."
    if po.requested_by_id == user.pk:
        return f"You can't {verb} your own PO. Ask another approver."
    return f"You can't {verb} this PO."


def allowed_actions(po, user):
    """What `user` may do with `po` now. The endpoints enforce the same rules; the app shows buttons from this."""
    ws = po.workspace_id
    own = po.requested_by_id == user.pk
    may_approve = may_decide(po, user)
    editable = po.is_editable and (own or user.is_superuser)
    return {
        "edit": editable,
        "delete": po.status == PurchaseOrder.DRAFT and (own or user.is_superuser),
        "submit": editable,
        # Submitting approves it at once (an approver's own PO): the app says "Approve" instead of "Submit".
        "submit_approves": editable and approves_own(po, user),
        "withdraw": po.status == PurchaseOrder.SUBMITTED and (own or user.is_superuser),
        "approve": po.status == PurchaseOrder.SUBMITTED and may_approve,
        "reject": po.status == PurchaseOrder.SUBMITTED and may_approve,
        "cancel": po.status == PurchaseOrder.APPROVED and can(user, ws, "purchase_orders.cancel"),
        "close": po.status == PurchaseOrder.APPROVED and is_finance(user, ws),
        "finance": is_finance(user, ws),
    }


# ── Totals ────────────────────────────────────────────────────────────────────
def line_total(quantity, rate):
    return money(Decimal(quantity) * Decimal(rate))


def calculate_totals(po, lines=None, save=True):
    """Each line's total (quantity x rate, to the cent), then subtotal, GST (when applied) and total."""
    lines = list(po.lines.all()) if lines is None else lines
    subtotal = Decimal("0.00")
    for line in lines:
        line.total = line_total(line.quantity, line.rate)
        subtotal += line.total
    po.subtotal = money(subtotal)
    po.gst_amount = money(po.subtotal * Decimal(po.gst_rate) / 100) if po.apply_gst else Decimal("0.00")
    po.total = money(po.subtotal + po.gst_amount)
    if save:
        po.save(update_fields=["subtotal", "gst_amount", "total", "updated_at"])
    return po


# ── History ───────────────────────────────────────────────────────────────────
def log_event(po, actor, kind, from_status="", to_status="", note="", changes=None, is_finance=False):
    return POEvent.objects.create(
        purchase_order=po, actor=actor, kind=kind, from_status=from_status or "", to_status=to_status or "",
        note=note or "", changes=changes or {}, is_finance=is_finance,
    )


def _plain(value):
    if value is None:
        return None
    if isinstance(value, Decimal):
        return str(money(value))
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "pk"):
        return str(value)
    return value


def snapshot_for_history(po):
    """The parts of a PO an edit can change, in a form that can be compared and stored as JSON."""
    return {
        "title": po.title,
        "project": str(po.project) if po.project_id else None,
        "primary_equipment": str(po.primary_equipment) if po.primary_equipment_id else None,
        "vendor": (po.vendor.name if po.vendor_id else (po.vendor_snapshot or {}).get("name")) or None,
        "needed_by": _plain(po.needed_by),
        "delivery_address": po.delivery_address,
        "notes": po.notes,
        "apply_gst": po.apply_gst,
        "gst_rate": _plain(po.gst_rate),
        "lines": [
            {
                "equipment": str(line.equipment) if line.equipment_id else None,
                "description": line.description,
                "quantity": _plain(line.quantity),
                "unit": line.unit,
                "rate": _plain(line.rate),
                "total": _plain(line.total),
            }
            for line in po.lines.select_related("equipment").all()
        ],
        "total": _plain(po.total),
    }


def diff_for_history(before, after):
    """{field: [old, new]} for what an edit changed."""
    return {key: [before.get(key), after.get(key)] for key in after if before.get(key) != after.get(key)}
