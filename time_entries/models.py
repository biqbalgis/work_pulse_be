from django.db import models
from core.models import SoftDeleteModel
from workspaces.models import Workspace
from projects.models import Project, JobTitle
from tasks.models import Task
from users.models import User
import uuid

class TimeEntry(SoftDeleteModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE)
    project = models.ForeignKey(Project, on_delete=models.SET_NULL, null=True, blank=True)
    task = models.ForeignKey(Task, on_delete=models.SET_NULL, null=True, blank=True)
    job_title = models.ForeignKey(JobTitle, on_delete=models.CASCADE, null=True)  # NEW
    description = models.TextField(blank=True)
    start_time = models.DateTimeField()
    end_time = models.DateTimeField(null=True, blank=True)
    duration = models.IntegerField(default=0)
    # Regular / overtime hours typed on a field ticket (they add up to the duration). When set they are this entry's
    # split everywhere (ticket, approvals, payroll, reports) instead of the automatic 8-hour rule
    # (core.utils.pay_rules.split_day). Blank on timesheet time: the rule splits it.
    rt_hours = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    ot_hours = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    # Regular / overtime hourly rates typed on a field ticket line. When set, the labour amount is
    # RT hours x RT rate + OT hours x OT rate (core.utils.pay_rules.entry_rates); otherwise the job-title rate
    # (hourly_rate) with the 1.5x / 2x premiums.
    rt_rate = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    ot_rate = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # Travel time typed on a field ticket and its hourly rate. Kept apart from RT / OT: it isn't part of the
    # duration (worked hours), never counts toward the day's first 8 hours or overtime, and bills at its own rate
    # (the amount is in `cost`). A travel-only day is an entry with no duration and TT hours.
    tt_hours = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    tt_rate = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    hourly_rate = models.DecimalField(max_digits=8, decimal_places=2, null=True)  # NEW
    cost = models.DecimalField(max_digits=12, decimal_places=2, default=0)  # NEW
    billable = models.BooleanField(default=False)
    meals = models.BooleanField(default=False)
    hotels = models.BooleanField(default=False)
    is_locked = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='created_timeentry')

    class Meta:
        indexes = [
            # Every report/dashboard query filters by workspace + a start_time
            # range; without this it's a full table scan once TimeEntry grows.
            models.Index(fields=['workspace', 'start_time'], name='timeentry_workspace_start_idx'),
            models.Index(fields=['user', 'start_time'], name='timeentry_user_start_idx'),
        ]

    def save(self, *args, **kwargs):
        # Time on a non-billable project is never billable to the client.
        if self.project_id and self.billable and not self.project.billable:
            self.billable = False
        super().save(*args, **kwargs)

    def field_ticket(self):
        """The (live) field ticket this time is on, or None."""
        tickets = [lem for lem in self.lem_reports.all() if not lem.is_deleted]
        return tickets[0] if tickets else None

    def timesheet_lock_reason(self):
        """Why this entry can't be changed from the timesheet, or None. Time on a field ticket is changed by an
        admin revising the ticket; once the ticket is invoiced, not at all."""
        ticket = self.field_ticket()
        if ticket is None:
            return None
        if ticket.status == "invoiced":
            return f"This time is on field ticket {ticket.ticket_number}, which is invoiced, so it can't be changed."
        return f"This time is on field ticket {ticket.ticket_number}. To change it, an admin revises the field ticket."

    @property
    def is_billable_to_client(self):
        """Counts toward client costs and invoices: the entry and its project are both billable."""
        return bool(self.billable and (self.project is None or self.project.billable))

    def __str__(self):
        return f"{self.user} - {self.project}"


APPROVED_LOCK_MESSAGE = "This time is approved, so it can't be edited or deleted."


def entry_lock_reason(entry):
    """Why nobody can edit or delete this entry (from the timesheet or the Approvals page), or "": time on a
    field ticket (revise the ticket), approved time (an approver rejects it first to unlock it) and time on an
    archived project."""
    reason = entry.timesheet_lock_reason()
    if reason:
        return reason
    if entry.is_locked:
        return APPROVED_LOCK_MESSAGE
    project = entry.project if entry.project_id else None
    if project is not None and project.archived_at is not None:
        return f"Project {project.name} is archived, so its time can't be changed."
    return ""


def entry_delete_block(entry):
    """Why nobody can delete this entry, or "". Approved time stays (an approver rejects it first); time on a field
    ticket can be deleted while the ticket is waiting or rejected (the person's line comes off the ticket), but not
    once it's invoiced, nor when it's the ticket's only entry (Edit ticket changes or removes the ticket then);
    time on an archived project stays."""
    if entry.is_locked:
        return APPROVED_LOCK_MESSAGE
    ticket = entry.field_ticket()
    if ticket is not None:
        if ticket.status == "invoiced":
            return f"This time is on field ticket {ticket.ticket_number}, which is invoiced, so it can't be changed."
        others = [e for e in ticket.time_entries.all() if not e.is_deleted and e.pk != entry.pk]
        if not others:
            return (f"This is the only entry on field ticket {ticket.ticket_number}. "
                    "Use Edit ticket to change or remove the ticket.")
    project = entry.project if entry.project_id else None
    if project is not None and project.archived_at is not None:
        return f"Project {project.name} is archived, so its time can't be changed."
    return ""
