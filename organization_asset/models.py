import uuid
from decimal import Decimal
from django.conf import settings
from django.db import models

from time_entries.models import TimeEntry
from workspaces.models import Workspace
from projects.models import Project

from core.models import SoftDeleteModel


class OrganizationAsset(SoftDeleteModel):
    CHARGE_TYPE = (
        ("hourly", "Per Hour"),
        ("quantity", "By Quantity"),
        # A percentage of a ticket's subtotal (e.g. a 25.88% Contractor Administration Fee), kept in quantity_rate.
        # Picked as a one-employee ticket's admin fee; never a line on someone's time.
        ("percentage", "Percentage"),
    )
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE)
    project = models.ForeignKey(
        Project,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assets",
    )
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    charge_type = models.CharField(max_length=20, choices=CHARGE_TYPE)
    # The regular-time (RT) hourly rate. Overtime and double-time hours are charged at their own rates; a blank one
    # charges the regular rate (rate_for).
    hourly_rate = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    overtime_rate = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    double_time_rate = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    quantity_rate = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    total_quantity = models.PositiveIntegerField(default=0, null=True, blank=True)
    # Equipment (dozer, grader, ...) vs a rate such as OPFC (one person field crew). On a field ticket
    # equipment is picked in the Equipment column and prints with equipment; rates are picked in the Rates
    # column and print in the labour section.
    is_equipment = models.BooleanField(default=True)
    # What one hour / unit costs the company: the employee's wages for a crew rate (e.g. OPFC), the running cost
    # for equipment. Rate vs cost is the profitability on the Expert Report. Blank = not known yet.
    cost_rate = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "name"],
                condition=models.Q(is_deleted=False),
                name="unique_active_asset_name_per_project",
            ),
        ]

    def __str__(self):
        return "{} ({})".format(self.name, self.get_charge_type_display())

    def rate_for(self, part):
        """The hourly rate for "rt", "ot" or "dt" hours; a blank OT / DT rate is the regular rate."""
        regular = Decimal(self.hourly_rate or 0)
        if part == "ot" and self.overtime_rate is not None:
            return Decimal(self.overtime_rate)
        if part == "dt" and self.double_time_rate is not None:
            return Decimal(self.double_time_rate)
        return regular


class AssetUsage(SoftDeleteModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # On a person's time entry (their card on a field ticket, or the timesheet) ...
    time_entry = models.ForeignKey(TimeEntry, on_delete=models.CASCADE, related_name="asset_usages", null=True, blank=True)
    # ... or on a field ticket itself (its Equipment list: not anyone's time), with an optional operator.
    lem_report = models.ForeignKey("reports.LEMReport", on_delete=models.CASCADE, null=True, blank=True,
                                   related_name="ticket_equipment")
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name="+")
    asset = models.ForeignKey(OrganizationAsset, on_delete=models.CASCADE)
    quantity_used = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # Hourly items on a field ticket: the regular / overtime / double-time hours typed for this item (they add up to
    # quantity_used), each charged at the item's own rate. Blank: the hours follow the person's split.
    rt_quantity = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    ot_quantity = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    dt_quantity = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # Rates typed on the field ticket line (RT: also the per-unit rate of a quantity item). Blank: the item's own.
    rt_rate = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    ot_rate = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # The person's own labour billed as this rate (e.g. Teddy's hours as "Forman"): the time entry carries no labour
    # amount of its own, so the hours are billed once, under both the person and the rate.
    bills_labour = models.BooleanField(default=False)
    # A line of a multi-day ticket's Equipment list for one day only; blank: the whole ticket.
    work_date = models.DateField(null=True, blank=True)
    cost = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    @property
    def has_split(self):
        return any(v is not None for v in (self.rt_quantity, self.ot_quantity, self.dt_quantity))

    def rate_for(self, part):
        """This line's rate for "rt" / "ot" / "dt" hours: typed on the ticket, else the item's."""
        typed = getattr(self, f"{part}_rate", None)
        return Decimal(typed) if typed is not None else self.asset.rate_for(part)

    def split_amount(self):
        """RT x RT rate + OT x OT rate + DT x DT rate, for an hourly usage with typed RT/OT/DT hours."""
        return sum((Decimal(getattr(self, f"{part}_quantity") or 0) * self.rate_for(part)
                    for part in ("rt", "ot", "dt")), Decimal("0"))

    def calculate_cost(self, duration_hours):
        if self.asset.charge_type == "hourly" and self.has_split:
            return self.split_amount()
        if self.asset.charge_type == "hourly":
            usage_hours = self.quantity_used if self.quantity_used is not None else Decimal(duration_hours)
            return Decimal(self.asset.hourly_rate) * Decimal(usage_hours)
        unit_rate = self.rt_rate if self.rt_rate is not None else self.asset.quantity_rate
        return Decimal(self.quantity_used or 0) * Decimal(unit_rate or 0)
