"""Move a person's "Travel" lines into their travel time (TT). See organization_asset/travel_move.py.

    python manage.py move_travel_to_tt                          # dry run: report only, changes nothing
    python manage.py move_travel_to_tt --report travel.txt      # dry run, report saved to a file (+ travel.json)
    python manage.py move_travel_to_tt --apply --plan travel.json   # runs the reviewed report
    python manage.py move_travel_to_tt --undo db_backups/travel_to_tt_<stamp>.json

Only items named "Travel" move by default; add --item "Operator Travel" (repeatable) for other names the report
lists. "Travel Truck" and other equipment are never touched unless named.
"""
import json
import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from organization_asset.travel_move import DEFAULT_ITEMS, apply_plan, build_plan, plan_shape, report_text, undo


class Command(BaseCommand):
    help = "Move people's Travel lines into their TT hours and rate (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--workspace", help="Only this workspace (id).")
        parser.add_argument("--item", action="append", help='Item name to move (default "Travel"); repeatable.')
        parser.add_argument("--report", help="Write the dry-run report to this .txt file (and a .json next to it).")
        parser.add_argument("--apply", action="store_true", help="Run the move (writes to the database).")
        parser.add_argument("--plan", help="With --apply: the reviewed .json report to run exactly.")
        parser.add_argument("--undo", help="Restore entries and lines from a backup file written by --apply.")

    def handle(self, *args, **opts):
        if opts["undo"]:
            entries, lines = undo(opts["undo"])
            self.stdout.write(self.style.SUCCESS(f"Restored {entries} entr(ies) and {lines} line(s) from {opts['undo']}."))
            return

        if opts["apply"]:
            if not opts["plan"]:
                raise CommandError("--apply needs --plan <report.json> (the dry run you reviewed).")
            with open(opts["plan"], encoding="utf-8") as fh:
                plan = json.load(fh)
            items = [i["name"] for i in plan["items"]] or list(DEFAULT_ITEMS)
            fresh = build_plan(items, None if plan["workspace"] == "all" else plan["workspace"])
            if plan_shape(fresh) != plan_shape(plan):
                raise CommandError("The data changed since that report was made. Run the dry run again and review it.")
            folder = os.path.join(settings.BASE_DIR, "db_backups")
            os.makedirs(folder, exist_ok=True)
            backup = os.path.join(folder, f"travel_to_tt_{timezone.now():%Y%m%d_%H%M%S}.json")
            try:
                checks = apply_plan(plan, backup)
            except RuntimeError as exc:
                raise CommandError(str(exc)) from exc
            self.stdout.write(self.style.SUCCESS(
                f"Moved {checks['lines_moved']} line(s) into TT on {checks['entries']} entr(ies); "
                f"{checks['tickets_checked']} ticket total(s) and approval hours checked unchanged. Backup: {backup}"))
            return

        plan = build_plan(opts["item"] or DEFAULT_ITEMS, opts["workspace"])
        text = report_text(plan)
        if opts["report"]:
            with open(opts["report"], "w", encoding="utf-8") as fh:
                fh.write(text)
            with open(os.path.splitext(opts["report"])[0] + ".json", "w", encoding="utf-8") as fh:
                json.dump(plan, fh, indent=1)
            self.stdout.write(f"Report written to {opts['report']} (and .json). Nothing was changed.")
        else:
            self.stdout.write(text)
            self.stdout.write("Dry run: nothing was changed.")
