from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .constants import ROLES, TABS
from .models import Project, ProjectMember
from .permissions import HasAdminRole, IsProjectMember
from .serializers import (
    AddMemberSerializer,
    MyProjectSerializer,
    ProjectMemberSerializer,
    ProjectSerializer,
    RoleListSerializer,
    SelfEnrollSerializer,
    UpdateMemberRoleSerializer,
)


class ProjectListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        project_ids = ProjectMember.objects.filter(
            user=request.user
        ).values_list('project_id', flat=True)
        created_ids = Project.objects.filter(
            created_by=request.user
        ).values_list('id', flat=True)
        all_ids = set(list(project_ids) + list(created_ids))
        projects = Project.objects.filter(id__in=all_ids, is_active=True)
        return Response(ProjectSerializer(projects, many=True).data)

    def post(self, request):
        serializer = ProjectSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        project = serializer.save(created_by=request.user)
        ProjectMember.objects.create(
            project=project,
            user=request.user,
            role='developer',
            invited_by=None,
        )
        return Response(ProjectSerializer(project).data, status=status.HTTP_201_CREATED)


class ProjectDetailView(APIView):
    permission_classes = [IsAuthenticated, IsProjectMember]

    def get(self, request, project_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        return Response(ProjectSerializer(project).data)

    def patch(self, request, project_id):
        project = get_object_or_404(Project, id=project_id)
        if project.created_by != request.user:
            return Response(
                {'error': 'Only the project creator can update project details.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        serializer = ProjectSerializer(project, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def delete(self, request, project_id):
        project = get_object_or_404(Project, id=project_id)
        if project.created_by != request.user:
            return Response(
                {'error': 'Only the project creator can delete this project.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        project.is_active = False
        project.save(update_fields=['is_active'])
        return Response({'message': 'Project deactivated.'}, status=status.HTTP_200_OK)


class ProjectMemberListView(APIView):
    permission_classes = [IsAuthenticated, IsProjectMember]

    def get(self, request, project_id):
        project = get_object_or_404(Project, id=project_id)
        members = project.members.filter(is_active=True).select_related('user', 'invited_by')
        return Response(ProjectMemberSerializer(members, many=True).data)

    def post(self, request, project_id):
        project = get_object_or_404(Project, id=project_id)
        if project.created_by != request.user:
            return Response(
                {'error': 'Only the project creator can add members.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        serializer = AddMemberSerializer(data=request.data, context={'project': project})
        serializer.is_valid(raise_exception=True)
        target_user = serializer.context['target_user']

        existing = ProjectMember.objects.filter(project=project, user=target_user).first()
        if existing:
            if existing.is_active:
                return Response(
                    {'error': f'{target_user.username} is already an active member of this project.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            existing.is_active = True
            existing.role = serializer.validated_data['role']
            existing.deactivated_by = None
            existing.deactivated_at = None
            existing.invited_by = request.user
            existing.save(update_fields=['is_active', 'role', 'deactivated_by', 'deactivated_at', 'invited_by'])
            return Response(ProjectMemberSerializer(existing).data, status=status.HTTP_200_OK)

        member = ProjectMember.objects.create(
            project=project,
            user=target_user,
            role=serializer.validated_data['role'],
            invited_by=request.user,
        )
        return Response(ProjectMemberSerializer(member).data, status=status.HTTP_201_CREATED)


class ProjectMemberDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, project_id, user_id):
        project = get_object_or_404(Project, id=project_id)
        if project.created_by != request.user:
            return Response(
                {'error': 'Only the project creator can change roles.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        member = get_object_or_404(ProjectMember, project=project, user_id=user_id)
        serializer = UpdateMemberRoleSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        member.role = serializer.validated_data['role']
        member.save(update_fields=['role'])
        return Response(ProjectMemberSerializer(member).data)

    def delete(self, request, project_id, user_id):
        project = get_object_or_404(Project, id=project_id)
        member = get_object_or_404(ProjectMember, project=project, user_id=user_id, is_active=True)
        is_creator = project.created_by == request.user
        is_self = str(request.user.id) == str(user_id)
        if not is_creator and not is_self:
            return Response(
                {'error': 'You do not have permission to deactivate this member.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        member.is_active = False
        member.deactivated_by = request.user
        member.deactivated_at = timezone.now()
        member.save(update_fields=['is_active', 'deactivated_by', 'deactivated_at'])
        return Response({'message': 'Member deactivated from project.'}, status=status.HTTP_200_OK)


class ProjectMembershipView(APIView):
    """Returns the authenticated user's role in the given project."""
    permission_classes = [IsAuthenticated, IsProjectMember]

    def get(self, request, project_id):
        member = get_object_or_404(ProjectMember, project_id=project_id, user=request.user)
        return Response({'project_id': str(project_id), 'role': member.role})


class ProjectTabView(APIView):
    """Returns the tabs the authenticated user can see for the given project, based on their role."""
    permission_classes = [IsAuthenticated, IsProjectMember]

    def get(self, request, project_id):
        member = get_object_or_404(ProjectMember, project_id=project_id, user=request.user, is_active=True)
        allowed_tabs = [t for t in TABS if member.role in t['allowed_roles']]
        return Response({
            'project_id': str(project_id),
            'role': member.role,
            'tabs': [{'key': t['key'], 'label': t['label']} for t in allowed_tabs],
        })


class ProjectMemberRosterView(APIView):
    """Returns all members (active and inactive) for admin-level visibility."""
    permission_classes = [IsAuthenticated, HasAdminRole]

    def get(self, request, project_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        members = project.members.select_related('user').order_by('joined_at')
        active = members.filter(is_active=True)
        inactive = members.filter(is_active=False)
        return Response({
            'total_active': active.count(),
            'total_inactive': inactive.count(),
            'members': ProjectMemberSerializer(members, many=True).data,
        })


class RoleListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(RoleListSerializer(ROLES, many=True).data)


class DefaultTabView(APIView):
    """Returns the default tabs shown before any project is selected. Dashboard is always visible."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        dashboard = next(t for t in TABS if t['key'] == 'dashboard')
        return Response({
            'project_id': None,
            'role': None,
            'tabs': [{'key': dashboard['key'], 'label': dashboard['label']}],
        })


class UserMembershipListView(APIView):
    """
    GET  — list all active project memberships for the authenticated user (profile screen).
    POST — join a project by choosing project_id and role (profile "+ add project").
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        memberships = ProjectMember.objects.filter(
            user=request.user, is_active=True, project__is_active=True
        ).select_related('project').order_by('joined_at')
        return Response(MyProjectSerializer(memberships, many=True).data)

    def post(self, request):
        serializer = SelfEnrollSerializer(
            data=request.data,
            context={'user': request.user},
        )
        serializer.is_valid(raise_exception=True)
        project = serializer.context['project']
        role = serializer.validated_data['role']

        existing = ProjectMember.objects.filter(project=project, user=request.user).first()
        if existing:
            existing.role = role
            existing.is_active = True
            existing.deactivated_at = None
            existing.deactivated_by = None
            existing.save()
            membership = existing
        else:
            membership = ProjectMember.objects.create(
                project=project,
                user=request.user,
                role=role,
                invited_by=None,
            )
        return Response(MyProjectSerializer(membership).data, status=status.HTTP_201_CREATED)


class UserMembershipLeaveView(APIView):
    """Soft-removes the authenticated user from a project."""
    permission_classes = [IsAuthenticated]

    def delete(self, request, project_id):
        membership = get_object_or_404(
            ProjectMember, project_id=project_id, user=request.user, is_active=True
        )
        membership.is_active = False
        membership.deactivated_by = request.user
        membership.deactivated_at = timezone.now()
        membership.save()
        return Response(status=status.HTTP_204_NO_CONTENT)
