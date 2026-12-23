"""
Envision GEO — LEM Report API Views
  POST /api/reports/envision/fieldTicket_Lem/           — Field Ticket LEM PDF (whole day)
  POST /api/reports/envision/fieldTicket_Lem/payload/   — Field Ticket LEM PDF (payload entries only)
  POST /api/reports/envision/costing-lem/                — Costing LEM PDF
  GET  /api/reports/envision/lem/search/                 — Search Field Ticket LEM by number
  GET  /api/reports/envision/lem/list/                   — List field tickets (paginated/searchable)
  GET  /api/reports/envision/lem/download/               — Re-download a field ticket's original PDF
  POST /api/reports/envision/lem/void/                   — Void a LEM (soft-delete LEM + its time entries)
  GET  /api/reports/envision/lem/entries/                — A Field Ticket LEM's time entries (to open it for revision)
  POST /api/reports/envision/lem/revise/                 — Revise a Field Ticket LEM (FTF- only, admins): "000012-R01", "-R02"...
  GET  /api/reports/envision/lem/history/                — Every issued revision of a field ticket
"""

import io
import re
import uuid
from collections import OrderedDict
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.db.models.functions import Coalesce, Lower, Trim, TruncDate
from django.utils import timezone
from django.http import FileResponse
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated

from approvals.models import TimeEntryApproval, TimeEntryApprovalItem
from core.utils import request_cache
from core.utils.envision_time import envision_day_bounds_utc, utc_to_envision_local
from organization_asset.models import AssetUsage, OrganizationAsset
from projects.models import Project
from tasks.models import Task
from time_entries.field_ticket_views import (
    create_field_ticket_entry,
    sync_approval_total,
    update_field_ticket_entry,
)
from time_entries.models import TimeEntry
from time_entries.serializers import FieldTicketEntrySerializer
from workspaces.models import WorkspaceMember
from workspaces.permissions import IsWorkspaceUser
from user_permissions.access import workspaces_with
from .models import Invoice, LEMDocument, LEMReport, LEMRevision, LEMStatusEvent, format_display_number, split_year_prefix
from .documents import document_json, save_upload, store_ticket_pdf, validate_upload
from .numbering import NumberTaken, lock_workspace, save_with_next_number, ticket_with_number
from .ticket_dates import in_range, parse_day, range_label, ticket_range
from .ticket_equipment import (
    TicketEquipmentSerializer, check_ticket_equipment, replace_ticket_equipment, ticket_equipment_json,
    ticket_equipment_of,
)
from user_permissions.access import has_perm
from notifications.models import Notification
from notifications.notify import notify_ticket
from core.utils.pay_rules import entry_day, reprice_days
from .boss_ticket_utils import (
    BOSS_TEMPLATES,
    DEFAULT_TEMPLATE,
    boss_data_from_snapshot,
    build_boss_ticket_data,
    render_boss_ticket,
)
from .one_employee import (INPUT_KEY, ONE_EMPLOYEE_TEMPLATE, build_one_employee_data, check_row,
                           check_ticket, parse_input)
from .envision_costing_pdf_utils import generate_envision_costing_pdf
from .envision_costing_excel_utils import generate_envision_costing_xlsx


# Workspace roles that see, download and void every field ticket in their workspace. Everyone else
# (managers and field managers included) only gets the tickets they created themselves.
FIELD_TICKET_ADMIN_ROLES = {"admin"}


def _address_to_lines(address: str) -> list:
    """Split a comma-separated address string into PDF lines."""
    return [part.strip() for part in (address or "").split(",") if part.strip()]


def _field_ticket_pdf(lem, report_data):
    """(pdf_buffer, filename) for one version of a field ticket (report_data is the current one or a revision
    snapshot), always on a BOSS template: the one stored with it (report_data "boss_template", else
    LEMReport.template, else template 1). Tickets issued before the BOSS templates have no "boss" data; their
    stored snapshot is converted, so they still print what was issued."""
    template = report_data.get("boss_template") or lem.template
    if template not in BOSS_TEMPLATES:
        template = DEFAULT_TEMPLATE
    data = report_data.get("boss")
    if data is None:
        data = boss_data_from_snapshot(report_data, lem.project)
    number = report_data.get("lem_number") or lem.display_number
    day = report_data.get("lem_date") or (str(lem.lem_date) if lem.lem_date else "")
    # Multi-day tickets print their range ("Nov 24 – 28, 2026").
    end = report_data.get("lem_end_date") or ""
    return render_boss_ticket(template, number, day, data, as_typed=lem.number_as_typed, end_date=end or None)


# One-employee tickets (template 3) need their own permission, on top of creating / revising field tickets.
ONE_EMPLOYEE_PERMISSION = "field_tickets.one_employee"
NO_ONE_EMPLOYEE_PERMISSION = "You don't have permission to save one-employee tickets."
CHANGE_DATE_PERMISSION = "field_tickets.change_date"
NO_CHANGE_DATE_PERMISSION = "You don't have permission to change a field ticket's date."


def _invalid_template_response(template):
    """400 for a template that isn't a BOSS one; None when it's valid or not given (template 1 is used)."""
    if template and template not in BOSS_TEMPLATES:
        return Response({"error": f"Unknown template '{template}'."}, status=400)
    return None


def _ticket_employee(raw, workspace_id):
    """(user id, name) of the person picked on the form to print in the ticket's EMPLOYEE box, or ("", "") when no
    one was picked (the box stays blank). Raises ValueError when the id isn't an active member of the workspace."""
    text = str(raw or "").strip()
    if not text:
        return "", ""
    try:
        user_id = uuid.UUID(text)
    except ValueError:
        raise ValueError("Pick the employee from the list.") from None
    member = (WorkspaceMember.objects.filter(workspace_id=workspace_id, user_id=user_id, is_active=True)
              .select_related("user").first())
    if member is None:
        raise ValueError("The employee isn't a member of this organization.")
    return str(member.user_id), member.user.get_full_name() or member.user.email


def _employee_of(report_data):
    """(user id, name) of the EMPLOYEE a ticket was issued with; ("", "") for none (and tickets from before it)."""
    report_data = report_data or {}
    return report_data.get("employee_id") or "", (report_data.get("boss") or {}).get("employee") or ""


# The client's ticket approver, kept as {"code": ...} (the approver's name comes at a later stage).
APPROVER_CODE_MAX_LENGTH = 60
NO_APPROVER = {"code": ""}


def _project_approver(project):
    """The approver a new ticket on this project starts with."""
    return {"code": project.approver_code or ""}


def _approver_from(data, default):
    """A ticket's approver {"code"}: approver_code from the request when it is sent (blank clears it), else `default`.
    Raises ValueError when it is too long."""
    if "approver_code" not in data:
        return {"code": (default or {}).get("code") or ""}
    code = str(data.get("approver_code") or "").strip()
    if len(code) > APPROVER_CODE_MAX_LENGTH:
        raise ValueError(f"The approver code can be at most {APPROVER_CODE_MAX_LENGTH} characters.")
    return {"code": code}


def _set_approver(pdf_data, approver):
    """Store the ticket's approver: as entered (to reopen the form) and as printed."""
    pdf_data["approver"] = approver
    pdf_data["boss"]["approver"] = approver["code"]


def _build_field_ticket_labour_and_equipment(entries):
    """Build (labour_rows, equipment_rows, total_cost) for the Field Ticket
    LEM PDF from a list/queryset of TimeEntry — shared by EnvisionLEMReportView
    (queries a whole day) and any endpoint that instead passes in only the
    entries it just created."""
    # ── Build labour rows ─────────────────────────────────────────────────
    labour_map = {}
    for entry in entries:
        jt_name = entry.job_title.name if entry.job_title else "-"
        key     = (entry.user_id, getattr(entry.job_title, "id", None))

        if key not in labour_map:
            labour_map[key] = {
                "name":  entry.user.get_full_name(),
                "role":  jt_name,
                "hours": Decimal("0"),
                "meals": False,
                "hotel": False,
            }

        labour_map[key]["hours"] += Decimal(entry.duration) / 60
        if entry.meals:
            labour_map[key]["meals"] = True
        if entry.hotels:
            labour_map[key]["hotel"] = True

    labour_rows = [
        {
            "name":  row["name"],
            "role":  row["role"],
            "hours": str(round(row["hours"], 2)),
            "meals": "1" if row["meals"] else "0",
            "hotel": "1" if row["hotel"] else "0",
        }
        for row in labour_map.values()
    ]

    # ── Build equipment rows & total cost (equipment only) ───────────────
    asset_map  = {}
    total_cost = Decimal("0")

    for entry in entries:
        for usage in entry.asset_usages.all():
            asset = usage.asset
            # Non-billable time carries no cost.
            cost  = Decimal(usage.cost or 0) if entry.is_billable_to_client else Decimal("0")
            total_cost += cost

            if asset.id not in asset_map:
                asset_map[asset.id] = {
                    "item":  asset.name,
                    "hours": Decimal("0"),
                    "days":  "",
                    "units": Decimal("0"),
                    "rate":  Decimal("0"),
                    "cost":  Decimal("0"),
                }

            asset_map[asset.id]["cost"] += cost

            if asset.charge_type == "hourly":
                # quantity_used is the authoritative value — if it wasn't
                # recorded for this usage, leave it out rather than
                # guessing from the time entry's duration.
                if usage.quantity_used is not None:
                    asset_map[asset.id]["hours"] += Decimal(usage.quantity_used)
                asset_map[asset.id]["rate"] = Decimal(asset.hourly_rate or 0)
            else:
                asset_map[asset.id]["units"] += Decimal(usage.quantity_used or 0)
                asset_map[asset.id]["rate"]   = Decimal(asset.quantity_rate or 0)

    equipment_rows = []
    for row in asset_map.values():
        equipment_rows.append({
            "item":  row["item"],
            "hours": str(round(row["hours"], 2)) if row["hours"] else "",
            "days":  row["days"],
            "units": str(round(row["units"], 2)) if row["units"] else "",
            "rate":  f"${row['rate']:,.2f}",
            "cost":  f"${row['cost']:,.2f}",
        })

    return labour_rows, equipment_rows, total_cost


def _merge_entry_descriptions(entries, override=None):
    """Merge distinct, non-blank TimeEntry descriptions into one paragraph,
    unless `override` (e.g. a user-supplied work_description) is given."""
    if override:
        return override

    seen       = set()
    desc_parts = []
    for e in entries:
        text = (e.description or "").strip()
        if text and text not in seen:
            seen.add(text)
            desc_parts.append(text)
    return ". ".join(desc_parts) + "." if desc_parts else "N/A"


class EnvisionLEMReportView(APIView):
    """
    Generate and download an Envision GEO Field Ticket LEM PDF.

    Address, PM info, and job code are read from the database
    (Workspace.address, Project.pm_info, Project.job_code).

    Required body params:
        project_id       (uuid)  — project to report on
        task_id          (uuid)  — task within the project to report on
        date             (str)   — report date, YYYY-MM-DD

    Optional body params:
        client_rep       (str)   — client representative name
        work_description (str)   — auto-built from time entry descriptions if omitted
        sign             (bool)
        sign_name        (str)
        sign_date        (str)   — YYYY-MM-DD

    Reuses the same FT- number for repeat calls on the same project+task+
    date, refreshing report_data from ALL of that day's entries each time.
    Unaffected by EnvisionFieldTicketLEMFromPayloadView (fieldTicket_Lem/
    payload/), which uses its own separate FTF- number series — the two
    prefixes can never collide (lem_number__startswith distinguishes them).
    """

    permission_classes = [IsAuthenticated, IsWorkspaceUser]

    def post(self, request):
        data = request.data

        # ── Validate required fields ──────────────────────────────────────────
        project_id = data.get("project_id")
        task_id    = data.get("task_id")
        date_str   = data.get("date")

        if not project_id or not task_id or not date_str:
            return Response({"error": "project_id, task_id and date are required"}, status=400)

        try:
            report_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            return Response({"error": "Invalid date format. Use YYYY-MM-DD"}, status=400)

        try:
            project = Project.objects.select_related("client", "workspace").get(id=project_id)
        except Project.DoesNotExist:
            return Response({"error": "Project not found"}, status=404)

        if not has_perm(request.user, project.workspace_id, "field_tickets.add"):
            return Response({"error": "You don't have permission to create field tickets in this workspace."}, status=403)

        try:
            task = Task.objects.get(id=task_id, project=project)
        except Task.DoesNotExist:
            return Response({"error": "Task not found for this project"}, status=404)

        # ── Pull workspace-level info from DB ─────────────────────────────────
        workspace     = project.workspace
        pm_info       = project.pm_info or {}
        pm_name       = pm_info.get("name", "")
        pm_contact    = pm_info.get("email", "")
        pm_phone      = pm_info.get("phone", "")
        address_lines = _address_to_lines(workspace.address or "")

        # ── Fetch time entries ────────────────────────────────────────────────
        # report_date is a Mountain-Time (Envision GEO) calendar day — match it
        # against the UTC-stored start_time using explicit MT day boundaries,
        # not start_time__date (which depends on server TIME_ZONE, i.e. UTC).
        day_start, day_end = envision_day_bounds_utc(report_date)
        entries = (
            TimeEntry.objects
            .filter(project_id=project_id, task_id=task_id, start_time__gte=day_start, start_time__lte=day_end)
            .select_related("user", "job_title")
            .prefetch_related("asset_usages__asset")
            .order_by("start_time")
        )

        if not entries.exists():
            return Response(
                {
                    "error": "No time entries found for this project on the selected date.",
                    "project_id": str(project_id),
                    "date": date_str,
                },
                status=404,
            )

        labour_rows, equipment_rows, total_cost = _build_field_ticket_labour_and_equipment(entries)
        work_description = _merge_entry_descriptions(entries, data.get("work_description"))

        # ── Signature fields ──────────────────────────────────────────────────
        user      = request.user
        sign      = data.get("sign", False)
        sign_name = data.get("sign_name") or user.get_full_name()
        sign_date = data.get("sign_date") or date_str

        # ── Reuse the FT LEM number for this project+task+date, or assign a new one ──
        FT_DB_PREFIX = "FT-"
        lem_report = (
            LEMReport.objects
            .filter(
                project=project,
                task=task,
                lem_date=report_date,
                lem_number__startswith=FT_DB_PREFIX,
            )
            .first()
        )
        is_new = lem_report is None
        if is_new:
            # The next FT- number, picked and saved with the workspace locked (reports.numbering): never reused,
            # never given to two tickets saved at the same moment.
            lem_report = LEMReport(
                requester=request.user,
                project=project,
                task=task,
                lem_date=report_date,
                report_data={},
            )
            save_with_next_number(lem_report, workspace, FT_DB_PREFIX)

        ft_display_number = lem_report.display_number

        # ── Build PDF data fresh from current time entries every time ────────
        pdf_data = {
            "lem_number":       ft_display_number,
            "lem_date":         date_str,
            "company_address":  address_lines,
            "project_name":     project.name,
            "task_name":        task.name,
            "job_number":       project.job_code or "",
            "client":           project.client.name if project.client else "",
            "pm_name":          pm_name,
            "pm_contact":       pm_contact,
            "pm_phone":         pm_phone,
            "labour_rows":      labour_rows,
            "work_description": work_description,
            "equipment_rows":   equipment_rows,
            "total_cost":       f"${total_cost:,.2f}",
            "client_rep":       data.get("client_rep", ""),
            "sign":             sign,
            "sign_name":        sign_name if sign else "",
            "sign_date":        sign_date if sign else "",
        }

        pdf_data["boss_template"] = lem_report.template or DEFAULT_TEMPLATE
        pdf_data["boss"] = build_boss_ticket_data(entries, project, task, prepared_by=request.user)
        lem_report.report_data = pdf_data
        lem_report.template = pdf_data["boss_template"]
        lem_report.save()
        # Record exactly which entries this snapshot was built from — voiding
        # this LEM later only touches these, not every entry that happens to
        # match the same project/task/date.
        lem_report.time_entries.set(entries)

        try:
            pdf_buffer, filename = _field_ticket_pdf(lem_report, pdf_data)
        except Exception as exc:
            if is_new:
                lem_report.delete()
            return Response({"error": f"PDF generation failed: {str(exc)}"}, status=500)

        return FileResponse(
            pdf_buffer,
            as_attachment=True,
            filename=filename,
            content_type="application/pdf",
        )


# A LEM number typed by the user: the number people see, "<yy>-<6 digits>" (e.g. "26-100235").
# A typed LEM number can be anything ("26-001", "26-00001", "EA-456", "VB-234"...) as long as no other field ticket
# in the workspace uses it. Only characters that would break file names and links are refused.
LEM_NUMBER_MAX_LENGTH = 30
LEM_NUMBER_BAD_CHARACTERS = re.compile(r'[\\/?#%"<>\x00-\x1f]')


def _typed_lem_number(raw, workspace, ticket_date, prefix, own=None):
    """The stored lem_number ("FTF-EA-456") for a LEM number the user typed ("EA-456"), or (None, error). Any format
    is fine; it only has to be new: no field ticket in the workspace may show it already, voided ones included,
    since numbers are never reused. (ticket_date is kept for older callers.)"""
    text = (raw or "").strip()
    if not text:
        return None, "Enter the LEM number."
    if len(text) > LEM_NUMBER_MAX_LENGTH:
        return None, f"The LEM number can be at most {LEM_NUMBER_MAX_LENGTH} characters."
    if LEM_NUMBER_BAD_CHARACTERS.search(text):
        return None, 'The LEM number can\'t contain / \\ ? # % " < or >.'
    taken = ticket_with_number(workspace, text)
    if taken and (own is None or taken.pk != own.pk):  # renaming a ticket: its own (old) numbers are fine
        return None, taken_message(text, taken)
    return f"{prefix}{text}", None


def taken_message(typed, ticket):
    """What the user is told when the number they typed is already on a ticket."""
    where = " · ".join(filter(None, [ticket.project.name if ticket.project_id else "",
                                     f"{ticket.lem_date:%b %d, %Y}" if ticket.lem_date else ""]))
    voided = " (a voided ticket)" if ticket.is_deleted else ""
    return (f"LEM number {typed} is already in our system{voided}{f': {where}' if where else ''}. "
            "Enter a different number.")


class EnvisionLEMNumberCheckView(APIView):
    """
    GET /api/reports/envision/lem/number-check/?lem_number=26-100235&date=2026-11-02&project=<id>

    Checks a LEM number typed on the field ticket form before it is saved: any format is fine (a few characters that
    break file names aside), as long as no field ticket in the project's workspace already uses it (voided ones included).
    Returns {"available": true} or {"available": false, "error": "..."}. Saving checks again (with the workspace
    locked), so two people typing the same number at once still can't both save it.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        raw = (request.query_params.get("lem_number") or "").strip()
        if not raw:
            return Response({"available": False, "error": "Enter the LEM number."})
        try:
            ticket_date = datetime.strptime(request.query_params.get("date") or "", "%Y-%m-%d").date()
        except ValueError:
            return Response({"error": "date must be YYYY-MM-DD."}, status=400)
        # Revising a ticket (?ticket=<its lem_number>): the new number may be the ticket's own.
        own = None
        if request.query_params.get("ticket"):
            own = _find_field_ticket_lem(request.query_params.get("ticket"), request.user)
            if own is None or not _can_revise_lem(request.user, own):
                return Response({"error": "You don't have permission to revise this field ticket."}, status=403)
            project = own.project
        else:
            project_id = request.query_params.get("project")
            project = (Project.objects.select_related("workspace").filter(id=project_id).first()
                       if _looks_like_uuid(project_id) else None)
            if project is None:
                return Response({"error": "Choose a project."}, status=400)
            if not has_perm(request.user, project.workspace_id, "field_tickets.add"):
                return Response({"error": "You don't have permission to add field tickets."}, status=403)
        _number, problem = _typed_lem_number(raw, project.workspace, ticket_date, "FTF-", own=own)
        return Response({"available": not problem, **({"error": problem} if problem else {})})


def _looks_like_uuid(value):
    try:
        uuid.UUID(str(value))
        return True
    except (TypeError, ValueError):
        return False


class EnvisionFieldTicketLEMFromPayloadView(APIView):
    """
    POST /api/reports/envision/fieldTicket_Lem/payload/

    Same request body as POST /api/time_entries/field-ticket-entry/
    (FieldTicketBulkEntryView) — an array of per-employee entries, each
    carrying its own project/job_title/task/date/start_time/end_time/
    description/billable/meals/hotels/assets. No other top-level fields.

    Creates those TimeEntry rows exactly like FieldTicketBulkEntryView does,
    then immediately generates a Field Ticket LEM PDF — but unlike
    EnvisionLEMReportView (fieldTicket_Lem/, which re-queries and reports on
    the WHOLE day for the given project/task/date), this LEM's data is built
    ONLY from the entries created in THIS call. Always assigns a brand-new
    number from its OWN "FTF-" (Field Ticket Field) series — a completely
    separate numbering sequence from fieldTicket_Lem/'s "FT-" numbers, so
    the two can never collide or overwrite each other for the same
    project/task/date, and creating/voiding FTF- LEMs never affects FT-
    numbering (or vice versa). Multiple submissions for the same day each
    get their own distinct FTF- field ticket.

    All rows must share the same project, task, and date — a single Field
    Ticket LEM PDF represents exactly one project/task/day. If any entry
    fails to validate/create, the whole batch is rolled back (no partial
    field ticket) and a 400 is returned.

    Because the payload is unchanged from FieldTicketBulkEntryView's bare
    array, there's no room for client_rep/work_description/signature fields
    in this request — they're left blank/false. work_description is always
    auto-built from the created entries' descriptions.
    """

    permission_classes = [IsAuthenticated, IsWorkspaceUser]

    FTF_DB_PREFIX = "FTF-"

    def post(self, request):
        # ?template=daily_ticket|cost_sheet issues the ticket on that BOSS template (the body is a bare array);
        # template 1 when none is given.
        template = request.query_params.get("template") or DEFAULT_TEMPLATE
        invalid = _invalid_template_response(template)
        if invalid:
            return invalid

        # The body: the crew rows (a bare array, as before), or {"entries": [...], "equipment": [...]} with the
        # ticket's own Equipment list (reports.ticket_equipment).
        # Several days: {"date_from": ..., "date_to": ...} in the body; each crew row is on its own day in that range.
        body = request.data
        equipment_data = []
        date_from = date_to = None
        employee_raw = None
        approver_data = {}
        one_employee_raw = None
        if isinstance(body, dict):
            approver_data = body  # approver_code (optional; left out = the project's)
            # Template 3: night shift / stat holiday hours and rates and the admin fee (reports.one_employee).
            one_employee_raw = body.get("one_employee")
            equipment_data = body.get("equipment") or []
            # Who prints in the EMPLOYEE box (optional).
            employee_raw = body.get("employee")
            date_from, date_to = body.get("date_from"), body.get("date_to")
            body = body.get("entries") or []
        serializer = FieldTicketEntrySerializer(data=body, many=True)
        serializer.is_valid(raise_exception=True)
        validated = list(serializer.validated_data)
        equipment_serializer = TicketEquipmentSerializer(data=equipment_data, many=True)
        if not equipment_serializer.is_valid():
            return Response({"error": "Check the Equipment list.", "equipment": equipment_serializer.errors}, status=400)

        if not validated:
            return Response({"error": "At least one entry is required."}, status=400)

        # All rows must share the same project + task, and the same date on a one-day ticket (the default); on a
        # multi-day ticket every row's date must be one of its days.
        first_row  = validated[0]
        project_id = first_row["project"]
        task_id    = first_row.get("task")
        entry_date = first_row["date"]
        last_date = None
        if date_from or date_to:
            try:
                entry_date, last_date = ticket_range(date_from or entry_date, date_to)
            except ValueError as exc:
                return Response({"error": str(exc), "date_to": [str(exc)]}, status=400)

        if not task_id:
            return Response({"error": "Each entry must include a task for a Field Ticket LEM."}, status=400)

        for row in validated:
            if row["project"] != project_id or row.get("task") != task_id:
                return Response({"error": "All entries must share the same project and task."}, status=400)
            if not in_range(row["date"], entry_date, last_date):
                problem = (f"Every entry must be on one of the ticket's days ({range_label(entry_date, last_date)})."
                           if last_date else "All entries must share the same project, task, and date.")
                return Response({"error": problem}, status=400)

        try:
            project = Project.objects.select_related("client", "workspace").get(id=project_id)
        except Project.DoesNotExist:
            return Response({"error": "Project not found"}, status=404)

        if not has_perm(request.user, project.workspace_id, "field_tickets.add"):
            return Response({"error": "You don't have permission to create field tickets in this workspace."}, status=403)

        try:
            task = Task.objects.get(id=task_id, project=project)
        except Task.DoesNotExist:
            return Response({"error": "Task not found for this project"}, status=404)

        # Who prints in the EMPLOYEE box, checked before anything is saved too.
        try:
            employee_id, employee_name = _ticket_employee(employee_raw, project.workspace_id)
        except ValueError as exc:
            return Response({"error": str(exc), "employee": [str(exc)]}, status=400)
        try:
            approver = _approver_from(approver_data, _project_approver(project))
        except ValueError as exc:
            return Response({"error": str(exc), "approver": [str(exc)]}, status=400)

        # The Equipment list is checked before anything is saved.
        try:
            checked_equipment = check_ticket_equipment(equipment_serializer.validated_data, project.workspace_id,
                                                       entry_date, last_date)
        except ValueError as exc:
            return Response({"error": str(exc), "equipment": [str(exc)]}, status=400)

        # Template 3: one person, one day, no equipment; the night / stat hours fit in the person's RT / OT hours.
        one_employee_values = None
        if template == ONE_EMPLOYEE_TEMPLATE:
            if not has_perm(request.user, project.workspace_id, ONE_EMPLOYEE_PERMISSION):
                return Response({"error": NO_ONE_EMPLOYEE_PERMISSION}, status=403)
            try:
                check_ticket(validated, equipment_data, entry_date, last_date)
                one_employee_values = parse_input(one_employee_raw, project.workspace_id)
                check_row(one_employee_values, validated[0])
            except ValueError as exc:
                return Response({"error": str(exc), "one_employee": [str(exc)]}, status=400)

        # ?lem_number=26-100235: the user's own LEM number (stored as FTF-100235); the next number when none is given.
        typed_lem_number = None
        if (request.query_params.get("lem_number") or "").strip():
            typed_lem_number, problem = _typed_lem_number(
                request.query_params["lem_number"], project.workspace, entry_date, self.FTF_DB_PREFIX)
            if problem:
                return Response({"error": problem, "lem_number": [problem]}, status=400)

        # All-or-nothing: if any row fails, roll back the whole batch rather
        # than generate a field ticket that's silently missing an employee.
        created_entry_ids = []
        try:
            with transaction.atomic():
                for index, row in enumerate(validated):
                    try:
                        entry = create_field_ticket_entry(request, row)
                    except Exception as exc:
                        raise ValueError(f"Entry {index}: {exc}") from exc
                    created_entry_ids.append(entry.id)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=400)

        entries = (
            TimeEntry.objects
            .filter(id__in=created_entry_ids)
            .select_related("user", "job_title")
            .prefetch_related("asset_usages__asset")
            .order_by("start_time")
        )

        workspace     = project.workspace
        pm_info       = project.pm_info or {}
        pm_name       = pm_info.get("name", "")
        pm_contact    = pm_info.get("email", "")
        pm_phone      = pm_info.get("phone", "")
        address_lines = _address_to_lines(workspace.address or "")

        date_str = entry_date.strftime("%Y-%m-%d")

        # Always a brand-new LEM in this endpoint's OWN "FTF-" number series —
        # a separate sequence from fieldTicket_Lem/'s "FT-" numbers (the two
        # prefixes can never match each other's lem_number__startswith).
        # The next number is one past the HIGHEST used (numbers are zero-padded, so text order is number order) —
        # not the last created — so a number someone typed in is never handed out again.
        # Picked and saved with the workspace locked (reports.numbering), so two tickets saved at the same moment
        # never get the same number, and a typed number taken in the meantime is caught here.
        lem_report = LEMReport(
            requester=request.user,
            project=project,
            task=task,
            lem_date=entry_date,
            lem_end_date=last_date,
            report_data={INPUT_KEY: one_employee_values} if one_employee_values else {},
        )
        try:
            save_with_next_number(lem_report, workspace, self.FTF_DB_PREFIX, typed_number=typed_lem_number)
        except NumberTaken:
            TimeEntry.objects.filter(id__in=created_entry_ids).delete()  # the entries were made for this ticket
            problem = "That LEM number was just used by another ticket. Enter a different number."
            return Response({"error": problem, "lem_number": [problem]}, status=400)

        # The ticket is exactly this submission: link its entries and price them as this ticket (its own rows
        # only, see core.utils.pay_rules) before anything is built from them, so time already on another ticket or
        # the timesheet that day never shows up in, or changes, this one.
        lem_report.time_entries.set(created_entry_ids)
        replace_ticket_equipment(lem_report, checked_equipment)
        reprice_days({(e.user_id, entry_day(e)) for e in entries})
        entries = entries.all()  # fresh: the amounts just repriced

        labour_rows, equipment_rows, total_cost = _build_field_ticket_labour_and_equipment(entries)
        work_description = _merge_entry_descriptions(entries)

        ft_display_number = lem_report.lem_number[len(self.FTF_DB_PREFIX):]

        pdf_data = {
            "lem_number":       ft_display_number,
            "lem_date":         date_str,
            "lem_end_date":     last_date.isoformat() if last_date else "",
            "company_address":  address_lines,
            "project_name":     project.name,
            "task_name":        task.name,
            "job_number":       project.job_code or "",
            "client":           project.client.name if project.client else "",
            "pm_name":          pm_name,
            "pm_contact":       pm_contact,
            "pm_phone":         pm_phone,
            "labour_rows":      labour_rows,
            "work_description": work_description,
            "equipment_rows":   equipment_rows,
            "total_cost":       f"${total_cost:,.2f}",
            "client_rep":       "",
            "sign":             False,
            "sign_name":        "",
            "sign_date":        "",
        }
        pdf_data["boss_template"] = template
        if one_employee_values:
            pdf_data[INPUT_KEY] = one_employee_values
            pdf_data["boss"] = build_one_employee_data(entries, project, task, one_employee_values,
                                                       prepared_by=request.user, ticket_day=entry_date)
        else:
            pdf_data["boss"] = build_boss_ticket_data(entries, project, task, prepared_by=request.user,
                                                      ticket_equipment=ticket_equipment_of(lem_report),
                                                      multi_day=bool(last_date))
        pdf_data["employee_id"] = employee_id
        # A one-employee ticket prints its person when no one else is picked for the EMPLOYEE box.
        pdf_data["boss"]["employee"] = employee_name or (pdf_data["boss"].get("employee", "") if one_employee_values
                                                         else "")
        _set_approver(pdf_data, approver)

        lem_report.report_data = pdf_data
        lem_report.template = template
        lem_report.save()
        # Record exactly these entries — this is the whole point of this
        # endpoint, so voiding it later only ever touches this submission.
        lem_report.time_entries.set(entries)
        # Submitted: pending the consultant's / contractor's approval.
        lem_report.set_status(LEMReport.STATUS_PENDING, request.user, "Submitted")

        try:
            pdf_buffer, filename = _field_ticket_pdf(lem_report, pdf_data)
        except Exception as exc:
            lem_report.delete()
            return Response({"error": f"PDF generation failed: {str(exc)}"}, status=500)

        # Keep the PDF as issued (S3): the record of what was sent for approval.
        pdf_bytes = pdf_buffer.getvalue()
        store_ticket_pdf(lem_report, pdf_bytes, filename, request.user)

        return FileResponse(
            io.BytesIO(pdf_bytes),
            as_attachment=True,
            filename=filename,
            content_type="application/pdf",
        )


def _id_list(params, key):
    """`?key=a,b` (or `?key=a&key=b`) as a list of UUID strings; ValueError on a bad one."""
    values = [part.strip() for value in params.getlist(key) for part in value.split(",") if part.strip()]
    for value in values:
        try:
            uuid.UUID(value)
        except ValueError:
            raise ValueError(f"{key} must be ids (comma-separated)")
    return values


def _same_name_items(item_ids):
    """The picked rates / equipment plus every item with the same name in the same workspace, retired copies
    included: a filter finds tickets from before the rates merge, and old tickets whose item was merged away."""
    picked = OrganizationAsset.all_objects.filter(id__in=item_ids).annotate(key=Lower(Trim("name")))
    keys = {(row["workspace_id"], row["key"]) for row in picked.values("workspace_id", "key")}
    if not keys:
        return []
    match = Q()
    for workspace_id, key in keys:
        match |= Q(workspace_id=workspace_id, key=key)
    return list(OrganizationAsset.all_objects.annotate(key=Lower(Trim("name"))).filter(match).values_list("id", flat=True))


def filter_tickets(qs, params):
    """The Field Tickets list's client / project / employee / rate / equipment filters (all optional, combined
    with AND; several ids in one filter match any of them)."""
    client = params.get("client", "").strip()
    project = params.get("project", "").strip()
    for key, value in (("client", client), ("project", project)):
        if value:
            _id_list(params, key)
    if client:
        qs = qs.filter(project__client_id=client)
    if project:
        qs = qs.filter(project_id=project)

    employees = _id_list(params, "employee")
    if employees:
        on_crew = LEMReport.time_entries.through.objects.filter(
            lemreport_id=OuterRef("pk"), timeentry__user_id__in=employees)
        operating = AssetUsage.objects.filter(lem_report_id=OuterRef("pk"), operator_id__in=employees)
        qs = qs.filter(Q(Exists(on_crew)) | Q(Exists(operating)))

    for key in ("rate", "equipment"):
        picked = _id_list(params, key)
        if not picked:
            continue
        items = _same_name_items(picked)
        on_crew = AssetUsage.objects.filter(asset_id__in=items, time_entry__lem_reports=OuterRef("pk"))
        on_ticket = AssetUsage.objects.filter(asset_id__in=items, lem_report_id=OuterRef("pk"))
        qs = qs.filter(Q(Exists(on_crew)) | Q(Exists(on_ticket)))
    return qs


class EnvisionFieldTicketListView(APIView):
    """
    GET /api/reports/envision/lem/list/

    Paginated, searchable list of tickets, one series at a time — the
    frontend's three tabs ("Field Ticket - Complete Day", "Field Ticket -
    Field", "Costing Ticket") each pass a different `type`:
      - type=FT   -> FT-  (whole-day field ticket)
      - type=FTF  -> FTF- (per-submission field ticket)
      - type=CT   -> CT-  (costing ticket)
    Defaults to FT- if `type` is missing/unrecognised.

    Visibility:
      - Superuser: every ticket of that type, optionally narrowed to one
        workspace via ?workspace=<id>.
      - Workspace admin, or anyone with the "Approve / reject field tickets"
        permission there: every ticket of that type in that workspace, PLUS
        their own (as requester) in any other workspace they belong to.
      - Everyone else (managers and field managers included): only tickets
        of that type where they are the requester.

    Query params (all optional except `type`):
        type        (str)   — "FT" | "FTF" | "CT", default "FT"
        search      (str)   — matches lem_number or project name, contains
        date_from   (str)   — YYYY-MM-DD, filters on the LEM date (created date if a ticket has none)
        date_to     (str)   — YYYY-MM-DD, filters on the LEM date (created date if a ticket has none)
        ordering    (str)   — "lem_date" | "-lem_date" | "created_at" | "-created_at" | "lem_number" | "-lem_number"
        client      (uuid)  — tickets on that client's projects
        project     (uuid)  — tickets on that project
        employee    (uuids, comma-separated) — any of them on the crew, or operating a line of the Equipment list
        rate        (uuids, comma-separated) — any of these rates on the ticket
        equipment   (uuids, comma-separated) — any of this equipment on the ticket (crew card or Equipment list)
        page        (int)   — default 1
        page_size   (int)   — default 20, max 100
        workspace   (uuid)  — superuser only, narrows to one workspace

    Each row's total_hours/asset_info are read from the ticket's stored
    report_data snapshot (frozen at generation time), not recomputed live —
    matching what EnvisionFieldTicketDownloadView will actually produce.
    FT-/FTF- tickets store report_data as labour_rows/equipment_rows; CT-
    tickets store it as labour_groups grouped by asset (job titles play no
    part in Costing Tickets — see EnvisionCostingLEMView) with no separate
    asset section, so total_hours/asset_info are derived differently for CT.
    """

    permission_classes = [IsAuthenticated, IsWorkspaceUser]
    ELEVATED_ROLES = FIELD_TICKET_ADMIN_ROLES
    TYPE_PREFIXES = {"FT": "FT-", "FTF": "FTF-", "CT": "CT-"}
    DEFAULT_PAGE_SIZE = 20
    MAX_PAGE_SIZE = 100
    ALLOWED_ORDERING = {"lem_date", "-lem_date", "created_at", "-created_at", "lem_number", "-lem_number"}

    def get(self, request):
        user = request.user
        ticket_type = request.GET.get("type", "FT").upper()
        prefix = self.TYPE_PREFIXES.get(ticket_type, self.TYPE_PREFIXES["FT"])

        qs = (
            LEMReport.objects
            .filter(lem_number__startswith=prefix, project__isnull=False)
            # Everything a row prints in one query: the status line names who approved / rejected it.
            .select_related("project", "project__workspace", "project__client", "requester", "status_changed_by")
            .annotate(effective_date=Coalesce("lem_date", TruncDate("created_at")))
            # A multi-day ticket's last day (the same day on a one-day ticket).
            .annotate(effective_end_date=Coalesce("lem_end_date", "lem_date", TruncDate("created_at")))
        )

        # Workspaces where this user may revise / void / invoice / upload to tickets (None = all, for superusers).
        self._allowed = None if user.is_superuser else {
            code: _ticket_workspaces(user, code)
            for code in ("field_tickets.revise", "field_tickets.delete", "field_tickets.invoice",
                         "field_tickets.upload_documents")
        }
        # ... and where they may mark tickets approved / rejected.
        self._status_workspace_ids = _lem_status_workspace_ids(user)

        status = request.GET.get("status", "").strip().lower()
        if status and status not in dict(LEMReport.STATUS_CHOICES):
            return Response({"error": "status must be pending, approved or rejected"}, status=400)

        if user.is_superuser:
            workspace_id = request.GET.get("workspace")
            if workspace_id:
                qs = qs.filter(project__workspace_id=workspace_id)
        else:
            elevated_workspace_ids = _lem_viewer_workspace_ids(user)
            if elevated_workspace_ids:
                qs = qs.filter(Q(project__workspace_id__in=elevated_workspace_ids) | Q(requester=user))
            else:
                qs = qs.filter(requester=user)

        raw_search = (request.GET.get("search") or "").strip()
        search, search_year = split_year_prefix(raw_search)
        if search:
            revision_match = re.match(r"^(.+?)-r(\d+)$", search, re.IGNORECASE)
            if revision_match:
                # "000012-R01": the number plus that printed revision
                printed = int(revision_match.group(2))
                match = Q(lem_number__icontains=revision_match.group(1)) & (
                    Q(printed_revision=printed) | Q(printed_revision__isnull=True, revision=printed))
            else:
                match = Q(lem_number__icontains=search) | Q(project__name__icontains=search)
            if search_year is not None:
                # "26-000123": that number on a ticket dated in 2026
                match &= Q(effective_date__year=2000 + search_year)
            # Numbers the ticket was issued with before (it was renamed, or an earlier revision's number).
            match |= Q(pk__in=LEMRevision.objects.filter(ticket_number__icontains=raw_search).values("lem_id"))
            qs = qs.filter(match)

        date_from = request.GET.get("date_from")
        date_to = request.GET.get("date_to")
        # Tickets with any day in the period: a multi-day ticket shows when any of its days is in it.
        if date_from:
            qs = qs.filter(effective_end_date__gte=date_from)
        if date_to:
            qs = qs.filter(effective_date__lte=date_to)

        try:
            qs = filter_tickets(qs, request.GET)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=400)

        # Counts per status for the status tabs: every other filter applies, the status filter itself doesn't.
        status_counts = {key: 0 for key in dict(LEMReport.STATUS_CHOICES)}
        for row in qs.order_by().values("status").annotate(n=Count("id")):
            status_counts[row["status"]] = row["n"]
        status_counts["all"] = sum(status_counts.values())
        if status:
            qs = qs.filter(status=status)

        ordering = request.GET.get("ordering", "-lem_date")
        if ordering not in self.ALLOWED_ORDERING:
            ordering = "-lem_date"
        # the LEM date, falling back to the created date for any ticket without one
        order_field = ordering.replace("lem_date", "effective_date")
        qs = qs.order_by(order_field, "-id")

        try:
            page = max(int(request.GET.get("page", 1)), 1)
            page_size = min(max(int(request.GET.get("page_size", self.DEFAULT_PAGE_SIZE)), 1), self.MAX_PAGE_SIZE)
        except ValueError:
            return Response({"error": "page and page_size must be integers"}, status=400)

        count = qs.count()
        start = (page - 1) * page_size
        page_qs = list(qs[start:start + page_size])
        self._document_counts = self._count_documents(page_qs)

        serialize = self._serialize_costing if prefix == "CT-" else self._serialize_field_ticket
        return Response({"results": [serialize(lem) for lem in page_qs], "count": count, "status_counts": status_counts})

    @staticmethod
    def _count_documents(lems):
        """{lem id: {document type: n}} of the files people attached, for this page in two queries: uploads on the
        ticket by their type, plus the files on its invoice (counted as invoices)."""
        empty = {value: 0 for value, _label in LEMDocument.DOCUMENT_TYPE_CHOICES}
        counts = {lem.id: dict(empty) for lem in lems}
        rows = (LEMDocument.objects.filter(lem__in=lems, kind__in=LEMDocument.UPLOADED_KINDS)
                .values("lem_id", "document_type").annotate(n=Count("id")))
        for row in rows:
            counts[row["lem_id"]][row["document_type"]] += row["n"]
        by_invoice = dict(LEMDocument.objects.filter(invoice_id__in={lem.invoice_id for lem in lems if lem.invoice_id},
                                                     lem__isnull=True)
                          .values_list("invoice_id").annotate(n=Count("id")))
        for lem in lems:
            if lem.invoice_id:
                counts[lem.id][LEMDocument.TYPE_INVOICE] += by_invoice.get(lem.invoice_id, 0)
        return counts

    def _may(self, lem, code):
        return self._allowed is None or (bool(lem.project_id) and lem.project.workspace_id in self._allowed[code])

    def _base_fields(self, lem):
        locked = lem.status == LEMReport.STATUS_INVOICED
        may_decide = self._status_workspace_ids is None or lem.project.workspace_id in self._status_workspace_ids
        return {
            "id": lem.id,
            "lem_number": lem.lem_number,
            "revision": lem.revision,
            "display_number": lem.ticket_number,
            "can_revise": not locked and lem.lem_number.startswith(REVISABLE_PREFIX) and self._may(lem, "field_tickets.revise"),
            # Rebuild the PDF with the current layout (amounts can't change, so invoiced tickets too).
            "can_regenerate": lem.lem_number.startswith(REVISABLE_PREFIX) and self._may(lem, "field_tickets.revise"),
            "can_delete": not locked and self._may(lem, "field_tickets.delete"),
            # Approved tickets are marked invoiced (see EnvisionLEMInvoiceView); invoicing locks the ticket.
            "can_invoice": lem.status == LEMReport.STATUS_APPROVED and self._may(lem, "field_tickets.invoice"),
            "locked": locked,
            "invoiced_on": lem.invoiced_on,
            "invoice_number": lem.invoice_number,
            # Documents kept with it (S3): verification documents on the ticket, files on its invoice.
            "document_counts": getattr(self, "_document_counts", {}).get(lem.id, {}),
            "can_upload_verification": lem.status in (LEMReport.STATUS_APPROVED, LEMReport.STATUS_INVOICED) and bool(lem.project_id) and (
                may_decide or self._may(lem, "field_tickets.upload_documents")
            ),
            "template": lem.template or DEFAULT_TEMPLATE,
            "template_label": dict(LEMReport.TEMPLATE_CHOICES)[lem.template or DEFAULT_TEMPLATE],
            **_lem_status_fields(lem),
            "can_change_status": not locked and bool(lem.project_id) and may_decide,
            "project_name": lem.project.name if lem.project else "-",
            "client_name": lem.project.client.name if lem.project and lem.project.client else "",
            "non_billable": bool(lem.project and not lem.project.billable),
            "lem_date": str(lem.lem_date) if lem.lem_date else timezone.localtime(lem.created_at).date().isoformat(),
            # Multi-day tickets: the last day; null on a one-day ticket.
            "lem_end_date": str(lem.lem_end_date) if lem.lem_end_date else None,
            "created_at": lem.created_at,
            "created_by": lem.requester.get_full_name() if lem.requester else "-",
        }

    def _serialize_field_ticket(self, lem):
        """FT-/FTF- shape: report_data.labour_rows / .equipment_rows (see
        envision_pdf_utils.py's docstring)."""
        data = lem.report_data or {}

        total_hours = Decimal("0")
        for row in data.get("labour_rows", []):
            try:
                total_hours += Decimal(str(row.get("hours") or 0))
            except (InvalidOperation, TypeError):
                pass

        asset_info = [
            {
                "name": row.get("item", ""),
                "hours": row.get("hours") or "",
                "units": row.get("units") or "",
                "cost": row.get("cost", ""),
            }
            for row in data.get("equipment_rows", [])
        ]

        boss = data.get("boss") or {}
        return {
            **self._base_fields(lem),
            "total_hours": _fmt_money(total_hours),
            "asset_info": asset_info,
            # The ticket's total as printed: labour + equipment + GST on a BOSS template (tickets issued before GST:
            # labour + equipment), equipment only on older tickets.
            "amount": boss.get("total") or boss.get("subtotal") or data.get("total_cost") or "",
            "subtotal": boss.get("subtotal") or data.get("total_cost") or "",
            "gst": boss.get("gst") or "",
            "gst_rate": boss.get("gst_rate") or "",
        }

    def _serialize_costing(self, lem):
        """CT- shape: report_data.labour_groups, each group keyed by the
        linked asset's name (job titles play no part — see
        _EnvisionCostingLEMDataMixin), with no separate asset section."""
        data = lem.report_data or {}
        groups = data.get("labour_groups", [])

        total_hours = Decimal("0")
        for group in groups:
            try:
                total_hours += Decimal(str(group.get("hours_total") or 0))
            except (InvalidOperation, TypeError):
                pass

        asset_info = [
            {
                "name": group.get("job_title", ""),
                "hours": group.get("hours_total") or "",
                "units": "",
                "cost": "${}".format(_fmt_money(group.get("subtotal") or 0)),
            }
            for group in groups
        ]

        return {
            **self._base_fields(lem),
            "total_hours": _fmt_money(total_hours),
            "asset_info": asset_info,
        }


class EnvisionFieldTicketDownloadView(APIView):
    """
    GET /api/reports/envision/lem/download/?lem_number=FT-000012

    Re-renders the PDF for an existing ticket (FT-, FTF-, or CT-) from its
    stored report_data snapshot — the exact content as originally issued,
    never recomputed from current live time entries/assets. CT- (Costing)
    tickets use the Costing PDF generator (different report_data shape —
    see EnvisionFieldTicketListView); FT-/FTF- use the field ticket one.
    Same visibility rule as EnvisionFieldTicketListView.
    """

    permission_classes = [IsAuthenticated, IsWorkspaceUser]
    ELEVATED_ROLES = FIELD_TICKET_ADMIN_ROLES

    def get(self, request):
        raw = request.GET.get("lem_number", "").strip()
        if not raw:
            return Response({"error": "lem_number query parameter is required"}, status=400)

        lem_report = (
            _lems_visible_to(request.user)
            .select_related("project__workspace", "requester")
            .filter(lem_number=raw)
            .order_by("-id")
            .first()
        )
        if not lem_report:
            return Response({"error": f"No field ticket found for number '{raw}'"}, status=404)

        if not _can_view_lem(request.user, lem_report):
            return Response({"error": "You do not have permission to download this field ticket."}, status=403)

        # ?revision=N downloads an earlier issued version; the current one needs no parameter.
        report_data = lem_report.report_data
        revision = lem_report.revision
        requested_revision = request.GET.get("revision", "").strip()
        if requested_revision:
            try:
                requested_revision = int(requested_revision)
            except ValueError:
                return Response({"error": "revision must be a number"}, status=400)
            if requested_revision != lem_report.revision:
                snapshot = lem_report.revisions.filter(revision=requested_revision).first()
                if not snapshot:
                    return Response({"error": f"Revision {requested_revision} not found."}, status=404)
                report_data = snapshot.report_data
                revision = requested_revision

        is_costing = lem_report.lem_number.startswith("CT-")
        digits = lem_report.ticket_number_for(revision)
        date_part = str(lem_report.lem_date) if lem_report.lem_date else ""
        prefix_label = "Costing_LEM" if is_costing else "Field_Ticket_LEM"
        filename = f"{prefix_label}_{digits}_{date_part}.pdf"
        try:
            if is_costing:
                pdf_buffer = generate_envision_costing_pdf(report_data)
            else:
                # Same BOSS template the ticket was issued on.
                pdf_buffer, filename = _field_ticket_pdf(lem_report, report_data)
        except Exception as exc:
            return Response({"error": f"PDF generation failed: {str(exc)}"}, status=500)

        return FileResponse(
            pdf_buffer,
            as_attachment=True,
            filename=filename,
            content_type="application/pdf",
        )


class EnvisionLEMSearchView(APIView):
    """
    Look up a saved Envision Field Ticket LEM by number.
    Searches the FTF- (Field Ticket Field, from EnvisionFieldTicketLEMFromPayloadView)
    series only — not the FT- whole-day series from EnvisionLEMReportView.
    Accepts the display number (digits only) or the full FTF- prefixed form.

    GET /api/reports/envision/lem/search/?lem_number=000001
    GET /api/reports/envision/lem/search/?lem_number=FTF-000001
    """

    permission_classes = [IsAuthenticated, IsWorkspaceUser]

    FTF_PREFIX = "FTF-"

    def get(self, request):
        raw = request.query_params.get("lem_number", "").strip()
        if not raw:
            return Response({"error": "lem_number query parameter is required"}, status=400)

        # Normalise: strip a "26-" year and the FTF- prefix if the caller included them, then re-add FTF-
        digits = split_year_prefix(raw)[0].replace(self.FTF_PREFIX, "").strip()
        db_key = f"{self.FTF_PREFIX}{digits}"

        visible = _lems_visible_to(request.user).select_related("project__workspace")
        report = _typed_ticket(visible, raw) or visible.filter(lem_number=db_key).first()
        if not report or not _can_view_lem(request.user, report):
            return Response(
                {"error": f"No Field Ticket LEM found for number '{digits}'"},
                status=404,
            )

        return Response({
            "lem_number":  digits,
            "revision":    report.revision,
            "display_number": report.ticket_number,
            "report_data": report.report_data,
            "created_at":  report.created_at,
            "project":     str(report.project_id) if report.project else None,
            "task":        str(report.task_id) if report.task else None,
            "lem_date":    str(report.lem_date) if report.lem_date else None,
            "requester":   report.requester.get_full_name() if report.requester else None,
        })


class EnvisionLEMVoidView(APIView):
    """
    POST /api/reports/envision/lem/void/

    Void a LEM: soft-deletes the LEMReport row itself, plus exactly the
    TimeEntry rows recorded on its `time_entries` relation — i.e. only the
    entries that were actually part of THIS LEM's snapshot the last time it
    was (re)generated, never other entries that just happen to share the
    same project/task/date (entered before, after, or as part of a
    different LEM). Also soft-deletes each of those entries' AssetUsage
    rows and TimeEntryApprovalItem rows, and any TimeEntryApproval left with
    no items after that. None of these show up in reports once their
    TimeEntry is gone. This makes the LEM number stop showing up in
    EnvisionLEMSearchView and frees its entries to be re-entered under a
    new LEM. Records who voided it and when (deleted_by / deleted_at).

    Works on both the FT- (whole-day, from EnvisionLEMReportView) and FTF-
    (per-submission, from EnvisionFieldTicketLEMFromPayloadView) field
    ticket series. CT- (Costing) and generic LEM- numbers cannot be voided
    through this endpoint.

    Required body params:
        lem_number  (str)  — fully prefixed (e.g. "FT-000012"), or bare
                             digits, which default to the FTF- series for
                             backwards compatibility with the existing
                             manual "void by number" search.

    Allowed for: an admin (or superuser) within the workspace that owns the
    LEM's project. The person who submitted it can't delete it themselves.

    Note: LEMs generated before the `time_entries` relation existed have
    nothing recorded on it, so voiding one soft-deletes the LEMReport but
    no time entries — there's no reliable way to know which ones were
    "this" LEM's after the fact.
    """

    permission_classes = [IsAuthenticated]
    ELEVATED_ROLES = FIELD_TICKET_ADMIN_ROLES

    def post(self, request):
        typed = str(request.data.get("lem_number", "")).strip()
        raw = split_year_prefix(typed)[0]
        if not raw:
            return Response({"error": "lem_number is required"}, status=400)

        lem_report = _typed_ticket(_lems_visible_to(request.user), typed) or self._find_lem(raw, request.user)
        if not lem_report:
            return Response({"error": f"No LEM found for number '{raw}'"}, status=404)
        if lem_report.status == LEMReport.STATUS_INVOICED:
            return Response({"error": INVOICED_LOCKED_MESSAGE}, status=400)

        if not lem_report.project_id:
            return Response(
                {"error": "This LEM's project no longer exists — cannot identify its time entries."},
                status=400,
            )

        workspace = lem_report.project.workspace
        user = request.user
        if not has_perm(user, workspace.id, "field_tickets.delete"):
            return Response({"error": "You don't have permission to void field tickets in this workspace."}, status=403)

        # Exactly the entries recorded against this LEM — not a re-query by
        # project/task/date, which would also catch entries from other LEMs
        # or entered before/after this one on the same day.
        entries = list(lem_report.time_entries.filter(is_deleted=False))

        # Approvals that reference any of these entries — synced (or voided
        # themselves, if left empty) after the entries are gone, so their
        # total_hours never counts a soft-deleted entry.
        approvals = list(
            TimeEntryApproval.objects.filter(items__time_entry__in=entries).distinct()
        )

        with transaction.atomic():
            for entry in entries:
                for asset_usage in entry.asset_usages.all():
                    asset_usage.delete()
                for approval_item in TimeEntryApprovalItem.objects.filter(time_entry=entry):
                    approval_item.delete()
                entry.delete()  # SoftDeleteModel.delete() -> is_deleted=True

            for approval in approvals:
                self._sync_approval_after_delete(approval)

            lem_report.deleted_by = user
            lem_report.delete()

        return Response({
            "message": f"LEM {lem_report.lem_number} voided.",
            "lem_number": lem_report.lem_number,
            "time_entries_voided": len(entries),
        })

    def _sync_approval_after_delete(self, approval):
        """Same pattern as TimeEntryViewSet._sync_approval_after_delete —
        drop the approval if it's left with no items, otherwise recompute
        total_hours from the entries that are still active."""
        active_items = TimeEntryApprovalItem.objects.filter(approval=approval)

        if not active_items.exists():
            approval.delete()
            return

        total_minutes = (
            active_items.filter(time_entry__is_deleted=False)
            .aggregate(total_minutes=Sum("time_entry__duration"))
            .get("total_minutes")
            or 0
        )
        approval.total_hours = Decimal(total_minutes) / Decimal("60")
        approval.save(update_fields=["total_hours"])

    FTF_PREFIX = "FTF-"
    FT_PREFIX = "FT-"

    def _find_lem(self, raw, user):
        """Matches both field ticket series (FT- whole-day, FTF- per-
        submission). A fully-prefixed number is looked up exactly as given.
        Bare digits (no recognizable prefix at all) default to the FTF-
        series, for backwards compatibility with the existing manual "void
        by number" search box. A fully-prefixed CT-/LEM- number is REJECTED
        outright (returns None -> 404) — it must never be silently stripped
        and re-looked-up as FTF-, which would void a same-numbered but
        completely unrelated ticket."""
        raw = raw.strip()
        lems = _lems_visible_to(user)
        if raw.startswith(self.FTF_PREFIX) or raw.startswith(self.FT_PREFIX):
            return lems.filter(lem_number=raw).first()
        if raw.startswith("CT-") or raw.startswith("LEM-"):
            return None

        db_key = f"{self.FTF_PREFIX}{raw}"
        return lems.filter(lem_number=db_key).first()


# ─────────────────────────────────────────────────────────────────────────────
#  Field ticket revisions
# ─────────────────────────────────────────────────────────────────────────────

def _lems_visible_to(user):
    """LEM numbers run per workspace (every workspace has its own FTF-000001), so a lookup by number only
    searches the workspaces `user` belongs to. Superusers search all of them."""
    lems = LEMReport.objects.all()
    if user.is_superuser:
        return lems
    workspace_ids = WorkspaceMember.objects.filter(user=user).values_list("workspace_id", flat=True)
    return lems.filter(project__workspace_id__in=workspace_ids)


def _typed_ticket(lems, text):
    """The field ticket among `lems` whose typed LEM number is `text` ("EA-456", "26-001"; any upper/lower case)."""
    text = (text or "").strip()
    if not text:
        return None
    return lems.filter(Q(lem_number__iexact=f"FTF-{text}") | Q(lem_number__iexact=f"FT-{text}")).first()


def _find_field_ticket_lem(raw, user):
    """A typed LEM number exactly as typed; FT-/FTF- numbers exactly as given; bare digits default to the FTF-
    series (same rule as the void endpoint); CT-/LEM- numbers are never revisable and never match. Only `user`'s
    workspaces are searched. A number the ticket had before it was renamed still finds it (old links)."""
    lems = _lems_visible_to(user).select_related("project__workspace", "requester")
    found = _find_current_number(lems, raw)
    text = (raw or "").strip()
    if found is None and text:
        old = LEMRevision.objects.filter(Q(lem_number=text) | Q(ticket_number__iexact=text)).values("lem_id")
        found = lems.filter(pk__in=old).order_by("-pk").first()
    return found


def _find_current_number(lems, raw):
    typed = _typed_ticket(lems, raw)
    if typed:
        return typed
    raw = split_year_prefix(raw)[0]
    if raw.startswith("FTF-") or raw.startswith("FT-"):
        return lems.filter(lem_number=raw).first()
    if raw.startswith("CT-") or raw.startswith("LEM-"):
        return None
    return lems.filter(lem_number=f"FTF-{raw}").first()


def _ticket_workspaces(user, code):
    """Workspaces where `user` has field ticket permission `code` (read once per request; superusers are handled by
    the callers)."""
    return request_cache.remember(("ticket_workspaces", user.pk, code), lambda: set(workspaces_with(user, code) or set()))


def _lem_viewer_workspace_ids(user):
    """Workspaces where `user` sees every field ticket, not just their own: where they may view all tickets or
    accept / reject them (they need the tickets to decide on them)."""
    return _ticket_workspaces(user, "field_tickets.view_all") | _ticket_workspaces(user, "field_tickets.approve")


def _can_view_lem(user, lem):
    if user.is_superuser or lem.requester_id == user.id:
        return True
    return bool(lem.project_id) and lem.project.workspace_id in _lem_viewer_workspace_ids(user)


def _lem_status_workspace_ids(user):
    """Workspaces where `user` may mark field tickets approved / rejected (None = all, for superusers):
    workspace admins, and anyone given the "Approve / reject field tickets" permission there."""
    if user.is_superuser:
        return None
    return _ticket_workspaces(user, "field_tickets.approve")


def _can_change_lem_status(user, lem):
    if not lem.project_id:
        return False
    allowed = _lem_status_workspace_ids(user)
    return allowed is None or lem.project.workspace_id in allowed


def _lem_status_fields(lem):
    by = lem.status_changed_by
    return {
        "status": lem.status,
        "status_label": lem.get_status_display(),
        "status_note": lem.status_note,
        "status_changed_by": (by.get_full_name() or by.email) if by else "",
        "status_changed_at": lem.status_changed_at,
    }


class EnvisionLEMStatusView(APIView):
    """
    POST /api/reports/envision/lem/status/   {"lem_number": "...", "status": "approved" | "rejected", "note": "..."}

    Records the consultant's / contractor's decision on a submitted field ticket. Allowed for workspace admins,
    superusers and users with the "Approve / reject field tickets" permission in the ticket's workspace. A
    rejection needs a reason; a rejected ticket is revised (lem/revise/), which puts it back to pending.
    """

    permission_classes = [IsAuthenticated]
    SETTABLE = {LEMReport.STATUS_APPROVED, LEMReport.STATUS_REJECTED, LEMReport.STATUS_PENDING}

    def post(self, request):
        lem = _find_field_ticket_lem(str(request.data.get("lem_number", "")), request.user)
        if not lem:
            return Response({"error": "Field ticket not found."}, status=404)
        if not _can_change_lem_status(request.user, lem):
            return Response({"error": "You do not have permission to approve or reject field tickets."}, status=403)
        if lem.status == LEMReport.STATUS_INVOICED:
            return Response({"error": INVOICED_LOCKED_MESSAGE}, status=400)

        status = str(request.data.get("status", "")).strip().lower()
        if status not in self.SETTABLE:
            return Response({"error": "status must be approved, rejected or pending"}, status=400)
        note = str(request.data.get("note") or "").strip()
        if status == LEMReport.STATUS_REJECTED and not note:
            return Response({"error": "Give a reason for the rejection."}, status=400)

        lem.set_status(status, request.user, note)
        if status == LEMReport.STATUS_APPROVED:
            notify_ticket(lem, request.user, Notification.TICKET_APPROVED)
        elif status == LEMReport.STATUS_REJECTED:
            notify_ticket(lem, request.user, Notification.TICKET_REJECTED, note)
        return Response({"lem_number": lem.lem_number, "display_number": lem.ticket_number, **_lem_status_fields(lem)})


REVISABLE_PREFIX = "FTF-"
INVOICED_LOCKED_MESSAGE = "This field ticket is invoiced, so it is locked and can't be changed."
NOT_REVISABLE_MESSAGE = "Only Field Ticket LEMs can be revised (not Daily LEM or Costing tickets)."


def _can_revise_lem(user, lem):
    """People with "Edit / revise field tickets" in the ticket's workspace, and superusers; Field Ticket LEMs (FTF-)
    only — never the Daily LEM (FT-), Costing (CT-) or generic (LEM-) series."""
    if not lem.lem_number.startswith(REVISABLE_PREFIX) or not lem.project_id:
        return False
    return has_perm(user, lem.project.workspace_id, "field_tickets.revise")


def _sum_labour_hours(report_data):
    total = Decimal("0")
    for row in (report_data or {}).get("labour_rows", []):
        try:
            total += Decimal(str(row.get("hours") or 0))
        except (InvalidOperation, TypeError):
            pass
    return total


class FieldTicketRevisionEntrySerializer(FieldTicketEntrySerializer):
    """A payload row of the revise endpoint: `id` set = edit that existing time entry, absent = a new one."""
    id = serializers.UUIDField(required=False)


class EnvisionFieldTicketEntriesView(APIView):
    """
    GET /api/reports/envision/lem/entries/?lem_number=FT-000012

    The ticket's current time entries in the shape the Field Ticket form works with, so an admin can open the
    ticket for revision. Same people as the revise endpoint: workspace admins and superusers.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        lem = _find_field_ticket_lem(request.GET.get("lem_number"), request.user)
        if not lem:
            return Response({"error": "Field ticket not found."}, status=404)
        if not lem.lem_number.startswith(REVISABLE_PREFIX):
            return Response({"error": NOT_REVISABLE_MESSAGE}, status=400)
        if lem.status == LEMReport.STATUS_INVOICED:
            return Response({"error": INVOICED_LOCKED_MESSAGE}, status=400)
        if not _can_revise_lem(request.user, lem):
            return Response({"error": "Only workspace admins can revise field tickets."}, status=403)

        entries = (
            lem.time_entries.filter(is_deleted=False)
            .select_related("user", "job_title")
            .prefetch_related("asset_usages__asset")
            .order_by("start_time", "created_at")
        )
        rows = []
        for e in entries:
            start_local = utc_to_envision_local(e.start_time)
            end_local = utc_to_envision_local(e.end_time)
            rows.append({
                "id": str(e.id),
                "user": str(e.user_id),
                "user_name": e.user.get_full_name() or e.user.email,
                "job_title": str(e.job_title_id) if e.job_title_id else None,
                "description": e.description or "",
                "date": start_local.date().isoformat(),
                "end_date": end_local.date().isoformat(),
                "start_time": start_local.strftime("%H:%M"),
                "end_time": end_local.strftime("%H:%M"),
                "duration_hours": str(round(Decimal(e.duration or 0) / 60, 4).normalize()),
                # Typed regular / overtime hours (None: split by the 8-hour rule).
                "rt_hours": str(e.rt_hours) if e.rt_hours is not None else None,
                "ot_hours": str(e.ot_hours) if e.ot_hours is not None else None,
                "rt_rate": str(e.rt_rate) if e.rt_rate is not None else None,
                "ot_rate": str(e.ot_rate) if e.ot_rate is not None else None,
                # Travel time and its rate (null: none).
                "tt_hours": str(e.tt_hours) if e.tt_hours is not None else None,
                "tt_rate": str(e.tt_rate) if e.tt_rate is not None else None,
                "hourly_rate": str(e.hourly_rate) if e.hourly_rate is not None else None,
                "billable": bool(e.billable),
                "meals": bool(e.meals),
                "hotels": bool(e.hotels),
                "assets": [
                    {
                        "asset_id": str(u.asset_id),
                        "name": u.asset.name,
                        "charge_type": u.asset.charge_type,
                        "is_equipment": u.asset.is_equipment,
                        "quantity_used": str(u.quantity_used) if u.quantity_used is not None else None,
                        **{f"{p}_quantity": (str(getattr(u, f"{p}_quantity"))
                                             if getattr(u, f"{p}_quantity") is not None else None)
                           for p in ("rt", "ot", "dt")},
                        **{f"{p}_rate": (str(getattr(u, f"{p}_rate")) if getattr(u, f"{p}_rate") is not None else None)
                           for p in ("rt", "ot")},
                        # The item's own rates, for lines saved before rates were typed on the ticket.
                        "item_rt_rate": str(u.asset.rate_for("rt")) if u.asset.charge_type == "hourly"
                        else (str(u.asset.quantity_rate) if u.asset.quantity_rate is not None else None),
                        "item_ot_rate": str(u.asset.rate_for("ot")) if u.asset.charge_type == "hourly" else None,
                        "bills_labour": bool(u.bills_labour),
                    }
                    for u in e.asset_usages.all()
                ],
            })

        return Response({
            "lem_number": lem.lem_number,
            "display_number": lem.ticket_number,
            "revision": lem.revision,
            # The number without its suffix (editable when revising) and the printed revision ("R01" = 1).
            "number": lem.bare_number,
            "printed_revision": lem.current_printed_revision,
            # The ticket's own Equipment list (not on anyone's time).
            "equipment": ticket_equipment_json(lem),
            "project": str(lem.project_id),
            "project_name": lem.project.name,
            "task": str(lem.task_id) if lem.task_id else None,
            "task_name": lem.task.name if lem.task_id else "",
            "date": str(lem.lem_date) if lem.lem_date else (rows[0]["date"] if rows else None),
            # Multi-day tickets: the first and last day (date_to is null on a one-day ticket).
            "date_from": str(lem.lem_date) if lem.lem_date else (rows[0]["date"] if rows else None),
            "date_to": str(lem.lem_end_date) if lem.lem_end_date else None,
            "template": lem.template or (lem.report_data or {}).get("boss_template") or DEFAULT_TEMPLATE,
            # Who prints in the EMPLOYEE box (null: blank).
            "employee": _employee_of(lem.report_data)[0] or None,
            "employee_name": _employee_of(lem.report_data)[1],
            # The ticket's approver as entered; null for a ticket from before approvers (the form uses the project's).
            "approver": (lem.report_data or {}).get("approver"),
            # Template 3's night shift / stat holiday hours and rates and admin fee (null on other templates).
            "one_employee": (lem.report_data or {}).get(INPUT_KEY),
            "entries": rows,
        })


class EnvisionFieldTicketReviseView(APIView):
    """
    POST /api/reports/envision/lem/revise/

    Body: {"lem_number": "FT-000012", "entries": [ <row>, ... ]}
    Each row has the same fields as the create endpoint (fieldTicket_Lem/payload/) plus an optional `id`:
      - `id` of one of the ticket's current time entries  -> that entry is updated in place
      - no `id`                                           -> a new time entry is added (e.g. another employee)
      - a current entry that is not in the list           -> removed from the timesheet and the approvals
    The ticket's project and task can't be changed (void and re-enter for that). Its first day changes only with
    "date_from" and the field_tickets.change_date permission; the entries must then be on the new day(s).

    Everything happens in one transaction: time entries, asset usages, weekly approvals (item moved if the
    employee/week changed, total_hours recalculated — admins may edit approved/locked entries), the LEM's
    report_data/PDF, and a new LEMRevision snapshot. The LEM number itself never changes; the revision shows
    as a suffix — "000012-R01", "000012-R02"... Responds with the new PDF.

    Workspace admins (of the ticket's workspace) and superusers only.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        lem = _find_field_ticket_lem(str(request.data.get("lem_number", "")), request.user)
        if not lem:
            return Response({"error": "Field ticket not found."}, status=404)
        if not lem.lem_number.startswith(REVISABLE_PREFIX):
            return Response({"error": NOT_REVISABLE_MESSAGE}, status=400)
        if lem.status == LEMReport.STATUS_INVOICED:
            return Response({"error": INVOICED_LOCKED_MESSAGE}, status=400)
        if not _can_revise_lem(request.user, lem):
            return Response({"error": "Only workspace admins can revise field tickets."}, status=403)
        invalid = _invalid_template_response(request.data.get("template"))
        if invalid:
            return invalid

        serializer = FieldTicketRevisionEntrySerializer(data=request.data.get("entries"), many=True)
        serializer.is_valid(raise_exception=True)
        rows = list(serializer.validated_data)
        if not rows:
            return Response(
                {"error": "At least one entry is required. To remove the whole ticket, delete it instead."},
                status=400,
            )

        # The first day changes only for people allowed to move tickets (date_from; the whole ticket moves with it:
        # a several-day ticket keeps its length unless date_to says otherwise). The last day can change (date_to: a
        # later or earlier last day, or the first day / blank for one day). Left out: the ticket keeps its days.
        first_day = lem.lem_date
        last_day = lem.lem_end_date
        moved_by = None
        if request.data.get("date_from") and first_day:
            try:
                new_first = parse_day(request.data.get("date_from"))
            except ValueError as exc:
                return Response({"error": str(exc), "date_from": [str(exc)]}, status=400)
            if new_first != first_day:
                if not has_perm(request.user, lem.project.workspace_id, CHANGE_DATE_PERMISSION):
                    return Response({"error": NO_CHANGE_DATE_PERMISSION}, status=403)
                if new_first > timezone.localdate():
                    problem = "A field ticket can't be dated in the future."
                    return Response({"error": problem, "date_from": [problem]}, status=400)
                moved_by = new_first - first_day
                first_day = new_first
                if last_day:
                    last_day = last_day + moved_by
        if first_day and ("date_to" in request.data or moved_by):
            try:
                first_day, last_day = ticket_range(
                    first_day, request.data.get("date_to") if "date_to" in request.data else last_day)
            except ValueError as exc:
                return Response({"error": str(exc), "date_to": [str(exc)]}, status=400)
        for row in rows:
            if row["project"] != lem.project_id or row.get("task") != lem.task_id:
                return Response({"error": "A revision can't change the ticket's project or task."}, status=400)
            if first_day and not in_range(row["date"], first_day, last_day):
                problem = (f"Every entry must be on one of the ticket's days ({range_label(first_day, last_day)})."
                           if last_day else f"Every entry must be on the ticket's day ({range_label(first_day, None)}).")
                return Response({"error": problem}, status=400)
        payload_ids = [row["id"] for row in rows if row.get("id")]
        if len(payload_ids) != len(set(payload_ids)):
            return Response({"error": "The same time entry appears more than once."}, status=400)

        # The ticket's own Equipment list: replaced when sent, kept as it was when left out.
        checked_equipment = None
        if request.data.get("equipment") is not None:
            equipment_serializer = TicketEquipmentSerializer(data=request.data.get("equipment"), many=True)
            if not equipment_serializer.is_valid():
                return Response({"error": "Check the Equipment list.", "equipment": equipment_serializer.errors}, status=400)
            try:
                checked_equipment = check_ticket_equipment(equipment_serializer.validated_data, lem.project.workspace_id,
                                                           first_day, last_day)
            except ValueError as exc:
                return Response({"error": str(exc), "equipment": [str(exc)]}, status=400)

        # The EMPLOYEE box: sent = the new choice (blank clears it); left out = kept as issued. The person already on
        # the ticket is kept even if they have since left the organization.
        employee = _employee_of(lem.report_data)
        if "employee" in request.data:
            raw = str(request.data.get("employee") or "").strip()
            if raw != employee[0]:
                try:
                    employee = _ticket_employee(raw, lem.project.workspace_id)
                except ValueError as exc:
                    return Response({"error": str(exc), "employee": [str(exc)]}, status=400)

        # The approver: sent = the new values; left out = kept as issued.
        try:
            approver = _approver_from(request.data, (lem.report_data or {}).get("approver") or NO_APPROVER)
        except ValueError as exc:
            return Response({"error": str(exc), "approver": [str(exc)]}, status=400)

        # "Counts as a revision": the printed suffix goes up by one (R01, R02...); otherwise the number prints as it
        # was. The form always sends it (unchecked to start); other callers that leave it out get a new revision.
        count_as_revision = _flag(request.data.get("count_as_revision", True))
        # A new LEM number (blank or the same: unchanged). Same rules as on a new ticket; the ticket's own old
        # numbers are fine.
        new_number = None
        typed = str(request.data.get("new_lem_number") or "").strip()
        if typed and typed != lem.bare_number:
            new_number, problem = _typed_lem_number(typed, lem.project.workspace, first_day or lem.lem_date,
                                                    _series_prefix(lem),
                                                    own=lem)
            if problem:
                return Response({"error": problem, "lem_number": [problem]}, status=400)

        # Template 3: one person, one day, no equipment. Its inputs: sent = the new ones; left out = kept as issued.
        one_employee_values = None
        template = request.data.get("template") or lem.template or DEFAULT_TEMPLATE
        if template == ONE_EMPLOYEE_TEMPLATE:
            if not has_perm(request.user, lem.project.workspace_id, ONE_EMPLOYEE_PERMISSION):
                return Response({"error": NO_ONE_EMPLOYEE_PERMISSION}, status=403)
            try:
                check_ticket(rows, request.data.get("equipment") or [], first_day, last_day)
                raw = request.data.get("one_employee")
                if raw is None:
                    raw = dict((lem.report_data or {}).get(INPUT_KEY) or {})
                    raw["admin_fee"] = (raw.get("admin_fee") or {}).get("id")
                    raw["bill_as"] = (raw.get("bill_as") or {}).get("id")
                one_employee_values = parse_input(raw, lem.project.workspace_id)
                check_row(one_employee_values, rows[0])
            except ValueError as exc:
                return Response({"error": str(exc), "one_employee": [str(exc)]}, status=400)
            checked_equipment = []  # never an Equipment list

        try:
            with transaction.atomic():
                return self._revise(request, lem, rows, payload_ids, checked_equipment, last_day, employee, approver,
                                    count_as_revision, new_number, one_employee_values,
                                    first_day=first_day if moved_by else None)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=400)
        except _PdfFailed as exc:
            return Response({"error": f"PDF generation failed: {exc}"}, status=500)

    def _revise(self, request, lem, rows, payload_ids, checked_equipment=None, last_day=None, employee=("", ""),
                approver=NO_APPROVER, count_as_revision=True, new_number=None, one_employee_values=None,
                first_day=None, drop_entry=None, extra_note=""):
        """rows None with drop_entry: only that entry comes off the ticket; everyone else's time stays exactly as
        it is (deleting one person's time from the timesheet or the Approvals page)."""
        # Lock the ticket so two admins revising at once get R01 and R02, not two R01s.
        lem = (
            LEMReport.objects.select_for_update(of=("self",))
            .select_related("project__client", "project__workspace", "task", "requester")
            .get(pk=lem.pk)
        )
        existing = {
            e.id: e for e in lem.time_entries.filter(is_deleted=False).select_related("user", "job_title")
        }
        if not existing:
            raise ValueError(
                "This ticket has no linked time entries (it was issued before entries were tracked), "
                "so it can't be revised. Delete it and enter it again."
            )
        unknown = [str(i) for i in payload_ids if i not in existing]
        if unknown:
            raise ValueError("Some entries don't belong to this ticket (it may have been revised in the meantime). Reopen it and try again.")

        # Capture the ticket as it stands the first time it is revised, so the original stays downloadable.
        if not lem.revisions.exists():
            original = LEMRevision.objects.create(
                lem=lem, revision=lem.revision, report_data=lem.report_data,
                time_entry_ids=[str(i) for i in existing], created_by=lem.requester,
                ticket_number=lem.ticket_number, lem_number=lem.lem_number,
            )
            LEMRevision.objects.filter(pk=original.pk).update(created_at=lem.created_at)
        # Versions saved before the issued number was kept get it now, before the number or suffix can change.
        for snapshot in lem.revisions.filter(ticket_number=""):
            snapshot.ticket_number = lem.ticket_number_for(snapshot.revision)
            snapshot.lem_number = lem.lem_number
            snapshot.save(update_fields=["ticket_number", "lem_number"])
        lem._issued_numbers_cache = None

        # A new number: checked again with the workspace's numbers locked, so no other ticket takes it meanwhile.
        old_number = lem.bare_number
        if new_number:
            lock_workspace(lem.project.workspace)
            taken = ticket_with_number(lem.project.workspace, new_number[len(_series_prefix(lem)):])
            if taken is not None and taken.pk != lem.pk:
                raise ValueError(taken_message(new_number[len(_series_prefix(lem)):], taken))
            lem.lem_number = new_number
            lem.number_as_typed = True
        new_printed = lem.current_printed_revision + (1 if count_as_revision else 0)

        # A new first day: the ticket moves, and its day-by-day Equipment lines move with it (unless a new
        # Equipment list was sent, already on the new days).
        old_day = lem.lem_date
        if first_day and first_day != old_day:
            if checked_equipment is None:
                for usage in AssetUsage.objects.filter(lem_report=lem, time_entry__isnull=True, work_date__isnull=False):
                    usage.work_date = usage.work_date + (first_day - old_day)
                    usage.save(update_fields=["work_date"])
            lem.lem_date = first_day
        lem.lem_end_date = last_day
        if checked_equipment is not None:
            replace_ticket_equipment(lem, checked_equipment)
        elif not last_day:
            # Now one day: the Equipment list is for the whole ticket.
            AssetUsage.objects.filter(lem_report=lem, time_entry__isnull=True).update(work_date=None)
        else:
            # Days that are no longer on the ticket: those lines become whole-ticket lines.
            AssetUsage.objects.filter(lem_report=lem, time_entry__isnull=True, work_date__gt=last_day).update(work_date=None)

        final_ids = []
        approvals = {}
        if rows is None:
            final_ids = [entry_id for entry_id in existing if entry_id != drop_entry]
        for index, row in enumerate(rows or []):
            row = dict(row)
            entry_id = row.pop("id", None)
            try:
                if entry_id:
                    for approval in update_field_ticket_entry(request, existing[entry_id], row):
                        approvals[approval.pk] = approval
                    final_ids.append(entry_id)
                else:
                    final_ids.append(create_field_ticket_entry(request, row).id)
            except ValueError as exc:
                raise ValueError(f"Entry {index}: {exc}") from exc

        # Entries the admin took off the ticket come off the timesheet too.
        removed = [e for eid, e in existing.items() if eid not in set(final_ids)]
        for entry in removed:
            for usage in entry.asset_usages.all():
                usage.delete()
            for item in TimeEntryApprovalItem.objects.filter(time_entry=entry).select_related("approval"):
                approvals[item.approval_id] = item.approval
                item.delete()
            entry.delete()
        for approval in approvals.values():
            if TimeEntryApprovalItem.objects.filter(approval=approval).exists():
                sync_approval_total(approval)
            else:
                approval.delete()

        # Template 3's night / stat inputs are kept on the ticket before its entries are priced (they're part of the
        # entry's cost); a ticket moved off template 3 drops them.
        kept = dict(lem.report_data or {})
        if one_employee_values:
            kept[INPUT_KEY] = one_employee_values
        else:
            kept.pop(INPUT_KEY, None)
        if kept != (lem.report_data or {}):
            LEMReport.objects.filter(pk=lem.pk).update(report_data=kept)

        # The revision is exactly these rows: link them and price them as this ticket before building from them.
        lem.time_entries.set(final_ids)
        reprice_days({
            (e.user_id, entry_day(e))
            for e in TimeEntry.objects.filter(id__in=final_ids).only("user_id", "start_time")
        })
        entries = list(
            TimeEntry.objects.filter(id__in=final_ids)
            .select_related("user", "job_title")
            .prefetch_related("asset_usages__asset")
            .order_by("start_time")
        )
        project, task = lem.project, lem.task
        previous = lem.report_data or {}
        new_revision = lem.revision + 1
        date_str = (lem.lem_date or (rows[0]["date"] if rows else entry_day(entries[0]))).strftime("%Y-%m-%d")
        pm_info = project.pm_info or {}
        labour_rows, equipment_rows, total_cost = _build_field_ticket_labour_and_equipment(entries)

        pdf_data = {
            "lem_number":       format_display_number(lem.lem_number, new_printed),
            "lem_date":         date_str,
            "lem_end_date":     last_day.isoformat() if last_day else "",
            "company_address":  _address_to_lines(project.workspace.address or ""),
            "project_name":     project.name,
            "task_name":        task.name if task else "",
            "job_number":       project.job_code or "",
            "client":           project.client.name if project.client else "",
            "pm_name":          pm_info.get("name", ""),
            "pm_contact":       pm_info.get("email", ""),
            "pm_phone":         pm_info.get("phone", ""),
            "labour_rows":      labour_rows,
            "work_description": _merge_entry_descriptions(entries),
            "equipment_rows":   equipment_rows,
            "total_cost":       f"${total_cost:,.2f}",
            "client_rep":       previous.get("client_rep", ""),
            "sign":             previous.get("sign", False),
            "sign_name":        previous.get("sign_name", ""),
            "sign_date":        previous.get("sign_date", ""),
        }
        # A revision stays on the ticket's BOSS template unless a different one is asked for.
        template = ((request.data.get("template") if rows is not None else None)
                    or lem.template or previous.get("boss_template") or DEFAULT_TEMPLATE)
        pdf_data["boss_template"] = template
        if one_employee_values:
            pdf_data[INPUT_KEY] = one_employee_values
            pdf_data["boss"] = build_one_employee_data(entries, project, task, one_employee_values,
                                                       prepared_by=lem.requester, ticket_day=lem.lem_date)
        else:
            pdf_data["boss"] = build_boss_ticket_data(entries, project, task, prepared_by=lem.requester,
                                                      ticket_equipment=ticket_equipment_of(lem),
                                                      multi_day=bool(last_day))
        pdf_data["employee_id"] = employee[0]
        pdf_data["boss"]["employee"] = employee[1] or (pdf_data["boss"].get("employee", "") if one_employee_values
                                                       else "")
        _set_approver(pdf_data, approver)
        try:
            pdf_buffer, filename = _field_ticket_pdf(lem, pdf_data)
        except Exception as exc:
            raise _PdfFailed(str(exc)) from exc

        lem.report_data = pdf_data
        lem.revision = new_revision
        lem.printed_revision = new_printed
        lem.template = template
        lem.save()
        lem.time_entries.set(entries)
        LEMRevision.objects.create(
            lem=lem, revision=new_revision, report_data=pdf_data,
            time_entry_ids=[str(e.id) for e in entries], created_by=request.user,
            ticket_number=lem.ticket_number, lem_number=lem.lem_number,
        )
        lem._issued_numbers_cache = None
        # A revision is a resubmission: it goes back to the consultant / contractor as pending.
        note = (f"Resubmitted as revision R{new_printed:02d}" if count_as_revision
                else "Resubmitted with corrections (not counted as a revision)")
        if lem.bare_number != old_number:
            note += f". Number changed from {old_number} to {lem.bare_number}"
        if old_day and lem.lem_date != old_day:
            note += f". Date moved from {old_day:%b %d, %Y} to {lem.lem_date:%b %d, %Y}"
        if extra_note:
            note += f". {extra_note}"
        lem.set_status(LEMReport.STATUS_PENDING, request.user, note)
        notify_ticket(lem, request.user, Notification.TICKET_UPDATED)

        # Keep this revision's PDF as issued (S3), next to the earlier ones.
        pdf_bytes = pdf_buffer.getvalue()
        store_ticket_pdf(lem, pdf_bytes, filename, request.user)

        response = FileResponse(
            io.BytesIO(pdf_bytes),
            as_attachment=True,
            filename=filename,
            content_type="application/pdf",
        )
        response["X-LEM-Display-Number"] = lem.ticket_number
        return response


class _PdfFailed(Exception):
    pass


NO_REVISE_TO_DELETE = 'You need "Edit / revise field tickets" to delete time that is on a field ticket.'


def remove_entry_from_ticket(request, entry):
    """Delete one person's time that is on a field ticket: their line comes off the ticket, which is repriced and
    reissued as a new revision (PDF, history note, back to pending), with their equipment lines and approval item.
    The caller has already checked the entry may be deleted (entry_delete_block: not approved, not invoiced, not
    the ticket's only entry). Raises PermissionError without the revise permission, ValueError otherwise."""
    ticket = entry.field_ticket()
    lem = LEMReport.objects.select_related("project__workspace").get(pk=ticket.pk)
    if not lem.lem_number.startswith(REVISABLE_PREFIX):
        raise ValueError(NOT_REVISABLE_MESSAGE)
    if lem.status == LEMReport.STATUS_INVOICED:
        raise ValueError(INVOICED_LOCKED_MESSAGE)
    if not _can_revise_lem(request.user, lem):
        raise PermissionError(NO_REVISE_TO_DELETE)
    template = lem.template or (lem.report_data or {}).get("boss_template") or DEFAULT_TEMPLATE
    if template == ONE_EMPLOYEE_TEMPLATE or not lem.time_entries.filter(is_deleted=False).exclude(pk=entry.pk).exists():
        raise ValueError(f"This is the only entry on field ticket {lem.ticket_number}. "
                         "Use Edit ticket to change or remove the ticket.")
    hours = (Decimal(entry.duration or 0) / 60).quantize(Decimal("0.01")).normalize()
    who = entry.user.get_full_name() or entry.user.email
    by = request.user.get_full_name() or request.user.email
    note = f"Entry for {who} ({hours:f} h) deleted by {by}"
    try:
        EnvisionFieldTicketReviseView()._revise(
            request, lem, None, [], checked_equipment=None, last_day=lem.lem_end_date,
            employee=_employee_of(lem.report_data),
            approver=_approver_from({}, (lem.report_data or {}).get("approver") or NO_APPROVER),
            count_as_revision=True, drop_entry=entry.pk, extra_note=note,
        )
    except _PdfFailed as exc:
        raise ValueError(f"PDF generation failed: {exc}") from exc


REGENERATED_NOTE = "PDF regenerated with the current layout (no amounts changed)"


def _issued_totals(report_data):
    """(subtotal, total) the ticket was issued with, as printed. Tickets from before the BOSS templates kept only
    their total cost."""
    boss = report_data.get("boss")
    if boss is None:
        total = report_data.get("total_cost", "")
        return total, total
    return boss.get("subtotal", ""), boss.get("total", boss.get("subtotal", ""))


class EnvisionFieldTicketRegenerateView(APIView):
    """
    POST /api/reports/envision/lem/regenerate/   Body: {"lem_number": "FTF-000012"}

    Rebuilds the current version's PDF with today's layout (e.g. every rate in the Price column) from the ticket's
    own time entries and Equipment list, and replaces the saved print data, so later downloads print the new
    layout. Only the look changes: number, revision, status, template, days, signature, Employee, Approver and
    Prepared by stay as issued, and if the subtotal or total would come out different (the entries changed after
    the ticket was issued) nothing is saved (use Revise for that). Earlier revisions stay exactly as issued.
    Same permission as Revise; allowed on invoiced tickets too, since the amounts can't change. Responds with the PDF.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        lem = _find_field_ticket_lem(str(request.data.get("lem_number", "")), request.user)
        if not lem:
            return Response({"error": "Field ticket not found."}, status=404)
        if not lem.lem_number.startswith(REVISABLE_PREFIX):
            return Response({"error": "Only Field Ticket LEMs can be regenerated (not Daily LEM or Costing tickets)."},
                            status=400)
        if not _can_revise_lem(request.user, lem):
            return Response({"error": "You do not have permission to regenerate this field ticket."}, status=403)

        previous = lem.report_data or {}
        entries = list(
            lem.time_entries.select_related("user", "job_title").prefetch_related("asset_usages__asset")
            .order_by("start_time")
        )
        equipment = ticket_equipment_of(lem)
        if not entries and not equipment:
            return Response({"error": "This ticket has no time entries or equipment left to rebuild it from."},
                            status=400)

        old_boss = previous.get("boss") or {}
        prepared_by = lem.requester
        if previous.get(INPUT_KEY) and entries:
            # Template 3: rebuilt from the same night / stat inputs.
            boss = build_one_employee_data(entries, lem.project, lem.task, previous[INPUT_KEY],
                                           prepared_by=prepared_by, ticket_day=lem.lem_date)
        else:
            boss = build_boss_ticket_data(entries, lem.project, lem.task, prepared_by=prepared_by,
                                          ticket_equipment=equipment, multi_day=bool(previous.get("lem_end_date")))
        # Kept as issued: who prepared it, the EMPLOYEE box and the approver code.
        for key in ("prepared_by", "employee", "approver"):
            # A one-employee ticket issued with a blank name gets its person's name.
            if key in old_boss and not (key == "employee" and not old_boss[key] and previous.get(INPUT_KEY)):
                boss[key] = old_boss[key]
        if "boss" not in previous:
            boss["employee"] = _employee_of(previous)[1]
            approver = previous.get("approver")
            if isinstance(approver, dict) and approver.get("code"):
                boss["approver"] = approver["code"]

        issued = _issued_totals(previous)
        now = (boss.get("subtotal", ""), boss.get("total", boss.get("subtotal", "")))
        if issued != now:
            return Response({
                "error": (f"Can't regenerate: the totals would change (issued {issued[1] or '-'}, now {now[1] or '-'}). "
                          "The time entries changed after this ticket was issued; use Revise to change its amounts."),
                "issued_total": issued[1],
                "new_total": now[1],
            }, status=409)

        pdf_data = dict(previous)
        pdf_data["boss"] = boss
        pdf_data.setdefault("boss_template", lem.template or DEFAULT_TEMPLATE)
        # One level of the print data as it was before, for audit / undo.
        pdf_data["boss_before_regenerate"] = old_boss or None
        try:
            pdf_buffer, filename = _field_ticket_pdf(lem, pdf_data)
        except Exception as exc:
            return Response({"error": f"PDF generation failed: {str(exc)}"}, status=500)

        with transaction.atomic():
            lem.report_data = pdf_data
            lem.save(update_fields=["report_data"])
            # Downloading "revision N" (the current one) prints the same as the ticket.
            lem.revisions.filter(revision=lem.revision).update(report_data=pdf_data)
            # A history line, without changing the status or its note.
            LEMStatusEvent.objects.create(lem=lem, revision=lem.revision, status=lem.status, note=REGENERATED_NOTE,
                                          changed_by=request.user)
        pdf_bytes = pdf_buffer.getvalue()
        store_ticket_pdf(lem, pdf_bytes, filename, request.user)

        response = FileResponse(io.BytesIO(pdf_bytes), as_attachment=True, filename=filename,
                                content_type="application/pdf")
        response["X-LEM-Display-Number"] = lem.ticket_number
        return response


def _flag(value):
    """A checkbox value from JSON or a form: true / "true" / "1" / "on" (anything else is false)."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "on", "yes")


def _series_prefix(lem):
    """The ticket's series prefix in its stored number ("FTF-" for "FTF-000123")."""
    return lem.lem_number.split("-", 1)[0] + "-"


class EnvisionFieldTicketHistoryView(APIView):
    """
    GET /api/reports/envision/lem/history/?lem_number=FT-000012

    Every issued version of the ticket, newest first (the current one flagged). Download any of them with
    GET lem/download/?lem_number=...&revision=N. Same visibility as the download endpoint.
    """

    permission_classes = [IsAuthenticated, IsWorkspaceUser]

    def get(self, request):
        lem = _find_field_ticket_lem(request.GET.get("lem_number"), request.user)
        if not lem:
            return Response({"error": "Field ticket not found."}, status=404)
        if not _can_view_lem(request.user, lem):
            return Response({"error": "You do not have permission to view this field ticket."}, status=403)

        stored = {r.revision: r for r in lem.revisions.select_related("created_by")}
        versions = []
        for number in range(lem.revision, -1, -1):
            snapshot = stored.get(number)
            is_current = number == lem.revision
            data = lem.report_data if is_current else (snapshot.report_data if snapshot else {})
            by = snapshot.created_by if snapshot else lem.requester
            versions.append({
                "revision": number,
                # Save number (1 = as first issued) and the number this version printed with (corrections that
                # didn't count as a revision print the same number as the version before).
                "save_number": number + 1,
                "display_number": lem.ticket_number_for(number),
                "is_current": is_current,
                "created_at": snapshot.created_at if snapshot else lem.created_at,
                "created_by": (by.get_full_name() or by.email) if by else "-",
                "total_hours": _fmt_money(_sum_labour_hours(data)),
                "downloadable": is_current or bool(snapshot),
            })
        status_events = [
            {
                "status": event.status,
                "status_label": event.get_status_display(),
                "note": event.note,
                "revision": event.revision,
                "display_number": lem.ticket_number_for(event.revision),
                "changed_by": (event.changed_by.get_full_name() or event.changed_by.email) if event.changed_by else "-",
                "created_at": event.created_at,
            }
            for event in lem.status_events.select_related("changed_by").order_by("-created_at", "-id")
        ]
        return Response({
            "lem_number": lem.lem_number,
            "display_number": lem.ticket_number,
            "revision": lem.revision,
            **_lem_status_fields(lem),
            "versions": versions,
            "status_events": status_events,
        })


class EnvisionFieldTicketDetailView(APIView):
    """
    GET /api/reports/envision/lem/view/?lem_number=FTF-000012[&revision=N]

    One field ticket as it was issued, to read on screen: its header (project, task, date, status, invoice) and
    the labour / equipment lines and totals exactly as the PDF prints them (from the stored snapshot, never
    recomputed). ?revision=N shows an earlier issued version. Same visibility as the download endpoint.
    """

    permission_classes = [IsAuthenticated, IsWorkspaceUser]

    def get(self, request):
        raw = (request.GET.get("lem_number") or "").strip()
        if not raw:
            return Response({"error": "lem_number query parameter is required"}, status=400)
        lem = (
            _lems_visible_to(request.user)
            .select_related("project__workspace", "project__client", "task", "requester")
            .filter(lem_number=raw)
            .order_by("-id")
            .first()
        ) or _find_field_ticket_lem(raw, request.user)
        if not lem or lem.lem_number.startswith("CT-"):
            return Response({"error": "Field ticket not found."}, status=404)
        if not _can_view_lem(request.user, lem):
            return Response({"error": "You do not have permission to view this field ticket."}, status=403)

        report_data = lem.report_data or {}
        revision = lem.revision
        requested = (request.GET.get("revision") or "").strip()
        if requested:
            try:
                requested = int(requested)
            except ValueError:
                return Response({"error": "revision must be a number"}, status=400)
            if requested != lem.revision:
                snapshot = lem.revisions.filter(revision=requested).first()
                if not snapshot:
                    return Response({"error": f"Revision {requested} not found."}, status=404)
                report_data = snapshot.report_data or {}
                revision = requested

        # Same lines and totals the PDF prints (tickets issued before the BOSS templates: converted snapshot).
        ticket = report_data.get("boss")
        if ticket is None:
            ticket = boss_data_from_snapshot(report_data, lem.project)
        template = report_data.get("boss_template") or lem.template or DEFAULT_TEMPLATE
        if template not in dict(LEMReport.TEMPLATE_CHOICES):
            template = DEFAULT_TEMPLATE
        project = lem.project
        return Response({
            "lem_number": lem.lem_number,
            "display_number": lem.ticket_number_for(revision),
            "revision": revision,
            "is_current": revision == lem.revision,
            **_lem_status_fields(lem),
            "lem_date": report_data.get("lem_date") or (str(lem.lem_date) if lem.lem_date else ""),
            "lem_end_date": report_data.get("lem_end_date") or "",
            "project_name": report_data.get("project_name") or (project.name if project else ""),
            "task_name": report_data.get("task_name") or (lem.task.name if lem.task_id else ""),
            "client_name": report_data.get("client") or (project.client.name if project and project.client else ""),
            "job_number": report_data.get("job_number") or (project.job_code if project else "") or "",
            "template": template,
            "template_label": dict(LEMReport.TEMPLATE_CHOICES)[template],
            "created_at": lem.created_at,
            "created_by": (lem.requester.get_full_name() or lem.requester.email) if lem.requester else "-",
            "invoice_number": lem.invoice_number,
            "invoiced_on": lem.invoiced_on,
            "ticket": ticket,
        })


# ─────────────────────────────────────────────────────────────────────────────
#  Costing LEM
# ─────────────────────────────────────────────────────────────────────────────

def _fmt_money(v):
    """Return a clean number string — int if whole, 2dp otherwise."""
    try:
        f = float(str(v or 0).replace(",", ""))
        return str(int(f)) if f == int(f) else f"{f:,.2f}"
    except (ValueError, TypeError):
        return str(v or "0")


class _EnvisionCostingLEMDataMixin:
    """
    Shared data-building logic for the Costing LEM PDF and Excel exports.

    Both export formats accept the identical request parameters and must
    reuse the identical CT- LEM number for the same project + task +
    date_from — routing both formats through this one method guarantees
    that (same query, same code path), rather than merely hoping two
    independent implementations agree.

    Required body params:
        project_id  (uuid)  — project to report on
        date_from   (str)   — start date, YYYY-MM-DD
        date_to     (str)   — end date,   YYYY-MM-DD

    Optional body params:
        task_id     (uuid)  — filter to a specific task within the project
        client_rep  (str)
        sign        (bool)
        sign_name   (str)
        sign_date   (str)   — YYYY-MM-DD

    LEM prefix: CT- (Costing Ticket), workspace-wide sequential.
    Same project + task + date_from reuses the existing LEM number, but the
    report content is always rebuilt from current data — never served from cache.

    Rows are driven entirely by AssetUsage — job titles play no part in this
    report. Each row is one (TimeEntry, AssetUsage) pair; an entry with no
    linked asset contributes nothing, an entry linked to several assets
    contributes one row per asset. Work Type/grouping/subtotals are the
    linked asset's name, and Rate/Total are always recomputed from
    Hrs-Units × the asset's own rate.
    """

    CT_PREFIX = "CT-"

    def _build_costing_data(self, request):
        """Returns (error_response, ctx). ctx is None if error_response is set.

        ctx keys: data (the report data dict), lem_report, is_new, ct_display, from_str.
        """
        data = request.data

        # ── Required params ───────────────────────────────────────────────────
        project_id = data.get("project_id")
        task_id    = data.get("task_id")
        from_str   = data.get("date_from")
        to_str     = data.get("date_to")

        if not all([project_id, from_str, to_str]):
            return Response(
                {"error": "project_id, date_from and date_to are required"},
                status=400,
            ), None

        try:
            date_from = datetime.strptime(from_str, "%Y-%m-%d").date()
            date_to   = datetime.strptime(to_str,   "%Y-%m-%d").date()
        except ValueError:
            return Response({"error": "Invalid date format. Use YYYY-MM-DD"}, status=400), None

        if date_to < date_from:
            return Response({"error": "date_to must be on or after date_from"}, status=400), None

        # ── Fetch project ─────────────────────────────────────────────────────
        try:
            project = Project.objects.select_related("client", "workspace").get(id=project_id)
        except Project.DoesNotExist:
            return Response({"error": "Project not found"}, status=404), None
        if not has_perm(request.user, project.workspace_id, "reports.view"):
            return Response({"error": "You don't have permission to open reports."}, status=403), None

        workspace = project.workspace

        # ── Fetch task (optional) ─────────────────────────────────────────────
        task = None
        if task_id:
            try:
                task = Task.objects.get(id=task_id, project=project)
            except Task.DoesNotExist:
                return Response({"error": "Task not found for this project"}, status=404), None

        # ── Build address / PM info ───────────────────────────────────────────
        pm_info       = project.pm_info or {}
        pm_name       = pm_info.get("name", "")
        pm_contact    = pm_info.get("email", "")
        pm_phone      = pm_info.get("phone", "")
        address_lines = _address_to_lines(workspace.address or "")

        # ── Fetch time entries ────────────────────────────────────────────────
        # date_from/date_to are Mountain-Time (Envision GEO) calendar days —
        # match them against UTC-stored start_time using explicit MT bounds.
        range_start, _ = envision_day_bounds_utc(date_from)
        _, range_end = envision_day_bounds_utc(date_to)
        entries_qs = (
            TimeEntry.objects
            .filter(
                project_id=project_id,
                start_time__gte=range_start,
                start_time__lte=range_end,
            )
            .select_related("user", "job_title", "task")
            .prefetch_related("asset_usages__asset")
            .order_by("job_title__name", "user__first_name", "user__last_name", "start_time")
        )
        if task_id:
            entries_qs = entries_qs.filter(task_id=task_id)

        if not entries_qs.exists():
            return Response(
                {"error": "No time entries found for the given project and date range."},
                status=404,
            ), None

        # ── Build labour groups from asset usage — Work Type is the linked
        # asset's name, never job_title (job titles play no part in this
        # report). An entry with no linked AssetUsage contributes no row;
        # an entry linked to several assets contributes one row per asset,
        # each using that AssetUsage's own quantity_used (never the entry's
        # full duration, so hours aren't double-counted across rows). Rate
        # and Total are always recomputed from Hrs/Units × the asset's own
        # rate, never trusted from a stored AssetUsage.cost value. Grouping
        # and subtotals are keyed by asset name — the "job_title" dict key
        # below is reused as-is (holding the asset name) purely so the PDF
        # and Excel renderers, which only treat it as a label string, need
        # no changes.
        asset_usage_pairs = [
            (entry, usage)
            for entry in entries_qs
            for usage in entry.asset_usages.all()
        ]
        asset_usage_pairs.sort(
            key=lambda pair: (pair[1].asset.name.lower(), utc_to_envision_local(pair[0].start_time))
        )

        if not asset_usage_pairs:
            return Response(
                {"error": "No asset usage found for the given project and date range."},
                status=404,
            ), None

        labour_map  = OrderedDict()
        grand_total = Decimal("0")
        included_entry_ids = set()

        for entry, usage in asset_usage_pairs:
            asset     = usage.asset
            emp_name  = entry.user.get_full_name() or entry.user.email
            task_name = entry.task.name if entry.task else ""

            # quantity_used is the authoritative Hrs/Units value when set;
            # otherwise fall back to the entry's own duration.
            if usage.quantity_used is not None:
                hrs_units = Decimal(usage.quantity_used)
            else:
                hrs_units = Decimal(entry.duration or 0) / 60

            if asset.charge_type == "hourly":
                rate = Decimal(asset.hourly_rate or 0)
            else:
                rate = Decimal(asset.quantity_rate or 0)
            line_total = round(hrs_units * rate, 2)

            key = asset.id
            if key not in labour_map:
                labour_map[key] = {
                    "job_title":   asset.name,
                    "entries":     [],
                    "hours_total": Decimal("0"),
                    "subtotal":    Decimal("0"),
                }

            labour_map[key]["entries"].append({
                "employee":    emp_name,
                "date":        utc_to_envision_local(entry.start_time).strftime("%b %d, %Y"),
                "task":        task_name,
                "description": (entry.description or "").strip(),
                "hours":       _fmt_money(round(hrs_units, 2)),
                "rate":        _fmt_money(rate),
                "total":       _fmt_money(line_total),
            })
            labour_map[key]["hours_total"] += hrs_units
            labour_map[key]["subtotal"]    += line_total
            grand_total += line_total
            included_entry_ids.add(entry.id)

        labour_groups = []
        for grp in labour_map.values():
            labour_groups.append({
                "job_title":   grp["job_title"],
                "entries":     grp["entries"],
                "hours_total": _fmt_money(round(grp["hours_total"], 2)),
                "subtotal":    _fmt_money(grp["subtotal"]),
            })

        # No separate Asset section any more — every asset usage is folded
        # directly into labour_groups above.
        asset_rows  = []
        asset_total = Decimal("0")

        # ── Reuse the CT LEM number for this project+task+date_from, or assign a new one ──
        lem_report = (
            LEMReport.objects
            .filter(
                project=project,
                task=task,
                lem_date=date_from,
                lem_number__startswith=self.CT_PREFIX,
            )
            .first()
        )
        is_new = lem_report is None
        if is_new:
            # The next CT- number, picked and saved with the workspace locked (reports.numbering).
            lem_report = LEMReport(
                requester=request.user,
                project=project,
                task=task,
                lem_date=date_from,
                report_data={},
            )
            save_with_next_number(lem_report, workspace, self.CT_PREFIX)

        ct_display = lem_report.lem_number.replace(self.CT_PREFIX, "")

        # ── Date range label ──────────────────────────────────────────────────
        if date_from == date_to:
            date_label = date_from.strftime("%b %d, %Y")
        else:
            date_label = "{} – {}".format(
                date_from.strftime("%b %d, %Y"),
                date_to.strftime("%b %d, %Y"),
            )

        # ── Signature fields ──────────────────────────────────────────────────
        sign      = data.get("sign", False)
        sign_name = data.get("sign_name") or request.user.get_full_name()
        sign_date = data.get("sign_date") or to_str

        pdf_data = {
            "lem_number":      ct_display,
            "lem_date":        date_label,
            "company_address": address_lines,
            "project_name":    project.name,
            "task_name":       task.name if task else "",
            "job_number":      project.job_code or "",
            "client":          project.client.name if project.client else "",
            "pm_name":         pm_name,
            "pm_contact":      pm_contact,
            "pm_phone":        pm_phone,
            "labour_groups":   labour_groups,
            "asset_rows":      asset_rows,
            "asset_total":     _fmt_money(asset_total),
            "grand_total":     _fmt_money(grand_total),
            "client_rep":      data.get("client_rep", ""),
            "sign":            sign,
            "sign_name":       sign_name if sign else "",
            "sign_date":       sign_date if sign else "",
        }

        # ── Save fresh report data onto the (reused or new) LEM record ────────
        lem_report.report_data = pdf_data
        lem_report.save()
        # Record exactly which entries this snapshot was built from — voiding
        # this LEM later only touches these, not every entry that happens to
        # match the same project/task/date range. Only entries that actually
        # contributed a row above (i.e. had a linked AssetUsage) are included.
        lem_report.time_entries.set(entries_qs.filter(id__in=included_entry_ids))

        return None, {
            "data":       pdf_data,
            "lem_report": lem_report,
            "is_new":     is_new,
            "ct_display": ct_display,
            "from_str":   from_str,
        }


class EnvisionCostingLEMView(_EnvisionCostingLEMDataMixin, APIView):
    """Generate and download an Envision GEO Costing LEM PDF. See
    _EnvisionCostingLEMDataMixin for the shared request contract."""

    permission_classes = [IsAuthenticated, IsWorkspaceUser]

    def post(self, request):
        error, ctx = self._build_costing_data(request)
        if error:
            return error

        try:
            pdf_buffer = generate_envision_costing_pdf(ctx["data"])
        except Exception as exc:
            if ctx["is_new"]:
                ctx["lem_report"].delete()
            return Response({"error": f"PDF generation failed: {str(exc)}"}, status=500)

        return FileResponse(
            pdf_buffer,
            as_attachment=True,
            filename=f"Envision_Costing_LEM_{ctx['ct_display']}_{ctx['from_str']}.pdf",
            content_type="application/pdf",
        )


class EnvisionCostingLEMExcelView(_EnvisionCostingLEMDataMixin, APIView):
    """Generate and download an Envision GEO Costing LEM Excel workbook.
    Accepts the identical request parameters as EnvisionCostingLEMView (PDF)
    and reuses the identical CT- LEM number for the same project + task +
    date_from — see _EnvisionCostingLEMDataMixin."""

    permission_classes = [IsAuthenticated, IsWorkspaceUser]

    def post(self, request):
        error, ctx = self._build_costing_data(request)
        if error:
            return error

        try:
            xlsx_buffer = generate_envision_costing_xlsx(ctx["data"])
        except Exception as exc:
            if ctx["is_new"]:
                ctx["lem_report"].delete()
            return Response({"error": f"Excel generation failed: {str(exc)}"}, status=500)

        return FileResponse(
            xlsx_buffer,
            as_attachment=True,
            filename=f"Envision_Costing_LEM_{ctx['ct_display']}_{ctx['from_str']}.xlsx",
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )


class EnvisionLEMInvoiceView(APIView):
    """
    POST /api/reports/envision/lem/invoice/
        {"lem_numbers": ["FTF-000012", ...], "invoice_number": "INV-1043", "invoiced_on": "2026-10-26"}
        or the same as multipart form data with the invoice document in "file" (PDF or image, optional)

    The tickets are recorded on an Invoice (one per workspace and invoice number: adding tickets to an existing
    number joins that invoice), and the uploaded invoice document is stored with it (S3, see reports.storage).

    Marks approved field tickets Invoiced: the status after Approved, recorded in the ticket's history. Invoicing is
    final: the ticket can't be revised, re-approved, rejected or deleted any more, and its time entries are locked
    (no edits anywhere). Workspace admins and superusers only. All tickets or none: if any number is unknown, not
    approved or not the caller's to change, nothing is saved.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        if hasattr(request.data, "getlist"):  # multipart: lem_numbers repeated, or one comma-separated value
            numbers = [n for raw in request.data.getlist("lem_numbers") for n in str(raw).split(",") if n.strip()]
        else:
            numbers = request.data.get("lem_numbers") or []
        if isinstance(numbers, str):
            numbers = [numbers]
        upload = request.FILES.get("file")
        if upload is not None:
            validate_upload(upload)  # before anything is saved
        if not numbers:
            return Response({"error": "lem_numbers is required."}, status=400)
        if request.data.get("clear"):
            return Response({"error": INVOICED_LOCKED_MESSAGE}, status=400)
        invoice_number = str(request.data.get("invoice_number") or "").strip()
        if not invoice_number:
            return Response({"error": "Enter the invoice number."}, status=400)
        raw_date = request.data.get("invoiced_on")
        try:
            invoiced_on = datetime.strptime(raw_date, "%Y-%m-%d").date() if raw_date else timezone.localdate()
        except (TypeError, ValueError):
            return Response({"error": "invoiced_on must be YYYY-MM-DD."}, status=400)

        lems = []
        for raw in numbers:
            lem = _find_field_ticket_lem(str(raw), request.user)
            if not lem:
                return Response({"error": f"Field ticket {raw} not found."}, status=404)
            if not has_perm(request.user, lem.project.workspace_id, "field_tickets.invoice"):
                return Response({"error": "You don't have permission to mark field tickets invoiced."}, status=403)
            if lem.status == LEMReport.STATUS_INVOICED:
                return Response({"error": f"{lem.ticket_number} is already invoiced."}, status=400)
            if lem.status != LEMReport.STATUS_APPROVED:
                return Response({"error": f"{lem.ticket_number} isn't approved yet, so it can't be invoiced."}, status=400)
            lems.append(lem)

        invoices = {}
        with transaction.atomic():
            for lem in lems:
                workspace_id = lem.project.workspace_id
                if workspace_id not in invoices:
                    invoices[workspace_id], _ = Invoice.objects.get_or_create(
                        workspace_id=workspace_id, number=invoice_number,
                        defaults={"invoiced_on": invoiced_on, "client_id": lem.project.client_id,
                                  "created_by": request.user},
                    )
                lem.invoice = invoices[workspace_id]
                lem.invoiced_on = invoiced_on
                lem.invoice_number = invoice_number
                lem.invoiced_by = request.user
                lem.save(update_fields=["invoice", "invoiced_on", "invoice_number", "invoiced_by"])
                lem.set_status(LEMReport.STATUS_INVOICED, request.user, f"Invoice {invoice_number}")
                lem.time_entries.update(is_locked=True)
                notify_ticket(lem, request.user, Notification.TICKET_INVOICED)
        documents = []
        if upload is not None:
            for invoice in invoices.values():
                upload.seek(0)
                documents.append(document_json(save_upload(upload, LEMDocument.INVOICE, request.user, invoice=invoice)))
        return Response({
            "updated": [lem.ticket_number for lem in lems],
            "invoice_number": invoice_number,
            "invoice_ids": [str(invoice.id) for invoice in invoices.values()],
            "documents": documents,
            "invoiced_on": invoiced_on,
        })
