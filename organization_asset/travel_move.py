"""Move a person's "Travel" lines into their travel time (TT). See the move_travel_to_tt command.

A Travel line on a person's crew card (or on a ticket's Equipment list with that person as operator, when they have
time on that ticket that day) becomes TT hours and a TT rate on their time entry; the line's amount moves into the
entry's cost and the line is soft-deleted (kept for undo). The ticket's total, the hours worked and approvals don't
change: TT isn't part of the worked hours. Travel on the Equipment list without a person stays as ticket travel.

Lines are left alone (and listed) when: the ticket is invoiced, the line has OT / DT hours, its amount isn't
hours x rate, the item isn't charged per hour, or the entry already has TT at another rate (or would pass 24 h).
"""

import json
from collections import Counter, defaultdict
from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.utils.pay_rules import entry_day
from organization_asset.models import AssetUsage, OrganizationAsset
from time_entries.models import TimeEntry

DEFAULT_ITEMS = ("Travel",)
HUNDREDTH = Decimal("0.01")
MAX_TT = Decimal("24")


def _dec(value):
    return None if value is None else Decimal(str(value))


def _s(value):
    return None if value is None else str(value)


def _name_key(name):
    return " ".join((name or "").split()).lower()


def travel_items(item_names=DEFAULT_ITEMS, workspace=None):
    """(items that move, other items with "travel" in the name that don't)."""
    wanted = {_name_key(n) for n in item_names}
    qs = OrganizationAsset.all_objects.filter(name__icontains="travel")
    if workspace:
        qs = qs.filter(workspace_id=workspace)
    moving, others = [], []
    for item in qs.order_by("name"):
        (moving if _name_key(item.name) in wanted else others).append(item)
    return moving, others


def _ticket_of(line):
    """The (live) field ticket a line is on, or None."""
    if line.lem_report_id:
        return line.lem_report if not line.lem_report.is_deleted else None
    if line.time_entry_id:
        return line.time_entry.field_ticket()
    return None


def _line_hours(line):
    if line.has_split:
        return Decimal(line.rt_quantity or 0)
    if line.quantity_used is not None:
        return Decimal(line.quantity_used)
    if line.time_entry_id:
        return (Decimal(line.time_entry.duration) / 60).quantize(HUNDREDTH)
    return Decimal("0")


def _target_entry(line, ticket):
    """The time entry a line's travel goes to: its own entry (crew card), or for an Equipment-list line with an
    operator, that person's entry on the ticket for the line's day. None when there's no such entry."""
    if line.time_entry_id:
        return line.time_entry
    if not line.operator_id or ticket is None:
        return None
    day = line.work_date or ticket.lem_date
    for entry in ticket.time_entries.filter(is_deleted=False, user_id=line.operator_id).order_by("start_time"):
        if day is None or entry_day(entry) == day:
            return entry
    return None


def build_plan(item_names=DEFAULT_ITEMS, workspace=None):
    """What would move and what would stay, as a JSON-ready dict (changes nothing)."""
    moving, others = travel_items(item_names, workspace)
    lines = list(
        AssetUsage.objects.filter(asset__in=moving)
        .select_related("asset", "time_entry__user", "lem_report", "operator")
        .prefetch_related("time_entry__lem_reports")
        .order_by("created_at" if hasattr(AssetUsage, "created_at") else "id")
    )
    moves, stays = [], []
    planned = defaultdict(lambda: {"hours": Decimal("0"), "rate": None})  # per entry, as lines are planned
    for line in lines:
        ticket = _ticket_of(line)
        number = ticket.ticket_number if ticket else ""
        person = line.time_entry.user if line.time_entry_id else line.operator
        hours = _line_hours(line)
        rate = line.rate_for("rt") if line.asset.charge_type == "hourly" else _dec(line.rt_rate or line.asset.quantity_rate)
        info = {
            "line_id": str(line.id), "item": line.asset.name, "ticket": number,
            "ticket_id": ticket.id if ticket else None,
            "person": (person.get_full_name() or person.email) if person else "",
            "where": "crew card" if line.time_entry_id else "Equipment list",
            "hours": str(hours), "rate": _s(rate), "amount": str(line.cost),
        }

        def stay(reason):
            stays.append({**info, "reason": reason})

        if ticket is None:
            stay("not on a field ticket")
            continue
        if ticket.status == "invoiced":
            stay("ticket is invoiced")
            continue
        if not line.time_entry_id and not line.operator_id:
            stay("ticket travel (no person)")
            continue
        if line.asset.charge_type != "hourly":
            stay("item isn't charged per hour")
            continue
        if Decimal(line.ot_quantity or 0) or Decimal(line.dt_quantity or 0):
            stay("has OT / DT hours")
            continue
        if hours <= 0:
            stay("no hours")
            continue
        if (hours * rate).quantize(HUNDREDTH) != Decimal(line.cost):
            stay(f"amount {line.cost} isn't hours x rate ({(hours * rate).quantize(HUNDREDTH)})")
            continue
        entry = _target_entry(line, ticket)
        if entry is None:
            stay("operator has no time on this ticket that day")
            continue
        state = planned[entry.id]
        if state["rate"] is None:
            state["hours"] = Decimal(entry.tt_hours or 0)
            state["rate"] = Decimal(entry.tt_rate) if entry.tt_hours else None
        if state["rate"] is not None and state["rate"] != rate:
            stay(f"entry already has TT at {state['rate']}")
            continue
        if state["hours"] + hours > MAX_TT:
            stay("TT would pass 24 hours")
            continue
        state["hours"] += hours
        state["rate"] = rate
        moves.append({**info, "entry_id": str(entry.id), "entry_person": entry.user.get_full_name() or entry.user.email})

    # JSON-safe ticket ids
    for row in moves + stays:
        row["ticket_id"] = str(row["ticket_id"]) if row["ticket_id"] else None
    return {
        "generated_at": timezone.now().isoformat(),
        "workspace": str(workspace) if workspace else "all",
        "items": [{"id": str(i.id), "name": i.name, "active": i.is_active and not i.is_deleted} for i in moving],
        "other_travel_items": [{"id": str(i.id), "name": i.name} for i in others],
        "moves": moves,
        "stays": stays,
        "summary": {
            "lines": len(lines), "moving": len(moves), "staying": len(stays),
            "people": len({m["entry_person"] for m in moves}),
            "tickets": len({m["ticket_id"] for m in moves}),
            "amount_moving": str(sum((Decimal(m["amount"]) for m in moves), Decimal("0"))),
        },
    }


def report_text(plan):
    s = plan["summary"]
    out = [
        f"Travel -> TT dry run - {plan['generated_at']} - workspace: {plan['workspace']}",
        "",
        "Items moved: " + (", ".join(
            f"{name} ({count} copies)" if count > 1 else name
            for name, count in sorted(Counter(i["name"] for i in plan["items"]).items())) or "(none found)"),
        "Other items with \"travel\" in the name (NOT touched; add with --item to include): "
        + (", ".join(i["name"] for i in plan["other_travel_items"]) or "none"),
        "",
        f"Travel lines: {s['lines']}. Moving into TT: {s['moving']} ({s['people']} people, {s['tickets']} tickets, "
        f"${Decimal(s['amount_moving']):,.2f}). Staying: {s['staying']}.",
        "Ticket totals, hours worked and approvals don't change.",
        "",
        "== Moving into TT",
    ]
    for m in sorted(plan["moves"], key=lambda r: (r["ticket"], r["person"])):
        out.append(f"   {m['ticket']:<22} {m['entry_person']:<26} {m['hours']:>6} h x {m['rate']:>8} = {m['amount']:>9}"
                   f"   ({m['where']})")
    out += ["", "== Staying as they are"]
    for st in sorted(plan["stays"], key=lambda r: (r["reason"], r["ticket"])):
        out.append(f"   {st['ticket'] or '-':<22} {st['person'] or '-':<26} {st['hours']:>6} h  {st['amount']:>9}   "
                   f"{st['where']}: {st['reason']}")
    out.append("")
    return "\n".join(out)


def plan_shape(plan):
    """What the move would do, without timestamps: to make sure the data hasn't changed since the review."""
    return sorted((m["line_id"], m["entry_id"], m["hours"], m["rate"], m["amount"]) for m in plan["moves"])


def _ticket_totals(ticket_ids):
    """Per ticket: its people's entry costs + its live lines (crew cards and Equipment list)."""
    from reports.models import LEMReport

    totals = {}
    for ticket in LEMReport.all_objects.filter(id__in=ticket_ids):
        entry_ids = list(ticket.time_entries.filter(is_deleted=False).values_list("id", flat=True))
        entries = TimeEntry.objects.filter(id__in=entry_ids).aggregate(t=Sum("cost"))["t"] or Decimal("0")
        lines = AssetUsage.objects.filter(Q(time_entry_id__in=entry_ids) | Q(lem_report=ticket)).aggregate(
            t=Sum("cost"))["t"] or Decimal("0")
        totals[str(ticket.id)] = str(Decimal(entries) + Decimal(lines))
    return totals


def _approval_hours(entry_ids):
    from approvals.models import TimeEntryApproval

    approvals = TimeEntryApproval.objects.filter(items__time_entry_id__in=entry_ids).distinct()
    return {str(a.pk): str(a.total_hours) for a in approvals}


def apply_plan(plan, backup_path):
    """Move the reviewed lines: backup -> TT onto entries -> soft-delete lines -> checks. All or nothing."""
    with transaction.atomic():
        line_ids = [m["line_id"] for m in plan["moves"]]
        if len(set(line_ids)) != len(line_ids):
            raise RuntimeError("A line appears twice in the report.")
        lines = {str(l.id): l for l in AssetUsage.all_objects.select_for_update().filter(id__in=line_ids)}
        entry_ids = {m["entry_id"] for m in plan["moves"]}
        entries = {str(e.id): e for e in TimeEntry.all_objects.select_for_update().filter(id__in=entry_ids)}
        if len(lines) != len(line_ids) or len(entries) != len(entry_ids) \
                or any(l.is_deleted for l in lines.values()):
            raise RuntimeError("Lines or entries in the report changed or were removed since; run the dry run again.")

        ticket_ids = {m["ticket_id"] for m in plan["moves"]}
        before_totals = _ticket_totals(ticket_ids)
        before_hours = _approval_hours(entry_ids)
        backup = {
            "created_at": timezone.now().isoformat(),
            "plan_generated_at": plan["generated_at"],
            "entries": [{"id": k, "tt_hours": _s(e.tt_hours), "tt_rate": _s(e.tt_rate), "cost": str(e.cost)}
                        for k, e in entries.items()],
            "lines": [{"id": k, "is_deleted": l.is_deleted, "deleted_at": l.deleted_at.isoformat() if l.deleted_at else None}
                      for k, l in lines.items()],
        }
        with open(backup_path, "w", encoding="utf-8") as fh:
            json.dump(backup, fh, indent=1)

        now = timezone.now()
        for m in plan["moves"]:
            entry = entries[m["entry_id"]]
            entry.tt_hours = Decimal(entry.tt_hours or 0) + Decimal(m["hours"])
            entry.tt_rate = Decimal(m["rate"])
            entry.cost = Decimal(entry.cost) + Decimal(m["amount"])
        # Queryset updates: no signals, so nothing is repriced or re-approved along the way.
        for key, entry in entries.items():
            TimeEntry.all_objects.filter(pk=key).update(tt_hours=entry.tt_hours, tt_rate=entry.tt_rate, cost=entry.cost)
        AssetUsage.all_objects.filter(id__in=line_ids).update(is_deleted=True, deleted_at=now)

        problems = []
        after_totals = _ticket_totals(ticket_ids)
        changed = [k for k, v in before_totals.items() if after_totals.get(k) != v]
        if changed:
            problems.append(f"{len(changed)} ticket total(s) changed")
        if _approval_hours(entry_ids) != before_hours:
            problems.append("approval hours changed")
        over = TimeEntry.all_objects.filter(id__in=entry_ids, tt_hours__gt=MAX_TT).count()
        if over:
            problems.append(f"{over} entr(ies) with more than 24 h of TT")
        if problems:
            raise RuntimeError("Checks failed, nothing was changed: " + "; ".join(problems))
        return {"lines_moved": len(line_ids), "entries": len(entries), "tickets_checked": len(before_totals)}


def undo(backup_path):
    """Put the entries' TT and cost and the lines back exactly as the backup has them."""
    with open(backup_path, encoding="utf-8") as fh:
        backup = json.load(fh)
    with transaction.atomic():
        for snap in backup["entries"]:
            TimeEntry.all_objects.filter(id=snap["id"]).update(
                tt_hours=_dec(snap["tt_hours"]), tt_rate=_dec(snap["tt_rate"]), cost=_dec(snap["cost"]))
        for snap in backup["lines"]:
            AssetUsage.all_objects.filter(id=snap["id"]).update(
                is_deleted=snap["is_deleted"],
                deleted_at=parse_datetime(snap["deleted_at"]) if snap["deleted_at"] else None)
    return len(backup["entries"]), len(backup["lines"])
