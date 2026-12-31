from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from projects.models import Project, ProjectMember
from .models import FeatureGroup, Feature, FeatureTestCase, FeatureClassificationReview
from .serializers import (
    FeatureGroupSerializer,
    FeatureSerializer,
    FeatureTestCaseSerializer,
    ClassificationReviewSerializer,
    ApproveClassificationSerializer,
    RejectClassificationSerializer,
)


def _user_in_project(user, project):
    return ProjectMember.objects.filter(
        project=project, user=user, is_active=True
    ).exists() or project.created_by == user


class FeatureGroupListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, project_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        if not _user_in_project(request.user, project):
            return Response({'error': 'You are not a member of this project.'}, status=status.HTTP_403_FORBIDDEN)
        groups = FeatureGroup.objects.filter(project=project).prefetch_related('features__test_cases')
        return Response(FeatureGroupSerializer(groups, many=True).data)

    def post(self, request, project_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        if not _user_in_project(request.user, project):
            return Response({'error': 'You are not a member of this project.'}, status=status.HTTP_403_FORBIDDEN)
        serializer = FeatureGroupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        group = serializer.save(project=project, created_by=request.user)
        return Response(FeatureGroupSerializer(group).data, status=status.HTTP_201_CREATED)


class FeatureGroupDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def _get_group(self, request, project_id, group_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        if not _user_in_project(request.user, project):
            return None, Response({'error': 'You are not a member of this project.'}, status=status.HTTP_403_FORBIDDEN)
        group = get_object_or_404(FeatureGroup, id=group_id, project=project)
        return group, None

    def get(self, request, project_id, group_id):
        group, err = self._get_group(request, project_id, group_id)
        if err:
            return err
        return Response(FeatureGroupSerializer(group).data)

    def patch(self, request, project_id, group_id):
        group, err = self._get_group(request, project_id, group_id)
        if err:
            return err
        serializer = FeatureGroupSerializer(group, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def delete(self, request, project_id, group_id):
        group, err = self._get_group(request, project_id, group_id)
        if err:
            return err
        group.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class FeatureListView(APIView):
    permission_classes = [IsAuthenticated]

    def _get_group(self, request, project_id, group_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        if not _user_in_project(request.user, project):
            return None, Response({'error': 'You are not a member of this project.'}, status=status.HTTP_403_FORBIDDEN)
        group = get_object_or_404(FeatureGroup, id=group_id, project=project)
        return group, None

    def get(self, request, project_id, group_id):
        group, err = self._get_group(request, project_id, group_id)
        if err:
            return err
        features = group.features.prefetch_related('test_cases')
        return Response(FeatureSerializer(features, many=True).data)

    def post(self, request, project_id, group_id):
        group, err = self._get_group(request, project_id, group_id)
        if err:
            return err
        serializer = FeatureSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        feature = serializer.save(group=group)
        return Response(FeatureSerializer(feature).data, status=status.HTTP_201_CREATED)


class FeatureDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def _get_feature(self, request, project_id, group_id, feature_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        if not _user_in_project(request.user, project):
            return None, Response({'error': 'You are not a member of this project.'}, status=status.HTTP_403_FORBIDDEN)
        group = get_object_or_404(FeatureGroup, id=group_id, project=project)
        feature = get_object_or_404(Feature, id=feature_id, group=group)
        return feature, None

    def get(self, request, project_id, group_id, feature_id):
        feature, err = self._get_feature(request, project_id, group_id, feature_id)
        if err:
            return err
        return Response(FeatureSerializer(feature).data)

    def patch(self, request, project_id, group_id, feature_id):
        feature, err = self._get_feature(request, project_id, group_id, feature_id)
        if err:
            return err
        serializer = FeatureSerializer(feature, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def delete(self, request, project_id, group_id, feature_id):
        feature, err = self._get_feature(request, project_id, group_id, feature_id)
        if err:
            return err
        feature.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class FeatureTestCaseListView(APIView):
    permission_classes = [IsAuthenticated]

    def _get_feature(self, request, project_id, group_id, feature_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        if not _user_in_project(request.user, project):
            return None, Response({'error': 'You are not a member of this project.'}, status=status.HTTP_403_FORBIDDEN)
        group = get_object_or_404(FeatureGroup, id=group_id, project=project)
        feature = get_object_or_404(Feature, id=feature_id, group=group)
        return feature, None

    def get(self, request, project_id, group_id, feature_id):
        feature, err = self._get_feature(request, project_id, group_id, feature_id)
        if err:
            return err
        return Response(FeatureTestCaseSerializer(feature.test_cases.all(), many=True).data)

    def post(self, request, project_id, group_id, feature_id):
        feature, err = self._get_feature(request, project_id, group_id, feature_id)
        if err:
            return err
        serializer = FeatureTestCaseSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        tc = serializer.save(feature=feature)
        return Response(FeatureTestCaseSerializer(tc).data, status=status.HTTP_201_CREATED)


class ClassificationReviewListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, project_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        if not _user_in_project(request.user, project):
            return Response({'error': 'You are not a member of this project.'}, status=status.HTTP_403_FORBIDDEN)
        reviews = FeatureClassificationReview.objects.filter(
            task__project=project,
            status=FeatureClassificationReview.STATUS_PENDING,
        ).select_related('task')
        return Response(ClassificationReviewSerializer(reviews, many=True).data)


class ClassificationReviewApproveView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, project_id, review_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        if not _user_in_project(request.user, project):
            return Response({'error': 'You are not a member of this project.'}, status=status.HTTP_403_FORBIDDEN)

        review = get_object_or_404(
            FeatureClassificationReview,
            id=review_id,
            task__project=project,
            status=FeatureClassificationReview.STATUS_PENDING,
        )

        serializer = ApproveClassificationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        group, _ = FeatureGroup.objects.get_or_create(
            project=project,
            name=data['group_name'],
            defaults={'created_by': request.user},
        )

        feature, created = Feature.objects.get_or_create(
            group=group,
            name=data['feature_name'],
        )

        if data['summary_update']:
            if created or not feature.summary:
                feature.summary = data['summary_update']
            else:
                feature.summary = feature.summary + '\n\n' + data['summary_update']
            feature.save(update_fields=['summary', 'updated_at'])

        for tc_data in data['test_cases']:
            FeatureTestCase.objects.create(
                feature=feature,
                title=tc_data.get('title', ''),
                description=tc_data.get('description', ''),
                steps=tc_data.get('steps', []),
                expected_result=tc_data.get('expected_result', ''),
            )

        review.status = FeatureClassificationReview.STATUS_APPROVED
        review.resolved_feature = feature
        review.reviewed_by = request.user
        review.reviewed_at = timezone.now()
        review.save(update_fields=['status', 'resolved_feature', 'reviewed_by', 'reviewed_at', 'updated_at'])

        return Response({
            'message': f'Classification approved. Feature "{feature.name}" updated.',
            'feature_id': str(feature.id),
            'group_id': str(group.id),
        })


class ClassificationReviewRejectView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, project_id, review_id):
        project = get_object_or_404(Project, id=project_id, is_active=True)
        if not _user_in_project(request.user, project):
            return Response({'error': 'You are not a member of this project.'}, status=status.HTTP_403_FORBIDDEN)

        review = get_object_or_404(
            FeatureClassificationReview,
            id=review_id,
            task__project=project,
            status=FeatureClassificationReview.STATUS_PENDING,
        )

        serializer = RejectClassificationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        review.status = FeatureClassificationReview.STATUS_REJECTED
        review.rejection_reason = serializer.validated_data.get('reason', '')
        review.reviewed_by = request.user
        review.reviewed_at = timezone.now()
        review.save(update_fields=['status', 'rejection_reason', 'reviewed_by', 'reviewed_at', 'updated_at'])

        return Response({'message': 'Classification rejected.'})
