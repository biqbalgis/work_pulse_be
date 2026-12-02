from rest_framework import serializers
from .models import Tag, TimeEntryTag

class TagSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tag
        fields = '__all__'
        # Set by the server (the caller's workspace and account), never sent: a PATCH can't move a tag into
        # another organization or forge who made it.
        read_only_fields = ['workspace', 'created_by']

class TimeEntryTagSerializer(serializers.ModelSerializer):
    class Meta:
        model = TimeEntryTag
        fields = '__all__'
