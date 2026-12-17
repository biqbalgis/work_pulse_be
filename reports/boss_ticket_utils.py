"""
Filling the BOSS paper LEM templates (template 1: Daily Ticket, template 2: Daily Cost Sheet) from a
submitted field ticket.

The field ticket's stored report_data carries "boss_template" (which template the user picked) and "boss"
(the data below), so a revision or a later re-download prints the same template the ticket was issued on.
Fields the field ticket form does not capture (PO#, AFE, CVE codes, materials, ...) stay blank. GST is the
project's GST rate (5% unless the project says otherwise) of the ticket subtotal.
"""

import re
from collections import OrderedDict
from datetime import date as date_cls
from decimal import ROUND_HALF_UP, Decimal

from core.utils.pay_rules import DAILY_RT_HOURS, entry_day, entry_rates, entry_travel_amount, split_entries
from projects.role_utils import DEFAULT_JOB_TITLE_NAME
from .cost_sheet_pdf_utils import generate_cost_sheet_pdf
from .one_employee_ticket_pdf_utils import generate_one_employee_ticket_pdf
from .daily_ticket_pdf_utils import generate_daily_ticket_pdf
from .models import DailyTicketDownload

# Tickets issued before the pay rules (snapshots without a split): the first 8 hours were regular time.
RT_HOURS_PER_DAY = DAILY_RT_HOURS

BOSS_TEMPLATES = {
    DailyTicketDownload.DAILY_TICKET: (generate_daily_ticket_pdf, "Daily_Ticket"),
    DailyTicketDownload.COST_SHEET: (generate_cost_sheet_pdf, "Daily_Cost_Sheet"),
    DailyTicketDownload.ONE_EMPLOYEE: (generate_one_employee_ticket_pdf, "One_Employee_Ticket"),
}
# Every field ticket prints on a BOSS template; one issued without a choice uses template 1.
DEFAULT_TEMPLATE = DailyTicketDownload.DAILY_TICKET


DEFAULT_GST_RATE = Decimal("5")


def _money(value):
    return f"${value:,.2f}"


def _percent(rate):
    """5 -> "5%", 5.25 -> "5.25%"."""
    return f"{rate.normalize():f}%" if rate == rate.to_integral() else f"{rate:f}".rstrip("0") + "%"


def gst_totals(subtotal, project):
    """{"gst_rate", "gst", "total"} for a ticket subtotal, at the project's GST rate."""
    rate = Decimal(getattr(project, "gst_rate", None) if getattr(project, "gst_rate", None) is not None
                   else DEFAULT_GST_RATE)
    gst = (subtotal * rate / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return {"gst_rate": _percent(rate), "gst": _money(gst), "total": _money(subtotal + gst)}


def _hours(value):
    """8 -> "8", 8.5 -> "8.5", 0 -> ""."""
    if not value:
        return ""
    return f"{value.normalize():f}" if value == value.to_integral() else f"{value:.2f}".rstrip("0")


def _add_rate_usage(rates, usage, entry, split, day=None):
    asset = usage.asset
    person = entry.user.get_full_name() or entry.user.email
    hourly = asset.charge_type == "hourly"
    row = rates.setdefault((day, asset.id, entry.user_id), {
        "day": day,
        "name": asset.name,
        "person": person,
        "hourly": hourly,
        # The rate typed on the ticket line, else the item's own.
        "rate": Decimal(usage.rt_rate if getattr(usage, "rt_rate", None) is not None
                        else (asset.hourly_rate if hourly else asset.quantity_rate) or 0),
        "rates": {},
        "quantity": Decimal("0"),
        "rt": Decimal("0"),
        "ot": Decimal("0"),
        "dt": Decimal("0"),
        "amount": Decimal("0"),
    })
    if usage.quantity_used is not None:
        quantity = Decimal(usage.quantity_used)
    elif hourly:
        quantity = Decimal(entry.duration) / 60
    else:
        quantity = Decimal("0")
    if not row["rates"]:
        row["rates"] = _usage_rates(usage, row["rate"])
    row["quantity"] += quantity
    if hourly:
        for key, part in _usage_parts(usage, quantity, split).items():
            row[key] += part
    row["amount"] += Decimal(usage.cost or 0)


def hours_summary(totals):
    """"Hours: Reg 80 · OT 2 · Travel 8" (double time only when there is some); "" when the ticket has no hours."""
    if not any(totals.values()):
        return ""
    parts = [f"Reg {_hours(totals['rt']) or '0'}", f"OT {_hours(totals['ot']) or '0'}"]
    if totals.get("dt"):
        parts.append(f"DT {_hours(totals['dt'])}")
    parts.append(f"Travel {_hours(totals.get('tt') or Decimal('0')) or '0'}")
    return "Hours: " + " · ".join(parts)


RATE_PARTS = ("rt", "ot", "dt", "tt")
RATE_LABELS = {"rt": "RT", "ot": "OT", "dt": "DT", "tt": "TT"}


def rate_lines(parts, rates):
    """[["RT", "$32.00", "8"], ["OT", "$56.00", "2"], ...]: each kind of hours above 0 that has a rate, with its rate
    and hours. A rate with no hours of its kind doesn't print (nor does a kind with no rate)."""
    return [[RATE_LABELS[part], _money(Decimal(rates[part])), _hours(parts[part])]
            for part in RATE_PARTS if parts.get(part) and rates.get(part) is not None]


def joined_rates(lines):
    """"RT: $32.00 · OT: $56.00" (one line of text, for screens); "" without rates."""
    return " · ".join(f"{label}: {rate}" for label, rate, _hours_ in lines)


def _usage_rates(usage, rt_rate):
    """An hourly item's rates by kind when its RT / OT / DT hours were typed (each part billed at its own rate);
    {} otherwise (the item prints its one rate, as it was billed)."""
    if usage.asset.charge_type != "hourly" or not getattr(usage, "has_split", False):
        return {}
    return {"rt": rt_rate, "ot": usage.rate_for("ot"), "dt": usage.rate_for("dt")}


def _item_rate_lines(row):
    """An equipment / rate row's rate lines: by kind when its hours were typed by kind, else none."""
    if not row.get("rates"):
        return []
    return rate_lines(row, row["rates"])


def _usage_parts(usage, quantity, split):
    """An hourly item's regular / overtime / double-time hours: as typed on the ticket, else in the same shares
    as its person's time."""
    if getattr(usage, "has_split", False):
        return {key: Decimal(getattr(usage, f"{key}_quantity") or 0) for key in ("rt", "ot", "dt")}
    if split is None or not split.total:
        return {"rt": quantity, "ot": Decimal("0"), "dt": Decimal("0")}
    return {key: quantity * getattr(split, key) / split.total for key in ("rt", "ot", "dt")}


def build_boss_ticket_data(entries, project, task, prepared_by=None, ticket_equipment=(), multi_day=False):
    """Everything the templates print, from a field ticket's TimeEntry rows (with user, job_title and
    asset_usages__asset loaded). Values are already formatted strings so they can be stored as JSON.
    multi_day: the ticket covers several days, so its lines are kept apart per day (each row gets "day", and the
    day goes in front of the activity); Equipment-list lines without a day are for the whole ticket."""
    entries = list(entries)
    day_of = (lambda entry: entry_day(entry)) if multi_day else (lambda entry: None)

    def activity(day):
        return f"{day:%b} {day.day} · {task_name}" if day else task_name

    def with_day(row, day):
        if multi_day:
            row["day"] = day.isoformat() if day else ""
        return row
    pm_info = project.pm_info or {}
    task_name = task.name if task else ""
    # Regular / overtime / double time per entry by the pay rules, from this ticket's own rows only: what the form
    # showed. Other tickets or timesheet time that day never change what this ticket prints.
    splits = split_entries(entries, context=entries)

    # ── Labour: one line per person, day, job title (or rate billed as) and rates ───
    # RT / OT / DT by the pay rules, and the person's travel time (TT) on the same line at its own rate. People with
    # different rates on the same day get separate lines, so the rates printed are true for every hour on the line.
    labour = OrderedDict()
    for entry in entries:
        # The person's labour billed as a rate (e.g. Forman): one row with their name and the rate as classification.
        as_rate = next((u for u in entry.asset_usages.all() if getattr(u, "bills_labour", False)), None)
        day = day_of(entry)
        if as_rate is not None:
            rates = {part: as_rate.rate_for(part) for part in ("rt", "ot", "dt")}
        else:
            own = entry_rates(entry)
            rates = dict(zip(("rt", "ot", "dt"), own)) if own else {}
        tt_hours = Decimal(getattr(entry, "tt_hours", None) or 0)
        if tt_hours:
            rates["tt"] = Decimal(entry.tt_rate or 0)
        rate_key = tuple(rates.get(part) for part in RATE_PARTS)
        key = (day, entry.user_id, ("rate", as_rate.asset_id) if as_rate else entry.job_title_id, rate_key)
        job_title = entry.job_title.name if entry.job_title and entry.job_title.name != DEFAULT_JOB_TITLE_NAME else ""
        row = labour.setdefault(key, {
            "day": day,
            "user_id": entry.user_id,
            "name": entry.user.get_full_name() or entry.user.email,
            # The placeholder job title time gets when none was chosen isn't a classification anyone entered.
            "classification": as_rate.asset.name if as_rate else job_title,
            "hours": Decimal("0"),
            "rt": Decimal("0"),
            "ot": Decimal("0"),
            "dt": Decimal("0"),
            "tt": Decimal("0"),
            "rates": rates,
            "amount": Decimal("0"),
            "meals": False,
            "hotel": False,
        })
        row["hours"] += Decimal(entry.duration) / 60
        row["tt"] += tt_hours
        if as_rate is not None:
            quantity = Decimal(as_rate.quantity_used) if as_rate.quantity_used is not None else Decimal(entry.duration) / 60
            for part, value in _usage_parts(as_rate, quantity, splits[entry.id]).items():
                row[part] += value
            # The rate line carries the labour amount; the entry's own cost is its travel time.
            row["amount"] += Decimal(as_rate.cost or 0) + entry_travel_amount(entry)
        else:
            for part in ("rt", "ot", "dt"):
                row[part] += getattr(splits[entry.id], part)
            row["amount"] += Decimal(entry.cost or 0)  # labour + travel time
        row["meals"] = row["meals"] or entry.meals
        row["hotel"] = row["hotel"] or entry.hotels

    labour_rows = []
    labour_total = Decimal("0")
    for row in labour.values():
        labour_total += row["amount"]
        lines = rate_lines(row, row["rates"])
        worked = row["rt"] + row["ot"] + row["dt"]
        classification = row["classification"]
        if row["tt"]:
            classification = f"{classification} + Travel" if classification and worked else "Travel"
        labour_rows.append(with_day({
            "name": row["name"],
            "classification": classification,
            "activity": activity(row["day"]),
            "uom": "Hour",
            "rate": joined_rates(lines),
            # Each kind of hours with its rate, one per line in the Price / Rate column ("RT: $32.00").
            "rates": lines,
            "hours": _hours(worked + row["tt"]),
            "rt": _hours(row["rt"]),
            "ot": _hours(row["ot"]),
            "dt": _hours(row["dt"]),
            "tt": _hours(row["tt"]),
            "subsistence": ", ".join(label for label, on in (("Meals", row["meals"]), ("Hotel", row["hotel"])) if on),
            # No labour rate (the person is billed through their crew rates): no labour amount either.
            "amount": _money(row["amount"]) if row["rates"] else "",
        }, row["day"]))

    # Hours on the ticket by kind, printed under the labour table: regular, overtime (and double time) and travel
    # kept apart, e.g. "Reg 80 · OT 0 · Travel 8". People's own hours only (not rate or equipment lines).
    hour_totals = {part: sum((row[part] for row in labour.values()), Decimal("0")) for part in RATE_PARTS}

    # ── Equipment: one row per asset ─────────────────────────────────────
    equipment = OrderedDict()
    rates = OrderedDict()  # rate sheet items that are not equipment (e.g. OPFC): one row per item + person
    # Equipment on people's time, then the ticket's own Equipment list (no time entry; an optional operator).
    # (A person's labour billed as a rate already printed on their labour row.)
    lines = [(usage, entry) for entry in entries for usage in entry.asset_usages.all()
             if not getattr(usage, "bills_labour", False)]
    lines += [(usage, None) for usage in ticket_equipment]
    for usage, entry in lines:
            asset = usage.asset
            if entry is not None and not asset.is_equipment:
                _add_rate_usage(rates, usage, entry, splits[entry.id], day_of(entry))
                continue
            # A person's equipment is on their day; an Equipment-list line on its own day, or the whole ticket.
            day = day_of(entry) if entry is not None else (getattr(usage, "work_date", None) if multi_day else None)
            rate = Decimal(usage.rt_rate if getattr(usage, "rt_rate", None) is not None
                           else (asset.hourly_rate if asset.charge_type == "hourly" else asset.quantity_rate) or 0)
            part_rates = _usage_rates(usage, rate)
            # One row per item and rates: two tool trucks at the same rates add up; at different rates they print apart.
            row = equipment.setdefault((day, asset.id, rate, tuple(sorted(part_rates.items()))), {
                "day": day,
                "name": asset.name,
                "hourly": asset.charge_type == "hourly",
                "rate": rate,
                "rates": part_rates,
                "quantity": Decimal("0"),
                "rt": Decimal("0"),
                "ot": Decimal("0"),
                "dt": Decimal("0"),
                "amount": Decimal("0"),
                "operators": [],
            })
            if usage.quantity_used is not None:
                quantity = Decimal(usage.quantity_used)
            elif row["hourly"] and entry is not None:
                quantity = Decimal(entry.duration) / 60
            else:
                quantity = Decimal("0")
            row["quantity"] += quantity
            if row["hourly"]:
                for key, part in _usage_parts(usage, quantity, splits[entry.id] if entry else None).items():
                    row[key] += part
            row["amount"] += Decimal(usage.cost or 0)
            person = entry.user if entry is not None else usage.operator
            operator = (person.get_full_name() or person.email) if person is not None else ""
            if operator and operator not in row["operators"]:
                row["operators"].append(operator)

    equipment_rows = []
    equipment_total = Decimal("0")
    for row in equipment.values():
        equipment_total += row["amount"]
        lines = _item_rate_lines(row)
        equipment_rows.append(with_day({
            "name": row["name"],
            "activity": activity(row["day"]),
            "uom": "Hour" if row["hourly"] else "Qty",
            "rate": joined_rates(lines) if lines else (_money(row["rate"]) if row["rate"] else ""),
            "rates": lines,
            "quantity": _hours(row["quantity"]),
            # Hourly equipment: its regular / overtime / double-time hours (the PDF shows them after the total).
            "rt": _hours(row["rt"]) if row["hourly"] else "",
            "ot": _hours(row["ot"]) if row["hourly"] else "",
            "dt": _hours(row["dt"]) if row["hourly"] else "",
            "operator": ", ".join(row["operators"]),
            "amount": _money(row["amount"]),
        }, row["day"]))

    # Rates print in the labour section and count toward the labour total.
    for row in rates.values():
        labour_total += row["amount"]
        quantity = _hours(row["quantity"])
        lines = _item_rate_lines(row)
        labour_rows.append(with_day({
            "name": f"{row['name']} - {row['person']}" + ("" if row["hourly"] or not quantity else f" x{quantity}"),
            "classification": "Rate",
            "activity": activity(row["day"]),
            "uom": "Hour" if row["hourly"] else "Qty",
            "rate": joined_rates(lines) if lines else (_money(row["rate"]) if row["rate"] else ""),
            "rates": lines,
            "hours": quantity,
            "rt": _hours(row["rt"]) if row["hourly"] else "",
            "ot": _hours(row["ot"]) if row["hourly"] else "",
            "dt": _hours(row["dt"]) if row["hourly"] else "",
            "subsistence": "",
            "amount": _money(row["amount"]),
        }, row["day"]))

    if multi_day:
        # Day by day (a stable sort keeps each day's people, then their rates, in order); whole-ticket equipment first.
        labour_rows.sort(key=lambda row: row["day"])
        equipment_rows.sort(key=lambda row: row["day"])

    descriptions = []
    for entry in entries:
        text = (entry.description or "").strip()
        if text and text not in descriptions:
            descriptions.append(text)

    consultant = " - ".join(part for part in (pm_info.get("name", ""), pm_info.get("email", "")) if part)
    data = {
        "customer": project.client.name if project.client else "",
        "attention": pm_info.get("name", ""),
        "consultant": consultant,
        "location": project.name,
        "project_number": project.job_code or "",
        "prepared_by": (prepared_by.get_full_name() or prepared_by.email) if prepared_by else "",
        "description": " ".join(descriptions),
        "labour": labour_rows,
        "equipment": equipment_rows,
        "hours_summary": hours_summary(hour_totals),
        "labour_total": _money(labour_total),
        "equipment_total": _money(equipment_total),
        "subtotal": _money(labour_total + equipment_total),
        **gst_totals(labour_total + equipment_total, project),
        "non_billable": not project.billable,
    }
    if not project.billable:
        # Non-billable project: hours only. Rates, amounts and totals stay blank; the templates say why.
        for row in labour_rows + equipment_rows:
            row["rate"] = ""
            row["rates"] = []
            row["amount"] = ""
        data.update(labour_total="", equipment_total="", subtotal="", gst_rate="", gst="", total="")
    return data


def _decimal(value):
    try:
        return Decimal(str(value).replace("$", "").replace(",", "").strip() or "0")
    except ArithmeticError:
        return Decimal("0")


def boss_data_from_snapshot(report_data, project=None):
    """Template data for a ticket issued before the BOSS templates, from the snapshot it was issued with
    (labour_rows / equipment_rows / total_cost), so it prints exactly what was issued. Those tickets carried
    no labour rates or amounts, only hours; the equipment rates and costs are kept."""
    labour_rows = []
    rt_left = {}
    for row in report_data.get("labour_rows") or []:
        hours = _decimal(row.get("hours"))
        remaining = rt_left.setdefault(row.get("name"), RT_HOURS_PER_DAY)
        rt = min(hours, remaining)
        rt_left[row.get("name")] = remaining - rt
        flags = (("Meals", row.get("meals")), ("Hotel", row.get("hotel")))
        labour_rows.append({
            "name": row.get("name", ""),
            "classification": "" if row.get("role") in (None, "-") else row["role"],
            "activity": report_data.get("task_name", ""),
            "uom": "Hour",
            "rate": "",
            "hours": _hours(hours),
            "rt": _hours(rt),
            "ot": _hours(hours - rt),
            "subsistence": ", ".join(label for label, on in flags if str(on) == "1"),
            "amount": "",
        })

    equipment_rows = []
    for row in report_data.get("equipment_rows") or []:
        hourly = bool(row.get("hours"))
        equipment_rows.append({
            "name": row.get("item", ""),
            "activity": report_data.get("task_name", ""),
            "uom": "Hour" if hourly else "Qty",
            "rate": row.get("rate", ""),
            "quantity": _hours(_decimal(row.get("hours") if hourly else row.get("units"))),
            "operator": "",
            "amount": row.get("cost", ""),
        })

    total = _decimal(report_data.get("total_cost"))
    description = report_data.get("work_description") or ""
    non_billable = project is not None and not project.billable
    data = {
        "customer": report_data.get("client", ""),
        "attention": report_data.get("pm_name", ""),
        "consultant": " - ".join(p for p in (report_data.get("pm_name"), report_data.get("pm_contact")) if p),
        "location": report_data.get("project_name", ""),
        "project_number": report_data.get("job_number", ""),
        "prepared_by": report_data.get("sign_name", ""),
        "description": "" if description == "N/A" else description,
        "labour": labour_rows,
        "equipment": equipment_rows,
        "labour_total": "",
        "equipment_total": _money(total),
        "subtotal": _money(total),
        "non_billable": non_billable,
    }
    if non_billable:
        for row in equipment_rows:
            row["rate"] = ""
            row["amount"] = ""
        data.update(equipment_total="", subtotal="")
    return data


def render_boss_ticket(template, ticket_number, ticket_date, data, as_typed=False, end_date=None):
    """(pdf_buffer, filename) for a filled BOSS template. ticket_date is "YYYY-MM-DD" (a multi-day ticket's first
    day, with end_date its last: printed "Nov 24 – 28, 2026"); the printed number is the ticket date's year + the
    LEM number, e.g. "000123-R01" on 2026-06-03 -> "26-000123-R01"."""
    from .ticket_dates import range_label

    generate_pdf, file_prefix = BOSS_TEMPLATES[template]
    try:
        day = date_cls.fromisoformat(ticket_date)
        printed_date = range_label(day, end_date) if end_date else f"{day:%b} {day.day}, {day.year}"
        # A typed number ("26-001", "EA-365") prints as typed; our own numbers get the year in front.
        printed_number = (ticket_number if as_typed or not str(ticket_number)[:1].isdigit()
                          else f"{day:%y}-{ticket_number}")
    except (TypeError, ValueError):
        printed_date = ticket_date or ""
        printed_number = ticket_number
    pdf_buffer = generate_pdf(printed_number, printed_date, data)
    safe_number = re.sub(r"[^\w.-]+", "_", str(printed_number))
    dates = f"{ticket_date}_to_{end_date}" if end_date and end_date != ticket_date else ticket_date
    return pdf_buffer, f"{file_prefix}_{safe_number}_{dates}.pdf"
