"""
A purchase order's way through approval (docs/PO_TRACKING_PLAN.md §2):

    draft --submit--> submitted --approve--> approved --close--> closed
      ^  <--withdraw--    |                     |
      |                reject                 cancel
      +---- rejected <----+                     +--> cancelled

The PO number is made only in approve(), in the same transaction that approves the PO: if anything fails, nothing
is saved and no number is used up. Every step locks the PO row first, so two people acting at once can't both
succeed, and is written to the history (POEvent) and announced (notifications).
"""

from django.db import transaction
from django.utils import timezone

from core.utils.envision_time import ENVISION_TZ
from notifications.models import Notification
from notifications.notify import notify
from user_permissions.access import has_perm
from workspaces.models import WorkspaceMember

from . import documents, services
from .models import POEvent, PONumberSequence, PurchaseOrder


class WorkflowError(Exception):
    """A step that isn't allowed now (shown to the person trying it)."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ── Numbers ───────────────────────────────────────────────────────────────────
# Every equipment PO is numbered in one series per year: 26-EQUP-00001, 26-EQUP-00002, ...
EQUIPMENT_KEY = "EQUP"


def number_key(po):
    """The middle part of the PO number: the project client's code, or "EQUP" for every equipment PO."""
    if po.kind == PurchaseOrder.KIND_PROJECT:
        client = po.project.client if po.project_id else None
        if client is None:
            raise WorkflowError(f"The project {po.project} has no client. Add the client to the project first.")
        if not client.code:
            raise WorkflowError(f"The client {client.name} has no code. Add one on the Clients page first.")
        return client.code
    return EQUIPMENT_KEY


def next_po_number(po, when=None):
    """Take the next number in the PO's series: (workspace, year approved, kind, key). Call inside a transaction —
    the series row stays locked until it ends, so two approvals at once get different numbers."""
    when = when or timezone.now()
    year = when.astimezone(ENVISION_TZ).year
    key = number_key(po)
    PONumberSequence.objects.get_or_create(workspace_id=po.workspace_id, year=year, kind=po.kind, key=key)
    series = PONumberSequence.objects.select_for_update().get(
        workspace_id=po.workspace_id, year=year, kind=po.kind, key=key)
    series.last_value += 1
    series.save(update_fields=["last_value"])
    return year, key, series.last_value, f"{year % 100:02d}-{key}-{series.last_value:05d}"


# ── Who hears about it ────────────────────────────────────────────────────────
def _name(user):
    return (user.get_full_name() or user.email) if user else "Someone"


def approvers_of(po):
    """Who decides on the PO: everyone who may approve POs in its workspace, except the requester."""
    members = (WorkspaceMember.objects.filter(workspace_id=po.workspace_id, is_active=True, user__is_active=True)
               .select_related("user"))
    return [m.user for m in members
            if m.user_id != po.requested_by_id and has_perm(m.user, po.workspace_id, "purchase_orders.approve")]


def _about(po):
    if po.kind == PurchaseOrder.KIND_PROJECT and po.project_id:
        return f"project PO for {po.project.name}"
    if po.primary_equipment_id:
        return f"equipment PO for {po.primary_equipment.equipment_id} {po.primary_equipment.name}"
    return "PO"


def _money(value):
    return f"${services.money(value):,.2f}"


def notify_po(po, actor, kind, note=""):
    who = _name(actor)
    about = _about(po)
    number = po.display_number
    if kind == Notification.PO_SUBMITTED:
        recipients = approvers_of(po)
        title = f"PO waiting for your approval"
        message = f"{who} submitted a {about} ({_money(po.total)}). It needs your approval."
    elif kind == Notification.PO_APPROVED:
        recipients = [po.requested_by]
        title = f"PO {number} approved"
        message = f"Your {about} was approved by {who}. PO number: {number}."
    elif kind == Notification.PO_REJECTED:
        recipients = [po.requested_by]
        title = "PO rejected"
        message = f"{who} rejected your {about}: {note}"
    elif kind == Notification.PO_CANCELLED:
        recipients = [po.requested_by, po.approved_by]
        title = f"PO {number} cancelled"
        message = f"{who} cancelled PO {number} ({about}): {note}"
    elif kind == Notification.PO_CLOSED:
        recipients = [po.requested_by]
        title = f"PO {number} closed"
        message = f"{who} closed PO {number} ({about})." + (f" {note}" if note else "")
    else:
        raise ValueError(kind)
    return notify(recipients, actor, kind, title, message, f"/purchase-orders/{po.id}", po.workspace,
                  "purchase_order", po.id)


# ── Steps ─────────────────────────────────────────────────────────────────────
def _locked(po):
    # Lock only the PO row: PostgreSQL refuses FOR UPDATE on the optional (outer-joined) related rows.
    return (PurchaseOrder.objects.select_for_update(of=("self",))
            .select_related("project__client", "primary_equipment", "vendor", "requested_by",
                            "approved_by", "workspace")
            .get(pk=po.pk))


def _allowed(po, user, step, message):
    if not services.allowed_actions(po, user)[step]:
        raise WorkflowError(message, status=403)


def _status_problem(po, *statuses):
    return f"This PO is {po.get_status_display().lower()}." if po.status not in statuses else None


def check_ready(po):
    """What has to be on a PO before it goes for approval."""
    lines = list(po.lines.select_related("equipment"))
    if not lines:
        raise WorkflowError("Add at least one line before submitting.")
    if po.total <= 0:
        raise WorkflowError("The PO total must be more than $0.00.")
    if not po.vendor_id and not (po.vendor_snapshot or {}).get("name"):
        raise WorkflowError("Choose or enter the vendor before submitting.")
    if po.vendor_id and not po.vendor.is_active:
        raise WorkflowError(f"The vendor {po.vendor.name} is no longer active. Choose another one.")
    inactive = [str(line.equipment) for line in lines if line.equipment_id and not line.equipment.is_active]
    if inactive:
        raise WorkflowError(f"This equipment is no longer in use: {', '.join(inactive)}.")
    number_key(po)  # project POs: the client code the number will need


@transaction.atomic
def submit(po, user):
    po = _locked(po)
    problem = _status_problem(po, *PurchaseOrder.EDITABLE)
    if problem:
        raise WorkflowError(f"{problem} Only a draft or rejected PO can be submitted.")
    _allowed(po, user, "submit", "Only the person who raised this PO can submit it.")
    check_ready(po)
    before = po.status
    po.status = PurchaseOrder.SUBMITTED
    po.submitted_at = timezone.now()
    po.rejected_by, po.rejected_at, po.rejection_reason = None, None, ""
    po.save(update_fields=["status", "submitted_at", "rejected_by", "rejected_at", "rejection_reason", "updated_at"])
    services.log_event(po, user, POEvent.SUBMITTED, before, po.status,
                       note="Resubmitted" if before == PurchaseOrder.REJECTED else "")
    # Raised by an approver: approved straight away (no one else is asked).
    if services.approves_own(po, user):
        return approve(po, user, note="Approved automatically: raised by an approver", own=True)
    notify_po(po, user, Notification.PO_SUBMITTED)
    return po


@transaction.atomic
def withdraw(po, user):
    po = _locked(po)
    problem = _status_problem(po, PurchaseOrder.SUBMITTED)
    if problem:
        raise WorkflowError(f"{problem} Only a submitted PO can be withdrawn.")
    _allowed(po, user, "withdraw", "Only the person who raised this PO can withdraw it.")
    po.status = PurchaseOrder.DRAFT
    po.save(update_fields=["status", "updated_at"])
    services.log_event(po, user, POEvent.WITHDRAWN, PurchaseOrder.SUBMITTED, po.status)
    return po


@transaction.atomic
def approve(po, user, note="", own=False):
    """Approve the PO and give it its number. All or nothing. `own`: an approver's own PO, approved as they submit
    it (submit() decides that; the approve endpoint never passes it)."""
    po = _locked(po)
    problem = _status_problem(po, PurchaseOrder.SUBMITTED)
    if problem:
        raise WorkflowError(f"{problem} Only a submitted PO can be approved.")
    if not (own and services.approves_own(po, user)):
        _allowed(po, user, "approve", services.approve_refusal(po, user))
    check_ready(po)

    now = timezone.now()
    po.number_year, po.number_key, po.number_sequence, po.po_number = next_po_number(po, now)
    if po.vendor_id:
        po.vendor_snapshot = po.vendor.snapshot()  # exactly what the PO says, even if the vendor changes later
    po.status = PurchaseOrder.APPROVED
    po.approved_by, po.approved_at = user, now
    po.save(update_fields=["number_year", "number_key", "number_sequence", "po_number", "vendor_snapshot",
                           "status", "approved_by", "approved_at", "updated_at"])
    services.log_event(po, user, POEvent.APPROVED, PurchaseOrder.SUBMITTED, po.status,
                       note=f"PO number {po.po_number}" + (f". {note}" if note else ""))
    # The PDF as approved, kept in the documents bucket under the PO number (never blocks the approval).
    documents.store_po_pdf(po, user)
    notify_po(po, user, Notification.PO_APPROVED)
    return po


@transaction.atomic
def reject(po, user, reason):
    reason = (reason or "").strip()
    if not reason:
        raise WorkflowError("Say why the PO is rejected.")
    po = _locked(po)
    problem = _status_problem(po, PurchaseOrder.SUBMITTED)
    if problem:
        raise WorkflowError(f"{problem} Only a submitted PO can be rejected.")
    _allowed(po, user, "reject", services.approve_refusal(po, user, "reject"))
    po.status = PurchaseOrder.REJECTED
    po.rejected_by, po.rejected_at, po.rejection_reason = user, timezone.now(), reason
    po.save(update_fields=["status", "rejected_by", "rejected_at", "rejection_reason", "updated_at"])
    services.log_event(po, user, POEvent.REJECTED, PurchaseOrder.SUBMITTED, po.status, note=reason)
    notify_po(po, user, Notification.PO_REJECTED, reason)
    return po


@transaction.atomic
def cancel(po, user, reason):
    reason = (reason or "").strip()
    if not reason:
        raise WorkflowError("Say why the PO is cancelled.")
    po = _locked(po)
    problem = _status_problem(po, PurchaseOrder.APPROVED)
    if problem:
        raise WorkflowError(f"{problem} Only an approved PO can be cancelled.")
    _allowed(po, user, "cancel", "You don't have permission to cancel purchase orders.")
    po.status = PurchaseOrder.CANCELLED
    po.cancelled_by, po.cancelled_at, po.cancel_reason = user, timezone.now(), reason
    po.save(update_fields=["status", "cancelled_by", "cancelled_at", "cancel_reason", "updated_at"])
    services.log_event(po, user, POEvent.CANCELLED, PurchaseOrder.APPROVED, po.status,
                       note=f"{reason} (PO number {po.po_number} is not reused)")
    notify_po(po, user, Notification.PO_CANCELLED, reason)
    return po


@transaction.atomic
def close(po, user, note=""):
    po = _locked(po)
    problem = _status_problem(po, PurchaseOrder.APPROVED)
    if problem:
        raise WorkflowError(f"{problem} Only an approved PO can be closed.")
    _allowed(po, user, "close", "Only finance can close purchase orders.")
    po.status = PurchaseOrder.CLOSED
    po.closed_by, po.closed_at = user, timezone.now()
    po.save(update_fields=["status", "closed_by", "closed_at", "updated_at"])
    services.log_event(po, user, POEvent.CLOSED, PurchaseOrder.APPROVED, po.status, note=(note or "").strip())
    notify_po(po, user, Notification.PO_CLOSED, (note or "").strip())
    return po
