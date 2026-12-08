"""Merge rate / equipment items that share a name (rates are workspace-wide now). See organization_asset/merge.py.

    python manage.py merge_rates                      # dry run: report only, changes nothing
    python manage.py merge_rates --report out.txt     # dry run, report saved to a file (+ out.json)
    python manage.py merge_rates --apply --plan out.json   # runs the reviewed report
    python manage.py merge_rates --undo db_backups/rates_merge_<stamp>.json
"""
import json
import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from organization_asset.merge import apply_plan, build_plan, report_text, undo


class Command(BaseCommand):
    help = "Merge rates/equipment with the same name into one workspace-wide item (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--workspace", help="Only this workspace (id).")
        parser.add_argument("--report", help="Write the dry-run report to this .txt file (and a .json next to it).")
        parser.add_argument("--apply", action="store_true", help="Run the merge (writes to the database).")
        parser.add_argument("--plan", help="With --apply: the reviewed .json report to run exactly.")
        parser.add_argument("--undo", help="Restore items and lines from a backup file written by --apply.")

    def handle(self, *args, **opts):
        if opts["undo"]:
            items, lines = undo(opts["undo"])
            self.stdout.write(self.style.SUCCESS(f"Restored {items} item(s) and {lines} line(s) from {opts['undo']}."))
            return

        if opts["apply"]:
            if not opts["plan"]:
                raise CommandError("--apply needs --plan <report.json> (the dry run you reviewed).")
            with open(opts["plan"], encoding="utf-8") as fh:
                plan = json.load(fh)
            fresh = build_plan(opts["workspace"])
            if _shape(fresh) != _shape(plan):
                raise CommandError("The data changed since that report was made. Run the dry run again and review it.")
            folder = os.path.join(settings.BASE_DIR, "db_backups")
            os.makedirs(folder, exist_ok=True)
            backup = os.path.join(folder, f"rates_merge_{timezone.now():%Y%m%d_%H%M%S}.json")
            checks = apply_plan(plan, backup)
            self.stdout.write(self.style.SUCCESS(
                f"Merged. {checks['lines_moved']} line(s) moved, {checks['lines_checked']} line amount(s) checked "
                f"unchanged. Backup: {backup}"))
            return

        plan = build_plan(opts["workspace"])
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


def _shape(plan):
    """What the merge would do, without timestamps: to make sure the data hasn't moved since the review."""
    return [(g["keep_id"], g.get("new_name"), tuple(c["id"] for c in g["copies"]), tuple(sorted(g["rates"].items())),
             g["lines_moved"]) for g in plan["groups"]]
