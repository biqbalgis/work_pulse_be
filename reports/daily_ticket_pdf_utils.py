"""
Daily Ticket (paper LEM, template 1) PDF for Bigstone Oilfield Services & Supplies Ltd.

A copy of the pre-printed ticket book page. Used two ways:
  - blank, to print and fill in by hand in the field: only the ticket number and date are filled in;
  - filled, from a submitted field ticket: everything the system knows is filled in, the rest
    (materials, approval stamp, signature, ...) is left blank to complete by hand.
"""

import io
import math
import os

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

LOGO_PATH = os.path.join(os.path.dirname(__file__), "static", "reports", "images", "bigstone_logo.png")

COMPANY_CONTACT_LINES = [
    "Ph: 780-891-BOSS (2677)",
    "bossadmin@bigstone.ca",
    "Box 429",
    "Wabasca, AB. T0G 2K0",
]

PAGE_W, PAGE_H = letter
LEFT, RIGHT = 36, PAGE_W - 36
MID = (LEFT + RIGHT) / 2
ROW_H = 17
HEADER_H = 16
LINE_W = 0.8

INK = colors.black
FAINT = colors.HexColor("#9a9a9a")
NAVY = colors.HexColor("#2B4B9B")
SUN = colors.HexColor("#B4472A")  # logo sun orange (dark shade), for the NON-BILLABLE label

LABOUR_ROWS = 14
EQUIPMENT_ROWS = 4


def _with_day(row, text):
    """Multi-day tickets: put the row's day in front ("Dec 2 · Taylor Quinn"); this template has no activity
    column. Rows without a day (one-day tickets, whole-ticket equipment) print as before."""
    day = row.get("day") or ""
    try:
        _, month, dom = (int(part) for part in day.split("-"))
    except ValueError:
        return text
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    return f"{months[month - 1]} {dom} · {text}"


def _text(c, x, y, value, size=8, bold=False, align="left", color=INK):
    c.setFillColor(color)
    c.setFont("Helvetica-Bold" if bold else "Helvetica", size)
    if align == "center":
        c.drawCentredString(x, y, value)
    elif align == "right":
        c.drawRightString(x, y, value)
    else:
        c.drawString(x, y, value)


# Text on the tickets is never cut off. A value that doesn't fit its box first gets slightly smaller type on one
# line, then is word-wrapped onto more lines inside the same box, getting smaller until every word fits.
SMALLEST_FONT = 4


def _font(bold):
    return "Helvetica-Bold" if bold else "Helvetica"


def _lines(text, width, size, bold=False):
    """Word-wrap `text` into lines no wider than `width` points. Nothing is dropped: a word too long for a line
    (an email address, say) is split across lines."""
    font = _font(bold)
    lines, current = [], ""
    for word in str(text or "").split():
        candidate = f"{current} {word}" if current else word
        if stringWidth(candidate, font, size) <= width:
            current = candidate
            continue
        if current:
            lines.append(current)
        current = ""
        for char in word:
            if current and stringWidth(current + char, font, size) > width:
                lines.append(current)
                current = ""
            current += char
    if current:
        lines.append(current)
    return lines


def _one_line_size(text, width, size, min_size, bold=False):
    """The largest size from `size` down to `min_size` at which `text` fits on one line, or None."""
    text = str(text or "")
    while size >= min_size:
        if stringWidth(text, _font(bold), size) <= width:
            return size
        size -= 0.5
    return None


def _wrap_to_lines(text, width, size, max_lines, bold=False):
    """(size, lines): `text` wrapped at the largest size from `size` down that needs at most `max_lines` lines."""
    while True:
        lines = _lines(text, width, size, bold)
        if len(lines) <= max_lines or size <= SMALLEST_FONT:
            return size, lines
        size -= 0.25


def _wrap_to_box(text, width, height, size, bold=False, leading=1.15):
    """(size, lines, line_height): `text` wrapped at the largest size from `size` down that fits `height` points."""
    while True:
        lines = _lines(text, width, size, bold)
        if len(lines) * size * leading <= height or size <= SMALLEST_FONT:
            return size, lines, size * leading
        size -= 0.25


def _draw_fitted(c, text, x1, x2, y_top, height, size, *, baseline=None, shrink_to=None, bold=False, align="left",
                 color=INK, leading=1.15):
    """Draw `text` inside the box x1..x2 by y_top..y_top-height, never cutting it off.

    One line at `size` (down to `shrink_to`) where it fits, at `baseline` if given; otherwise word-wrapped and
    centred in the box in the largest type that fits."""
    text = " ".join(str(text or "").split())
    if not text:
        return
    width = x2 - x1
    x = {"left": x1, "right": x2, "center": (x1 + x2) / 2}[align]
    single = _one_line_size(text, width, size, shrink_to or size, bold)
    if single is not None and baseline is not None:
        _text(c, x, baseline, text, size=single, bold=bold, align=align, color=color)
        return
    if single is not None:
        size, lines, line_h = single, [text], single * leading
    else:
        size, lines, line_h = _wrap_to_box(text, width, height, size, bold, leading)
    _draw_lines(c, lines, x, y_top - (height - len(lines) * line_h) / 2, line_h, size, bold=bold, align=align,
                color=color)


def _draw_lines(c, lines, x, y_top, line_h, size, bold=False, align="left", color=INK):
    """Draw `lines` one under another, starting at `y_top`, each centred in its `line_h` slot."""
    for i, line in enumerate(lines):
        baseline = y_top - i * line_h - line_h / 2 - size * 0.34
        _text(c, x, baseline, line, size=size, bold=bold, align=align, color=color)


def paginate(filled, labour_per_page, equipment_per_page, labour_slots=None, equipment_slots=None):
    """Split a filled ticket's labour / equipment rows into pages: [(labour_rows, equipment_rows), ...].
    `*_per_page` count writing lines; a row with several rates takes more than one (labour_slots / equipment_slots
    say how many; one each when not given)."""
    labour = _pack((filled or {}).get("labour", []), labour_per_page, labour_slots)
    equipment = _pack((filled or {}).get("equipment", []), equipment_per_page, equipment_slots)
    pages = max(1, len(labour), len(equipment))
    return [(labour[i] if i < len(labour) else [], equipment[i] if i < len(equipment) else []) for i in range(pages)]


def _pack(rows, capacity, slots):
    """Rows into pages of at most `capacity` writing lines, in order."""
    pages, current, used = [], [], 0
    for row in rows:
        size = min(slots(row) if slots else 1, capacity)
        if current and used + size > capacity:
            pages.append(current)
            current, used = [], 0
        current.append(row)
        used += size
    if current:
        pages.append(current)
    return pages


def fit_pages(rows, capacity, height_of, min_scale):
    """[(rows, scale), ...]: rows split into pages whose heights (height_of(row, scale)) add up to at most
    `capacity` points. Spacing is squeezed evenly (scale 1 down to min_scale) to use as few pages as the tightest
    spacing needs, at the roomiest scale that still does: a short ticket keeps its full-size rows, a long one fits
    one page before it ever goes to two. Nothing is dropped."""
    def pack(scale):
        pages, current, used = [], [], 0.0
        for row in rows:
            height = min(height_of(row, scale), capacity)
            if current and used + height > capacity + 0.01:
                pages.append(current)
                current, used = [], 0.0
            current.append(row)
            used += height
        if current:
            pages.append(current)
        return pages or [[]]

    fewest = len(pack(min_scale))
    scale = 1.0
    while True:
        pages = pack(scale)
        if len(pages) <= fewest or scale <= min_scale:
            return [(page, scale) for page in pages]
        scale = max(min_scale, round(scale - 0.01, 4))


def paginate_fitted(filled, capacity, labour_height, min_scale, equipment_per_page, equipment_slots=None):
    """[(labour_rows, equipment_rows, labour_scale), ...]: labour fitted by height (fit_pages), equipment by
    writing lines (_pack)."""
    labour = fit_pages((filled or {}).get("labour", []), capacity, labour_height, min_scale)
    equipment = _pack((filled or {}).get("equipment", []), equipment_per_page, equipment_slots)
    pages = max(len(labour), len(equipment), 1)
    return [(labour[i][0] if i < len(labour) else [], equipment[i] if i < len(equipment) else [],
             labour[i][1] if i < len(labour) else labour[-1][1]) for i in range(pages)]


def ruled_rows(c, x1, x2, y_top, capacity, column_widths, heights, blank_h):
    """The writing area: a box `capacity` points tall with column dividers, a rule under each row (rows are
    `heights` tall), then empty writing lines `blank_h` apart down to the bottom. Returns the bottom y."""
    y_bottom = y_top - capacity
    c.rect(x1, y_bottom, x2 - x1, capacity)
    y = y_top
    for height in heights:
        y -= height
        if y > y_bottom + 0.5:
            c.line(x1, y, x2, y)
    while y - blank_h > y_bottom + blank_h * 0.5:
        y -= blank_h
        c.line(x1, y, x2, y)
    x = x1
    for width in column_widths:
        x += width
        c.line(x, y_top, x, y_bottom)
    return y_bottom


# Labour rows: as tall as they need, squeezed evenly (down to 12pt rows, 7pt text) to stay on one page.
# A row's rates stack in its PRICE cell ("RT: $32.00" / "OT: $56.00" / "TT: $44.00").
LABOUR_CAPACITY = LABOUR_ROWS * ROW_H
MIN_SCALE = 12 / ROW_H
RATE_LINE_H = 8.5
# Column widths: RT 1x, OT 1.5x, DT 2x (double time: overtime on a stat holiday), TT travel time; the name column
# is wide enough for "Jan 20 · Janessa J.G. Taron" on one line.
HOUR_COL_W = 18
NAME_COL_W = 100
PRICE_COL_W = 52
NAME_MIN_SIZE = 6.5


def labour_text_size(scale):
    return max(7, 8.5 * scale)


def rate_line_h(scale):
    return max(7.5, RATE_LINE_H * scale)


def _name_lines(row):
    """1, or 2 when the name (with its day) doesn't fit one line even at the smallest name size."""
    text = _with_day(row, row.get("name", ""))
    return 1 if _one_line_size(text, NAME_COL_W - 6, 8.5, NAME_MIN_SIZE) is not None else 2


def labour_row_height(row, scale=1.0):
    """Points a labour row takes: one writing line, or what its stacked rates / two-line name need."""
    height = ROW_H * scale
    count = len(row.get("rates") or [])
    if count > 1:
        height = max(height, count * rate_line_h(scale) + 7 * scale)
    if _name_lines(row) > 1:
        height = max(height, 2 * NAME_MIN_SIZE * 1.08 + 3)
    return height


def labour_slots(row):
    """Writing lines (17pt) a labour row takes at full size, rounded up."""
    return math.ceil(labour_row_height(row) / ROW_H - 0.01)


def draw_page_count(c, page_no, page_count):
    if page_count > 1:
        _text(c, PAGE_W - 24, 14, f"Page {page_no} of {page_count}", size=7.5, align="right", color=FAINT)


def _header_row(c, x1, x2, y_top, columns):
    """Bold column-heading row. `columns` is a list of (label, width); the last one takes the rest."""
    c.rect(x1, y_top - HEADER_H, x2 - x1, HEADER_H)
    x = x1
    for label, width in columns:
        _text(c, x + width / 2, y_top - HEADER_H + 5, label, size=7.5, bold=True, align="center")
        x += width
    return y_top - HEADER_H


def _grid(c, x1, x2, y_top, rows, column_widths):
    """Empty writing rows with vertical dividers after each width in `column_widths`."""
    y_bottom = y_top - rows * ROW_H
    c.rect(x1, y_bottom, x2 - x1, y_top - y_bottom)
    for i in range(1, rows):
        c.line(x1, y_top - i * ROW_H, x2, y_top - i * ROW_H)
    x = x1
    for width in column_widths:
        x += width
        c.line(x, y_top, x, y_bottom)
    return y_bottom


def _total_row(c, x1, x2, amount_x, y_top, label):
    """A labelled total line: label right-aligned before the amount box."""
    y_bottom = y_top - ROW_H
    c.rect(x1, y_bottom, x2 - x1, ROW_H)
    c.line(amount_x, y_top, amount_x, y_bottom)
    _text(c, amount_x - 6, y_bottom + 5.5, label, size=7.5, bold=True, align="right")
    return y_bottom


def generate_daily_ticket_pdf(ticket_number: str, ticket_date: str, filled: dict | None = None) -> io.BytesIO:
    """
    ticket_number: printed as given, e.g. "26-000001" or "26-000123-R01"
    ticket_date:   already formatted for printing, e.g. "Oct 23, 2026"
    filled:        a submitted ticket's data (see reports.boss_ticket_utils.build_boss_ticket_data), or None
                   for a blank ticket. Rows beyond one page continue on extra pages; totals go on the last page.
    """
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    c.setTitle(f"Daily Ticket {ticket_number}")
    c.setAuthor("Bigstone Oilfield Services & Supplies Ltd.")

    pages = paginate_fitted(filled, LABOUR_CAPACITY, labour_row_height, MIN_SCALE, EQUIPMENT_ROWS)
    for page_no, (labour, equipment, scale) in enumerate(pages, start=1):
        _draw_page(c, ticket_number, ticket_date, filled or {}, labour, equipment, is_last=page_no == len(pages),
                   scale=scale)
        draw_page_count(c, page_no, len(pages))
        c.showPage()

    c.save()
    buffer.seek(0)
    return buffer


def _draw_page(c, ticket_number, ticket_date, filled, labour, equipment, is_last, scale=1.0):
    c.setLineWidth(LINE_W)
    c.setStrokeColor(INK)

    # ── Letterhead ───────────────────────────────────────────────────────
    logo = ImageReader(LOGO_PATH)
    logo_w_px, logo_h_px = logo.getSize()
    logo_w = 230
    logo_h = logo_w * logo_h_px / logo_w_px
    logo_top = PAGE_H - 30
    c.drawImage(logo, LEFT, logo_top - logo_h, width=logo_w, height=logo_h)

    contact_x = LEFT + logo_w / 2
    y = logo_top - logo_h - 14
    for line in COMPANY_CONTACT_LINES:
        _text(c, contact_x, y, line, size=8.5, bold=(line == COMPANY_CONTACT_LINES[0]), align="center")
        y -= 10.5
    contact_bottom = y

    # ── Ticket box (top right) ───────────────────────────────────────────
    box_x1, box_x2 = 312, RIGHT
    box_top = PAGE_H - 52
    number_h = 36
    field_h = 27

    c.rect(box_x1, box_top - number_h, box_x2 - box_x1, number_h)
    number_label = "DAILY TICKET NO."
    _text(c, box_x1 + 10, box_top - number_h + 13, number_label, size=11, bold=True)
    number_x1 = box_x1 + 10 + stringWidth(number_label, "Helvetica-Bold", 11) + 10
    _draw_fitted(c, ticket_number, number_x1, box_x2 - 10, box_top - 2, number_h - 4, 18,
                 baseline=box_top - number_h + 11, shrink_to=11, bold=True, align="right", color=NAVY)

    fields = [
        ("DATE", ticket_date, 11),
        ("JOB LOCATION", filled.get("location", ""), 9),
        ("EMPLOYEE", filled.get("employee", ""), 9),  # the person picked on the form; blank when none was
        ("CONSULTANT'S NAME & EMAIL", filled.get("consultant", ""), 9),
        ("APPROVER CODE", filled.get("approver", ""), 9),  # the client's ticket approver code, e.g. N344
    ]
    y = box_top - number_h
    for label, value, size in fields:
        c.rect(box_x1, y - field_h, box_x2 - box_x1, field_h)
        _text(c, box_x1 + 5, y - 9, label, size=6.5, bold=True)
        if value:
            value_x1 = box_x1 + 70
            if _one_line_size(value, box_x2 - value_x1 - 6, size, size - 1.5, bold=True) is None:
                # Wrapping: use the box's full height, to the right of its label.
                value_x1 = max(value_x1, box_x1 + 5 + stringWidth(label, "Helvetica-Bold", 6.5) + 6)
            _draw_fitted(c, value, value_x1, box_x2 - 6, y - 2, field_h - 4, size, baseline=y - field_h + 7,
                         shrink_to=size - 1.5, bold=True)
        y -= field_h
    box_bottom = y

    # ── TO: lines ────────────────────────────────────────────────────────
    to_y = contact_bottom - 8
    _text(c, LEFT, to_y + 2, "TO:", size=9, bold=True)
    if filled.get("customer"):
        # A long name carries on along the next TO: lines.
        size, lines = _wrap_to_lines(filled["customer"], 290 - LEFT - 28, 10, 3, bold=True)
        for i, line in enumerate(lines):
            _text(c, LEFT + 26, to_y + 3 - i * 20, line, size=size, bold=True)
    c.setLineWidth(0.5)
    for i in range(3):
        line_y = to_y - i * 20
        c.line(LEFT + (22 if i == 0 else 0), line_y, 290, line_y)
    c.setLineWidth(LINE_W)
    to_bottom = to_y - 2 * 20

    # ── Description of work ──────────────────────────────────────────────
    desc_top = min(to_bottom, box_bottom) - 12
    desc_lines = 4
    desc_line_h = 19
    desc_bottom = desc_top - HEADER_H - desc_lines * desc_line_h
    c.rect(LEFT, desc_bottom, RIGHT - LEFT, desc_top - desc_bottom)
    c.line(LEFT, desc_top - HEADER_H, RIGHT, desc_top - HEADER_H)
    _text(c, MID, desc_top - HEADER_H + 5, "DESCRIPTION OF WORK", size=8, bold=True, align="center")
    if filled.get("non_billable"):
        _text(c, RIGHT - 6, desc_top - HEADER_H + 5, "NON-BILLABLE · HOURS ONLY", size=8, bold=True, align="right",
              color=SUN)
    desc_width = RIGHT - LEFT - 12
    description = _lines(filled.get("description", ""), desc_width, 9)
    if len(description) <= desc_lines:
        # Fits the ruled writing lines.
        c.setLineWidth(0.4)
        c.setStrokeColor(FAINT)
        for i in range(1, desc_lines):
            line_y = desc_top - HEADER_H - i * desc_line_h
            c.line(LEFT + 4, line_y, RIGHT - 4, line_y)
        c.setStrokeColor(INK)
        c.setLineWidth(LINE_W)
        for i, line in enumerate(description):
            _text(c, LEFT + 6, desc_top - HEADER_H - i * desc_line_h - 13, line, size=9)
    else:
        # Too long for the ruled lines: smaller type over the whole box, without the rules.
        body_h = desc_lines * desc_line_h - 6
        size, lines, line_h = _wrap_to_box(filled["description"], desc_width, body_h, 8.5, leading=1.2)
        _draw_lines(c, lines, LEFT + 6, desc_top - HEADER_H - 3, line_h, size)

    # ── Labour (left) ────────────────────────────────────────────────────
    table_top = desc_bottom - 8
    split = 312
    labour_cols = [("RT", HOUR_COL_W), ("OT", HOUR_COL_W), ("DT", HOUR_COL_W), ("TT", HOUR_COL_W),
                   ("EMPLOYEE", NAME_COL_W), ("PRICE", PRICE_COL_W),
                   ("AMOUNT", split - LEFT - 4 * HOUR_COL_W - NAME_COL_W - PRICE_COL_W)]
    labour_body_top = _header_row(c, LEFT, split, table_top, labour_cols)
    heights = [labour_row_height(row, scale) for row in labour]
    y = ruled_rows(c, LEFT, split, labour_body_top, LABOUR_CAPACITY, [w for _, w in labour_cols[:-1]], heights,
                   ROW_H * scale)
    labour_amount_x = split - labour_cols[-1][1]
    labour_bottom = _total_row(c, LEFT, split, labour_amount_x, y, "TOTAL LABOUR")

    col_x = [LEFT]
    for _, width in labour_cols:
        col_x.append(col_x[-1] + width)
    size = labour_text_size(scale)
    line_h = rate_line_h(scale)
    row_top = labour_body_top
    for row, height in zip(labour, heights):
        # The first line's baseline: centred in a one-line row's height (in the whole row for a two-line name).
        base = row_top - ROW_H * scale / 2 - size * 0.34
        if _name_lines(row) > 1 and len(row.get("rates") or []) <= 1:
            base = row_top - height / 2 - size * 0.34
        _text(c, (col_x[0] + col_x[1]) / 2, base, row.get("rt", ""), size=size, align="center")
        _text(c, (col_x[1] + col_x[2]) / 2, base, row.get("ot", ""), size=size, align="center")
        _text(c, (col_x[2] + col_x[3]) / 2, base, row.get("dt", ""), size=size, align="center")
        _text(c, (col_x[3] + col_x[4]) / 2, base, row.get("tt", ""), size=size, align="center")
        _draw_fitted(c, _with_day(row, row.get("name", "")), col_x[4] + 3, col_x[5] - 3, row_top - 0.5, height - 1,
                     size, baseline=base, shrink_to=NAME_MIN_SIZE, leading=1.08)
        if row.get("rates"):
            # Every rate on its own line: "RT: $32.00", "OT: $56.00", "TT: $44.00".
            for j, (label, rate, _hours) in enumerate(row["rates"]):
                line_base = base - j * line_h
                _draw_fitted(c, f"{label}: {rate}", col_x[5] + 2, col_x[6] - 3, line_base + line_h - 0.5, line_h,
                             min(7.5, size), baseline=line_base, shrink_to=5.5, align="right")
        else:
            _draw_fitted(c, row.get("rate", ""), col_x[5] + 2, col_x[6] - 3, row_top - 0.5, height - 1, size,
                         baseline=base, shrink_to=6, align="right")
        _text(c, col_x[7] - 3, base, row.get("amount", ""), size=size, align="right")
        row_top -= height
    if is_last and filled.get("labour_total"):
        _text(c, split - 3, labour_bottom + 5.5, filled["labour_total"], size=8.5, bold=True, align="right")
    if is_last and filled.get("hours_summary"):
        # Hours by kind, in the TOTAL LABOUR row's empty left side: "Hours: Reg 80 · OT 0 · Travel 8".
        _draw_fitted(c, filled["hours_summary"], LEFT + 4, labour_amount_x - 70, labour_bottom + ROW_H - 2, ROW_H - 4,
                     7.5, baseline=labour_bottom + 5.5, shrink_to=6, bold=True)

    # ── Material / equipment / totals (right) ────────────────────────────
    gap = 8
    rx1 = split + gap
    amount_w = 72
    rx_amount = RIGHT - amount_w
    item_cols = [rx_amount - rx1]

    y = _header_row(c, rx1, RIGHT, table_top, [("MATERIAL", rx_amount - rx1), ("AMOUNT", amount_w)])
    y = _grid(c, rx1, RIGHT, y, 5, item_cols)
    y = _total_row(c, rx1, RIGHT, rx_amount, y, "TOTAL MATERIAL")
    y -= gap
    equipment_body_top = _header_row(c, rx1, RIGHT, y, [("EQUIPMENT", rx_amount - rx1), ("AMOUNT", amount_w)])
    y = _grid(c, rx1, RIGHT, equipment_body_top, EQUIPMENT_ROWS, item_cols)
    for i, row in enumerate(equipment):
        base = equipment_body_top - i * ROW_H - 12
        detail = " ".join(part for part in (row.get("quantity", ""), row.get("uom", "")) if part)
        if row.get("ot") or row.get("dt"):  # hours past regular time: show the split
            detail += " (" + ", ".join(f"{k.upper()} {row[k]}" for k in ("rt", "ot", "dt") if row.get(k)) + ")"
        if row.get("rate"):
            detail = f"{detail} @ {row['rate']}".strip()
        label = f"{row.get('name', '')} ({detail})" if detail else row.get("name", "")
        label = _with_day(row, label)
        _draw_fitted(c, label, rx1 + 3, rx_amount - 3, base + 12, ROW_H - 1, 7.5, baseline=base, shrink_to=6.5,
                     leading=1.08)
        _text(c, RIGHT - 3, base, row.get("amount", ""), size=8.5, align="right")
    y -= gap
    totals = {
        "TOTAL EQUIPMENT": filled.get("equipment_total", ""),
        "TOTAL LABOUR": filled.get("labour_total", ""),
        "SUBTOTAL": filled.get("subtotal", ""),
        "GST": filled.get("gst", ""),
        "TOTAL": filled.get("total", ""),
    }
    for label in ("TOTAL EQUIPMENT", "TOTAL MATERIAL", "TOTAL LABOUR", "SUBTOTAL", "GST", "TOTAL"):
        printed = f"GST ({filled['gst_rate']})" if label == "GST" and filled.get("gst_rate") else label
        y = _total_row(c, rx1, RIGHT, rx_amount, y, printed)
        if is_last and totals.get(label):
            _text(c, RIGHT - 3, y + 5.5, totals[label], size=8.5, bold=True, align="right")
    totals_bottom = y

    # ── Approval stamp (left) & signature (right) ────────────────────────
    stamp_top = labour_bottom - 22
    _text(c, LEFT, stamp_top + 6, "Approval Stamp", size=10, bold=True)
    stamp_bottom = 48
    c.rect(LEFT, stamp_bottom, split - LEFT, stamp_top - stamp_bottom)

    sig_y = max(stamp_bottom + 46, min(totals_bottom - 40, 110))
    c.setLineWidth(0.5)
    for label, line_y in (("SIGNATURE", sig_y), ("DATE", stamp_bottom + 6)):
        _text(c, rx1, line_y + 2, label, size=8, bold=True)
        c.line(rx1 + (58 if label == "SIGNATURE" else 30), line_y, RIGHT, line_y)
