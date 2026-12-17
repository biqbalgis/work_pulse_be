"""
One-employee, one-day field tickets (template 3, "one_employee").

The person's time entry is as on any field ticket (RT / OT hours and rates), with no travel time: travel is part of
the RT hours and prints on the TRAVEL / REG HOURS line. What only this ticket has
is kept in its report_data["one_employee_input"], never on the time entry:
  - night shift hours (out of the RT hours) and night-shift overtime hours (out of the OT hours), at their own rates;
  - stat holiday worked hours (out of the RT hours), at their own rate;
  - stat holiday not worked hours: paid hours with no work, at the RT rate;
  - the contractor administration fee: a percentage rate from the Rates list, on the ticket's subtotal;
  - "Bill as": what the person worked as (an hourly rate's name, e.g. Operator), printed on the first line of the
    table ("Operator: December 16, 2026"). Only its name is used: the rates are always the ones typed.

The ticket prints six lines (see ROW_KEYS), whose amounts add up to the entry's cost (core.utils.pay_rules prices
the entry with ticket_extra_amount, so the Expert Report matches the ticket), then the fee, GST and total.
"""

from decimal import Decimal, InvalidOperation

from core.utils.pay_rules import entry_labour_amount, entry_travel_amount, split_entries

ONE_EMPLOYEE_TEMPLATE = "one_employee"
INPUT_KEY = "one_employee_input"

HOURS_FIELDS = ("night_hours", "night_ot_hours", "stat_worked_hours", "stat_off_hours")
RATE_FIELDS = ("night_rate", "night_ot_rate", "stat_worked_rate")
# Print order on the ticket (reports.one_employee_ticket_pdf_utils.ROW_LABELS).
ROW_KEYS = ("reg", "night", "stat_off", "ot", "night_ot", "stat_worked")
ROW_TITLES = {
    "reg": "Travel / reg hours", "night": "Night shift", "stat_off": "Stat holiday (not worked)",
    "ot": "Overtime hours", "night_ot": "Night shift overtime hours", "stat_worked": "Stat holiday (worked)",
}

ZERO = Decimal("0")
CENT = Decimal("0.01")


def _dec(value, label, maximum):
    if value in (None, ""):
        return ZERO
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{label}: enter a number.")
    if number < 0 or number > maximum:
        raise ValueError(f"{label}: enter a number between 0 and {maximum}.")
    return number


def parse_input(raw, workspace_id):
    """The one-employee inputs from the form, checked: {"night_hours": "2", ..., "admin_fee": {...} or None}.
    Numbers are kept as strings (report_data is JSON). Raises ValueError with a message for the form."""
    from organization_asset.models import OrganizationAsset

    raw = raw if isinstance(raw, dict) else {}
    labels = {"night_hours": "Night h", "night_ot_hours": "Night OT h", "stat_worked_hours": "Stat worked h",
              "stat_off_hours": "Stat not worked h", "night_rate": "Night $/h", "night_ot_rate": "Night OT $/h",
              "stat_worked_rate": "Stat worked $/h"}
    values = {key: _dec(raw.get(key), labels[key], 24) for key in HOURS_FIELDS}
    values.update({key: _dec(raw.get(key), labels[key], Decimal("100000")) for key in RATE_FIELDS})
    for hours, rate in (("night_hours", "night_rate"), ("night_ot_hours", "night_ot_rate"),
                        ("stat_worked_hours", "stat_worked_rate")):
        if values[hours] > 0 and raw.get(rate) in (None, ""):
            raise ValueError(f"{labels[hours]}: enter the {labels[rate]} too.")
    fee = None
    if raw.get("admin_fee"):
        asset = OrganizationAsset.objects.filter(id=raw["admin_fee"], workspace_id=workspace_id,
                                                 charge_type="percentage").first()
        if asset is None or asset.quantity_rate is None:
            raise ValueError("Admin fee: pick a percentage rate from this organization's Rates list.")
        fee = {"id": str(asset.id), "name": asset.name,
               "percent": format(Decimal(asset.quantity_rate).normalize(), "f")}
    bill_as = None
    if raw.get("bill_as"):
        asset = OrganizationAsset.objects.filter(id=raw["bill_as"], workspace_id=workspace_id, charge_type="hourly",
                                                 is_equipment=False).first()
        if asset is None:
            raise ValueError("Bill as: pick an hourly rate (a classification such as Operator) from the Rates list.")
        bill_as = {"id": str(asset.id), "name": asset.name}
    result = {key: format(value.normalize(), "f") if value else "" for key, value in values.items()}
    result["admin_fee"] = fee
    result["bill_as"] = bill_as
    return result


def check_row(values, row):
    """The inputs against the day's time (a validated form row): night / stat worked come out of the RT hours,
    night OT out of the OT hours. Raises ValueError."""
    if row.get("rt_hours") is None and row.get("ot_hours") is None:
        raise ValueError("Enter the person's RT h (and OT h) on a one-employee ticket.")
    rt = Decimal(row.get("rt_hours") or 0)
    ot = Decimal(row.get("ot_hours") or 0)
    # Only typed rates: a one-employee ticket never takes a rate from the job title or the Rates list.
    if rt > 0 and row.get("rt_rate") is None:
        raise ValueError("Enter the RT $/h.")
    if ot > 0 and row.get("ot_rate") is None:
        raise ValueError("Enter the OT $/h.")
    night, stat_worked = Decimal(values["night_hours"] or 0), Decimal(values["stat_worked_hours"] or 0)
    if night + stat_worked > rt:
        raise ValueError("Night h and Stat worked h are part of the RT hours: together they can't be more than RT h.")
    if Decimal(values["night_ot_hours"] or 0) > ot:
        raise ValueError("Night OT h is part of the OT hours: it can't be more than OT h.")
    if Decimal(values["stat_off_hours"] or 0) > 0 and row.get("rt_rate") is None:
        raise ValueError("Stat not worked h is paid at the RT rate: enter the RT $/h.")


def check_ticket(rows, equipment, date_from, date_to):
    """One person, one day, no equipment. Raises ValueError."""
    if len(rows) != 1:
        raise ValueError("A one-employee ticket has exactly one person.")
    if date_to and date_to != date_from:
        raise ValueError("A one-employee ticket is for one day.")
    if equipment:
        raise ValueError("A one-employee ticket has no Equipment list.")
    if rows[0].get("assets"):
        raise ValueError("A one-employee ticket has no equipment or rates on the person's card.")
    if Decimal(rows[0].get("tt_hours") or 0) > 0:
        raise ValueError("A one-employee ticket has no travel time (TT): include travel in the RT h.")


def _amount(hours, rate):
    return (Decimal(hours) * Decimal(rate)).quantize(CENT)


def ticket_lines(entry, split, values):
    """{key: {"hours", "rates", "amount"}} for the six printed lines, as Decimals (rates: [(label, rate)])."""
    # The rates typed on the ticket only (never the job title's); typed hours have no double time.
    rt_rate = Decimal(entry.rt_rate) if entry.rt_rate is not None else ZERO
    ot_rate = Decimal(entry.ot_rate) if entry.ot_rate is not None else ZERO
    dt_rate = ot_rate
    get = lambda key: Decimal(values.get(key) or 0)  # noqa: E731
    night, night_ot = get("night_hours"), get("night_ot_hours")
    stat_worked, stat_off = get("stat_worked_hours"), get("stat_off_hours")
    tt = Decimal(getattr(entry, "tt_hours", None) or 0)
    tt_rate = Decimal(getattr(entry, "tt_rate", None) or 0)
    reg = split.rt - night - stat_worked
    ot = split.ot - night_ot

    reg_rates = [("RT", rt_rate)] if not tt or tt_rate == rt_rate else [("RT", rt_rate), ("TT", tt_rate)]
    ot_rates = [("OT", ot_rate)] + ([("DT", dt_rate)] if split.dt and dt_rate != ot_rate else [])
    return {
        "reg": {"hours": reg + tt, "rates": reg_rates, "amount": _amount(reg, rt_rate) + _amount(tt, tt_rate)},
        "night": {"hours": night, "rates": [("Night", get("night_rate"))] if night else [],
                  "amount": _amount(night, get("night_rate"))},
        "stat_off": {"hours": stat_off, "rates": [("RT", rt_rate)] if stat_off else [],
                     "amount": _amount(stat_off, rt_rate)},
        "ot": {"hours": ot + split.dt, "rates": ot_rates if ot or split.dt else [],
               "amount": _amount(ot, ot_rate) + _amount(split.dt, dt_rate)},
        "night_ot": {"hours": night_ot, "rates": [("Night OT", get("night_ot_rate"))] if night_ot else [],
                     "amount": _amount(night_ot, get("night_ot_rate"))},
        "stat_worked": {"hours": stat_worked, "rates": [("Stat", get("stat_worked_rate"))] if stat_worked else [],
                        "amount": _amount(stat_worked, get("stat_worked_rate"))},
    }


def ticket_extra_amount(entry, split, values):
    """What the ticket bills for the entry beyond its usual cost (labour + travel): the night / stat rates instead of
    RT / OT, plus the stat holiday not worked. Added to the entry's cost so it equals the ticket's lines."""
    # What core.utils.pay_rules priced the entry at (it may use the job-title rate for a rate left blank), so the
    # entry's cost ends up equal to the ticket's lines, which use typed rates only.
    labour = entry_labour_amount(entry, split)
    if labour is None:
        labour = ZERO
    base = labour + entry_travel_amount(entry)
    total = sum((line["amount"] for line in ticket_lines(entry, split, values).values()), ZERO)
    return total - base


def entry_ticket_values(entry):
    """The one-employee inputs of the (live) ticket an entry is on, or None. Reads entry.lem_reports (prefetch it)."""
    for lem in entry.lem_reports.all():
        if getattr(lem, "is_deleted", False):
            continue
        values = (lem.report_data or {}).get(INPUT_KEY)
        if values:
            return values
    return None


def _hours_text(value):
    value = Decimal(value)
    return format(value.normalize(), "f") if value else ""


def client_address_lines(client):
    """The client's address lines, from its contact info ("address": text or list), or []."""
    info = getattr(client, "contact_info", None) or {}
    address = info.get("address") if isinstance(info, dict) else None
    if isinstance(address, list):
        return [str(line).strip() for line in address if str(line).strip()]
    if isinstance(address, str):
        return [part.strip() for part in address.replace("\n", ",").split(",") if part.strip()]
    return []


def build_one_employee_data(entries, project, task, values, prepared_by=None, ticket_day=None):
    """The print data of a one-employee ticket: the usual BOSS data (its labour line is what the view popup and
    the hours summary use) plus "one_employee" (the six lines, the fee) and the one-employee totals."""
    from .boss_ticket_utils import _money, build_boss_ticket_data, gst_totals

    entries = list(entries)
    data = build_boss_ticket_data(entries, project, task, prepared_by=prepared_by)
    entry = entries[0]
    split = split_entries(entries, context=entries)[entry.id]
    lines = ticket_lines(entry, split, values)
    subtotal = sum((line["amount"] for line in lines.values()), ZERO)
    fee_info = values.get("admin_fee")
    fee = ZERO
    fee_label = ""
    if fee_info:
        fee = (subtotal * Decimal(fee_info["percent"]) / 100).quantize(CENT)
        fee_label = f"{fee_info['name']} {fee_info['percent']}%"
    day = ticket_day or (entry.start_time.date() if entry.start_time else None)
    # The first line: what the person worked as (Bill as), else the task, with the day.
    title = (values.get("bill_as") or {}).get("name") or (task.name if task else "")
    work_line = f"{title}: {day:%B} {day.day}, {day.year}" if day else title

    rows = []
    for key in ROW_KEYS:
        line = lines[key]
        rows.append({
            "key": key,
            "title": ROW_TITLES[key],
            "hours": _hours_text(line["hours"]),
            # One rate prints as "$52.00"; two (regular and travel at different rates) as "RT $52.00" / "TT $44.00".
            "rates": ([_money(line["rates"][0][1])] if len(line["rates"]) == 1
                      else [f"{label} {_money(rate)}" for label, rate in line["rates"]]),
            "amount": _money(line["amount"]) if line["amount"] else "",
        })
    person = entry.user.get_full_name() or entry.user.email
    data.update({
        "employee": person,
        "attention": (project.pm_info or {}).get("name", ""),
        "client_address": client_address_lines(project.client) if project.client else [],
        "pp": "",
        "one_employee": {
            "work_line": work_line,
            "rows": rows,
            "subtotal_before_fee": _money(subtotal),
            "fee_label": fee_label,
            "fee_percent": fee_info["percent"] if fee_info else "",
            "fee": _money(fee) if fee_info else "",
        },
        "labour_total": _money(subtotal),
        "equipment_total": "",
        "subtotal": _money(subtotal + fee),
        **gst_totals(subtotal + fee, project),
    })
    if not project.billable:
        for row in rows:
            row["rates"] = []
            row["amount"] = ""
        data["one_employee"].update(subtotal_before_fee="", fee="")
        data.update(labour_total="", subtotal="", gst_rate="", gst="", total="")
    return data
