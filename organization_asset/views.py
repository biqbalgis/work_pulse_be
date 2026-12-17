from django.db.models import Case, DecimalField, F, Value, When
from rest_framework import viewsets, permissions, filters
from rest_framework.exceptions import ValidationError
from .models import OrganizationAsset
from .serializers import OrganizationAssetSerializer
from workspaces.models import Workspace, WorkspaceMember
from user_permissions.drf import require

# Every member reads rates (picked on time and field tickets); adding, changing and removing them needs the rate
# permissions in their workspace. Rates belong to the workspace, not to a project: every project's field tickets
# and timesheets pick from the same list (the old project link is kept on the model but no longer used).


class OrganizationAssetViewSet(viewsets.ModelViewSet):
    serializer_class = OrganizationAssetSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name', 'workspace__name', 'charge_type']
    ordering_fields = ['name', 'workspace__name', 'charge_type', 'total_quantity', 'effective_rate']

    def paginate_queryset(self, queryset):
        if self.request.query_params.get('pagination') == 'false':
            return None
        return super().paginate_queryset(queryset)

    def get_queryset(self):
        user = self.request.user

        if user.is_superuser:
            qs = OrganizationAsset.objects.filter(is_active=True, is_deleted=False)
        else:
            workspace_ids = WorkspaceMember.objects.filter(
                user=user
            ).values_list("workspace_id", flat=True)
            qs = OrganizationAsset.objects.filter(
                workspace_id__in=workspace_ids,
                is_active=True,
                is_deleted=False,
            )

        # One workspace's list (the Rates page sends the one it shows). `?project=` from older pages is ignored:
        # every project uses the workspace's whole list.
        workspace_id = self.request.query_params.get("workspace")
        if workspace_id:
            qs = qs.filter(workspace_id=workspace_id)

        # "Rate" has no single backend column — hourly vs quantity charge types
        # store their rate in different fields — so annotate the effective one
        # to make the column sortable.
        # the workspace name is read for every asset by the serializer -> JOIN it in
        qs = qs.select_related("workspace").annotate(
            effective_rate=Case(
                When(charge_type='hourly', then=F('hourly_rate')),
                When(charge_type__in=('quantity', 'percentage'), then=F('quantity_rate')),
                default=Value(0),
                output_field=DecimalField(max_digits=10, decimal_places=2),
            )
        )

        return qs.order_by("-created_at")

    def _create_workspace(self):
        """The workspace a new rate goes in: the one the page sent (if the user may use it), else the user's own."""
        user = self.request.user
        members = WorkspaceMember.objects.filter(user=user).select_related("workspace")
        wanted = self.request.data.get("workspace") if hasattr(self.request, "data") else None
        if wanted:
            if user.is_superuser:
                workspace = Workspace.objects.filter(pk=wanted).first()
            else:
                member = members.filter(workspace_id=wanted).first()
                workspace = member.workspace if member else None
            if workspace is None:
                raise ValidationError({"workspace": "You are not part of this workspace."})
            return workspace
        member = members.filter(is_active=True).first() or members.first()
        if not member:
            raise ValidationError("You are not part of any workspace.")
        return member.workspace

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if getattr(self, "action", None) == "create":
            context["workspace"] = self._create_workspace()
        return context

    def perform_create(self, serializer):
        workspace = serializer.context["workspace"]
        require(self.request.user, workspace.id, "rates.add", "You don't have permission to add rates.")
        serializer.save(workspace=workspace, project=None)

    def perform_update(self, serializer):
        instance = self.get_object()
        require(self.request.user, instance.workspace_id, "rates.edit", "You don't have permission to edit rates.")
        serializer.save()

    def perform_destroy(self, instance):
        require(self.request.user, instance.workspace_id, "rates.delete", "You don't have permission to delete rates.")
        instance.delete()
