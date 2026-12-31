from rest_framework import serializers
from django.contrib.auth import get_user_model
from .models import Project, ProjectMember, ROLE_CHOICES
from .constants import ROLES, TABS

User = get_user_model()


class ProjectSerializer(serializers.ModelSerializer):
    created_by_username = serializers.CharField(source='created_by.username', read_only=True)
    member_count = serializers.SerializerMethodField()

    class Meta:
        model = Project
        fields = ['id', 'name', 'description', 'created_by_username', 'member_count', 'is_active', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_by_username', 'member_count', 'created_at', 'updated_at']

    def get_member_count(self, obj):
        return obj.members.filter(is_active=True).count()


class ProjectMemberSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)
    email = serializers.CharField(source='user.email', read_only=True)
    full_name = serializers.SerializerMethodField()
    employee_number = serializers.CharField(source='user.employee_number', read_only=True)
    invited_by_username = serializers.CharField(source='invited_by.username', read_only=True)
    deactivated_by_username = serializers.CharField(source='deactivated_by.username', read_only=True, default=None)

    class Meta:
        model = ProjectMember
        fields = [
            'id', 'username', 'email', 'full_name', 'employee_number', 'role',
            'is_active', 'invited_by_username',
            'deactivated_by_username', 'joined_at', 'deactivated_at',
        ]
        read_only_fields = fields

    def get_full_name(self, obj):
        return f"{obj.user.first_name} {obj.user.last_name}".strip()


class AddMemberSerializer(serializers.Serializer):
    username = serializers.CharField()
    role = serializers.ChoiceField(choices=ROLE_CHOICES)

    def validate_username(self, value):
        try:
            user = User.objects.get(username=value)
        except User.DoesNotExist:
            raise serializers.ValidationError("No user found with this username.")
        self.context['target_user'] = user
        return value

    def validate(self, data):
        project = self.context.get('project')
        target_user = self.context.get('target_user')
        if project and target_user:
            if ProjectMember.objects.filter(project=project, user=target_user).exists():
                raise serializers.ValidationError(
                    f"{data['username']} is already a member of this project."
                )
        return data


class UpdateMemberRoleSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=ROLE_CHOICES)


class RoleListSerializer(serializers.Serializer):
    value = serializers.CharField()
    label = serializers.CharField()
    description = serializers.CharField()


class MyProjectSerializer(serializers.ModelSerializer):
    """Compact project+role view for the user's own profile."""
    project_id = serializers.UUIDField(source='project.id', read_only=True)
    name = serializers.CharField(source='project.name', read_only=True)
    description = serializers.CharField(source='project.description', read_only=True)
    role = serializers.CharField(read_only=True)
    joined_at = serializers.DateTimeField(read_only=True)

    class Meta:
        model = ProjectMember
        fields = ['project_id', 'name', 'description', 'role', 'joined_at']


class SelfEnrollSerializer(serializers.Serializer):
    """User joins a project themselves, choosing their role."""
    project_id = serializers.UUIDField()
    role = serializers.ChoiceField(choices=ROLE_CHOICES)

    def validate_project_id(self, value):
        try:
            project = Project.objects.get(id=value, is_active=True)
        except Project.DoesNotExist:
            raise serializers.ValidationError("Project not found or is not active.")
        self.context['project'] = project
        return value

    def validate(self, data):
        project = self.context.get('project')
        user = self.context.get('user')
        if project and user:
            existing = ProjectMember.objects.filter(project=project, user=user).first()
            if existing and existing.is_active:
                raise serializers.ValidationError("You are already an active member of this project.")
        return data
