"""Merge rate / equipment items that share a name, now that rates belong to the workspace instead of a project.

Plan (see plans/2026-12-08_field-ticket-changes-plan.md, change 3):
- Items are grouped by workspace + name (case and spaces ignored) + charge type + equipment/rate.
- Same name with a different charge type stays a separate item: the quantity one is renamed "<name> (Qty)" (and a rate
  that shares an equipment item's name "<name> (Rate)"), so every name is unique in the workspace afterwards.
- One copy per group is kept: active before inactive, then the one used by the most lines, then the oldest.
- The kept item takes the most-used rate (by lines; ties: the rate most copies have, then the oldest copy's).
- Every line (ticket / timesheet AssetUsage, soft-deleted ones too) is moved to the kept item. A line without a typed
  rate first gets its old item's rate written on it, so no amount changes. Copies are soft-deleted, never deleted
  (a hard delete cascades to their lines).
- build_plan() only reads. apply_plan() writes, in one transaction, after saving a JSON backup that undo() can restore.
"""
import json
import re
from collections import Counter, defaultdict
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import AssetUsage, OrganizationAsset

RATE_FIELDS = ("hourly_rate", "overtime_rate", "double_time_rate", "quantity_rate", "cost_rate")
# Rates in one group this far apart probably mean different units (e.g. Fuel $2 a litre vs $619.50 a load).
UNIT_SPREAD = Decimal("5")


def name_key(name):
    return re.sub(r"\s+", " ", (name or "").strip()).casefold()


def _dec(value):
    return None if value is None else Decimal(value)


def _money(value):
    return "" if value is None else f"${Decimal(value):,.2f}"


def _pick(line_votes, copies, field):
    """The most-used value of `field`: by lines (line_votes: Counter value -> lines), then by copies, then oldest."""
    line_votes = Counter({k: v for k, v in line_votes.items() if k is not None})
    copy_votes = Counter(_dec(getattr(c, field)) for c in copies if getattr(c, field) is not None)
    if not line_votes and not copy_votes:
        return None
    candidates = line_votes or copy_votes
    best = max(candidates.values())
    tied = [value for value, n in candidates.items() if n == best]
    if len(tied) > 1:
        best_copies = max(copy_votes.get(value, 0) for value in tied)
        tied = [value for value in tied if copy_votes.get(value, 0) == best_copies]
    if len(tied) > 1:
        for copy in sorted(copies, key=lambda c: c.created_at):  # the oldest copy's value
            value = _dec(getattr(copy, field))
            if value in tied:
                return value
    return tied[0]


def build_plan(workspace_id=None):
    """Read-only: what a merge would do, as a dict (also the dry-run report)."""
    items = OrganizationAsset.objects.select_related("project", "workspace").order_by("created_at")
    if workspace_id:
        items = items.filter(workspace_id=workspace_id)
    items = list(items)
    by_id = {item.id: item for item in items}

    lines = list(AssetUsage.all_objects.filter(asset_id__in=by_id).select_related("lem_report", "time_entry"))
    lines_by_item = defaultdict(list)
    for line in lines:
        lines_by_item[line.asset_id].append(line)
    ticket_ids = _tickets_by_line(lines)

    # name -> {(charge_type, is_equipment): [items]}
    names = defaultdict(lambda: defaultdict(list))
    for item in items:
        names[(item.workspace_id, name_key(item.name))][(item.charge_type, item.is_equipment)].append(item)

    groups, renames = [], []
    for (ws_id, _), kinds in names.items():
        live_lines = {kind: sum(len([l for l in lines_by_item[c.id] if not l.is_deleted]) for c in copies)
                      for kind, copies in kinds.items()}
        # Per hour keeps the plain name (the quantity one becomes "(Qty)"); then equipment over rate; then lines.
        main_kind = max(kinds, key=lambda kind: (kind[0] == "hourly", kind[1], live_lines[kind]))
        main_equipment = main_kind[1]
        for kind, copies in kinds.items():
            group = _plan_group(copies, lines_by_item, ticket_ids)
            if kind != main_kind:
                charge, is_equipment = kind
                suffix = []
                if charge != main_kind[0]:
                    suffix.append("Qty" if charge == "quantity" else "Hourly")
                if is_equipment != main_equipment:
                    suffix.append("Equipment" if is_equipment else "Rate")
                group["new_name"] = f"{group['name']} ({', '.join(suffix)})"
                renames.append(group)
            if len(copies) > 1 or group.get("new_name"):
                groups.append(group)

    _avoid_name_clashes(items, groups)
    groups.sort(key=lambda g: (g["workspace"], name_key(g["name"]), g.get("new_name") or ""))
    merged = [g for g in groups if len(g["copies"]) > 1]
    return {
        "generated_at": timezone.now().isoformat(),
        "workspace": str(workspace_id) if workspace_id else "all",
        "summary": {
            "items": len(items),
            "items_with_project": sum(1 for i in items if i.project_id),
            "names_merged": len(merged),
            "copies_removed": sum(len(g["copies"]) - 1 for g in merged),
            "renamed": len(renames),
            "lines_moved": sum(g["lines_moved"] for g in merged),
            "tickets_touched": len({t for g in merged for t in g["tickets_touched"]}),
            "invoiced_tickets_touched": len({t for g in merged for t in g["invoiced_tickets_touched"]}),
            "lines_getting_rates": sum(g["lines_getting_rates"] for g in merged),
            "flagged": sum(1 for g in groups if g["flags"]),
        },
        "groups": groups,
    }


def _tickets_by_line(lines):
    """line id -> [(ticket id, invoiced?)] for the field tickets each line is on."""
    from reports.models import LEMReport

    entry_ids = {l.time_entry_id for l in lines if l.time_entry_id}
    by_entry = defaultdict(list)
    for lem in LEMReport.objects.filter(time_entries__in=entry_ids).prefetch_related("time_entries").distinct():
        for entry in lem.time_entries.all():
            if entry.id in entry_ids:
                by_entry[entry.id].append(lem)
    out = {}
    for line in lines:
        lems = [line.lem_report] if line.lem_report_id else by_entry.get(line.time_entry_id, [])
        out[line.id] = [(lem.lem_number, bool(lem.invoiced_on or lem.invoice_number)) for lem in lems if lem]
    return out


def _plan_group(copies, lines_by_item, ticket_ids):
    keep = max(copies, key=lambda c: (c.is_active, len([l for l in lines_by_item[c.id] if not l.is_deleted]),
                                      -c.created_at.timestamp()))
    charge = keep.charge_type
    rt_votes, ot_votes = Counter(), Counter()
    for copy in copies:
        for line in lines_by_item[copy.id]:
            if line.is_deleted:
                continue
            own = copy.hourly_rate if charge == "hourly" else copy.quantity_rate
            rt_votes[_dec(line.rt_rate if line.rt_rate is not None else own)] += 1
            if line.ot_rate is not None:
                ot_votes[_dec(line.ot_rate)] += 1
    # Copies vote for cost / DT by how many lines they carry.
    weighted = Counter()
    for copy in copies:
        weighted[copy.id] = len([l for l in lines_by_item[copy.id] if not l.is_deleted])

    def by_weight(field):
        votes = Counter()
        for copy in copies:
            if getattr(copy, field) is not None and weighted[copy.id]:
                votes[_dec(getattr(copy, field))] += weighted[copy.id]
        return votes

    rates = {
        "hourly_rate": _pick(rt_votes, copies, "hourly_rate") if charge == "hourly" else None,
        "quantity_rate": _pick(rt_votes, copies, "quantity_rate") if charge == "quantity" else None,
        "overtime_rate": _pick(ot_votes or by_weight("overtime_rate"), copies, "overtime_rate") if charge == "hourly" else None,
        "double_time_rate": _pick(by_weight("double_time_rate"), copies, "double_time_rate") if charge == "hourly" else None,
        "cost_rate": _pick(by_weight("cost_rate"), copies, "cost_rate"),
    }

    moved = [l for c in copies if c.id != keep.id for l in lines_by_item[c.id]]
    getting_rates = [l for l in moved if _missing_rates(l, charge)]
    tickets = {t for l in moved for t, _ in ticket_ids.get(l.id, [])}
    invoiced = {t for l in moved for t, inv in ticket_ids.get(l.id, []) if inv}

    flags = []
    seen_rates = [_dec(c.hourly_rate if charge == "hourly" else c.quantity_rate) for c in copies]
    seen_rates = [r for r in seen_rates if r]
    if len(seen_rates) > 1 and max(seen_rates) >= min(seen_rates) * UNIT_SPREAD:
        flags.append(f"Rates {_money(min(seen_rates))}–{_money(max(seen_rates))} may be different units")
    if invoiced:
        flags.append(f"{len(invoiced)} invoiced ticket(s) have lines that move")
    if any(not c.is_active for c in copies) and any(c.is_active for c in copies):
        flags.append("Mix of active and inactive copies (the kept item stays active)")
    # Hourly lines without an RT/OT split are worked out from the item's own rate if they're edited again.
    if charge == "hourly":
        kept_rate = rates["hourly_rate"]
        by_copy = {c.id: _dec(c.hourly_rate) for c in copies}
        plain = [l for c in copies for l in lines_by_item[c.id]
                 if not l.is_deleted and not l.has_split and by_copy[c.id] != kept_rate]
        if plain:
            flags.append(f"{len(plain)} hourly line(s) without an RT/OT split: amount kept now, but if re-saved it "
                         f"is worked out at the kept rate")
    dt_lines = [l for l in moved if not l.is_deleted and l.dt_quantity]
    if dt_lines and any(_dec(c.double_time_rate) != rates["double_time_rate"] for c in copies if c.id != keep.id):
        flags.append(f"{len(dt_lines)} line(s) with DT hours: DT has no typed rate on the line")

    # The spelling most copies use ("Travel" over "travel "); ties: the kept copy's.
    spellings = Counter(re.sub(r"\s+", " ", c.name.strip()) for c in copies)
    top = max(spellings.values())
    own = re.sub(r"\s+", " ", keep.name.strip())
    name = own if spellings[own] == top else next(n for n, k in spellings.items() if k == top)
    return {
        "workspace": keep.workspace.name,
        "name": name,
        "old_name": keep.name,
        "charge_type": charge,
        "is_equipment": keep.is_equipment,
        "keep_id": str(keep.id),
        "keep_project": keep.project.name if keep.project else "",
        "rates": {k: (str(v) if v is not None else None) for k, v in rates.items()},
        "copies": [{
            "id": str(c.id),
            "project": c.project.name if c.project else "",
            "active": c.is_active,
            "lines": weighted[c.id],
            **{k: (str(getattr(c, k)) if getattr(c, k) is not None else None) for k in RATE_FIELDS},
        } for c in sorted(copies, key=lambda c: (c.id != keep.id, -weighted[c.id], c.created_at))],
        "lines_moved": len(moved),
        "lines_getting_rates": len(getting_rates),
        "tickets_touched": sorted(tickets),
        "invoiced_tickets_touched": sorted(invoiced),
        "flags": flags,
    }


def _missing_rates(line, charge):
    if line.rt_rate is None:
        return True
    if charge == "hourly" and line.ot_quantity and line.ot_rate is None:
        return True
    return False


def _avoid_name_clashes(items, groups):
    """A new "(Qty)" name must not be taken already: add a number if it is."""
    taken = {name_key(i.name) for i in items}
    for group in groups:
        new = group.get("new_name")
        if not new:
            continue
        base, n = new, 2
        while name_key(new) in taken:
            new = f"{base} {n}"
            n += 1
        taken.add(name_key(new))
        group["new_name"] = new


def report_text(plan):
    """The dry run as plain text, for review."""
    s = plan["summary"]
    out = [
        f"Rates merge dry run - {plan['generated_at']} - workspace: {plan['workspace']}",
        "",
        f"Items: {s['items']} ({s['items_with_project']} tied to a project; all become workspace-wide)",
        f"Names merged: {s['names_merged']}, copies removed (soft-deleted): {s['copies_removed']}",
        f"Renamed (different charge type / kind): {s['renamed']}",
        f"Lines moved: {s['lines_moved']} on {s['tickets_touched']} ticket(s); invoiced tickets touched: "
        f"{s['invoiced_tickets_touched']}",
        f"Lines that get their old rate typed on first: {s['lines_getting_rates']}",
        f"Names flagged for review: {s['flagged']}",
        "",
    ]
    for g in plan["groups"]:
        title = g["name"] + (f"  ->  renamed \"{g['new_name']}\"" if g.get("new_name") else "")
        kind = ("equipment" if g["is_equipment"] else "rate") + ", " + ("per hour" if g["charge_type"] == "hourly" else "by quantity")
        out.append(f"== {title}  [{kind}]")
        r = g["rates"]
        main = r["hourly_rate"] if g["charge_type"] == "hourly" else r["quantity_rate"]
        extra = []
        if r.get("overtime_rate"):
            extra.append(f"OT {_money(r['overtime_rate'])}")
        if r.get("double_time_rate"):
            extra.append(f"DT {_money(r['double_time_rate'])}")
        if r.get("cost_rate"):
            extra.append(f"cost {_money(r['cost_rate'])}")
        out.append(f"   Keep: {_money(main)}" + (f" ({', '.join(extra)})" if extra else "")
                   + f" - copy from {g['keep_project'] or 'no project'}")
        for i, c in enumerate(g["copies"]):
            rate = c["hourly_rate"] if g["charge_type"] == "hourly" else c["quantity_rate"]
            mark = "keep" if i == 0 else "drop"
            out.append(f"   [{mark}] {c['project'] or '(no project)'}: {_money(rate)}"
                       + ("" if c["active"] else " (inactive)") + f" - {c['lines']} line(s)")
        if len(g["copies"]) > 1:
            out.append(f"   Moves {g['lines_moved']} line(s) on {len(g['tickets_touched'])} ticket(s)")
        for flag in g["flags"]:
            out.append(f"   ! {flag}")
        out.append("")
    return "\n".join(out)


def _item_snapshot(item):
    return {
        "id": str(item.id), "name": item.name, "project_id": str(item.project_id) if item.project_id else None,
        "is_active": item.is_active, "is_deleted": item.is_deleted,
        "deleted_at": item.deleted_at.isoformat() if item.deleted_at else None,
        **{k: (str(getattr(item, k)) if getattr(item, k) is not None else None) for k in RATE_FIELDS},
    }


def apply_plan(plan, backup_path):
    """Run the merge: backup -> rates onto lines -> move lines -> update kept items -> soft-delete copies -> clear
    projects. All or nothing. Returns the checks run afterwards."""
    with transaction.atomic():
        ws_filter = {} if plan["workspace"] == "all" else {"workspace_id": plan["workspace"]}
        all_items = list(OrganizationAsset.all_objects.select_for_update().filter(is_deleted=False, **ws_filter))
        by_id = {str(i.id): i for i in all_items}
        touched_ids = {c["id"] for g in plan["groups"] for c in g["copies"]}
        missing = touched_ids - set(by_id)
        if missing:
            raise RuntimeError(f"{len(missing)} item(s) in the report changed or were removed since; run the dry run again.")

        lines = list(AssetUsage.all_objects.select_for_update().filter(asset_id__in=[i.id for i in all_items]))
        before_cost = {str(l.id): str(l.cost) for l in lines}
        backup = {
            "created_at": timezone.now().isoformat(),
            "plan_generated_at": plan["generated_at"],
            "items": [_item_snapshot(i) for i in all_items],
            "lines": [{"id": str(l.id), "asset_id": str(l.asset_id), "rt_rate": _s(l.rt_rate), "ot_rate": _s(l.ot_rate),
                       "cost": str(l.cost)} for l in lines],
        }
        with open(backup_path, "w", encoding="utf-8") as fh:
            json.dump(backup, fh, indent=1)

        lines_by_item = defaultdict(list)
        for line in lines:
            lines_by_item[str(line.asset_id)].append(line)

        moved = 0
        for g in plan["groups"]:
            keep = by_id[g["keep_id"]]
            for copy_info in g["copies"][1:]:
                copy = by_id[copy_info["id"]]
                for line in lines_by_item[copy_info["id"]]:
                    _type_old_rates(line, copy)
                    line.asset_id = keep.id
                    line.save(update_fields=["asset", "rt_rate", "ot_rate"])
                    moved += 1
                copy.delete()  # soft delete
            # Lines staying on the kept item keep their amounts too when its rate changes.
            for line in lines_by_item[g["keep_id"]]:
                if _type_old_rates(line, keep):
                    line.save(update_fields=["rt_rate", "ot_rate"])
            for field, value in g["rates"].items():
                setattr(keep, field, _dec(value))
            keep.name = g.get("new_name") or g["name"]
            keep.is_active = keep.is_active or any(c["active"] for c in g["copies"])
            keep.save()

        OrganizationAsset.objects.filter(**ws_filter).exclude(project=None).update(project=None)
        checks = _check(lines, before_cost, ws_filter)
        if checks["problems"]:
            raise RuntimeError("Checks failed, nothing was changed: " + "; ".join(checks["problems"]))
        checks["lines_moved"] = moved
        return checks


def _s(value):
    return None if value is None else str(value)


def _type_old_rates(line, item):
    """Write the item's current rate onto a line that has none, so its amount stays the same. True if changed."""
    changed = False
    if line.rt_rate is None:
        line.rt_rate = item.hourly_rate if item.charge_type == "hourly" else item.quantity_rate
        changed = line.rt_rate is not None
    if item.charge_type == "hourly" and line.ot_quantity and line.ot_rate is None:
        line.ot_rate = item.rate_for("ot")
        changed = True
    return changed


def _check(lines, before_cost, ws_filter):
    problems = []
    after = {str(l.id): str(l.cost) for l in AssetUsage.all_objects.filter(id__in=[l.id for l in lines])}
    changed = [k for k, v in before_cost.items() if after.get(k) != v]
    if changed:
        problems.append(f"{len(changed)} line amount(s) changed")
    orphan = AssetUsage.objects.filter(asset__is_deleted=True, asset__in=OrganizationAsset.all_objects.filter(**ws_filter)).count()
    if orphan:
        problems.append(f"{orphan} live line(s) still on a removed item")
    names = Counter((i.workspace_id, name_key(i.name)) for i in OrganizationAsset.objects.filter(**ws_filter))
    dupes = [n for n, count in names.items() if count > 1]
    if dupes:
        problems.append(f"{len(dupes)} name(s) still repeated")
    return {"problems": problems, "lines_checked": len(lines)}


def undo(backup_path):
    """Put items and lines back exactly as the backup has them."""
    with open(backup_path, encoding="utf-8") as fh:
        backup = json.load(fh)
    with transaction.atomic():
        for snap in backup["items"]:
            OrganizationAsset.all_objects.filter(id=snap["id"]).update(
                name=snap["name"], project_id=snap["project_id"], is_active=snap["is_active"],
                is_deleted=snap["is_deleted"], deleted_at=parse_datetime(snap["deleted_at"]) if snap["deleted_at"] else None,
                **{k: _dec(snap[k]) for k in RATE_FIELDS},
            )
        for snap in backup["lines"]:
            AssetUsage.all_objects.filter(id=snap["id"]).update(
                asset_id=snap["asset_id"], rt_rate=_dec(snap["rt_rate"]), ot_rate=_dec(snap["ot_rate"]),
            )
    return len(backup["items"]), len(backup["lines"])
