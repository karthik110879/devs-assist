from django.contrib import admin
from .models import Task, TaskAnalysis, ProductAnswer


class TaskAnalysisInline(admin.StackedInline):
    model = TaskAnalysis
    readonly_fields = ['identified_repos', 'inaccessible_repos', 'summary', 'requirements',
                       'acceptance_criteria', 'gaps', 'risks', 'product_questions', 'created_at']
    extra = 0


@admin.register(Task)
class TaskAdmin(admin.ModelAdmin):
    list_display = ['id', 'jira_id', 'title', 'project', 'created_by', 'status', 'created_at']
    list_filter = ['status', 'project']
    search_fields = ['jira_id', 'title', 'description', 'created_by__username']
    readonly_fields = ['id', 'created_at', 'updated_at']
    inlines = [TaskAnalysisInline]


@admin.register(ProductAnswer)
class ProductAnswerAdmin(admin.ModelAdmin):
    list_display = ['id', 'analysis', 'answered_by', 'answered_at']
    readonly_fields = ['id', 'answered_at']
