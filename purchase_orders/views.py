"""
Purchase order API (docs/PO_TRACKING_PLAN.md):

    /api/purchase-orders/equipment/        the PO equipment list (read: anyone raising POs; write: manage_equipment)
    /api/purchase-orders/vendors/          vendors (read: anyone raising POs; write: manage_vendors)
    /api/purchase-orders/                  POs: list (only what the caller may see), create a draft
    /api/purchase-orders/<id>/             one PO; edit / delete while it's the requester's draft
    /api/purchase-orders/<id>/history/     what happened to it (finance-only events for finance)
    /api/purchase-orders/<id>/submit|withdraw|approve|reject|cancel|close/   the approval steps (POST)
    /api/purchase-orders/summary/          the caller's counts (theirs by status, waiting for their approval)
    /api/purchase-orders/<id>/pdf/         the PO as a PDF (kept at approval; drafts made on the fly)
    /api/purchase-orders/<id>/documents/   its attachments;  /api/po-documents/<id>/download/  one of them
"""

import io

from django.db.models import Count, Q
from django.http import FileResponse, Http404
from rest_framework.views import APIView
from rest_framework import permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from user_permissions.access import workspaces_with
from user_permissions.drf import ActionPermissions, request_workspace_id, require
from workspaces.models import WorkspaceMember

from . import documents as po_documents
from . import services, workflow
from .models import Equipment, PODocument, POEvent, PurchaseOrder, Vendor
from .serializers import (
    EquipmentSerializer, POEventSerializer, PurchaseOrderListSerializer, PurchaseOrderSerializer, VendorSerializer,
)

TRUE = {"1", "true", "yes"}
UUID_PATTERN = r"[0-9a-fA-F-]{36}"


def _workspaces_with_any(user, codes):
    """Workspace ids where `user` has any of `codes` (None = all, for superusers)."""
    if user.is_superuser:
        return None
    found = set()
    for code in codes:
        found |= workspaces_with(user, code)
    return found


class _NoPaginationOnRequest:
    """?pagination=false returns the whole list (for pickers)."""

    def paginate_queryset(self, queryset):
        if self.request.query_params.get("pagination") == "false":
            return None
        return super().paginate_queryset(queryset)


class _CatalogViewSet(_NoPaginationOnRequest, viewsets.ModelViewSet):
    """Equipment and vendors: read by anyone working with POs in the workspace, changed by its managers. Removing
    one that's on a PO only deactivates it (POs keep pointing at it)."""

    permission_classes = [permissions.IsAuthenticated, ActionPermissions]
    model = None
    read_codes = ()
    manage_code = ""
    noun = ""
    search_fields = ()
    # ?ordering=<key> / -<key>: the table's sortable columns, mapped to fields (po_count is annotated below).
    ordering_map = {}
    default_ordering = ()

    def ordered(self, queryset):
        key = (self.request.query_params.get("ordering") or "").strip()
        field = self.ordering_map.get(key.lstrip("-"))
        if not field:
            return queryset.order_by(*self.default_ordering)
        return queryset.order_by(f"{'-' if key.startswith('-') else ''}{field}", *self.default_ordering)

    @property
    def action_permissions(self):
        return {
            "list": self.read_codes, "retrieve": self.read_codes,
            "create": self.manage_code, "update": self.manage_code, "partial_update": self.manage_code,
            "destroy": self.manage_code,
        }

    @property
    def action_permission_messages(self):
        return {
            "list": f"You don't have permission to see {self.noun}.",
            "create": f"You don't have permission to manage {self.noun}.",
            "update": f"You don't have permission to manage {self.noun}.",
            "partial_update": f"You don't have permission to manage {self.noun}.",
            "destroy": f"You don't have permission to manage {self.noun}.",
        }

    def get_queryset(self):
        user = self.request.user
        queryset = self.model.objects.all()
        allowed = _workspaces_with_any(user, self.read_codes)
        if allowed is not None:
            queryset = queryset.filter(workspace_id__in=allowed)
        workspace = self.request.query_params.get("workspace")
        if workspace:
            queryset = queryset.filter(workspace_id=workspace)

        # Inactive ones exist only for their managers. Lists show active ones unless ?active=all / false.
        managed = _workspaces_with_any(user, (self.manage_code,))
        if managed is not None:
            queryset = queryset.filter(Q(is_active=True) | Q(workspace_id__in=managed))
        if self.action == "list":
            active = self.request.query_params.get("active", "true").lower()
            if active in {"0", "false", "no"}:
                queryset = queryset.filter(is_active=False)
            elif active != "all":
                queryset = queryset.filter(is_active=True)

        search = (self.request.query_params.get("search") or "").strip()
        if search:
            match = Q()
            for field in self.search_fields:
                match |= Q(**{f"{field}__icontains": search})
            queryset = queryset.filter(match)
        return self.ordered(queryset.annotate(po_count=self.po_count()))

    def po_count(self):
        raise NotImplementedError

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if getattr(self, "action", None) == "create":
            context["workspace_id"] = request_workspace_id(self.request)
        return context

    def perform_create(self, serializer):
        workspace_id = request_workspace_id(self.request)
        require(self.request.user, workspace_id, self.manage_code, f"You don't have permission to manage {self.noun}.")
        serializer.save(workspace_id=workspace_id, created_by=self.request.user)

    def destroy(self, request, *args, **kwargs):
        item = self.get_object()
        if self.in_use(item):
            item.is_active = False
            item.save(update_fields=["is_active", "updated_at"])
            return Response({"detail": f"{item} is on purchase orders, so it was deactivated instead of deleted.",
                             "deactivated": True})
        item.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def in_use(self, item):
        raise NotImplementedError


class EquipmentViewSet(_CatalogViewSet):
    model = Equipment
    serializer_class = EquipmentSerializer
    read_codes = ("purchase_orders.view", "purchase_orders.add", "purchase_orders.manage_equipment")
    manage_code = "purchase_orders.manage_equipment"
    noun = "PO equipment"
    search_fields = ("equipment_id", "name", "category", "make", "model", "serial_number")
    ordering_map = {"equipment_id": "equipment_id", "name": "name", "category": "category", "make": "make",
                    "serial_number": "serial_number", "po_count": "po_count"}
    default_ordering = ("equipment_id",)

    def get_queryset(self):
        queryset = super().get_queryset()
        category = self.request.query_params.get("category")
        if category:
            queryset = queryset.filter(category__iexact=category)
        return queryset

    def po_count(self):
        return Count("po_lines__purchase_order", distinct=True, filter=Q(po_lines__purchase_order__is_deleted=False))

    def in_use(self, item):
        return item.po_lines.exists() or item.primary_on_purchase_orders.exists()


class VendorViewSet(_CatalogViewSet):
    model = Vendor
    serializer_class = VendorSerializer
    read_codes = ("purchase_orders.view", "purchase_orders.add", "purchase_orders.manage_vendors",
                  "purchase_orders.finance")
    manage_code = "purchase_orders.manage_vendors"
    noun = "vendors"
    search_fields = ("name", "contact_name", "email", "phone", "gst_number")
    ordering_map = {"name": "name", "contact_name": "contact_name", "email": "email", "phone": "phone",
                    "gst_number": "gst_number", "po_count": "po_count"}
    default_ordering = ("name",)

    def po_count(self):
        return Count("purchase_orders", distinct=True, filter=Q(purchase_orders__is_deleted=False))

    def in_use(self, item):
        return PurchaseOrder.all_objects.filter(vendor=item).exists()


class PurchaseOrderViewSet(_NoPaginationOnRequest, viewsets.ModelViewSet):
    permission_classes = [permissions.IsAuthenticated]
    lookup_value_regex = UUID_PATTERN
    # ?ordering=<key> / -<key>. Keys are the list's sortable columns; some map to a related field.
    ORDERING = {"created_at": "created_at", "updated_at": "updated_at", "total": "total", "po_number": "po_number",
                "status": "status", "needed_by": "needed_by", "approved_at": "approved_at",
                "vendor": "vendor__name", "for": "project__name", "title": "title",
                "requested_by": "requested_by__first_name"}

    def get_serializer_class(self):
        return PurchaseOrderListSerializer if self.action == "list" else PurchaseOrderSerializer

    def get_queryset(self):
        user = self.request.user
        queryset = services.visible_purchase_orders(user).select_related(
            "project__client", "primary_equipment", "vendor", "requested_by", "approved_by",
            "rejected_by", "cancelled_by", "closed_by",
        )
        if self.action == "list":
            return self._filter(queryset.annotate(line_count=Count("lines")))
        return queryset.prefetch_related("lines__equipment")

    def _filter(self, queryset):
        params = self.request.query_params
        user = self.request.user
        if params.get("workspace"):
            queryset = queryset.filter(workspace_id=params["workspace"])
        if params.get("status"):
            queryset = queryset.filter(status__in=[s.strip() for s in params["status"].split(",") if s.strip()])
        if params.get("kind"):
            queryset = queryset.filter(kind=params["kind"])
        if params.get("project"):
            queryset = queryset.filter(project_id=params["project"])
        if params.get("equipment"):
            queryset = queryset.filter(
                Q(primary_equipment_id=params["equipment"]) | Q(lines__equipment_id=params["equipment"])).distinct()
        if params.get("vendor"):
            queryset = queryset.filter(vendor_id=params["vendor"])
        if params.get("requested_by"):
            queryset = queryset.filter(requested_by_id=params["requested_by"])
        if params.get("mine", "").lower() in TRUE:
            queryset = queryset.filter(requested_by=user)
        if params.get("awaiting_me", "").lower() in TRUE:
            queryset = queryset.filter(status=PurchaseOrder.SUBMITTED)
            approve_in = _workspaces_with_any(user, ("purchase_orders.approve",))
            if approve_in is not None:
                queryset = queryset.filter(workspace_id__in=approve_in).exclude(requested_by=user)
        if params.get("date_from"):
            queryset = queryset.filter(created_at__date__gte=params["date_from"])
        if params.get("date_to"):
            queryset = queryset.filter(created_at__date__lte=params["date_to"])
        search = (params.get("search") or "").strip()
        if search:
            queryset = queryset.filter(
                Q(po_number__icontains=search) | Q(title__icontains=search) | Q(vendor__name__icontains=search)
                | Q(vendor_snapshot__name__icontains=search) | Q(project__name__icontains=search)
                | Q(project__client__name__icontains=search) | Q(primary_equipment__equipment_id__icontains=search)
                | Q(primary_equipment__name__icontains=search) | Q(lines__description__icontains=search)
            ).distinct()
        ordering = params.get("ordering") or "-created_at"
        field = self.ORDERING.get(ordering.lstrip("-"))
        if field:
            queryset = queryset.order_by(f"{'-' if ordering.startswith('-') else ''}{field}", "-created_at")
        return queryset

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if getattr(self, "action", None) == "create":
            context["workspace_id"] = request_workspace_id(self.request)
        return context

    def perform_create(self, serializer):
        # The PO's workspace is the project's / equipment's (checked in the serializer); creating needs "add" there.
        workspace_id = serializer.validated_data["_workspace_id"]
        require(self.request.user, workspace_id, "purchase_orders.add",
                "You don't have permission to create purchase orders.")
        serializer.save()

    def _check(self, po, action_name, message):
        if not services.allowed_actions(po, self.request.user)[action_name]:
            raise PermissionDenied(message)

    def perform_update(self, serializer):
        po = serializer.instance
        if not po.is_editable:
            message = f"This PO is {po.get_status_display().lower()}, so it can't be changed."
        else:
            message = "Only the person who raised this PO can change it."
        self._check(po, "edit", message)
        serializer.save()

    def perform_destroy(self, po):
        if po.status != PurchaseOrder.DRAFT:
            raise PermissionDenied("Only a draft PO can be deleted.")
        self._check(po, "delete", "Only the person who raised this PO can delete it.")
        services.log_event(po, self.request.user, POEvent.DELETED, from_status=po.status, to_status=po.status)
        po.delete()

    # ── Approval steps (purchase_orders.workflow) ──
    def _step(self, request, run, *args):
        po = self.get_object()  # 404 unless the caller may see it
        try:
            po = run(po, request.user, *args)
        except workflow.WorkflowError as exc:
            return Response({"error": str(exc), "detail": str(exc)}, status=exc.status)
        po = self.get_queryset().get(pk=po.pk)
        return Response(PurchaseOrderSerializer(po, context=self.get_serializer_context()).data)

    @staticmethod
    def _text(request, key):
        body = request.data if hasattr(request.data, "get") else {}
        return str(body.get(key) or "")

    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        """Send the draft (or rejected PO) for approval. Approvers are notified."""
        return self._step(request, workflow.submit)

    @action(detail=True, methods=["post"])
    def withdraw(self, request, pk=None):
        """Take a submitted PO back to draft (the requester)."""
        return self._step(request, workflow.withdraw)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        """{note?} Approve it: the PO number is made now. The requester is notified."""
        return self._step(request, workflow.approve, self._text(request, "note"))

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        """{reason} Send it back to the requester."""
        return self._step(request, workflow.reject, self._text(request, "reason"))

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        """{reason} Cancel an approved PO. Its number is never reused."""
        return self._step(request, workflow.cancel, self._text(request, "reason"))

    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        """{note?} Finance: the PO is done."""
        return self._step(request, workflow.close, self._text(request, "note"))

    @action(detail=False, methods=["get"])
    def summary(self, request):
        """Counts for the caller: their POs by status, and how many are waiting for their approval."""
        visible = services.visible_purchase_orders(request.user)
        mine = visible.filter(requested_by=request.user).values("status").annotate(n=Count("id"))
        waiting = [po for po in visible.filter(status=PurchaseOrder.SUBMITTED)
                   if services.may_decide(po, request.user)]
        return Response({
            "mine": {row["status"]: row["n"] for row in mine},
            "awaiting_my_approval": len(waiting),
        })

    @action(detail=True, methods=["get"])
    def pdf(self, request, pk=None):
        """The PO as a PDF: the copy kept at approval for a numbered PO, a DRAFT made on the fly otherwise."""
        po = self.get_object()
        content, filename = po_documents.po_pdf(po, request.user)
        return FileResponse(io.BytesIO(content), as_attachment=True, filename=filename, content_type="application/pdf")

    @action(detail=True, methods=["get"])
    def documents(self, request, pk=None):
        """The PO's attachments (the approved PDF, ...); finance-only files only for finance."""
        po = self.get_object()
        files = PODocument.objects.filter(purchase_order=po).select_related("uploaded_by")
        if not services.is_finance(request.user, po.workspace_id):
            files = files.filter(is_finance=False)
        return Response([po_documents.document_json(document) for document in files])

    @action(detail=True, methods=["get"])
    def history(self, request, pk=None):
        po = self.get_object()
        events = po.events.select_related("actor")
        if not services.is_finance(request.user, po.workspace_id):
            events = events.filter(is_finance=False)
        return Response(POEventSerializer(events, many=True).data)


class PODocumentDownloadView(APIView):
    """GET /api/po-documents/<id>/download/ — one attachment, for anyone who can see its PO (finance files: finance)."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        document = PODocument.objects.select_related("purchase_order").filter(pk=pk).first()
        if document is None or not services.visible_purchase_orders(request.user).filter(
                pk=document.purchase_order_id).exists():
            raise Http404
        if document.is_finance and not services.is_finance(request.user, document.purchase_order.workspace_id):
            raise Http404
        try:
            handle = document.file.open("rb")
        except Exception:  # noqa: BLE001
            return Response({"error": "That file couldn't be read from storage. Please try again."}, status=502)
        return FileResponse(handle, as_attachment=True, filename=document.original_name or "document",
                            content_type=document.content_type or "application/octet-stream")
