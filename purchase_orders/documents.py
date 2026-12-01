"""
The PO's PDF and attachments.

Approved POs: the PDF is made once, at approval, and kept in the documents bucket (DigitalOcean Spaces), in the PO's
own folder named by its number:  <AWS_DOCUMENTS_PREFIX>/purchase_orders/26-EQUP-00001/po-pdf_<time>_PO-26-EQUP-00001.pdf
It never changes afterwards (vendor details, prices and names are as approved), and it is listed as an attachment.
If keeping it fails (storage down), the approval still goes through; the first download makes and keeps it.

Drafts and POs waiting for approval: the PDF is made on the fly (watermarked DRAFT, no number) and not kept.
"""

import logging

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from . import services
from .models import POEvent, PODocument
from .pdf import po_pdf_data, render_po_pdf

logger = logging.getLogger(__name__)


def pdf_filename(po):
    return f"PO-{po.po_number}.pdf" if po.po_number else f"PO-draft-{po.id.hex[:6].upper()}.pdf"


def stored_po_pdf(po):
    return PODocument.objects.filter(purchase_order=po, doc_type=PODocument.PO_PDF).order_by("-uploaded_at").first()


def store_po_pdf(po, user):
    """Make the approved PO's PDF and keep it as the PO's attachment. Never raises: a storage problem is logged and
    the PDF is made again on the first download."""
    try:
        pdf_bytes = render_po_pdf(po_pdf_data(po))
        name = pdf_filename(po)
        with transaction.atomic():
            document = PODocument(purchase_order=po, doc_type=PODocument.PO_PDF, original_name=name,
                                  content_type="application/pdf", size=len(pdf_bytes), uploaded_by=user)
            document.file.save(name, ContentFile(pdf_bytes), save=False)
            document.save()
            services.log_event(po, user, POEvent.PDF_GENERATED, po.status, po.status, note=name)
        return document
    except Exception:  # noqa: BLE001 — the approval matters more than its stored copy
        logger.exception("Could not keep the PDF of purchase order %s", po.display_number)
        return None


def po_pdf(po, user):
    """(bytes, filename) to download: the kept PDF for a numbered PO (made and kept now if missing), otherwise the
    draft made on the fly."""
    if po.po_number:
        document = stored_po_pdf(po) or store_po_pdf(po, user)
        if document is not None:
            try:
                with document.file.open("rb") as handle:
                    return handle.read(), document.original_name or pdf_filename(po)
            except Exception:  # noqa: BLE001 — fall back to making it, so the download still works
                logger.exception("Could not read the kept PDF of purchase order %s", po.display_number)
    return render_po_pdf(po_pdf_data(po)), pdf_filename(po)


def document_json(document):
    user = document.uploaded_by
    return {
        "id": str(document.id),
        "doc_type": document.doc_type,
        "doc_type_label": document.get_doc_type_display(),
        "name": document.original_name or document.file.name.rsplit("/", 1)[-1],
        "content_type": document.content_type,
        "size": document.size,
        "is_finance": document.is_finance,
        "uploaded_by": (user.get_full_name() or user.email) if user else "",
        "uploaded_at": timezone.localtime(document.uploaded_at).isoformat(),
        "download_url": f"/api/po-documents/{document.id}/download/",
    }
