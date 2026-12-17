from rest_framework import serializers
from .models import OrganizationAsset


class OrganizationAssetSerializer(serializers.ModelSerializer):
    project_name = serializers.CharField(source="project.name", read_only=True)
    workspace_name = serializers.CharField(source="workspace.name", read_only=True)

    class Meta:
        model = OrganizationAsset
        fields = "__all__"
        # Rates belong to the workspace; the old project link is read-only and no longer set.
        read_only_fields = ["id", "workspace", "project", "created_at"]

    def validate(self, data):
        charge_type = data.get("charge_type") or (self.instance.charge_type if self.instance else None)
        # The regular (RT) rate: from this request, else (a partial update) the one already saved.
        hourly_rate = data["hourly_rate"] if "hourly_rate" in data else (self.instance.hourly_rate if self.instance else None)
        if charge_type == "hourly" and not hourly_rate:
            raise serializers.ValidationError("Hourly assets require hourly_rate.")
        if charge_type == "percentage":
            # The percentage is kept in quantity_rate (25.88 = 25.88%).
            percent = data["quantity_rate"] if "quantity_rate" in data else (
                self.instance.quantity_rate if self.instance else None)
            if percent is None or not (0 < percent <= 100):
                raise serializers.ValidationError({"quantity_rate": "Enter a percentage between 0 and 100."})
            data["hourly_rate"] = None
        # Overtime / double-time rates are optional (blank = the regular rate) and only for hourly items.
        if charge_type != "hourly":
            data["overtime_rate"] = None
            data["double_time_rate"] = None

        # One name per workspace. Checked only for a new name (a new item, or a rename): items saved before rates
        # were workspace-wide may share a name until they're merged, and can still be edited.
        name = (data.get("name") or "").strip()
        if name:
            data["name"] = name
        workspace = self.instance.workspace if self.instance else self.context.get("workspace")
        renamed = self.instance is None or (name and name.casefold() != (self.instance.name or "").strip().casefold())
        if workspace is not None and name and renamed:
            qs = OrganizationAsset.objects.filter(workspace=workspace, name__iexact=name, is_deleted=False)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    {"name": "A rate or equipment item with this name already exists."}
                )
        return data
