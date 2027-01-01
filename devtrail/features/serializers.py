from rest_framework import serializers
from .models import FeatureGroup, Feature, FeatureTestCase, FeatureClassificationReview


class FeatureTestCaseSerializer(serializers.ModelSerializer):
    class Meta:
        model = FeatureTestCase
        fields = ['id', 'title', 'description', 'steps', 'expected_result', 'status', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']


class FeatureSerializer(serializers.ModelSerializer):
    test_cases = FeatureTestCaseSerializer(many=True, read_only=True)
    test_case_count = serializers.SerializerMethodField()

    class Meta:
        model = Feature
        fields = ['id', 'name', 'summary', 'order', 'test_cases', 'test_case_count', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_test_case_count(self, obj):
        return obj.test_cases.count()


class FeatureListSerializer(serializers.ModelSerializer):
    test_case_count = serializers.SerializerMethodField()

    class Meta:
        model = Feature
        fields = ['id', 'name', 'summary', 'order', 'test_case_count', 'created_at', 'updated_at']
        read_only_fields = fields

    def get_test_case_count(self, obj):
        return obj.test_cases.count()


class FeatureGroupSerializer(serializers.ModelSerializer):
    features = FeatureListSerializer(many=True, read_only=True)
    feature_count = serializers.SerializerMethodField()

    class Meta:
        model = FeatureGroup
        fields = ['id', 'name', 'description', 'order', 'features', 'feature_count', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_feature_count(self, obj):
        return obj.features.count()


class ClassificationReviewSerializer(serializers.ModelSerializer):
    task_title = serializers.CharField(source='task.title', read_only=True)
    task_id = serializers.UUIDField(source='task.id', read_only=True)

    class Meta:
        model = FeatureClassificationReview
        fields = [
            'id', 'task_id', 'task_title',
            'proposed_group_name', 'proposed_feature_name',
            'proposed_summary_update', 'proposed_test_cases',
            'is_new_group', 'is_new_feature', 'ai_confidence',
            'status', 'resolved_feature', 'reviewed_by',
            'reviewed_at', 'rejection_reason', 'created_at',
        ]
        read_only_fields = fields


class ApproveClassificationSerializer(serializers.Serializer):
    group_name = serializers.CharField(max_length=200)
    feature_name = serializers.CharField(max_length=200)
    summary_update = serializers.CharField(allow_blank=True, default='')
    test_cases = serializers.ListField(child=serializers.DictField(), default=list)


class RejectClassificationSerializer(serializers.Serializer):
    reason = serializers.CharField(allow_blank=True, default='')
