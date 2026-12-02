from rest_framework import serializers

from .codes import CODE_RULES, is_valid_code, normalize_code, suggest_client_code
from .models import Client


class ClientSerializer(serializers.ModelSerializer):
    # Optional: left blank, the client gets a code made from its name (clients.codes).
    code = serializers.CharField(required=False, allow_blank=True, max_length=20)
    code_locked = serializers.SerializerMethodField()

    class Meta:
        model = Client
        fields = ['id', 'workspace', 'name', 'code', 'code_locked', 'contact_info', 'created_at']
        # Set from the caller's workspace on create (ClientViewSet.perform_create); a client never moves.
        read_only_fields = ['workspace']
        # The (workspace, code) uniqueness is checked in validate_code (with a readable message); DRF's own
        # unique-together check would make `code` required.
        validators = []

    def get_code_locked(self, obj):
        return obj.code_locked

    def _workspace_id(self):
        if self.instance is not None:
            return self.instance.workspace_id
        return self.context.get("workspace_id")

    def validate_code(self, value):
        code = normalize_code(value)
        if self.instance is not None and code != self.instance.code and self.instance.code_locked:
            raise serializers.ValidationError(
                f"The code {self.instance.code} is on approved purchase orders, so it can't be changed."
            )
        if not code:
            return code
        if not is_valid_code(code):
            raise serializers.ValidationError(CODE_RULES)
        workspace_id = self._workspace_id()
        if workspace_id:
            other = Client.all_objects.filter(workspace_id=workspace_id, code=code)
            if self.instance is not None:
                other = other.exclude(pk=self.instance.pk)
            other = other.first()
            if other:
                name = self.initial_data.get("name") or (self.instance.name if self.instance else "")
                free = suggest_client_code(name or code, workspace_id, exclude_client_id=getattr(self.instance, "pk", None))
                deleted = " (a deleted client)" if other.is_deleted else ""
                raise serializers.ValidationError(
                    f"Code {code} is already used by {other.name}{deleted}. Try {free}."
                )
        return code

    def update(self, instance, validated_data):
        # Clearing the code makes a new one from the (new) name, unless the code is locked.
        if "code" in validated_data and not validated_data["code"]:
            if instance.code_locked:
                validated_data.pop("code")
        return super().update(instance, validated_data)
