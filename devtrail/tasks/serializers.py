from rest_framework import serializers
from .models import Task, TaskAnalysis, ProductAnswer


class ProductAnswerSerializer(serializers.ModelSerializer):
    answered_by_username = serializers.CharField(source='answered_by.username', read_only=True)

    class Meta:
        model = ProductAnswer
        fields = ['id', 'question', 'answer', 'answered_by_username', 'answered_at']
        read_only_fields = ['id', 'answered_by_username', 'answered_at']


class TaskAnalysisSerializer(serializers.ModelSerializer):
    answers = ProductAnswerSerializer(many=True, read_only=True)

    class Meta:
        model = TaskAnalysis
        fields = [
            'id', 'identified_repos', 'inaccessible_repos',
            'summary', 'requirements', 'acceptance_criteria',
            'gaps', 'risks', 'product_questions',
            'answers', 'created_at', 'updated_at',
        ]
        read_only_fields = fields


class TaskSerializer(serializers.ModelSerializer):
    created_by_username = serializers.CharField(source='created_by.username', read_only=True)
    analysis = TaskAnalysisSerializer(read_only=True)

    class Meta:
        model = Task
        fields = [
            'id', 'project', 'jira_id', 'shortcut_story_id', 'shortcut_story_url',
            'title', 'description', 'attachment', 'status', 'error_message',
            'created_by_username', 'analysis', 'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'status', 'error_message', 'created_by_username',
            'analysis', 'created_at', 'updated_at',
        ]

    def validate_description(self, value):
        if len(value.strip()) < 10:
            raise serializers.ValidationError("Description must be at least 10 characters.")
        return value.strip()


class TaskListSerializer(serializers.ModelSerializer):
    """Compact serializer for list views — no analysis detail."""
    created_by_username = serializers.CharField(source='created_by.username', read_only=True)
    has_analysis = serializers.SerializerMethodField()

    class Meta:
        model = Task
        fields = [
            'id', 'jira_id', 'title', 'description', 'status',
            'created_by_username', 'has_analysis', 'created_at',
        ]
        read_only_fields = fields

    def get_has_analysis(self, obj):
        return hasattr(obj, 'analysis') and obj.analysis is not None


class SubmitAnswerSerializer(serializers.Serializer):
    """Submit product team answers to AI-generated questions."""
    answers = serializers.ListField(
        child=serializers.DictField(child=serializers.CharField()),
        min_length=1,
    )

    def validate_answers(self, value):
        for item in value:
            if 'question' not in item or 'answer' not in item:
                raise serializers.ValidationError(
                    "Each answer must have 'question' and 'answer' keys."
                )
            if not item['answer'].strip():
                raise serializers.ValidationError("Answer cannot be empty.")
        return value
