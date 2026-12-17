"""
One-employee Daily Ticket (template 3) PDF for Bigstone Oilfield Services & Supplies Ltd.

One person, one day: regular (with travel), night shift, stat holiday not worked, overtime, night-shift overtime and
stat holiday worked, each with its hours, rate and total; then a subtotal, the contractor administration fee (a
percentage rate), a second subtotal, GST and the total. No equipment or materials.

`filled` comes from reports.one_employee.build_one_employee_data (its "one_employee" part holds the rows and totals);
None prints a blank ticket to fill in by hand.
"""

import io

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import letter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from .daily_ticket_pdf_utils import INK, LOGO_PATH, _draw_fitted, _lines, _text

PAGE_W, PAGE_H = letter
LEFT, RIGHT = 40, PAGE_W - 92
THICK = 1.6
THIN = 0.6
RED = HexColor("#D0201C")

COMPANY_LINES = ["P.O. Box 429", "Wabasca, AB  T0G 2K0", "1 (780) 891-2677"]

# The body table: DESCRIPTION OF WORK | HOURS | RATE | TOTAL.
DESC_W, HOURS_W, RATE_W = 305, 42, 55
ROW_H = 16.5

# The ticket's lines, in print order: (key, label). Keys match one_employee.ROW_KEYS.
ROW_LABELS = [
    ("reg", "TRAVEL / REG HOURS"),
    ("night", "NIGHT SHIFT"),
    ("stat_off", "STAT HOLIDAY (NOT WORKED)"),
    None,  # a blank line, as on the paper ticket
    ("ot", "OVERTIME HOURS"),
    ("night_ot", "NIGHT SHIFT OVERTIME HOURS"),
    ("stat_worked", "STAT HOLIDAY (WORKED)"),
]


def _money_cell(c, x1, x2, baseline, amount, bold=False, size=8.5):
    """A TOTAL cell as on the paper ticket: "$" on the left, the amount (or "-" when none) on the right."""
    _text(c, x1 + 4, baseline, "$", size=size, bold=bold)
    shown = amount if amount not in (None, "", "$0.00") else "-"
    shown = shown.replace("$", "").strip() if shown != "-" else shown
    _text(c, x2 - 4, baseline, shown, size=size, bold=bold, align="right")


def _boxed_amount(c, y, label, amount, x_label_right, x1, x2, h=17, bold_label=True):
    """A label right-aligned before a thick-bordered amount box (Subtotal / GST / TOTAL)."""
    _text(c, x_label_right, y + 5, label, size=9, bold=bold_label, align="right")
    c.setLineWidth(THICK)
    c.rect(x1, y, x2 - x1, h)
    c.setLineWidth(THIN)
    _money_cell(c, x1, x2, y + 5, amount)


def generate_one_employee_ticket_pdf(ticket_number: str, ticket_date: str, filled: dict | None = None) -> io.BytesIO:
    """
    ticket_number: printed as given, e.g. "OP-DR175" or "26-000123"
    ticket_date:   already formatted for printing, e.g. "Oct 20, 2026"
    filled:        a submitted one-employee ticket's data, or None for a blank ticket.
    """
    filled = filled or {}
    one = filled.get("one_employee") or {}
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    c.setTitle(f"Daily Ticket {ticket_number}")
    c.setAuthor("Bigstone Oilfield Services & Supplies Ltd.")
    c.setStrokeColor(INK)
    c.setLineWidth(THIN)

    # ── Letterhead ───────────────────────────────────────────────────────
    logo = ImageReader(LOGO_PATH)
    logo_w_px, logo_h_px = logo.getSize()
    logo_w = 150
    logo_h = logo_w * logo_h_px / logo_w_px
    logo_top = PAGE_H - 70
    c.drawImage(logo, LEFT, logo_top - logo_h, width=logo_w, height=logo_h, mask="auto")
    y = logo_top - logo_h - 16
    for i, line in enumerate(COMPANY_LINES):
        _text(c, LEFT, y, line, size=9, bold=i < 2)
        y -= 13
    letterhead_bottom = y

    # ── Ticket number box and date (right) ──────────────────────────────
    box_x1, box_x2, box_top = 300, RIGHT, logo_top - logo_h + 12
    c.setLineWidth(THICK)
    c.rect(box_x1, box_top - 18, box_x2 - box_x1, 18)
    c.setLineWidth(THIN)
    _text(c, box_x1 + 18, box_top - 13, "Daily Ticket No.", size=9.5, bold=True)
    _draw_fitted(c, ticket_number, box_x1 + 120, box_x2 - 8, box_top - 2, 15, 9.5, baseline=box_top - 13,
                 shrink_to=7, bold=True, color=RED)
    _text(c, box_x1 + 90, box_top - 42, "Date", size=9, bold=True, align="right")
    _text(c, box_x1 + 95, box_top - 42, ticket_date, size=9)

    # ── TO: and employee information ────────────────────────────────────
    to_y = letterhead_bottom - 26
    _text(c, LEFT + 66, to_y, "TO:", size=9, bold=True, align="right")
    _draw_fitted(c, filled.get("customer", ""), LEFT + 70, 280, to_y + 10, 12, 9, baseline=to_y, shrink_to=7,
                 bold=True)
    label_x = LEFT + 110
    _text(c, label_x, to_y - 17, "Attention:", size=9, bold=True, align="right")
    _draw_fitted(c, filled.get("attention", ""), label_x + 4, 280, to_y - 7, 12, 9, baseline=to_y - 17, shrink_to=7,
                 bold=True)
    address = filled.get("client_address") or []
    for i, line in enumerate(address[:4]):
        _draw_fitted(c, line, label_x + 4, 280, to_y - 24 - i * 17, 12, 9, baseline=to_y - 34 - i * 17,
                     shrink_to=7, bold=True)

    info_x = box_x1 + 90
    _text(c, info_x + 52, to_y, "Employee Information", size=9, bold=True, align="center")
    for i, (label, key) in enumerate((("Name", "employee"), ("Location", "location"), ("PP#", "pp"))):
        line_y = to_y - 17 - i * 17
        _text(c, info_x, line_y, label, size=9, bold=True, align="right")
        _draw_fitted(c, filled.get(key, ""), info_x + 5, RIGHT + 40, line_y + 10, 12, 9, baseline=line_y,
                     shrink_to=6.5)

    # The client's approver code line, e.g. "N240   U11002007".
    code_y = to_y - 34 - max(len(address[:4]), 3) * 17 - 14
    _draw_fitted(c, filled.get("approver", ""), label_x - 10, RIGHT - 40, code_y + 10, 12, 9, baseline=code_y,
                 shrink_to=7)

    # ── Body table ───────────────────────────────────────────────────────
    x0 = LEFT - 10
    x_hours = x0 + DESC_W
    x_rate = x_hours + HOURS_W
    x_total = x_rate + RATE_W
    x_end = RIGHT
    top = code_y - 16

    rows = []  # (kind, payload)
    rows.append(("blank", None))
    rows.append(("text", one.get("work_line", "")))
    description = _lines(filled.get("description", ""), DESC_W - 8, 8.5)[:4]
    for line in description:
        rows.append(("text", line))
    while len(rows) < 4:
        rows.append(("blank", None))
    lines_by_key = {line["key"]: line for line in one.get("rows", [])}
    for item in ROW_LABELS:
        if item is None:
            rows.append(("blank", None))
        else:
            rows.append(("line", (item[1], lines_by_key.get(item[0], {}))))
    rows.append(("blank", None))

    heights = []
    for kind, payload in rows:
        rate_count = len(payload[1].get("rates") or []) if kind == "line" else 0
        heights.append(max(ROW_H, rate_count * 9 + 6))

    # Heading row.
    head_h = 16
    c.setLineWidth(THICK)
    c.rect(x0, top - head_h, x_end - x0, head_h)
    for x in (x_hours, x_rate, x_total):
        c.line(x, top, x, top - head_h)
    c.setLineWidth(THIN)
    _text(c, (x0 + x_hours) / 2, top - 11.5, "DESCRIPTION OF WORK", size=9, bold=True, align="center")
    _text(c, (x_hours + x_rate) / 2, top - 11.5, "HOURS", size=9, bold=True, align="center")
    _text(c, (x_rate + x_total) / 2, top - 11.5, "RATE", size=9, bold=True, align="center")
    _text(c, (x_total + x_end) / 2, top - 11.5, "TOTAL", size=9, bold=True, align="center")

    y = top - head_h
    body_top = y
    for (kind, payload), height in zip(rows, heights):
        bottom = y - height
        c.line(x0, bottom, x_end, bottom)
        base = y - 11.5
        if kind == "text":
            _draw_fitted(c, payload, x0 + 3, x_hours - 4, y - 1, height - 2, 8.5, baseline=base, shrink_to=6.5,
                         bold=True)
        elif kind == "line":
            label, line = payload
            _text(c, x_hours - 3, base, label, size=8.5, bold=True, align="right")
            _text(c, x_rate - 3, base, line.get("hours", ""), size=8.5, align="right")
            rates = line.get("rates") or []
            for j, rate in enumerate(rates):
                _draw_fitted(c, rate, x_rate + 2, x_total - 3, base + 9 - j * 9, 9, 8.5 if len(rates) == 1 else 7,
                             baseline=base - j * 9, shrink_to=5.5, align="right")
            _money_cell(c, x_total, x_end, base, line.get("amount", ""))
        y = bottom
    c.setLineWidth(THICK)
    c.rect(x0, y, x_end - x0, body_top - y)
    c.setLineWidth(THIN)
    for x in (x_hours, x_rate, x_total):
        c.line(x, body_top, x, y)

    # ── Totals ───────────────────────────────────────────────────────────
    non_billable = filled.get("non_billable")
    y -= 18
    _boxed_amount(c, y, "Subtotal", "" if non_billable else one.get("subtotal_before_fee", ""), x_total - 4,
                  x_total, x_end)
    y -= 30
    # The contractor administration fee: label across the left, the amount boxed on the right.
    c.setLineWidth(THICK)
    c.rect(x0, y, x_rate + 28 - x0, 15)
    c.rect(x_total, y, x_end - x_total, 15)
    c.setLineWidth(THIN)
    _draw_fitted(c, one.get("fee_label", ""), x0 + 3, x_rate + 24, y + 13, 13, 8.5, baseline=y + 4.5, shrink_to=6.5)
    _money_cell(c, x_total, x_end, y + 4.5, "" if non_billable else one.get("fee", ""))
    y -= 36
    _boxed_amount(c, y, "Subtotal", "" if non_billable else filled.get("subtotal", ""), x_total - 4, x_total, x_end)
    gst_label = f"GST ({filled['gst_rate']})" if filled.get("gst_rate") else "GST"
    y -= 30
    _boxed_amount(c, y, gst_label, "" if non_billable else filled.get("gst", ""), x_total - 4, x_total, x_end)
    sign_y = y + 4
    y -= 30
    _boxed_amount(c, y, "TOTAL", "" if non_billable else filled.get("total", ""), x_total - 4, x_total, x_end)
    if non_billable:
        _text(c, x0, y + 5, "NON-BILLABLE · HOURS ONLY", size=8, bold=True)

    # ── Signature / date ─────────────────────────────────────────────────
    for label, line_y in (("Signature", sign_y), ("Date", sign_y - 30)):
        _text(c, LEFT + 86, line_y, label, size=9, align="right")
        c.setLineWidth(1.2)
        c.line(LEFT + 98, line_y - 3, LEFT + 290, line_y - 3)
        c.setLineWidth(THIN)

    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer
