from django.db import IntegrityError, transaction
from rest_framework import viewsets, permissions, serializers, filters
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from .codes import CODE_RULES, suggest_client_code
from .models import Client
from .serializers import ClientSerializer
from core.utils.logger import log_activity
from workspaces.models import WorkspaceMember
from user_permissions.drf import ActionPermissions, has_any, require

class ClientViewSet(viewsets.ModelViewSet):
    serializer_class = ClientSerializer
    # Reading clients: the Clients page, or picking a client for a project. Changing them: the client permissions,
    # in the client's workspace.
    permission_classes = [permissions.IsAuthenticated, ActionPermissions]
    action_permissions = {
        "list": ("clients.view", "projects.view", "projects.add", "projects.edit"),
        "retrieve": ("clients.view", "projects.view", "projects.add", "projects.edit"),
        "create": "clients.add",
        "update": "clients.edit",
        "partial_update": "clients.edit",
        "destroy": "clients.delete",
    }
    action_permission_messages = {
        "list": "You don't have permission to view clients.",
        "create": "You don't have permission to add clients.",
        "update": "You don't have permission to edit clients.",
        "partial_update": "You don't have permission to edit clients.",
        "destroy": "You don't have permission to delete clients.",
    }
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name', 'code', 'workspace__name', 'contact_info']
    ordering_fields = ['name', 'code', 'workspace__name', 'contact_info', 'created_at']

    def paginate_queryset(self, queryset):
        if self.request.query_params.get('pagination') == 'false':
            return None
        return super().paginate_queryset(queryset)

    def get_queryset(self):
        user = self.request.user
        queryset = Client.objects.filter(is_deleted=False)

        if user.is_superuser:
            workspace_id = self.request.query_params.get('workspace')
            if not workspace_id:
                raise serializers.ValidationError({"workspace": "Workspace parameter is required for superusers."})
            queryset = queryset.filter(workspace_id=workspace_id)
        else:
            workspace_ids = WorkspaceMember.objects.filter(user=user).values_list('workspace_id', flat=True)
            queryset = queryset.filter(workspace_id__in=workspace_ids)
            
            # Optional: allow further filtering
            workspace_id = self.request.query_params.get('workspace')
            if workspace_id:
                queryset = queryset.filter(workspace_id=workspace_id)

        return queryset

    def _create_workspace_id(self):
        member = WorkspaceMember.objects.filter(user=self.request.user, is_active=True).first()
        return member.workspace_id if member else None

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if getattr(self, "action", None) == "create":
            context["workspace_id"] = self._create_workspace_id()
        return context

    def perform_create(self, serializer):
        user = self.request.user
        member = WorkspaceMember.objects.filter(user=user, is_active=True).first()
        if not member:
            raise serializers.ValidationError("User is not part of any workspace.")
        require(user, member.workspace_id, "clients.add", "You don't have permission to add clients.")
        typed_code = serializer.validated_data.get("code")
        # Two clients saved at the same moment can't take the same code (unique per workspace): a made-up code is
        # made again; a typed one that was just taken is reported.
        for attempt in range(3):
            try:
                with transaction.atomic():
                    instance = serializer.save(workspace=member.workspace)
                break
            except IntegrityError:
                if typed_code or attempt == 2:
                    raise serializers.ValidationError({"code": [f"Code {typed_code or ''} was just taken. Try another."]})
                serializer.validated_data["code"] = ""
        log_activity(user, "CREATE", "Client", instance.id, request=self.request)

    @action(detail=False, methods=["get"], url_path="suggest-code")
    def suggest_code(self, request):
        """The code a client with this name would get: ?name=...&exclude=<client id, when editing>."""
        workspace_id = request.query_params.get("workspace") or self._create_workspace_id()
        if not request.user.is_superuser and not has_any(
                request.user, workspace_id, ("clients.add", "clients.edit")):
            raise PermissionDenied("You don't have permission to add clients.")
        name = request.query_params.get("name", "")
        code = suggest_client_code(name, workspace_id, exclude_client_id=request.query_params.get("exclude") or None)
        return Response({"code": code, "rules": CODE_RULES})

    def perform_destroy(self, instance):
        log_activity(self.request.user, "DELETE", "Client", instance.id,request=self.request)
        instance.delete()
