from rest_framework import serializers
from .models import TimeOffType, TimeOffRequest

class TimeOffTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = TimeOffType
        fields = '__all__'
        read_only_fields = ['workspace', 'created_by']  # set by the server, never moved between organizations

class TimeOffRequestSerializer(serializers.ModelSerializer):
    type_name = serializers.CharField(source='type.name', read_only=True)
    user_name = serializers.CharField(source='user.get_full_name', read_only=True)

    class Meta:
        model = TimeOffRequest
        fields = '__all__'
        # Who it's for, where, and the decision are set by the server (approve / reject actions), never sent.
        read_only_fields = ['workspace', 'user', 'status', 'reviewed_by', 'reviewer_comment', 'created_by']

    def validate_type(self, value):
        # Only a time-off type of an organization the requester belongs to.
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is not None and not user.is_superuser and not user.memberships.filter(
                workspace_id=value.workspace_id, is_active=True).exists():
            raise serializers.ValidationError("Choose one of your organization's time-off types.")
        return value
