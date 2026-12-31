from django.contrib import admin
from .models import FeatureGroup, Feature, FeatureTestCase, FeatureClassificationReview

admin.site.register(FeatureGroup)
admin.site.register(Feature)
admin.site.register(FeatureTestCase)
admin.site.register(FeatureClassificationReview)
