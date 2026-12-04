from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from core.utils.pay_rules import entry_day, entry_rates, split_entries
from workspaces.models import WorkspaceMember


def approval_decision(request_user, workspace_id, employee_id, employee_manager_id, approver_member):
    """The rule behind can_approve, from already-loaded facts (list pages answer it for many rows at once).

     - Superusers may approve anyone.
     - Otherwise the approver must be an active member of the workspace, and either have "Approve / reject time"
       (approvals.approve) there, or be that employee's assigned approver.
     - Nobody approves their own time, except administrators (full access).
    """
    from user_permissions.access import has_perm

    if request_user.is_superuser:
        return True
    if approver_member is None or not approver_member.is_active:
        return False
    if employee_id == request_user.id:
        return has_perm(request_user, workspace_id, "team.manage_permissions")
    return has_perm(request_user, workspace_id, "approvals.approve") or employee_manager_id == request_user.id


def can_approve(request_user, target_user, workspace):
    """May `request_user` approve / reject `target_user`'s time in `workspace`? (see approval_decision)"""
    if request_user.is_superuser:
        return True
    workspace_id = getattr(workspace, "pk", workspace)
    approver = WorkspaceMember.objects.filter(user=request_user, workspace_id=workspace_id).first()
    employee = WorkspaceMember.objects.filter(user=target_user, workspace_id=workspace_id).first()
    if not approver or not employee:
        return False
    return approval_decision(request_user, workspace_id, employee.user_id, employee.manager_id, approver)


def get_week_bounds(date):
    """Return start (Sunday) and end (Saturday) of the week for given date."""
    # weekday(): Monday=0 ... Sunday=6
    days_since_sunday = (date.weekday() + 1) % 7
    start_of_week = date - timedelta(days=days_since_sunday)
    end_of_week = start_of_week + timedelta(days=6)
    return start_of_week, end_of_week


def _new_breakdown_bucket():
    return {
        "total":   Decimal("0.00"),
        "rt":      Decimal("0.00"),
        "ot":      Decimal("0.00"),
        "dt":      Decimal("0.00"),
        "rt_cost": Decimal("0.00"),
        "ot_cost": Decimal("0.00"),
        "dt_cost": Decimal("0.00"),
        "cost":    Decimal("0.00"),
    }


def calculate_rt_ot_and_cost(approval_items, workspace=None, splits=None, billed=None):
    """
    Regular / overtime / double-time hours and labour cost for a set of TimeEntryApprovalItem, by the pay rules
    in core.utils.pay_rules (first 8 h of a day regular, the rest overtime at 1.5x; on a stat holiday the first
    8 h overtime and the rest double time at 2x). Hours count each person's whole day, entries outside this set
    included. Labour cost is what the time bills: the entry's hourly rate with the premiums of its own field
    ticket (each ticket priced on its own rows, as stored); non-billable time costs nothing here.

    `workspace` is accepted for older callers and no longer changes anything. `splits` / `billed` are the
    split_entries() results (plain and per_ticket=True) when the caller already worked them out for many
    approvals at once; they may cover more entries than these items.
    Returns totals plus a per-(date, project_name) breakdown dict.
    """
    items = list(approval_items)
    if splits is None:
        splits = split_entries([item.time_entry for item in items])
    if billed is None:
        billed = split_entries([item.time_entry for item in items], per_ticket=True)
    breakdown = defaultdict(_new_breakdown_bucket)
    totals = defaultdict(Decimal)

    for item in items:
        entry = item.time_entry
        split = splits[entry.id]
        bill = billed[entry.id]
        # RT / OT / DT rates: typed on the ticket line, else the job-title rate with the premiums.
        rates = entry_rates(entry) if entry.is_billable_to_client else None
        rt_rate, ot_rate, dt_rate = rates or (Decimal("0"), Decimal("0"), Decimal("0"))
        costs = {
            "rt_cost": rt_rate * bill.rt,
            "ot_cost": ot_rate * bill.ot,
            "dt_cost": dt_rate * bill.dt,
        }
        bucket = breakdown[(entry_day(entry), entry.project.name if entry.project else None)]
        bucket["total"] += split.total
        for key in ("rt", "ot", "dt"):
            bucket[key] += getattr(split, key)
            totals[key] += getattr(split, key)
        for key, value in costs.items():
            bucket[key] += value
            bucket["cost"] += value
            totals[key] += value

    def number(key):
        return round(float(totals[key]), 2)

    return {
        "rt_hours":    number("rt"),
        "ot_hours":    number("ot"),
        "dt_hours":    number("dt"),
        "total_hours": round(float(totals["rt"] + totals["ot"] + totals["dt"]), 2),
        "rt_cost":     number("rt_cost"),
        "ot_cost":     number("ot_cost"),
        "dt_cost":     number("dt_cost"),
        "total_cost":  round(float(totals["rt_cost"] + totals["ot_cost"] + totals["dt_cost"]), 2),
        "breakdown":   dict(breakdown),
    }
