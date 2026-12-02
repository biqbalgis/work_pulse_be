from rest_framework import viewsets, permissions, serializers, status, generics
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .throttles import ForgotPasswordEmailThrottle, ForgotPasswordIPThrottle, LoginEmailThrottle, LoginIPThrottle
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken, BlacklistedToken
from rest_framework_simplejwt.views import TokenObtainPairView

from rest_framework.views import APIView

from projects.models import UserProjectRole
from workspaces.models import WorkspaceMember, Workspace
from .emails import send_password_changed_email, send_password_reset_email
from .models import PasswordResetToken
from .serializers import (
    ChangePasswordSerializer,
    EmailTokenObtainPairSerializer,
    ForgotPasswordSerializer,
    RegisterSerializer,
    ResetPasswordConfirmSerializer,
    UserSerializer,
    _workspace_logo_url,
)
from workspaces.permissions import IsSuperUser
from user_permissions.access import has_perm
from user_permissions.drf import ActionPermissions, require
from core.utils.workspace_utils import get_user_workspace_ids, get_user_primary_workspace
from core.utils.logger import log_activity, log_error

User = get_user_model()


def _blacklist_all_tokens_for(user, request=None):
    """Force logout everywhere by blacklisting every outstanding JWT for this user."""
    try:
        tokens = OutstandingToken.objects.filter(user=user)
        for token in tokens:
            BlacklistedToken.objects.get_or_create(token=token)
    except Exception as e:
        log_error(request, e, {"context": f"Error blacklisting tokens for {user}: {e}"})


class MeView(APIView):
    """
    GET /api/me/

    Returns the logged-in user's profile plus their workspace(s) — same
    shape as the "user" object in the /login/ response, including each
    workspace's logo URL. Usable with just the JWT access token, so the
    frontend can re-fetch this (e.g. on page reload) without logging in
    again.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        memberships = WorkspaceMember.objects.filter(user=user).select_related("workspace")

        if memberships.exists():
            workspace_data = [
                {
                    "id": str(m.workspace.id),
                    "name": m.workspace.name,
                    "role": m.role,
                    "logo": _workspace_logo_url(m.workspace, request),
                }
                for m in memberships
            ]
        else:
            workspace_data = {
                "id": None,
                "name": None,
                "role": "superuser" if user.is_superuser else None,
                "logo": None,
            }

        return Response({
            "id": str(user.id),
            "email": user.email,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "is_superuser": user.is_superuser,
            "workspace": workspace_data,
        })

# Seeing the people of a workspace: the Team page, and the employee pickers of pages that work on other people's
# time and approvals.
USER_PICKERS = ("team.view", "team.add", "team.edit", "timesheet.view_all", "timesheet.add_all", "approvals.view_all")


class UserViewSet(viewsets.ModelViewSet):
    serializer_class = UserSerializer
    permission_classes = [permissions.IsAuthenticated, ActionPermissions]
    lookup_field = 'id'
    action_permissions = {
        "list": USER_PICKERS,
        "retrieve": USER_PICKERS,
        "create": "team.add",
        "update": "team.edit",
        "partial_update": "team.edit",
        "destroy": "team.delete",
        "toggle_active": "team.delete",
    }
    action_permission_messages = {
        "list": "You don't have permission to view users.",
        "create": "You don't have permission to add users.",
        "update": "You don't have permission to edit users.",
        "partial_update": "You don't have permission to edit users.",
        "destroy": "You don't have permission to remove users.",
        "toggle_active": "You don't have permission to deactivate users.",
    }

    def permission_workspace_of(self, target):
        """The workspace a change to `target` is checked in: the one asked for, else one the caller shares with them."""
        memberships = WorkspaceMember.objects.filter(user=target)
        asked = self.request.query_params.get('workspace')
        if asked:
            return asked if memberships.filter(workspace_id=asked).exists() else None
        mine = WorkspaceMember.objects.filter(user=self.request.user, is_active=True).values_list('workspace_id', flat=True)
        return memberships.filter(workspace_id__in=mine).values_list('workspace_id', flat=True).first()

    def _guard_administrator(self, target):
        """Changing, deactivating or removing an administrator needs "Manage permissions" (so nobody with only
        "Edit users" can take over an administrator's account), and nobody removes themselves."""
        actor = self.request.user
        if actor.is_superuser:
            return
        if target.is_superuser:
            raise PermissionDenied("Only a superuser can change a superuser's account.")
        workspace_id = self.permission_workspace_of(target)
        if target.pk == actor.pk and self.action in ("destroy", "toggle_active"):
            raise PermissionDenied("You can't remove or deactivate your own account.")
        if target.pk == actor.pk:
            return
        from user_permissions.models import UserPermission
        # An account is global: being an administrator in ANY organization protects it, and the caller needs
        # "Manage permissions" in each of those organizations (not only in the one this request is checked in).
        admin_of = set(UserPermission.objects.filter(user=target, group__is_system=True)
                       .values_list("workspace_id", flat=True))
        if any(not has_perm(actor, ws, "team.manage_permissions") for ws in admin_of):
            raise PermissionDenied("Only someone who manages permissions can change an administrator.")
        # Accounts that also belong to another organization can only be changed by a superuser.
        if WorkspaceMember.objects.filter(user=target).exclude(workspace_id=workspace_id).exists():
            raise PermissionDenied("This user also belongs to another organization. Ask a superuser.")

    def _guard_email_change(self, target, new_email):
        """The login email is how an account is recovered (forgot password): changing someone else's needs
        "Manage permissions", so "Edit users" alone can't take an account over."""
        actor = self.request.user
        if not new_email or new_email.strip().lower() == (target.email or "").lower():
            return False
        if actor.is_superuser or target.pk == actor.pk:
            return True
        if not has_perm(actor, self.permission_workspace_of(target), "team.manage_permissions"):
            raise PermissionDenied("Only someone who manages permissions can change another user's email.")
        return True

    def paginate_queryset(self, queryset):
        if self.request.query_params.get('pagination') == 'false':
            return None
        return super().paginate_queryset(queryset)

    def get_queryset(self):
        user = self.request.user
        # Base queryset: only active users and not deleted
        queryset = User.objects.filter(is_active=True, is_deleted=False)

        if user.is_superuser:
            workspace_id = self.request.query_params.get('workspace')
            if not workspace_id:
                raise serializers.ValidationError({"workspace": "Workspace parameter is required for superusers."})
            
            # Filter users belonging to this workspace
            member_ids = WorkspaceMember.objects.filter(workspace_id=workspace_id).values_list('user_id', flat=True)
            queryset = queryset.filter(id__in=member_ids)
        else:
            workspace_ids = get_user_workspace_ids(user)
            member_ids = WorkspaceMember.objects.filter(
                workspace_id__in=workspace_ids
            ).values_list('user_id', flat=True)
            queryset = queryset.filter(id__in=member_ids)
            
            # Optional: allow further filtering
            workspace_id = self.request.query_params.get('workspace')
            if workspace_id:
                 # Ensure user belongs to this workspace
                 if str(workspace_id) in [str(wid) for wid in workspace_ids]:
                     member_ids = WorkspaceMember.objects.filter(workspace_id=workspace_id).values_list('user_id', flat=True)
                     queryset = queryset.filter(id__in=member_ids)

        return queryset

    def perform_create(self, serializer):
        creator = self.request.user

        # Determine workspace context
        workspace = None
        if creator.is_superuser:
            # Superuser can manually assign workspace via payload

            workspace_id = self.request.data.get('workspace')
            if workspace_id:
                workspace = Workspace.objects.filter(id=workspace_id).first()
            else:
                raise serializers.ValidationError("Workspace is required for superuser.")
        else:
            # Regular users use their own workspace context
            workspace = get_user_primary_workspace(creator)
        require(creator, workspace.id if workspace else None, "team.add", "You don't have permission to add users.")

        # Create new user
        email = serializer.validated_data.get("email").strip().lower()
        serializer.validated_data["username"] = email

        new_user = serializer.save(is_active=True, primary_workspace=workspace)

        # Add to workspace as 'user' (default)
        WorkspaceMember.objects.create(
            workspace=workspace,
            user=new_user,
            role='user'
        )

        # Log activity
        log_activity(creator, "CREATE", "User", new_user.id, request=self.request)

    def perform_destroy(self, instance):
        """
        Soft-delete a user: revoke login access everywhere, but only remove
        them from the ONE workspace this delete was scoped to (a user
        belongs to a single workspace; deleting them from a different
        workspace requires switching into that workspace first) — never
        touch any historical record. TimeEntry/TimeEntryApproval/etc.
        dereference `.user` via Django's unfiltered base manager (not the
        soft-delete-filtered `objects` manager), so past entries and reports
        keep resolving the user and their frozen historical rate/cost data
        untouched — nothing else needs to change for those to keep working.
        """
        self._guard_administrator(instance)
        admin = self.request.user
        workspace_id = self.request.query_params.get('workspace')

        if not workspace_id and not admin.is_superuser:
            # Scope to the workspace this admin actually shares with the
            # target user, rather than every WorkspaceMember row that user
            # happens to have.
            admin_workspace_ids = get_user_workspace_ids(admin)
            workspace_id = WorkspaceMember.objects.filter(
                user=instance, workspace_id__in=admin_workspace_ids
            ).values_list('workspace_id', flat=True).first()

        with transaction.atomic():
            instance.is_active = False
            instance.is_deleted = True
            instance.deleted_at = timezone.now()
            instance.save(update_fields=['is_active', 'is_deleted', 'deleted_at'])

            # "Removed from all projects" — scoped to this one workspace only,
            # so this can never reach into a different workspace the user
            # might belong to. Stops them appearing in every field-ticket/
            # timesheet user picker, which already filters out soft-deleted
            # UserProjectRole rows.
            if workspace_id:
                UserProjectRole.objects.filter(user=instance, workspace_id=workspace_id).update(
                    is_deleted=True, deleted_at=timezone.now()
                )
                WorkspaceMember.objects.filter(user=instance, workspace_id=workspace_id).update(
                    is_deleted=True, deleted_at=timezone.now()
                )

            _blacklist_all_tokens_for(instance, request=self.request)

        log_activity(self.request.user, "DELETE", "User", instance.id, request=self.request)

    @action(
        detail=True, methods=['post'], url_path='reactivate',
        permission_classes=[permissions.IsAuthenticated, IsSuperUser],
    )
    def reactivate(self, request, id=None):
        """
        Undo a soft-delete. Restricted to Django superusers only — a
        workspace admin can delete a user but cannot bring them back on
        their own, so removal isn't trivially reversible by whoever removed
        them. Does not restore their old workspace/project assignments;
        those must be re-added explicitly since the user may return with a
        different role or to a different workspace.
        """
        user = get_object_or_404(User.all_objects, id=id)
        user.is_active = True
        user.is_deleted = False
        user.deleted_at = None
        user.save(update_fields=['is_active', 'is_deleted', 'deleted_at'])

        log_activity(request.user, "REACTIVATE", "User", user.id, request=request)
        return Response({"status": "User has been reactivated."}, status=status.HTTP_200_OK)

    # ✅ Endpoint to deactivate or activate a user
    @action(detail=True, methods=['post'], url_path='toggle-active')
    def toggle_active(self, request, id=None):
        user = self.get_object()
        self._guard_administrator(user)
        user.is_active = not user.is_active
        user.save()

        status_str = "activated" if user.is_active else "deactivated"
        log_activity(request.user, status_str.upper(), "User", user.id, request=self.request)

        # 🚫 Blacklist all JWT tokens for this user
        if not user.is_active:
            try:
                tokens = OutstandingToken.objects.filter(user=user)
                for token in tokens:
                    BlacklistedToken.objects.get_or_create(token=token)
                tokens.delete()
            except Exception as e:
                log_error(self.request, e, {"context": f"Error while blacklisting tokens for {user}: {e}"})
                print(f"Error while blacklisting tokens for {user}: {e}")

        return Response({"status": f"User has been {status_str}."}, status=status.HTTP_200_OK)


    def perform_update(self, serializer):
        self._guard_administrator(serializer.instance)
        # Ensure username always matches email
        email = serializer.validated_data.get("email")
        email_changed = self._guard_email_change(serializer.instance, email)
        if email:
            serializer.validated_data["username"] = email.lower()

        instance = serializer.save()
        if email_changed and instance.pk != self.request.user.pk:
            # Sessions opened under the old email end: whoever had them has to sign in again.
            _blacklist_all_tokens_for(instance, request=self.request)
        log_activity(self.request.user, "UPDATE", "User", instance.id, request=self.request)


class EmailLoginView(TokenObtainPairView):
    serializer_class = EmailTokenObtainPairSerializer
    # Brute force / credential stuffing: limited per client IP and per email (users/throttles.py).
    throttle_classes = [LoginIPThrottle, LoginEmailThrottle]


class RegisterView(generics.CreateAPIView):
    """
    Create a user + workspace membership (the Team / Organizations "add member" forms).

    Superusers may create users anywhere. Everyone else needs the "Add users" permission (team.add) in the workspace
    they are creating the user in, and "Manage permissions" to make them an administrator.
    """
    serializer_class = RegisterSerializer
    permission_classes = [permissions.IsAuthenticated]

    def perform_create(self, serializer):
        actor = self.request.user
        if not actor.is_superuser:
            workspace_id = serializer.validated_data.get("workspace_id")
            if workspace_id:  # without one, the serializer itself rejects a non-superuser
                from user_permissions.access import has_perm
                from user_permissions.models import PermissionGroup

                if not has_perm(actor, workspace_id, "team.add"):
                    raise PermissionDenied("You don't have permission to add users to this workspace.")
                group_id = serializer.validated_data.get("permission_group")
                makes_admin = (
                    PermissionGroup.objects.filter(id=group_id, is_system=True).exists() if group_id
                    else serializer.validated_data.get("role", "user") == "admin"
                )
                if makes_admin and not has_perm(actor, workspace_id, "team.manage_permissions"):
                    raise PermissionDenied("Only someone who manages permissions can add an administrator.")

        user = self.request.user if self.request.user.is_authenticated else None
        new_user = serializer.save()
        if user:
            log_activity(user, "CREATE", "User", new_user.id, request=self.request)
        else:
            log_activity(new_user, "REGISTER", "User", new_user.id, request=self.request)



class ForgotPasswordView(APIView):
    """
    POST /api/auth/forgot-password/  { "email": "..." }

    Always returns the same generic response whether or not the email
    matches an account, so this endpoint can't be used to enumerate
    registered users. Throttled per-IP so it can't be used to spam
    someone's inbox with reset emails.
    """

    permission_classes = [permissions.AllowAny]
    throttle_classes = [ForgotPasswordIPThrottle, ForgotPasswordEmailThrottle]
    GENERIC_MESSAGE = "If an account exists for that email, we've sent password reset instructions."

    def post(self, request):
        serializer = ForgotPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"].strip().lower()

        user = User.objects.filter(email__iexact=email, is_active=True, is_deleted=False).first()
        if user:
            ttl_minutes = settings.PASSWORD_RESET_TIMEOUT_MINUTES
            reset_token = PasswordResetToken.issue_for_user(user, ttl_minutes=ttl_minutes)
            reset_url = f"{settings.FRONTEND_URL.rstrip('/')}/reset-password?token={reset_token.token}"

            try:
                send_password_reset_email(user, reset_url, ttl_minutes)
                log_activity(user, "PASSWORD_RESET_REQUEST", "User", user.id, request=request)
            except Exception as e:
                log_error(request, e, {"context": f"Failed to send password reset email to {email}"})

        return Response({"message": self.GENERIC_MESSAGE}, status=status.HTTP_200_OK)


class ResetPasswordConfirmView(APIView):
    """POST /api/auth/reset-password/  { "token": "...", "password": "...", "confirm_password": "..." }"""

    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = ResetPasswordConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        reset_token = serializer.validated_data["reset_token"]
        user = reset_token.user

        user.set_password(serializer.validated_data["password"])
        user.save(update_fields=["password"])

        reset_token.used_at = timezone.now()
        reset_token.save(update_fields=["used_at"])

        _blacklist_all_tokens_for(user, request=request)
        log_activity(user, "PASSWORD_RESET", "User", user.id, request=request)

        try:
            send_password_changed_email(user)
        except Exception as e:
            log_error(request, e, {"context": f"Failed to send password-changed email to {user.email}"})

        return Response(
            {"message": "Your password has been reset. You can now log in with your new password."},
            status=status.HTTP_200_OK,
        )


class ChangePasswordView(APIView):
    """PUT /api/auth/change-password/  { old_password, new_password, confirm_password } — requires auth."""

    permission_classes = [permissions.IsAuthenticated]

    def put(self, request):
        serializer = ChangePasswordSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)

        user = request.user
        user.set_password(serializer.validated_data["new_password"])
        user.save(update_fields=["password"])
        # Sessions opened with the old password end (a stolen refresh token stops working); the access token
        # this browser holds keeps working until it expires, then the user signs in with the new password.
        _blacklist_all_tokens_for(user, request=request)

        log_activity(user, "PASSWORD_CHANGE", "User", user.id, request=request)

        try:
            send_password_changed_email(user)
        except Exception as e:
            log_error(request, e, {"context": f"Failed to send password-changed email to {user.email}"})

        return Response({"message": "Password changed successfully."}, status=status.HTTP_200_OK)