from django.urls import path
from .views import (
    ProjectListCreateView,
    ProjectDetailView,
    ProjectMemberListView,
    ProjectMemberDetailView,
    ProjectMembershipView,
    ProjectTabView,
    ProjectMemberRosterView,
    RoleListView,
    DefaultTabView,
    UserMembershipListView,
    UserMembershipLeaveView,
)

urlpatterns = [
    # Roles reference
    path('roles/', RoleListView.as_view(), name='role-list'),

    # Authenticated user's memberships (profile screen)
    path('me/tabs/', DefaultTabView.as_view(), name='default-tabs'),
    path('me/memberships/', UserMembershipListView.as_view(), name='user-memberships'),
    path('me/memberships/<uuid:project_id>/leave/', UserMembershipLeaveView.as_view(), name='user-membership-leave'),

    # Project CRUD
    path('', ProjectListCreateView.as_view(), name='project-list'),
    path('<uuid:project_id>/', ProjectDetailView.as_view(), name='project-detail'),

    # Project member management (admin actions)
    path('<uuid:project_id>/members/', ProjectMemberListView.as_view(), name='project-members'),
    path('<uuid:project_id>/members/<int:user_id>/', ProjectMemberDetailView.as_view(), name='project-member-detail'),
    path('<uuid:project_id>/members/all/', ProjectMemberRosterView.as_view(), name='project-member-roster'),

    # Authenticated user's context within a project
    path('<uuid:project_id>/membership/', ProjectMembershipView.as_view(), name='project-membership'),
    path('<uuid:project_id>/tabs/', ProjectTabView.as_view(), name='project-tabs'),
]
