"""
Make every superuser a member and Administrator of every organization (workspace).

    python manage.py add_superusers_as_admins            # make the changes
    python manage.py add_superusers_as_admins --dry-run  # only list them

Safe to run again: members who already are administrators are left alone. A removed or deactivated membership is
brought back. Run it again after making someone a superuser.
"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import transaction

from user_permissions.access import ensure_access, ensure_starter_groups, set_access
from user_permissions.models import PermissionGroup
from workspaces.models import Workspace, WorkspaceMember


def administrator_group(workspace):
    group = PermissionGroup.objects.filter(workspace=workspace, is_system=True).first()
    if group is None:
        ensure_starter_groups(workspace)
        group = PermissionGroup.objects.filter(workspace=workspace, is_system=True).first()
    return group


def add_superusers_as_admins(dry_run=False):
    """[(email, workspace name, what was done)] for every superuser / workspace pair that needed a change."""
    done = []
    superusers = get_user_model().objects.filter(is_superuser=True, is_active=True, is_deleted=False)
    for workspace in Workspace.objects.order_by("name"):
        group = administrator_group(workspace)
        for user in superusers:
            member = WorkspaceMember.all_objects.filter(workspace=workspace, user=user).first()
            if member is None:
                change = "added as administrator"
            elif member.is_deleted or not member.is_active:
                change = "membership restored, made administrator"
            else:
                access = ensure_access(member)
                if access.group_id == group.pk and member.role == "admin":
                    continue
                change = "made administrator"
            done.append((user.email, workspace.name, change))
            if dry_run:
                continue
            with transaction.atomic():
                if member is None:
                    member = WorkspaceMember.objects.create(workspace=workspace, user=user, role="admin",
                                                            created_by=user)
                elif member.is_deleted or not member.is_active or member.role != "admin":
                    member.is_deleted, member.deleted_at, member.is_active, member.role = False, None, True, "admin"
                    member.save(update_fields=["is_deleted", "deleted_at", "is_active", "role"])
                set_access(member, group=group)
    return done


class Command(BaseCommand):
    help = "Make every superuser a member and Administrator of every organization."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Only list what would change.")

    def handle(self, *args, dry_run=False, **options):
        done = add_superusers_as_admins(dry_run=dry_run)
        for email, workspace, change in done:
            self.stdout.write(f"{email} in {workspace}: {change}")
        verb = "Would change" if dry_run else "Changed"
        self.stdout.write(self.style.SUCCESS(f"{verb} {len(done)} membership(s)."))
