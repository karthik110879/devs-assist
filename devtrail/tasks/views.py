import threading

from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from projects.models import Project, ProjectMember
from .models import Task, TaskAnalysis, ProductAnswer
from .serializers import (
    TaskSerializer,
    TaskListSerializer,
    SubmitAnswerSerializer,
)
from .services import analyse_task, fetch_shortcut_story, parse_shortcut_story_id


def _user_in_project(user, project):
    """Check user is an active member of the project."""
    return ProjectMember.objects.filter(
        project=project, user=user, is_active=True
    ).exists() or project.created_by == user


def _run_analysis_async(task):
    """Run analysis in a background thread so the POST returns immediately."""
    t = threading.Thread(target=analyse_task, args=(task,), daemon=True)
    t.start()


class ProjectTaskListView(APIView):
    """
    GET  — list all tasks for a project.
    POST — create a new task and trigger analysis immediately.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, project_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        if not _user_in_project(request.user, project):
            return Response({'error': 'You are not a member of this project.'}, status=status.HTTP_403_FORBIDDEN)
        tasks = Task.objects.filter(project=project).select_related('created_by').prefetch_related('analysis')
        return Response(TaskListSerializer(tasks, many=True).data)

    def post(self, request, project_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        if not _user_in_project(request.user, project):
            return Response({'error': 'You are not a member of this project.'}, status=status.HTTP_403_FORBIDDEN)

        if not request.user.github_access_token:
            return Response(
                {'error': 'GitHub is not connected. Connect GitHub from your profile to enable story analysis.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = TaskSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        task = serializer.save(project=project, created_by=request.user)

        # Fire analysis in the background — returns 202 immediately
        _run_analysis_async(task)

        return Response(TaskSerializer(task).data, status=status.HTTP_202_ACCEPTED)


class TaskDetailView(APIView):
    """
    GET    — get task with full analysis.
    DELETE — delete task (creator only).
    """
    permission_classes = [IsAuthenticated]

    def _get_task(self, request, project_id, task_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        if not _user_in_project(request.user, project):
            return None, Response({'error': 'You are not a member of this project.'}, status=status.HTTP_403_FORBIDDEN)
        task = get_object_or_404(Task, id=task_id, project=project)
        return task, None

    def get(self, request, project_id, task_id):
        task, err = self._get_task(request, project_id, task_id)
        if err:
            return err
        return Response(TaskSerializer(task).data)

    def delete(self, request, project_id, task_id):
        task, err = self._get_task(request, project_id, task_id)
        if err:
            return err
        if task.created_by != request.user:
            return Response({'error': 'Only the task creator can delete it.'}, status=status.HTTP_403_FORBIDDEN)
        task.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class TaskRegenerateView(APIView):
    """Re-run analysis for a task (useful after answering product questions)."""
    permission_classes = [IsAuthenticated]

    def post(self, request, project_id, task_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        if not _user_in_project(request.user, project):
            return Response({'error': 'You are not a member of this project.'}, status=status.HTTP_403_FORBIDDEN)
        task = get_object_or_404(Task, id=task_id, project=project)

        if task.status == Task.STATUS_ANALYZING:
            return Response({'error': 'Analysis is already in progress.'}, status=status.HTTP_400_BAD_REQUEST)

        _run_analysis_async(task)
        return Response({'message': 'Analysis re-triggered.', 'task_id': str(task.id)}, status=status.HTTP_202_ACCEPTED)


class TaskProductAnswersView(APIView):
    """
    POST — save product team answers to the AI-generated questions.
           Replaces all previous answers for this analysis.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, project_id, task_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        if not _user_in_project(request.user, project):
            return Response({'error': 'You are not a member of this project.'}, status=status.HTTP_403_FORBIDDEN)

        task = get_object_or_404(Task, id=task_id, project=project)
        analysis = getattr(task, 'analysis', None)
        if not analysis:
            return Response({'error': 'No analysis found for this task. Run analysis first.'}, status=status.HTTP_404_NOT_FOUND)

        serializer = SubmitAnswerSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Replace existing answers
        ProductAnswer.objects.filter(analysis=analysis).delete()
        created = []
        for item in serializer.validated_data['answers']:
            ans = ProductAnswer.objects.create(
                analysis=analysis,
                question=item['question'],
                answer=item['answer'],
                answered_by=request.user,
            )
            created.append(ans)

        return Response(
            {'message': f'{len(created)} answer(s) saved.', 'task_id': str(task.id)},
            status=status.HTTP_200_OK,
        )


class TaskStatusView(APIView):
    """Lightweight poll endpoint — returns only task id + status + error."""
    permission_classes = [IsAuthenticated]

    def get(self, request, project_id, task_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        if not _user_in_project(request.user, project):
            return Response({'error': 'You are not a member of this project.'}, status=status.HTTP_403_FORBIDDEN)
        task = get_object_or_404(Task, id=task_id, project=project)
        return Response({
            'task_id': str(task.id),
            'status': task.status,
            'error_message': task.error_message or None,
        })


class ShortcutStoryPreviewView(APIView):
    """
    GET /api/tasks/shortcut/preview/?url=<shortcut_url_or_story_id>

    Fetches a Shortcut story and returns its title + description so the
    frontend can pre-fill the task creation form before the user clicks Analyse.
    Does not create a task.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        raw = request.query_params.get('url', '').strip()
        if not raw:
            return Response(
                {'error': 'Provide a Shortcut story URL or story ID as ?url='},
                status=status.HTTP_400_BAD_REQUEST,
            )

        story_id = parse_shortcut_story_id(raw)
        if not story_id:
            return Response(
                {'error': 'Could not extract a story ID from the value provided. '
                          'Paste the full Shortcut story URL or just the numeric story ID.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            story = fetch_shortcut_story(request.user, story_id)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(story)
