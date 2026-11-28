"""
Load the PO equipment list from the old system's export (CSV or Excel), keeping its Equipment IDs.

    python manage.py import_po_equipment equipment.xlsx --dry-run      # check the file, change nothing
    python manage.py import_po_equipment equipment.xlsx                # import it
    python manage.py import_po_equipment equipment.csv --workspace "Bigstone Oilfield Services & Supplies"

The first row holds the column names. Only "Equipment ID" and "Name" are required; recognised columns (any case,
spaces or underscores):
    Equipment ID (or Equipment #, Unit, Unit #, Unit Number, Asset ID, ID)
    Name (or Description, Equipment)       Category (or Type, Class)
    Make (or Manufacturer)   Model   Serial Number (or Serial, Serial #, VIN)   Year   Notes (or Comments)
    Active (yes/no, true/false, 1/0, active/inactive; blank = active)

An Equipment ID already in the list updates that equipment (blank cells leave a value as it is); a new one adds it.
Every row is checked first; if any row is wrong nothing is saved, and each problem is listed with its row number.
"""

import csv
import io
import re
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from purchase_orders.models import Equipment
from purchase_orders.serializers import EquipmentSerializer
from workspaces.models import Workspace

COLUMNS = {
    "equipment_id": {"equipmentid", "equipment", "equipmentno", "equipmentnumber", "unit", "unitno", "unitnumber",
                     "assetid", "assetno", "assetnumber", "id"},
    "name": {"name", "description", "equipmentname"},
    "category": {"category", "type", "class", "equipmenttype"},
    "make": {"make", "manufacturer", "brand"},
    "model": {"model"},
    "serial_number": {"serialnumber", "serial", "serialno", "vin"},
    "year": {"year", "modelyear"},
    "notes": {"notes", "note", "comments", "comment"},
    "is_active": {"active", "isactive", "status"},
}
YES = {"yes", "y", "true", "1", "active"}
NO = {"no", "n", "false", "0", "inactive", "retired", "sold", "disposed"}


def _key(header):
    return re.sub(r"[^a-z0-9]", "", str(header or "").lower().replace("#", "no"))


def read_rows(path):
    """[(row number, {column: text})] from a .csv or .xlsx file."""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        text = path.read_bytes().decode("utf-8-sig", errors="replace")
        rows = list(csv.reader(io.StringIO(text)))
    elif suffix in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook

        sheet = load_workbook(path, read_only=True, data_only=True).active
        rows = [["" if v is None else v for v in row] for row in sheet.iter_rows(values_only=True)]
    else:
        raise CommandError("Use a .csv or .xlsx file.")
    if not rows:
        raise CommandError("The file is empty.")

    # "Equipment" means the name column when there's also an ID column, else the ID.
    headers = [_key(h) for h in rows[0]]
    mapping = {}
    for index, header in enumerate(headers):
        for field, names in COLUMNS.items():
            if header in names and field not in mapping.values():
                if header == "equipment" and any(h in COLUMNS["equipment_id"] - {"equipment"} for h in headers):
                    if "name" not in mapping.values():
                        mapping[index] = "name"
                    break
                mapping[index] = field
                break
    missing = {"equipment_id", "name"} - set(mapping.values())
    if missing:
        names = ", ".join("Equipment ID" if m == "equipment_id" else "Name" for m in sorted(missing))
        raise CommandError(f"The first row needs these columns: {names}. Found: {', '.join(map(str, rows[0]))}")

    out = []
    for number, row in enumerate(rows[1:], start=2):
        values = {}
        for index, field in mapping.items():
            value = row[index] if index < len(row) else ""
            if isinstance(value, float) and value.is_integer():
                value = int(value)  # Excel stores 24530023 as 24530023.0
            values[field] = str(value).strip()
        if any(values.values()):
            out.append((number, values))
    return out


def to_data(values):
    data = {field: value for field, value in values.items() if value != ""}
    if "is_active" in data:
        flag = data["is_active"].lower()
        if flag not in YES | NO:
            raise ValueError(f"Active must be yes or no, not \"{data['is_active']}\".")
        data["is_active"] = flag in YES
    if "year" in data:
        try:
            data["year"] = int(float(data["year"]))
        except ValueError:
            raise ValueError(f"Year must be a number, not \"{data['year']}\".")
    return data


class Command(BaseCommand):
    help = "Import the PO equipment list (Equipment ID, name, ...) from a CSV or Excel file."

    def add_arguments(self, parser):
        parser.add_argument("file")
        parser.add_argument("--workspace", help="Workspace name or id (needed when there is more than one).")
        parser.add_argument("--dry-run", action="store_true", help="Check the file and report; save nothing.")

    def _workspace(self, value):
        workspaces = Workspace.objects.filter(is_deleted=False)
        if value:
            match = workspaces.filter(name__iexact=value).first()
            if match is None and re.fullmatch(r"[0-9a-fA-F-]{36}", value):
                match = workspaces.filter(pk=value).first()
            if match is None:
                raise CommandError(f"No workspace called {value}.")
            return match
        if workspaces.count() != 1:
            names = ", ".join(workspaces.values_list("name", flat=True))
            raise CommandError(f"Say which workspace with --workspace ({names}).")
        return workspaces.get()

    def handle(self, *args, **options):
        path = Path(options["file"])
        if not path.exists():
            raise CommandError(f"File not found: {path}")
        workspace = self._workspace(options.get("workspace"))
        rows = read_rows(path)

        existing = {e.equipment_id: e for e in Equipment.all_objects.filter(workspace=workspace)}
        seen, problems = {}, []
        created = updated = unchanged = 0
        with transaction.atomic():
            for number, values in rows:
                try:
                    data = to_data(values)
                except ValueError as exc:
                    problems.append(f"Row {number}: {exc}")
                    continue
                key = (data.get("equipment_id") or "").strip().upper()
                if key in seen:
                    problems.append(f"Row {number}: Equipment ID {key} is also on row {seen[key]}.")
                    continue
                seen[key] = number
                instance = existing.get(key)
                if instance is not None and instance.is_deleted:
                    problems.append(f"Row {number}: Equipment ID {key} belonged to deleted equipment "
                                    f"({instance.name}); it can't be reused.")
                    continue
                serializer = EquipmentSerializer(instance, data=data, partial=instance is not None,
                                                 context={"workspace_id": workspace.id})
                if not serializer.is_valid():
                    errors = "; ".join(f"{field}: {' '.join(map(str, msgs))}"
                                       for field, msgs in serializer.errors.items())
                    problems.append(f"Row {number} ({key or 'no ID'}): {errors}")
                    continue
                if instance is None:
                    serializer.save(workspace=workspace)
                    created += 1
                else:
                    changed = any(getattr(instance, f) != v for f, v in serializer.validated_data.items())
                    if changed:
                        serializer.save()
                        updated += 1
                    else:
                        unchanged += 1

            summary = f"{len(rows)} rows: {created} new, {updated} updated, {unchanged} unchanged"
            if problems:
                transaction.set_rollback(True)
                for problem in problems:
                    self.stderr.write(problem)
                raise CommandError(f"{len(problems)} row(s) need fixing; nothing was saved. ({summary} otherwise.)")
            if options["dry_run"]:
                transaction.set_rollback(True)
                self.stdout.write(self.style.WARNING(f"Dry run, nothing saved. {summary} into {workspace.name}."))
                return
        self.stdout.write(self.style.SUCCESS(f"Imported into {workspace.name}. {summary}."))
