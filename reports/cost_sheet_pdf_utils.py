"""
Daily Cost Sheet (paper LEM, template 2) PDF for Bigstone Oilfield Services & Supplies Ltd.

A copy of the client cost-sheet form. Used two ways:
  - blank, to print and fill in by hand in the field: only the ticket number and date are filled in;
  - filled, from a submitted field ticket: everything the system knows is filled in, the rest
    (PO#, CVE codes, materials, supervisor signature, ...) is left blank to complete by hand.
"""

import io
import math

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from .daily_ticket_pdf_utils import INK, LOGO_PATH, NAVY, SUN, _draw_fitted, _text, draw_page_count

COMPANY_NAME = "Bigstone Oilfield Services & Supplies Ltd."
COMPANY_ADDRESS = ["#166a, Wabasca-Desmarais, Alberta", "T0G 2K0"]
COMPANY_PHONE = "780-891-2677"

PAGE_W, PAGE_H = letter
LEFT, RIGHT = 24, PAGE_W - 24
WIDTH = RIGHT - LEFT
ROW_H = 11.5
LINE_W = 0.6
CELL_SIZE = 6.5

HEADER_BG = colors.HexColor("#d9d9d9")
AMOUNT_BG = colors.HexColor("#e6eef9")  # the form's tinted AMOUNT / CVE CODE 4 columns
SUMMARY_BG = colors.HexColor("#2f6f7e")

LABOUR_ROWS = 14
EQUIPMENT_ROWS = 10

# The three tables share their right-hand columns so AMOUNT / CVE CODE 4 line up down the page.
# Each column: (heading, width, filled-data key or None, alignment).
LABOUR_COLS = [
    ("EMPLOYEE NAME", 80, "name", "left"), ("CLASSIFICATION", 62, "classification", "left"),
    ("ACTIVITY", 62, "activity", "left"), ("UOM", 36, "uom", "center"), ("RATE", 44, "rate", "right"),
    ("HOURS /\nDAYS", 40, "hours", "center"), ("SERVICE TRUCK", 62, None, "left"),
    ("SUBSISTENCE", 62, "subsistence", "left"), ("AMOUNT", 62, "amount", "right"), ("CVE CODE 4", 54, None, "left"),
]
EQUIPMENT_COLS = [
    ("EQUIPMENT TYPE", 80, "name", "left"), ("UNIT", 62, None, "left"), ("ACTIVITY", 62, "activity", "left"),
    ("UOM", 36, "uom", "center"), ("RATE", 44, "rate", "right"), ("HOURS /\nDAYS", 40, "quantity", "center"),
    ("OPERATOR NAME", 124, "operator", "left"), ("AMOUNT", 62, "amount", "right"), ("CVE CODE 4", 54, None, "left"),
]
MATERIAL_COLS = [
    ("MATERIALS / THIRD-PARTY", 142, None, "left"), ("ACTIVITY", 62, None, "left"), ("QUANTITY", 36, None, "left"),
    ("COST", 44, None, "left"), ("MARKUP\n(5%)", 40, None, "left"), ("DESCRIPTION", 124, None, "left"),
    ("AMOUNT", 62, None, "left"), ("CVE CODE 4", 54, None, "left"),
]
SHADED = {"AMOUNT", "CVE CODE 4"}


# A row's rates stack in its RATE cell ("RT: $32.00" / "OT: $56.00" / "TT: $44.00") with the matching hours beside
# them in HOURS / DAYS. Rows are as tall as they need; the labour rows squeeze evenly (11.5pt rows down to 9pt) to
# stay on one page before they go on to a second.
RATE_LINE_H = 7
HOURS_KEYS = ("hours", "quantity")
MIN_SCALE = 9 / ROW_H


def rate_line_h(scale):
    return max(6.8, RATE_LINE_H * scale)


def row_height(row, scale=1.0):
    """Points a labour / equipment row takes: one writing line, or what its stacked rates need."""
    count = len(row.get("rates") or [])
    height = ROW_H * scale
    if count > 1:
        height = max(height, count * rate_line_h(scale) + 3 * scale)
    return height


def row_slots(row):
    """Writing lines (11.5pt) a row takes at full size, rounded up."""
    return math.ceil(row_height(row) / ROW_H - 0.01)


# Labour and equipment share one block of lines on each page (14 + 10 = 24, the same height as always). A short
# ticket keeps 14 / 10; a long labour list borrows empty equipment lines (equipment keeps what it needs, at least 3
# for handwriting), and the other way round, before rows squeeze and before page 2.
TABLE_LINES = LABOUR_ROWS + EQUIPMENT_ROWS
MIN_LINES = 3


def _lines_for(height):
    return math.ceil(height / ROW_H - 0.01)


def _labour_height(rows, scale):
    return sum((row_height(row, scale) for row in rows), 0.0)


def _equipment_lines(rows):
    return sum(row_slots(row) for row in rows)


def _split(labour_lines, equipment_lines):
    """(labour, equipment) lines for a page whose rows need these many, or None when they can't share one page."""
    if labour_lines <= LABOUR_ROWS and equipment_lines <= EQUIPMENT_ROWS:
        return LABOUR_ROWS, EQUIPMENT_ROWS
    labour_keep, equipment_keep = max(labour_lines, MIN_LINES), max(equipment_lines, MIN_LINES)
    if labour_keep + equipment_keep > TABLE_LINES:
        return None
    if labour_lines > LABOUR_ROWS:
        return TABLE_LINES - equipment_keep, equipment_keep
    return labour_keep, TABLE_LINES - labour_keep


def _roomiest_scale(rows, capacity):
    """The largest scale (1 down to MIN_SCALE) at which `rows` fit `capacity` points, or None."""
    scale = 1.0
    while True:
        if _labour_height(rows, scale) <= capacity + 0.01:
            return scale
        if scale <= MIN_SCALE:
            return None
        scale = max(MIN_SCALE, round(scale - 0.01, 4))


def _take(rows, capacity, height_of):
    """The leading rows that fit `capacity` (always at least one, so every page makes progress)."""
    taken, used = [], 0.0
    for row in rows:
        height = min(height_of(row), capacity)
        if taken and used + height > capacity + 0.01:
            break
        taken.append(row)
        used += height
    return taken


def layout_pages(filled):
    """[(labour_rows, equipment_rows, labour_lines, equipment_lines, labour_scale), ...]. Per page: everything left
    at full size (sharing lines when needed) -> labour rows squeezed -> a full page and the rest on the next one."""
    labour = list((filled or {}).get("labour", []))
    equipment = list((filled or {}).get("equipment", []))
    pages = []
    while True:
        equipment_need = _equipment_lines(equipment)
        split = _split(_lines_for(_labour_height(labour, 1.0)), equipment_need)
        if split:
            pages.append((labour, equipment, split[0], split[1], 1.0))
            return pages
        equipment_keep = max(equipment_need, MIN_LINES)
        if equipment_keep <= TABLE_LINES - MIN_LINES:
            labour_lines = TABLE_LINES - equipment_keep
            scale = _roomiest_scale(labour, labour_lines * ROW_H)
            if scale is not None:
                pages.append((labour, equipment, labour_lines, TABLE_LINES - labour_lines, scale))
                return pages
        # Too much for one page: fill this one, the rest goes on the next.
        if equipment_need <= MIN_LINES:
            labour_lines = TABLE_LINES - MIN_LINES
        elif _lines_for(_labour_height(labour, MIN_SCALE)) <= MIN_LINES:
            labour_lines = MIN_LINES
        else:
            labour_lines = LABOUR_ROWS
        equipment_lines = TABLE_LINES - labour_lines
        labour_here = _take(labour, labour_lines * ROW_H, lambda row: row_height(row, MIN_SCALE)) if labour else []
        equipment_here = (_take(equipment, equipment_lines * ROW_H, lambda row: row_slots(row) * ROW_H)
                          if equipment else [])
        scale = _roomiest_scale(labour_here, labour_lines * ROW_H) or MIN_SCALE
        pages.append((labour_here, equipment_here, labour_lines, equipment_lines, scale))
        labour, equipment = labour[len(labour_here):], equipment[len(equipment_here):]


def _table(c, y_top, columns, rows, data_rows=(), header_h=16, scale=1.0):
    """Column-heading row plus a writing area `rows` lines tall, filled from `data_rows` (each as tall as it needs
    at `scale`), then empty writing lines. Returns the y of the bottom edge."""
    x = LEFT
    body_top = y_top - header_h
    y_bottom = body_top - rows * ROW_H
    heights = [row_height(row, scale) for row in data_rows]

    for label, width, _, _ in columns:
        if label in SHADED:
            c.setFillColor(AMOUNT_BG)
            c.rect(x, y_bottom, width, body_top - y_bottom, stroke=0, fill=1)
        c.setFillColor(HEADER_BG)
        c.rect(x, body_top, width, header_h, stroke=0, fill=1)
        lines = label.split("\n")
        first_y = body_top + header_h / 2 + (len(lines) - 1) * 3.2 - 2
        for i, line in enumerate(lines):
            _text(c, x + width / 2, first_y - i * 6.4, line, size=5.8, bold=True, align="center")
        x += width

    c.setStrokeColor(INK)
    c.setLineWidth(LINE_W)
    c.rect(LEFT, y_bottom, WIDTH, y_top - y_bottom)
    c.line(LEFT, body_top, RIGHT, body_top)
    c.setLineWidth(0.3)
    y = body_top
    for height in heights:
        y -= height
        if y > y_bottom + 0.5:
            c.line(LEFT, y, RIGHT, y)
    blank_h = ROW_H * scale
    while y - blank_h > y_bottom + blank_h * 0.5:
        y -= blank_h
        c.line(LEFT, y, RIGHT, y)
    x = LEFT
    for _, width, _, _ in columns[:-1]:
        x += width
        c.line(x, y_top, x, y_bottom)
    c.setLineWidth(LINE_W)

    row_top = body_top
    line_h = rate_line_h(scale)
    for row, height in zip(data_rows, heights):
        base = row_top - ROW_H * scale / 2 - 2.75
        x = LEFT
        for _, width, key, align in columns:
            stacked = row.get("rates") and key in ("rate",) + HOURS_KEYS
            if stacked:
                # Each rate on its own line, its hours on the same line in HOURS / DAYS.
                for j, (label, rate, hours) in enumerate(row["rates"]):
                    line_base = base - j * line_h
                    _draw_fitted(c, f"{label}: {rate}" if key == "rate" else hours, x + 2, x + width - 2,
                                 line_base + line_h, line_h, CELL_SIZE, baseline=line_base, shrink_to=4.8, align=align)
            elif key:
                _draw_fitted(c, row.get(key, ""), x + 2, x + width - 2, row_top - 0.25, height - 0.5, CELL_SIZE,
                             baseline=base, shrink_to=5.5, align=align, leading=1.05)
            x += width
        row_top -= height
    return y_bottom


def _subtotal(c, y_top, columns, label, amount=""):
    """Bold subtotal line under a table: label right-aligned before the AMOUNT cell."""
    amount_x = RIGHT - columns[-1][1] - columns[-2][1]
    cve_x = RIGHT - columns[-1][1]
    y_bottom = y_top - ROW_H - 1
    c.setFillColor(AMOUNT_BG)
    c.rect(amount_x, y_bottom, RIGHT - amount_x, y_top - y_bottom, stroke=0, fill=1)
    c.setStrokeColor(INK)
    c.rect(amount_x, y_bottom, RIGHT - amount_x, y_top - y_bottom)
    c.line(cve_x, y_top, cve_x, y_bottom)
    _text(c, amount_x - 5, y_bottom + 3.5, label, size=6.5, bold=True, align="right")
    if amount:
        _text(c, cve_x - 2, y_bottom + 3.5, amount, size=CELL_SIZE, bold=True, align="right")
    return y_bottom


def _info_grid(c, y_top, rows, label_w, split, right_label_w, row_h=13):
    """Two-column label/value grid. Each row is (left_label, left_value, right_label, right_value[, rows_tall]);
    a row whose right_label is None spans the full width. Values too long for their cell are wrapped, never cut."""
    y = y_top
    c.setLineWidth(LINE_W)
    for left_label, left_value, right_label, right_value, *tall in rows:
        height = row_h * (tall[0] if tall else 1)
        y_next = y - height
        c.rect(LEFT, y_next, WIDTH, height)
        _text(c, LEFT + 3, y - row_h + 4, left_label, size=6.5, bold=True)
        c.setLineWidth(0.3)
        c.line(LEFT + label_w, y, LEFT + label_w, y_next)
        left_end = RIGHT if right_label is None else split
        _draw_fitted(c, left_value, LEFT + label_w + 4, left_end - 4, y - 0.5, height - 1, 8,
                     baseline=y - row_h + 3.5 if height == row_h else None, shrink_to=7, bold=True, color=NAVY)
        if right_label is not None:
            c.line(split, y, split, y_next)
            c.line(split + right_label_w, y, split + right_label_w, y_next)
            _text(c, split + 3, y_next + 4, right_label, size=6.5, bold=True)
            _draw_fitted(c, right_value, split + right_label_w + 4, RIGHT - 4, y - 0.5, height - 1, 8.5,
                         baseline=y_next + 3, shrink_to=7, bold=True, color=NAVY)
        c.setLineWidth(LINE_W)
        y = y_next
    return y


def generate_cost_sheet_pdf(ticket_number: str, ticket_date: str, filled: dict | None = None) -> io.BytesIO:
    """
    ticket_number: printed as given, e.g. "26-000001" or "26-000123-R01"
    ticket_date:   already formatted for printing, e.g. "Oct 23, 2026"
    filled:        a submitted ticket's data (see reports.boss_ticket_utils.build_boss_ticket_data), or None
                   for a blank sheet. Rows beyond one page continue on extra pages; totals go on the last page.
    """
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    c.setTitle(f"Daily Cost Sheet {ticket_number}")
    c.setAuthor(COMPANY_NAME)

    pages = layout_pages(filled)
    for page_no, (labour, equipment, labour_lines, equipment_lines, scale) in enumerate(pages, start=1):
        _draw_page(c, ticket_number, ticket_date, filled or {}, labour, equipment, is_last=page_no == len(pages),
                   scale=scale, labour_lines=labour_lines, equipment_lines=equipment_lines)
        draw_page_count(c, page_no, len(pages))
        c.showPage()

    c.save()
    buffer.seek(0)
    return buffer


def _draw_page(c, ticket_number, ticket_date, filled, labour, equipment, is_last, scale=1.0,
               labour_lines=LABOUR_ROWS, equipment_lines=EQUIPMENT_ROWS):
    c.setStrokeColor(INK)
    c.setLineWidth(LINE_W)

    # ── Header: logo | title | company details ───────────────────────────
    top = PAGE_H - 22
    logo = ImageReader(LOGO_PATH)
    logo_w_px, logo_h_px = logo.getSize()
    logo_w = 150
    logo_h = logo_w * logo_h_px / logo_w_px
    c.drawImage(logo, LEFT, top - logo_h, width=logo_w, height=logo_h)

    _text(c, 290, top - logo_h / 2 - 6, "DAILY COST SHEET", size=17, bold=True, align="center")
    if filled.get("non_billable"):
        _text(c, 290, top - logo_h / 2 - 22, "NON-BILLABLE · HOURS ONLY", size=9, bold=True, align="center", color=SUN)

    details_x = 420
    details = [("Company:", COMPANY_NAME), ("Address:", COMPANY_ADDRESS[0]), ("", COMPANY_ADDRESS[1]),
               ("Phone:", COMPANY_PHONE)]
    y = top - 12
    for label, value in details:
        if label:
            _text(c, details_x, y, label, size=6.5, bold=True)
        size = 5.9 if value == COMPANY_NAME else 6.5
        _text(c, details_x + 33, y, value, size=size, bold=(value == COMPANY_NAME))
        y -= 9.5

    # ── Ticket information ───────────────────────────────────────────────
    label_w = 62
    y = _info_grid(
        c, top - logo_h - 6,
        [
            ("CUSTOMER:", filled.get("customer", ""), "TICKET#:", ticket_number),
            ("ATTENTION:", filled.get("attention", ""), "PREPARED BY:", filled.get("prepared_by", "")),
            ("LOCATION:", filled.get("location", ""), "PO#:", ""),
            ("DATE:", ticket_date, "PROJECT #:", filled.get("project_number", "")),
            ("DESCRIPTION:", filled.get("description", ""), None, None, 2),
        ],
        label_w=label_w, split=360, right_label_w=62,
    )

    # ── Labour / equipment / materials ───────────────────────────────────
    y = _table(c, y - 6, LABOUR_COLS, labour_lines, labour, scale=scale)
    y = _subtotal(c, y, LABOUR_COLS, "EMPLOYEE SUBTOTAL:", filled.get("labour_total", "") if is_last else "")
    if is_last and filled.get("hours_summary"):
        # Hours by kind, on the subtotal line's empty left side: "Hours: Reg 80 · OT 0 · Travel 8".
        _draw_fitted(c, filled["hours_summary"], LEFT + 2, LEFT + 330, y + ROW_H, ROW_H, CELL_SIZE, baseline=y + 3.5,
                     shrink_to=5.5, bold=True)
    y = _table(c, y - 6, EQUIPMENT_COLS, equipment_lines, equipment)
    y = _subtotal(c, y, EQUIPMENT_COLS, "EQUIPMENT SUBTOTAL:", filled.get("equipment_total", "") if is_last else "")
    y = _table(c, y - 6, MATERIAL_COLS, 6)
    y = _subtotal(c, y, MATERIAL_COLS, "MATERIALS / SUPPLIES / THIRD-PARTY SUBTOTAL:")

    # ── CVE CODE 4 summary + subtotal ────────────────────────────────────
    summary_top = y - 8
    summary_w = 330
    band_h = 10
    cols = 6
    col_w = summary_w / cols
    summary_rows = 3  # activity, CVE code, amount
    c.setFillColor(SUMMARY_BG)
    c.rect(LEFT, summary_top - band_h, summary_w, band_h, stroke=0, fill=1)
    _text(c, LEFT + summary_w / 2, summary_top - band_h + 3, "CVE CODE 4 SUMMARY", size=6.5, bold=True,
          align="center", color=colors.white)
    body_top = summary_top - band_h
    summary_bottom = body_top - summary_rows * ROW_H
    c.setStrokeColor(INK)
    c.rect(LEFT, summary_bottom, summary_w, summary_top - summary_bottom)
    c.setLineWidth(0.3)
    for i in range(1, summary_rows):
        c.line(LEFT, body_top - i * ROW_H, LEFT + summary_w, body_top - i * ROW_H)
    for i in range(1, cols):
        c.line(LEFT + i * col_w, body_top, LEFT + i * col_w, summary_bottom)
    c.setLineWidth(LINE_W)

    # Subtotal, GST and total, stacked in the box beside the summary.
    box_x1 = RIGHT - 140
    box_h = summary_top - summary_bottom
    row_h = box_h / 3
    gst_label = f"GST ({filled['gst_rate']}):" if filled.get("gst_rate") else "GST:"
    rows = (("SUBTOTAL:", "subtotal", 10), (gst_label, "gst", 10), ("TOTAL:", "total", 12))
    for i, (label, key, size) in enumerate(rows):
        row_top = summary_top - i * row_h
        is_total = key == "total"
        if is_total:
            c.setFillColor(AMOUNT_BG)
            c.rect(box_x1, row_top - row_h, RIGHT - box_x1, row_h, stroke=0, fill=1)
        c.setStrokeColor(INK)
        c.rect(box_x1, row_top - row_h, RIGHT - box_x1, row_h)
        _text(c, box_x1 - 8, row_top - row_h / 2 - 3, label, size=9 if is_total else 8, bold=True, align="right")
        if is_last and filled.get(key):
            _text(c, RIGHT - 8, row_top - row_h / 2 - size * 0.36, filled[key], size=size, bold=True, align="right")

    # ── Bill to + approval details ───────────────────────────────────────
    bill_y = summary_bottom - 14
    _text(c, PAGE_W / 2 - 60, bill_y, "Bill to:", size=7.5, bold=True, align="right")
    if filled.get("customer"):
        _draw_fitted(c, filled["customer"], PAGE_W / 2 - 52, PAGE_W / 2 + 108, bill_y + 9, 10, 7.5, baseline=bill_y,
                     shrink_to=6, bold=True)
    c.setLineWidth(0.4)
    c.line(PAGE_W / 2 - 55, bill_y - 2, PAGE_W / 2 + 110, bill_y - 2)

    values = {
        "Attention:": filled.get("attention", ""),
        "Job Name:": filled.get("location", ""),
        "Service Date:": ticket_date if filled else "",
        "Vendor:": COMPANY_NAME,
        "Amount:": (filled.get("total") or filled.get("subtotal", "")) if is_last else "",
        "Ticket Approver:": filled.get("approver", ""),
    }
    left_fields = ["Attention:", "Invoice Contact / Department:", "Site Name:", "Job Name:", "Service Date:",
                   "WBS / AFE:", "GL Code:", "MG Code:"]
    right_fields = ["Vendor:", "Commitment (PO / MSG):", "Amount:", "Supervisor Name:", "Supervisor Signature:",
                    "Additional Contact:", "Ticket Approver:"]
    line_gap = 10.5
    first_y = bill_y - 16
    for fields, label_right_x, line_end_x in ((left_fields, 150, 290), (right_fields, 400, RIGHT - 20)):
        for i, label in enumerate(fields):
            fy = first_y - i * line_gap
            _text(c, label_right_x, fy, label, size=6.5, bold=True, align="right")
            c.line(label_right_x + 4, fy - 1.5, line_end_x, fy - 1.5)
            _draw_fitted(c, values.get(label, ""), label_right_x + 6, line_end_x - 2, fy + 7.5, 8.5, 6.5,
                         baseline=fy, shrink_to=5.5)
