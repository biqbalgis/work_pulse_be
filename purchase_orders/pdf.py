"""
The purchase order PDF, laid out like BOSS's invoices (letter size): logo and company at the top left, a PO number /
page / date box at the top right, Vendor and Ship To boxes, a reference bar, the lines table down the page, and the
Bill To / approval block with the totals box at the bottom.

render_po_pdf(data) -> PDF bytes, from plain data (po_pdf_data(po) builds it from a PurchaseOrder). Long tables continue
on more pages; the totals print on the last one. A PO that isn't approved yet is watermarked DRAFT and has no number.
"""

import io
import os
from decimal import Decimal

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from reports.daily_ticket_pdf_utils import _lines, _wrap_to_box

PAGE_W, PAGE_H = letter
LEFT, RIGHT = 58, PAGE_W - 45
INK = colors.black
GREY = colors.HexColor("#555555")
LABEL_FILL = colors.HexColor("#00E5FF")  # the coloured document label at the bottom, as on the invoice
LOGO_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "reports", "static", "reports", "images",
                         "bigstone_logo.png")

# Used when the workspace has no address / GST number of its own.
COMPANY_DEFAULT = {
    "name": "Bigstone Oilfield Services & Supplies Ltd.",
    "address": ["Box 429", "Wabasca, AB T0G 2K0"],
    "gst": "865160188RT0001",
}

TABLE_TOP = 526
TABLE_BOTTOM_LAST = 168  # leaves room for the Bill To / totals block
TABLE_BOTTOM_MORE = 70
HEADER_H = 18


def _money(value):
    return f"{Decimal(str(value or 0)):,.2f}"


def _qty(value):
    """4000 -> "4,000", 2.50 -> "2.5"."""
    amount = Decimal(str(value or 0))
    return f"{amount:,.2f}".rstrip("0").rstrip(".") if amount != amount.to_integral() else f"{amount:,.0f}"


def _text(c, x, y, text, size=9, bold=False, align="left", color=INK):
    c.setFillColor(color)
    c.setFont("Helvetica-Bold" if bold else "Helvetica", size)
    if align == "right":
        c.drawRightString(x, y, str(text))
    elif align == "center":
        c.drawCentredString(x, y, str(text))
    else:
        c.drawString(x, y, str(text))


def _box_text(c, lines, x, y_top, width, height, size=9, bold_first=False):
    """Lines (already split by the caller) word-wrapped inside a box, shrinking the type if needed."""
    text_lines = []
    for index, line in enumerate(lines):
        for wrapped in _lines(line, width, size, bold=bold_first and index == 0) or [""]:
            text_lines.append((wrapped, bold_first and index == 0))
    while len(text_lines) * size * 1.2 > height and size > 6:
        size -= 0.25
        text_lines = []
        for index, line in enumerate(lines):
            for wrapped in _lines(line, width, size, bold=bold_first and index == 0) or [""]:
                text_lines.append((wrapped, bold_first and index == 0))
    y = y_top - size
    for line, bold in text_lines:
        _text(c, x, y, line, size=size, bold=bold)
        y -= size * 1.2


def _columns(kind):
    """(key, title, x1, x2, align) for the lines table."""
    if kind == "equipment":
        edges = [LEFT, 78, 158, 370, 412, 452, 510, RIGHT]
        keys = [("no", "#", "center"), ("equipment", "Equipment", "left"), ("description", "Description", "left"),
                ("qty", "Qty", "right"), ("unit", "Unit", "center"), ("rate", "Unit Price", "right"),
                ("amount", "Amount", "right")]
    else:
        edges = [LEFT, 78, 370, 412, 452, 510, RIGHT]
        keys = [("no", "#", "center"), ("description", "Description", "left"), ("qty", "Qty", "right"),
                ("unit", "Unit", "center"), ("rate", "Unit Price", "right"), ("amount", "Amount", "right")]
    return [(key, title, edges[i], edges[i + 1], align) for i, (key, title, align) in enumerate(keys)]


def _row_cells(line, index, kind):
    cells = {
        "no": str(index),
        "description": line.get("description") or "",
        "qty": _qty(line.get("quantity")),
        "unit": line.get("unit") or "",
        "rate": _money(line.get("rate")),
        "amount": _money(line.get("amount")),
    }
    if kind == "equipment":
        cells["equipment"] = "\n".join(filter(None, [line.get("equipment_id"), line.get("equipment_name")]))
    return cells


def _row_layout(cells, columns, size=8.5):
    """Wrapped lines per cell and the row height."""
    wrapped, height = {}, 0
    for key, _title, x1, x2, _align in columns:
        parts = []
        for piece in str(cells.get(key, "")).split("\n"):
            parts += _lines(piece, x2 - x1 - 6, size, bold=(key == "equipment" and not parts)) or [""]
        wrapped[key] = parts
        height = max(height, len(parts) * size * 1.25 + 6)
    return wrapped, max(height, 16)


def _paginate(lines, kind):
    columns = _columns(kind)
    rows = [_row_layout(_row_cells(line, i, kind), columns) for i, line in enumerate(lines, start=1)]
    pages, current, used = [], [], 0
    for wrapped, height in rows:
        room_last = TABLE_TOP - HEADER_H - TABLE_BOTTOM_LAST
        room_more = TABLE_TOP - HEADER_H - TABLE_BOTTOM_MORE
        if current and used + height > room_more:
            pages.append(current)
            current, used = [], 0
        current.append((wrapped, height))
        used += height
    pages.append(current)
    # The totals need the bottom of the last page: push rows over if they'd run into it.
    last_used = sum(h for _w, h in pages[-1])
    if last_used > TABLE_TOP - HEADER_H - TABLE_BOTTOM_LAST:
        moved = []
        while pages[-1] and sum(h for _w, h in pages[-1]) > TABLE_TOP - HEADER_H - TABLE_BOTTOM_LAST:
            moved.insert(0, pages[-1].pop())
        pages.append(moved)
    return columns, pages


def _header(c, data, page, pages):
    # Logo + company
    if os.path.exists(LOGO_PATH):
        logo = ImageReader(LOGO_PATH)
        w_px, h_px = logo.getSize()
        logo_h = 50
        logo_w = logo_h * w_px / h_px
        c.drawImage(logo, LEFT + 6, PAGE_H - 36 - logo_h, width=logo_w, height=logo_h, mask="auto")
    company = data["company"]
    _text(c, LEFT, PAGE_H - 104, company["name"], size=12.5, bold=True)
    y = PAGE_H - 116
    for line in company["address"][:3]:
        _text(c, LEFT, y, line, size=9)
        y -= 10.5

    # PO number / page / date box (top right)
    x1, x2, top = 406, RIGHT, PAGE_H - 42
    c.setStrokeColor(INK)
    c.setLineWidth(1)
    c.rect(x1, top - 42, x2 - x1, 42)
    number = data.get("number") or "Pending approval"
    for i, (label, value) in enumerate((("PO Number:", number), ("Page:", f"{page} of {pages}"),
                                        ("Date:", data.get("date") or ""))):
        y = top - 12 - i * 12
        _text(c, x1 + 3, y, label, size=8.5, bold=True)
        _text(c, x2 - 4, y, value, size=8.5 if label != "PO Number:" or len(value) < 18 else 7.5,
              bold=(label == "PO Number:"), align="right")


def _address_boxes(c, data):
    top, height = PAGE_H - 145, 70
    gap = 12
    mid = (LEFT + RIGHT) / 2
    for x1, x2, label, body in ((LEFT, mid - gap / 2, "Vendor:", data["vendor_lines"]),
                                (mid + gap / 2, RIGHT, "Ship To:", data["ship_to_lines"])):
        c.rect(x1, top - height, x2 - x1, height)
        _text(c, x1 + 2, top - 10, label, size=8.5, bold=True)
        attn = body.get("attn")
        lines = body.get("lines") or []
        _box_text(c, lines, x1 + 44, top - 2, x2 - x1 - 48, height - (16 if attn else 4), size=8.5,
                  bold_first=bool(body.get("bold_first")))
        if attn:
            _text(c, x1 + 2, top - height + 4, "Attn:", size=8.5, bold=True)
            _text(c, x1 + 44, top - height + 4, attn, size=8.5)


def _reference_bar(c, refs):
    """One labelled cell per reference, widths by how much text each usually holds."""
    top, header_h, value_h = PAGE_H - 224, 15, 15
    weights = [max(len(label), min(len(value or ""), 34)) + 6 for label, value in refs]
    total = sum(weights)
    x = LEFT
    c.rect(LEFT, top - header_h - value_h, RIGHT - LEFT, header_h + value_h)
    c.line(LEFT, top - header_h, RIGHT, top - header_h)
    for (label, value), weight in zip(refs, weights):
        w = (RIGHT - LEFT) * weight / total
        if x > LEFT:
            c.line(x, top, x, top - header_h - value_h)
        _text(c, x + 3, top - 10.5, label, size=8.5, bold=True)
        size, lines, _lh = _wrap_to_box(value or "-", w - 6, value_h, 8.5)
        if len(lines) > 1:  # one line only: shrink until it fits
            while size > 5.5 and len(_lines(value, w - 6, size)) > 1:
                size -= 0.25
            lines = [" ".join(_lines(value, w - 6, size))]
        _text(c, x + 3, top - header_h - 10.5, (lines or [""])[0], size=size)
        x += w


def _table(c, columns, rows, bottom):
    c.rect(LEFT, bottom, RIGHT - LEFT, TABLE_TOP - bottom)
    c.line(LEFT, TABLE_TOP - HEADER_H, RIGHT, TABLE_TOP - HEADER_H)
    for _key, title, x1, x2, align in columns:
        if x1 > LEFT:
            c.line(x1, TABLE_TOP, x1, bottom)
        tx = x2 - 4 if align == "right" else (x1 + x2) / 2 if align == "center" else x1 + 4
        _text(c, tx, TABLE_TOP - 12.5, title, size=9, bold=True, align=align)
    y = TABLE_TOP - HEADER_H - 4
    size = 8.5
    for wrapped, height in rows:
        for key, _title, x1, x2, align in columns:
            tx = x2 - 4 if align == "right" else (x1 + x2) / 2 if align == "center" else x1 + 4
            ly = y - size
            for i, line in enumerate(wrapped[key]):
                _text(c, tx, ly, line, size=size, bold=(key == "equipment" and i == 0), align=align)
                ly -= size * 1.25
        y -= height


def _footer(c, data):
    # Bill To + approval (left)
    y = 150
    _text(c, LEFT + 4, y, "Bill To:", size=9, bold=True)
    company = data["company"]
    for i, line in enumerate([company["name"]] + company["address"]):
        _text(c, LEFT + 4, y - 13 - i * 11, line, size=9)
    _text(c, LEFT, y - 70, f"GST #: {company['gst']}", size=9)

    # Totals (right)
    x1, xm, x2, top = 360, 474, RIGHT, 152
    rows = [("Subtotal before taxes", data["subtotal"]), (data["gst_label"], data["gst"]), ("Total amount", data["total"])]
    height = len(rows) * 13 + 6
    c.rect(x1, top - height, x2 - x1, height)
    c.line(xm, top, xm, top - height)
    for i, (label, value) in enumerate(rows):
        y = top - 12 - i * 13
        bold = label == "Total amount"
        _text(c, xm - 4, y, label, size=9, bold=True, align="right")
        _text(c, x2 - 4, y, _money(value), size=9, bold=bold, align="right")

    # Requested / approved (right, under totals)
    approval_y = top - height - 16
    _text(c, x1, approval_y, f"Requested by: {data.get('requested_by') or ''}", size=8.5)
    approved = data.get("approved_by")
    _text(c, x1, approval_y - 12,
          f"Approved by: {approved} on {data.get('approved_at')}" if approved else "Approved by: ________________________",
          size=8.5)

    # Notes / terms
    if data.get("notes"):
        size, lines, line_h = _wrap_to_box(f"Notes / terms: {data['notes']}", 320, 26, 8)
        for i, line in enumerate(lines):
            _text(c, LEFT, 56 - i * line_h, line, size=size, color=GREY)

    # Document label
    c.setFillColor(LABEL_FILL)
    c.rect(PAGE_W / 2 - 54, 22, 108, 18, fill=1, stroke=1)
    _text(c, PAGE_W / 2, 27, "Purchase Order", size=11, bold=True, align="center")


def _draft_mark(c):
    c.saveState()
    c.setFillColor(colors.Color(0.85, 0.1, 0.1, alpha=0.12))
    c.setFont("Helvetica-Bold", 46)
    c.translate(PAGE_W / 2, PAGE_H / 2 - 20)
    c.rotate(38)
    c.drawCentredString(0, 0, "DRAFT - NOT APPROVED")
    c.restoreState()


def render_po_pdf(data):
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    c.setTitle(f"Purchase Order {data.get('number') or 'draft'}")
    columns, pages = _paginate(data["lines"], data["kind"])
    for number, rows in enumerate(pages, start=1):
        last = number == len(pages)
        if data.get("draft"):
            _draft_mark(c)
        _header(c, data, number, len(pages))
        _address_boxes(c, data)
        _reference_bar(c, data["references"])
        _table(c, columns, rows, TABLE_BOTTOM_LAST if last else TABLE_BOTTOM_MORE)
        if last:
            _footer(c, data)
        else:
            _text(c, RIGHT, TABLE_BOTTOM_MORE - 12, "Continued on next page", size=8.5, align="right", color=GREY)
        c.showPage()
    c.save()
    return buffer.getvalue()


# ── From a PurchaseOrder ───────────────────────────────────────────────────────
def _date(value):
    if not value:
        return ""
    from core.utils.envision_time import ENVISION_TZ

    if hasattr(value, "astimezone"):
        value = value.astimezone(ENVISION_TZ)
    return f"{value.month}/{value.day}/{value.year}"


def _person(user):
    return (user.get_full_name() or user.email) if user else ""


def _company(workspace):
    address = [line.strip() for line in (workspace.address or "").splitlines() if line.strip()]
    return {
        "name": COMPANY_DEFAULT["name"] if not address else workspace.name,
        "address": address or COMPANY_DEFAULT["address"],
        "gst": COMPANY_DEFAULT["gst"],
    }


def po_pdf_data(po):
    """Everything the PDF shows, from the PO as the form saved it.

    Both kinds: vendor (saved vendor, or the one-off typed on the PO; as approved once approved), Ship To = the PO's
    "Deliver to" (the company address when left blank) with Attn = the requester, needed by, title, notes / terms,
    the lines and GST. Project POs add the project / job number and client; equipment POs have no project or client
    (their equipment is listed line by line in the table)."""
    from .models import PurchaseOrder

    company = _company(po.workspace)
    approved = po.status in (PurchaseOrder.APPROVED, PurchaseOrder.CLOSED, PurchaseOrder.CANCELLED) and po.po_number

    if po.vendor_id and not approved:
        vendor = po.vendor.snapshot()
    else:
        vendor = po.vendor_snapshot or (po.vendor.snapshot() if po.vendor_id else {})
    vendor_lines = [vendor.get("name") or "Vendor not chosen yet"]
    vendor_lines += [line for line in (vendor.get("address") or "").splitlines() if line.strip()]
    contact = " · ".join(filter(None, [vendor.get("phone"), vendor.get("email")]))
    if contact:
        vendor_lines.append(contact)
    if vendor.get("gst_number"):
        vendor_lines.append(f"GST # {vendor['gst_number']}")

    deliver_to = [line for line in (po.delivery_address or "").splitlines() if line.strip()]
    ship_to = deliver_to or [company["name"], *company["address"]]

    lines = list(po.lines.select_related("equipment").order_by("position"))
    if po.kind == PurchaseOrder.KIND_PROJECT:
        project = po.project
        client = project.client if project else None
        references = [
            ("Project / Job No.", " - ".join(filter(None, [project.job_code if project else "", project.name if project else ""]))),
            ("Client", f"{client.name} ({client.code})" if client else ""),
            ("PO Title", po.title),
            ("Requested By", _person(po.requested_by)),
            ("Needed By", _date(po.needed_by)),
        ]
    else:
        # The equipment is listed line by line in the table (a PO can cover several pieces), so not up here.
        references = [
            ("PO Title", po.title),
            ("Requested By", _person(po.requested_by)),
            ("Needed By", _date(po.needed_by)),
        ]

    rate = Decimal(po.gst_rate).normalize()
    return {
        "kind": po.kind,
        "number": po.po_number if approved else "",
        "draft": not approved,
        "date": _date(po.approved_at if approved else (po.submitted_at or po.created_at)),
        "company": company,
        "vendor_lines": {"lines": vendor_lines, "attn": vendor.get("contact_name") or "", "bold_first": True},
        "ship_to_lines": {"lines": ship_to, "attn": _person(po.requested_by)},
        "references": references,
        "lines": [
            {
                "equipment_id": line.equipment.equipment_id if line.equipment_id else "",
                "equipment_name": line.equipment.name if line.equipment_id else "",
                "description": line.description,
                "quantity": line.quantity, "unit": line.unit, "rate": line.rate, "amount": line.total,
            }
            for line in lines
        ],
        "subtotal": po.subtotal,
        "gst_label": f"GST ({rate:f}%)" if po.apply_gst else "GST (not charged)",
        "gst": po.gst_amount,
        "total": po.total,
        "requested_by": _person(po.requested_by),
        "approved_by": _person(po.approved_by) if approved else "",
        "approved_at": _date(po.approved_at) if approved else "",
        "notes": po.notes,
    }


# ── Blank, fillable PO (paper or on-screen) ───────────────────────────────────
BLANK_ROW_H = 20
FIELD_FILL = colors.HexColor("#F3F8FF")


def _field(c, name, x, y, width, height, size=9, multiline=False):
    """A typeable box (PDF form field), inset so it never covers the ruled lines."""
    c.acroForm.textfield(
        name=name, x=x + 1.5, y=y + 1.5, width=max(width - 3, 4), height=max(height - 3, 4), fontSize=size,
        borderWidth=0, borderColor=None, fillColor=FIELD_FILL, textColor=INK, forceBorder=False,
        fieldFlags="multiline" if multiline else "", annotationFlags="print", value="",
    )


def render_blank_po_pdf(company=None):
    """A one-page purchase order with every value left empty: no PO number, no lines, no prices. The boxes are
    typeable form fields, and the table has ruled lines, so it can be filled in on screen or by hand."""
    company = company or COMPANY_DEFAULT
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    c.setTitle("Purchase Order (blank)")

    # Header: logo, company, PO number / page / date
    _header(c, {"company": company, "number": " ", "date": ""}, 1, 1)
    for row, name in ((0, "po_number"), (2, "po_date")):
        _field(c, name, 466, PAGE_H - 42 - 15 - row * 12, RIGHT - 466 - 2, 12, size=8.5)

    # Vendor and Ship To
    top, height, gap = PAGE_H - 145, 70, 12
    mid = (LEFT + RIGHT) / 2
    for prefix, x1, x2, label in (("vendor", LEFT, mid - gap / 2, "Vendor:"), ("ship_to", mid + gap / 2, RIGHT, "Ship To:")):
        c.rect(x1, top - height, x2 - x1, height)
        _text(c, x1 + 2, top - 10, label, size=8.5, bold=True)
        _text(c, x1 + 2, top - height + 4, "Attn:", size=8.5, bold=True)
        _field(c, prefix, x1 + 42, top - height + 16, x2 - x1 - 44, height - 18, size=8.5, multiline=True)
        _field(c, f"{prefix}_attn", x1 + 42, top - height + 1, x2 - x1 - 44, 13, size=8.5)

    # Reference bar (no project here: fill in what applies)
    refs = ["Project / Job No.", "Client", "PO Title", "Requested By", "Needed By"]
    weights = [1.25, 1.2, 1.35, 1.05, 0.75]
    ref_top, header_h, value_h = PAGE_H - 224, 15, 15
    c.rect(LEFT, ref_top - header_h - value_h, RIGHT - LEFT, header_h + value_h)
    c.line(LEFT, ref_top - header_h, RIGHT, ref_top - header_h)
    x = LEFT
    for label, weight in zip(refs, weights):
        w = (RIGHT - LEFT) * weight / sum(weights)
        if x > LEFT:
            c.line(x, ref_top, x, ref_top - header_h - value_h)
        _text(c, x + 3, ref_top - 10.5, label, size=8.5, bold=True)
        _field(c, "ref_" + label.lower().replace(" / ", "_").replace(" ", "_").replace(".", ""), x, ref_top - header_h - value_h,
               w, value_h, size=8.5)
        x += w

    # Lines table: ruled rows, no equipment column, no prices
    columns = _columns("project")
    bottom = TABLE_BOTTOM_LAST
    _table(c, columns, [], bottom)
    c.setStrokeColor(colors.HexColor("#BBBBBB"))
    c.setLineWidth(0.5)
    rows = int((TABLE_TOP - HEADER_H - bottom) // BLANK_ROW_H)
    for r in range(rows):
        y_top = TABLE_TOP - HEADER_H - r * BLANK_ROW_H
        if r:
            c.line(LEFT, y_top, RIGHT, y_top)
        _text(c, (columns[0][2] + columns[0][3]) / 2, y_top - 13, str(r + 1), size=8, align="center", color=GREY)
        for key, _title, x1, x2, _align in columns[1:]:
            _field(c, f"line{r + 1}_{key}", x1, y_top - BLANK_ROW_H, x2 - x1, BLANK_ROW_H, size=8.5)
    c.setStrokeColor(INK)
    c.setLineWidth(1)

    # Bill To, totals, sign-off
    _text(c, LEFT + 4, 150, "Bill To:", size=9, bold=True)
    for i, line in enumerate([company["name"]] + company["address"]):
        _text(c, LEFT + 4, 137 - i * 11, line, size=9)
    _text(c, LEFT, 80, f"GST #: {company['gst']}", size=9)

    x1, xm, x2, ttop = 360, 474, RIGHT, 152
    labels = ["Subtotal before taxes", "GST (____%)", "Total amount"]
    theight = len(labels) * 13 + 6
    c.rect(x1, ttop - theight, x2 - x1, theight)
    c.line(xm, ttop, xm, ttop - theight)
    for i, label in enumerate(labels):
        y = ttop - 12 - i * 13
        _text(c, xm - 4, y, label, size=9, bold=True, align="right")
        _field(c, ["subtotal", "gst", "total"][i], xm, y - 3.5, x2 - xm, 13, size=9)
    _field(c, "gst_rate", xm - 37, ttop - 12 - 13 - 3.5, 20, 13, size=8)

    ay = ttop - theight - 16
    _text(c, x1, ay, "Requested by:", size=8.5)
    c.line(x1 + 58, ay - 2, x2, ay - 2)
    _field(c, "requested_by", x1 + 58, ay - 3, x2 - x1 - 58, 13, size=8.5)
    _text(c, x1, ay - 14, "Approved by:", size=8.5)
    c.line(x1 + 58, ay - 16, x2 - 62, ay - 16)
    _field(c, "approved_by", x1 + 58, ay - 17, x2 - x1 - 120, 13, size=8.5)
    _text(c, x2 - 58, ay - 14, "Date:", size=8.5)
    c.line(x2 - 36, ay - 16, x2, ay - 16)
    _field(c, "approved_on", x2 - 36, ay - 17, 36, 13, size=8)

    _text(c, LEFT, 58, "Notes / terms:", size=8, bold=True, color=GREY)
    _field(c, "notes", LEFT + 60, 44, 270, 24, size=8, multiline=True)

    c.setFillColor(LABEL_FILL)
    c.rect(PAGE_W / 2 - 54, 22, 108, 18, fill=1, stroke=1)
    _text(c, PAGE_W / 2, 27, "Purchase Order", size=11, bold=True, align="center")
    c.showPage()
    c.save()
    return buffer.getvalue()
