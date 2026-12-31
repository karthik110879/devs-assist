import uuid
from django.db import models
from django.conf import settings


class Task(models.Model):
    STATUS_PENDING = 'pending'
    STATUS_ANALYZING = 'analyzing'
    STATUS_COMPLETED = 'completed'
    STATUS_FAILED = 'failed'

    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_ANALYZING, 'Analyzing'),
        (STATUS_COMPLETED, 'Completed'),
        (STATUS_FAILED, 'Failed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        'projects.Project', on_delete=models.CASCADE, related_name='tasks'
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='tasks'
    )
    jira_id = models.CharField(max_length=50, blank=True)
    shortcut_story_id = models.CharField(max_length=50, blank=True)
    shortcut_story_url = models.URLField(blank=True)
    title = models.CharField(max_length=300, blank=True)
    description = models.TextField()
    attachment = models.FileField(upload_to='task_attachments/', blank=True, null=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    error_message = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'tasks'
        ordering = ['-created_at']

    def __str__(self):
        return f"Task({self.jira_id or self.id})"


class TaskAnalysis(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    task = models.OneToOneField(Task, on_delete=models.CASCADE, related_name='analysis')
    # Repos Claude identified as relevant
    identified_repos = models.JSONField(default=list)
    # Repos that could not be accessed (permission errors)
    inaccessible_repos = models.JSONField(default=list)
    # Structured AI output
    summary = models.TextField(blank=True)
    requirements = models.JSONField(default=list)
    acceptance_criteria = models.JSONField(default=list)
    gaps = models.JSONField(default=list)
    risks = models.JSONField(default=list)
    product_questions = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'task_analyses'

    def __str__(self):
        return f"Analysis(task={self.task_id})"


class ProductAnswer(models.Model):
    """Stores product team answers to AI-generated clarification questions."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    analysis = models.ForeignKey(TaskAnalysis, on_delete=models.CASCADE, related_name='answers')
    question = models.TextField()
    answer = models.TextField()
    answered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='product_answers'
    )
    answered_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'task_product_answers'
