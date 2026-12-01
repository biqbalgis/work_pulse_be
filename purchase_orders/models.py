"""
Purchase orders (POs): raised for equipment (from the PO equipment list) or for a project, approved by someone with
"Approve / reject purchase orders", and only then given a number:

    equipment PO   26-EQUP-00001       (year approved - "EQUP" - sequence: one series for all equipment POs)
    project PO     26-CNRL-00001       (year approved - the project client's code - sequence)

Status: draft -> submitted -> approved -> closed, with rejected (back to the requester) and cancelled.
Finance-only: vendor invoices recorded against a PO (POInvoice), and the history / documents marked is_finance.
See docs/PO_TRACKING_PLAN.md.
"""

import os
import re
import uuid
from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from core.models import SoftDeleteModel
from reports.storage import document_storage

User = settings.AUTH_USER_MODEL
DEFAULT_GST_RATE = Decimal("5.00")


class Equipment(SoftDeleteModel):
    """The equipment POs are raised for. Used only by purchase orders (not the Rates list or field tickets)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="po_equipment")
    # The company's own ID, e.g. "24530023": capitals, digits and dashes. Unique in the workspace, deleted equipment
    # included (IDs come from the company's equipment system and are never reused).
    equipment_id = models.CharField(max_length=30)
    name = models.CharField(max_length=255)
    category = models.CharField(max_length=100, blank=True, default="")
    make = models.CharField(max_length=100, blank=True, default="")
    model = models.CharField(max_length=100, blank=True, default="")
    serial_number = models.CharField(max_length=100, blank=True, default="")
    year = models.PositiveSmallIntegerField(null=True, blank=True)
    notes = models.TextField(blank=True, default="")
    # Inactive: no longer offered for new POs, still shown on old ones.
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["equipment_id"]
        verbose_name_plural = "equipment"
        constraints = [
            models.UniqueConstraint(fields=["workspace", "equipment_id"], name="unique_po_equipment_id_per_workspace"),
        ]
        indexes = [models.Index(fields=["workspace", "is_active"], name="po_equipment_active_idx")]

    def __str__(self):
        return f"{self.equipment_id} {self.name}"


class Vendor(SoftDeleteModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="vendors")
    name = models.CharField(max_length=255)
    contact_name = models.CharField(max_length=255, blank=True, default="")
    email = models.EmailField(blank=True, default="")
    phone = models.CharField(max_length=50, blank=True, default="")
    address = models.TextField(blank=True, default="")
    gst_number = models.CharField(max_length=50, blank=True, default="")
    notes = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["workspace", "name"], condition=models.Q(is_deleted=False),
                                    name="unique_active_vendor_name_per_workspace"),
        ]

    # The vendor details printed on a PO (PurchaseOrder.vendor_snapshot).
    SNAPSHOT_FIELDS = ("name", "contact_name", "email", "phone", "address", "gst_number")

    def snapshot(self):
        return {field: getattr(self, field) for field in self.SNAPSHOT_FIELDS}

    def __str__(self):
        return self.name


class PurchaseOrder(SoftDeleteModel):
    KIND_EQUIPMENT = "equipment"
    KIND_PROJECT = "project"
    KIND_CHOICES = ((KIND_EQUIPMENT, "Equipment"), (KIND_PROJECT, "Project"))

    DRAFT = "draft"
    SUBMITTED = "submitted"
    REJECTED = "rejected"
    APPROVED = "approved"
    CLOSED = "closed"
    CANCELLED = "cancelled"
    STATUS_CHOICES = (
        (DRAFT, "Draft"),
        (SUBMITTED, "Submitted"),
        (REJECTED, "Rejected"),
        (APPROVED, "Approved"),
        (CLOSED, "Closed"),
        (CANCELLED, "Cancelled"),
    )
    # The requester may still change the PO.
    EDITABLE = (DRAFT, REJECTED)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="purchase_orders")
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=DRAFT)

    # Given on approval only (purchase_orders.services), never changed or reused. Blank before.
    po_number = models.CharField(max_length=40, blank=True, default="")
    number_year = models.PositiveSmallIntegerField(null=True, blank=True)
    number_key = models.CharField(max_length=30, blank=True, default="")
    number_sequence = models.PositiveIntegerField(null=True, blank=True)

    project = models.ForeignKey("projects.Project", on_delete=models.PROTECT, null=True, blank=True,
                                related_name="purchase_orders")
    # Equipment POs: the main equipment (the first line's), shown in lists and searches.
    primary_equipment = models.ForeignKey(Equipment, on_delete=models.PROTECT, null=True, blank=True,
                                          related_name="primary_on_purchase_orders")
    title = models.CharField(max_length=255, blank=True, default="")

    vendor = models.ForeignKey(Vendor, on_delete=models.PROTECT, null=True, blank=True, related_name="purchase_orders")
    # The vendor details as typed for a one-off vendor, or (from approval on) exactly as printed on the PO.
    vendor_snapshot = models.JSONField(default=dict, blank=True)

    needed_by = models.DateField(null=True, blank=True)
    delivery_address = models.TextField(blank=True, default="")
    notes = models.TextField(blank=True, default="")

    apply_gst = models.BooleanField(default=True)
    gst_rate = models.DecimalField(
        max_digits=5, decimal_places=2, default=DEFAULT_GST_RATE,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
    )
    # Worked out by the server from the lines (services.calculate_totals), never taken from the client.
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    gst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))

    # Approvers aren't picked per PO: anyone given "Approve / reject purchase orders" may decide (not on their own).
    requested_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="purchase_orders")
    submitted_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    approved_at = models.DateTimeField(null=True, blank=True)
    rejected_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    rejected_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True, default="")
    cancelled_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.TextField(blank=True, default="")
    closed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    closed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["workspace", "po_number"], condition=~models.Q(po_number=""),
                                    name="unique_po_number_per_workspace"),
        ]
        indexes = [
            models.Index(fields=["workspace", "status"], name="po_workspace_status_idx"),
            models.Index(fields=["workspace", "requested_by"], name="po_workspace_requester_idx"),
            models.Index(fields=["workspace", "po_number"], name="po_workspace_number_idx"),
        ]

    @property
    def reference(self):
        """How the PO is called before it has a number: "Draft #A1B2C3"."""
        return f"Draft #{self.id.hex[:6].upper()}"

    @property
    def display_number(self):
        return self.po_number or self.reference

    @property
    def is_editable(self):
        return self.status in self.EDITABLE

    def __str__(self):
        return self.display_number


class PurchaseOrderLine(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name="lines")
    position = models.PositiveIntegerField(default=0)
    # Equipment POs: the equipment this line is for (required). Project POs: none.
    equipment = models.ForeignKey(Equipment, on_delete=models.PROTECT, null=True, blank=True, related_name="po_lines")
    # Project POs: what is being bought (required). Equipment POs: optional detail.
    description = models.TextField(blank=True, default="")
    quantity = models.DecimalField(max_digits=12, decimal_places=2)
    unit = models.CharField(max_length=20, blank=True, default="")
    rate = models.DecimalField(max_digits=12, decimal_places=2)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        ordering = ["position", "id"]

    def __str__(self):
        return f"{self.purchase_order} #{self.position}"


class POEvent(models.Model):
    """The PO's history (never edited): every change, by whom and when. Finance events only show to finance."""

    CREATED = "created"
    EDITED = "edited"
    SUBMITTED = "submitted"
    WITHDRAWN = "withdrawn"
    APPROVED = "approved"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    CLOSED = "closed"
    DELETED = "deleted"
    PDF_GENERATED = "pdf_generated"
    DOCUMENT_ADDED = "document_added"
    DOCUMENT_REMOVED = "document_removed"
    INVOICE_ADDED = "invoice_added"
    INVOICE_UPDATED = "invoice_updated"
    INVOICE_REMOVED = "invoice_removed"
    KIND_CHOICES = tuple((k, k.replace("_", " ").capitalize()) for k in (
        CREATED, EDITED, SUBMITTED, WITHDRAWN, APPROVED, REJECTED, CANCELLED, CLOSED, DELETED, PDF_GENERATED,
        DOCUMENT_ADDED, DOCUMENT_REMOVED, INVOICE_ADDED, INVOICE_UPDATED, INVOICE_REMOVED,
    ))

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name="events")
    kind = models.CharField(max_length=30, choices=KIND_CHOICES)
    from_status = models.CharField(max_length=20, blank=True, default="")
    to_status = models.CharField(max_length=20, blank=True, default="")
    note = models.TextField(blank=True, default="")
    # For edits: {field: [old, new]}.
    changes = models.JSONField(default=dict, blank=True)
    is_finance = models.BooleanField(default=False)
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.purchase_order} {self.kind}"


class PONumberSequence(models.Model):
    """The last number given in one PO number series: (workspace, year, kind, key), e.g. 2026 / project / CNRL."""

    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    year = models.PositiveSmallIntegerField()
    kind = models.CharField(max_length=20, choices=PurchaseOrder.KIND_CHOICES)
    key = models.CharField(max_length=30)
    last_value = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["workspace", "year", "kind", "key"], name="unique_po_number_series"),
        ]

    def __str__(self):
        return f"{self.year % 100:02d}-{self.key}: {self.last_value}"


def _safe(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name or "").strip("-.") or "file"


def po_document_path(instance, filename):
    """purchase_orders/<PO number>/<type>_<time>_<file>, inside the bucket's folder (AWS_DOCUMENTS_PREFIX). A PO
    without a number yet (draft attachments) uses its UUID as the folder name."""
    stamp = timezone.now().strftime("%Y%m%d-%H%M%S")
    doc_type = (instance.doc_type or "attachment").replace("_", "-")
    po = instance.purchase_order
    folder = _safe(po.po_number) if po.po_number else str(po.id)
    return f"purchase_orders/{folder}/{doc_type}_{stamp}_{_safe(os.path.basename(filename))}"


class PODocument(SoftDeleteModel):
    PO_PDF = "po_pdf"
    QUOTE = "quote"
    ATTACHMENT = "attachment"
    INVOICE = "invoice"
    DOC_TYPE_CHOICES = (
        (PO_PDF, "Purchase order PDF"),
        (QUOTE, "Quote"),
        (ATTACHMENT, "Attachment"),
        (INVOICE, "Vendor invoice"),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name="documents")
    doc_type = models.CharField(max_length=20, choices=DOC_TYPE_CHOICES, default=ATTACHMENT)
    file = models.FileField(storage=document_storage, upload_to=po_document_path, max_length=500)
    original_name = models.CharField(max_length=255, blank=True, default="")
    content_type = models.CharField(max_length=100, blank=True, default="")
    size = models.PositiveBigIntegerField(default=0)
    # Vendor invoices and other finance files: only finance sees them.
    is_finance = models.BooleanField(default=False)
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    uploaded_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-uploaded_at"]

    def __str__(self):
        return self.original_name or self.file.name


class POInvoice(SoftDeleteModel):
    """A vendor's invoice against an approved PO. Finance only (purchase_orders.finance)."""

    RECEIVED = "received"
    APPROVED_FOR_PAYMENT = "approved_for_payment"
    PAID = "paid"
    DISPUTED = "disputed"
    STATUS_CHOICES = (
        (RECEIVED, "Received"),
        (APPROVED_FOR_PAYMENT, "Approved for payment"),
        (PAID, "Paid"),
        (DISPUTED, "Disputed"),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.PROTECT, related_name="invoices")
    invoice_number = models.CharField(max_length=100)
    invoice_date = models.DateField()
    due_date = models.DateField(null=True, blank=True)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2)
    gst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    total = models.DecimalField(max_digits=12, decimal_places=2)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default=RECEIVED)
    paid_at = models.DateField(null=True, blank=True)
    payment_reference = models.CharField(max_length=100, blank=True, default="")
    notes = models.TextField(blank=True, default="")
    document = models.ForeignKey(PODocument, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-invoice_date", "-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["purchase_order", "invoice_number"], condition=models.Q(is_deleted=False),
                                    name="unique_active_invoice_number_per_po"),
        ]

    def __str__(self):
        return f"{self.invoice_number} ({self.purchase_order})"
