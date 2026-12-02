from rest_framework import viewsets, permissions, filters
from rest_framework.exceptions import PermissionDenied
from django.db.models import Count, IntegerField, OuterRef, Prefetch, Subquery
from django.db.models.functions import Coalesce
from .models import Workspace, WorkspaceMember
from .serializers import WorkspaceSerializer, WorkspaceMemberSerializer
from .permissions import ADMIN_ONLY, require_workspace_role
from user_permissions.access import has_perm
from user_permissions.drf import require
from user_permissions.models import UserPermission



def _active_workspace_ids(user):
    """The organizations `user` is an active member of now (not removed, not deactivated)."""
    return WorkspaceMember.objects.filter(user=user, is_active=True).values("workspace_id")


class WorkspaceViewSet(viewsets.ModelViewSet):
    serializer_class = WorkspaceSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name', 'address', 'created_by__email']
    ordering_fields = ['name', 'created_at', 'created_by__email', 'member_count']

    def paginate_queryset(self, queryset):
        if self.request.query_params.get('pagination') == 'false':
            return None
        return super().paginate_queryset(queryset)

    def get_queryset(self):
        # Annotated as an independent correlated subquery (not a plain
        # Count('members') annotate) so it isn't silently corrupted by the
        # members__user filter below reusing the same join — that reuse would
        # make member_count only count the current user's own membership.
        member_count_subquery = (
            WorkspaceMember.objects.filter(workspace=OuterRef('pk'))
            .order_by().values('workspace').annotate(cnt=Count('id')).values('cnt')
        )
        base_queryset = Workspace.objects.all().prefetch_related(
            Prefetch('members', queryset=WorkspaceMember.objects.select_related('user'))
        ).annotate(
            member_count=Coalesce(Subquery(member_count_subquery, output_field=IntegerField()), 0)
        ).order_by('-created_at')

        user = self.request.user
        if user.is_superuser:
            qs = base_queryset
        else:
            # Only organizations they are an active member of now (a join through `members` would also match a
            # removed or deactivated membership, which the default manager doesn't filter on a join).
            qs = base_queryset.filter(id__in=_active_workspace_ids(user))

        # Optional filters
        name = self.request.query_params.get('name')
        if name:
            qs = qs.filter(name__icontains=name)

        address = self.request.query_params.get('address')
        if address:
            qs = qs.filter(address__icontains=address)

        return qs

    def perform_create(self, serializer):
        # Nobody creates organizations (workspaces) through the app, superusers included: the organizations are set
        # up once, outside the app. Creating one would also make its creator the admin of a new tenant.
        raise PermissionDenied("New organizations can't be created.")

    def perform_update(self, serializer):
        require(self.request.user, serializer.instance.id, "organization.edit",
                "You don't have permission to change this workspace's settings.")
        serializer.save()

    def perform_destroy(self, instance):
        require_workspace_role(self.request.user, instance, ADMIN_ONLY, "Only a workspace admin can delete it.")
        instance.delete()


class WorkspaceMemberViewSet(viewsets.ModelViewSet):
    serializer_class = WorkspaceMemberSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['user__first_name', 'user__last_name', 'user__email', 'role', 'workspace__name']
    ordering_fields = ['user__first_name', 'user__email', 'role', 'group', 'workspace__name', 'joined_at']

    def paginate_queryset(self, queryset):
        if self.request.query_params.get('pagination') == 'false':
            return None
        return super().paginate_queryset(queryset)
    def get_queryset(self):
        workspace_id = self.request.query_params.get("workspace", None)

        # Superuser sees all
        if self.request.user.is_superuser:
            qs = WorkspaceMember.objects.filter(is_deleted=False, is_active=True)

        else:
            # Normal users see only their workspace
            qs = WorkspaceMember.objects.filter(
                workspace_id__in=_active_workspace_ids(self.request.user),
                is_deleted=False,
                is_active=True
            )

        # Filter for specific workspace if provided
        if workspace_id:
            qs = qs.filter(workspace_id=workspace_id)

        group = self.request.query_params.get("group")
        if group == "none":
            qs = qs.filter(group__isnull=True)
        elif group:
            qs = qs.filter(group=group)

        # Each member's permission group (user_permissions), read in the same query.
        from django.db.models import OuterRef, Subquery
        from user_permissions.models import UserPermission

        access = UserPermission.objects.filter(user_id=OuterRef("user_id"), workspace_id=OuterRef("workspace_id"))
        qs = qs.annotate(
            permission_group_id=Subquery(access.values("group_id")[:1]),
            permission_group_name=Subquery(access.values("group__name")[:1]),
        )
        return qs.select_related("user", "workspace")

    # Writes need the "Users" permissions in the member's workspace (user_permissions.catalog). A member's role
    # follows their permission group, changed through /api/user-permissions/, never here.
    def perform_create(self, serializer):
        actor = self.request.user
        workspace = serializer.validated_data["workspace"]
        target = serializer.validated_data["user"]
        require(actor, workspace.id, "team.add", "You don't have permission to add members.")
        # A member's role picks their permission group (the post_save signal): anything above a plain user needs
        # "Manage permissions", the same rule as adding a user through RegisterView.
        role = serializer.validated_data.get("role") or "user"
        if role != "user" and not has_perm(actor, workspace.id, "team.manage_permissions"):
            raise PermissionDenied("Only someone who manages permissions can add a member with this role.")
        # Accounts are not pulled in from another organization (their account would then be editable from here).
        if not actor.is_superuser and WorkspaceMember.objects.filter(user=target).exclude(workspace=workspace).exists():
            raise PermissionDenied("This user belongs to another organization.")
        serializer.save(role=role, created_by=actor)

    def perform_update(self, serializer):
        member = serializer.instance
        actor = self.request.user
        data = serializer.validated_data

        # A membership is never moved to another workspace or user.
        if ("workspace" in data and data["workspace"].pk != member.workspace_id) or (
            "user" in data and data["user"].pk != member.user_id
        ):
            raise PermissionDenied("A membership cannot be moved to another workspace or user.")

        require(actor, member.workspace_id, "team.edit", "You don't have permission to edit members.")
        if data.get("role", member.role) != member.role:
            raise PermissionDenied("A member's role follows their permission group. Change their group on the "
                                   "Permissions page instead.")
        serializer.save()

    def perform_destroy(self, instance):
        actor = self.request.user
        require(actor, instance.workspace_id, "team.delete", "You don't have permission to remove members.")
        if instance.user_id == actor.id and not actor.is_superuser:
            raise PermissionDenied("You can't remove yourself from the workspace.")
        is_admin = UserPermission.objects.filter(user_id=instance.user_id, workspace_id=instance.workspace_id,
                                                 group__is_system=True).exists()
        if is_admin and not has_perm(actor, instance.workspace_id, "team.manage_permissions"):
            raise PermissionDenied("Only someone who manages permissions can remove an administrator.")
        instance.delete()

