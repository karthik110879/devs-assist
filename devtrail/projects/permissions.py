from rest_framework.permissions import BasePermission
from .models import ProjectMember


class IsProjectMember(BasePermission):
    """User must be a member of the project (any role)."""
    message = "You are not a member of this project."

    def has_permission(self, request, view):
        project_id = view.kwargs.get('project_id')
        if not project_id or not request.user or not request.user.is_authenticated:
            return False
        return ProjectMember.objects.filter(
            project_id=project_id,
            user=request.user,
            is_active=True,
        ).exists()


class IsProjectDeveloper(BasePermission):
    message = "Developer role required for this project."

    def has_permission(self, request, view):
        project_id = view.kwargs.get('project_id')
        if not project_id or not request.user or not request.user.is_authenticated:
            return False
        return ProjectMember.objects.filter(
            project_id=project_id,
            user=request.user,
            role='developer',
            is_active=True,
        ).exists()


class IsProjectQA(BasePermission):
    message = "QA role required for this project."

    def has_permission(self, request, view):
        project_id = view.kwargs.get('project_id')
        if not project_id or not request.user or not request.user.is_authenticated:
            return False
        return ProjectMember.objects.filter(
            project_id=project_id,
            user=request.user,
            role='qa',
            is_active=True,
        ).exists()


class IsProjectProduct(BasePermission):
    message = "Product role required for this project."

    def has_permission(self, request, view):
        project_id = view.kwargs.get('project_id')
        if not project_id or not request.user or not request.user.is_authenticated:
            return False
        return ProjectMember.objects.filter(
            project_id=project_id,
            user=request.user,
            role='product',
            is_active=True,
        ).exists()


class IsProjectDeveloperOrProduct(BasePermission):
    message = "Developer or Product role required for this project."

    def has_permission(self, request, view):
        project_id = view.kwargs.get('project_id')
        if not project_id or not request.user or not request.user.is_authenticated:
            return False
        return ProjectMember.objects.filter(
            project_id=project_id,
            user=request.user,
            role__in=('developer', 'product'),
            is_active=True,
        ).exists()


class IsProjectAdmin(BasePermission):
    """User must be the creator of the project (to manage members)."""
    message = "Only the project creator can manage members."

    def has_permission(self, request, view):
        project_id = view.kwargs.get('project_id')
        if not project_id or not request.user or not request.user.is_authenticated:
            return False
        from .models import Project
        return Project.objects.filter(
            id=project_id,
            created_by=request.user,
        ).exists()


class HasAdminRole(BasePermission):
    """User must have the 'admin' role in the project."""
    message = "Admin role required for this project."

    def has_permission(self, request, view):
        project_id = view.kwargs.get('project_id')
        if not project_id or not request.user or not request.user.is_authenticated:
            return False
        return ProjectMember.objects.filter(
            project_id=project_id,
            user=request.user,
            role='admin',
            is_active=True,
        ).exists()
