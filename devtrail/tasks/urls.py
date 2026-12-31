from django.urls import path
from .views import (
    ProjectTaskListView,
    TaskDetailView,
    TaskRegenerateView,
    TaskProductAnswersView,
    TaskStatusView,
    ShortcutStoryPreviewView,
)

urlpatterns = [
    # Shortcut story preview (no project context needed — user-level)
    path('shortcut/preview/', ShortcutStoryPreviewView.as_view(), name='shortcut-preview'),

    # List / create tasks for a project
    path('<uuid:project_id>/tasks/', ProjectTaskListView.as_view(), name='project-tasks'),

    # Task detail
    path('<uuid:project_id>/tasks/<uuid:task_id>/', TaskDetailView.as_view(), name='task-detail'),

    # Poll task status (lightweight, for frontend polling)
    path('<uuid:project_id>/tasks/<uuid:task_id>/status/', TaskStatusView.as_view(), name='task-status'),

    # Re-trigger analysis
    path('<uuid:project_id>/tasks/<uuid:task_id>/regenerate/', TaskRegenerateView.as_view(), name='task-regenerate'),

    # Save product team answers
    path('<uuid:project_id>/tasks/<uuid:task_id>/answers/', TaskProductAnswersView.as_view(), name='task-answers'),
]
