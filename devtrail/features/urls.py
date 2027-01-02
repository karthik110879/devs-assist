from django.urls import path
from .views import (
    FeatureGroupListView,
    FeatureGroupDetailView,
    FeatureListView,
    FeatureDetailView,
    FeatureTestCaseListView,
    ClassificationReviewListView,
    ClassificationReviewApproveView,
    ClassificationReviewRejectView,
)

urlpatterns = [
    path('<uuid:project_id>/features/', FeatureGroupListView.as_view(), name='feature-group-list'),
    path('<uuid:project_id>/features/<uuid:group_id>/', FeatureGroupDetailView.as_view(), name='feature-group-detail'),
    path('<uuid:project_id>/features/<uuid:group_id>/items/', FeatureListView.as_view(), name='feature-list'),
    path('<uuid:project_id>/features/<uuid:group_id>/items/<uuid:feature_id>/', FeatureDetailView.as_view(), name='feature-detail'),
    path('<uuid:project_id>/features/<uuid:group_id>/items/<uuid:feature_id>/test-cases/', FeatureTestCaseListView.as_view(), name='feature-testcases'),
    path('<uuid:project_id>/feature-reviews/', ClassificationReviewListView.as_view(), name='classification-review-list'),
    path('<uuid:project_id>/feature-reviews/<uuid:review_id>/approve/', ClassificationReviewApproveView.as_view(), name='classification-approve'),
    path('<uuid:project_id>/feature-reviews/<uuid:review_id>/reject/', ClassificationReviewRejectView.as_view(), name='classification-reject'),
]
