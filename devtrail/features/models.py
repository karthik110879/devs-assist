import uuid
from django.db import models
from django.conf import settings


class FeatureGroup(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey('projects.Project', on_delete=models.CASCADE, related_name='feature_groups')
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    order = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='created_feature_groups')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'feature_groups'
        ordering = ['order', 'name']
        unique_together = ('project', 'name')

    def __str__(self):
        return f"{self.project.name} / {self.name}"


class Feature(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    group = models.ForeignKey(FeatureGroup, on_delete=models.CASCADE, related_name='features')
    name = models.CharField(max_length=200)
    summary = models.TextField(blank=True)
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'features'
        ordering = ['order', 'name']
        unique_together = ('group', 'name')

    def __str__(self):
        return f"{self.group.name} / {self.name}"


class FeatureTestCase(models.Model):
    STATUS_PENDING = 'pending'
    STATUS_PASS = 'pass'
    STATUS_FAIL = 'fail'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_PASS, 'Pass'),
        (STATUS_FAIL, 'Fail'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    feature = models.ForeignKey(Feature, on_delete=models.CASCADE, related_name='test_cases')
    title = models.CharField(max_length=300)
    description = models.TextField(blank=True)
    steps = models.JSONField(default=list)
    expected_result = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'feature_test_cases'
        ordering = ['created_at']

    def __str__(self):
        return self.title


class FeatureClassificationReview(models.Model):
    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_REJECTED = 'rejected'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_APPROVED, 'Approved'),
        (STATUS_REJECTED, 'Rejected'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    task = models.OneToOneField('tasks.Task', on_delete=models.CASCADE, related_name='feature_classification')

    proposed_group_name = models.CharField(max_length=200)
    proposed_feature_name = models.CharField(max_length=200)
    proposed_summary_update = models.TextField(blank=True)
    proposed_test_cases = models.JSONField(default=list)
    is_new_group = models.BooleanField(default=False)
    is_new_feature = models.BooleanField(default=False)
    ai_confidence = models.CharField(max_length=10, blank=True)

    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    resolved_feature = models.ForeignKey(Feature, on_delete=models.SET_NULL, null=True, blank=True, related_name='classifications')
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='reviewed_classifications')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'feature_classification_reviews'
        ordering = ['-created_at']

    def __str__(self):
        return f"Classification({self.proposed_group_name}/{self.proposed_feature_name}, {self.status})"
