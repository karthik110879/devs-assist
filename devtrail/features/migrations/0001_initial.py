import uuid
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        ('projects', '0004_expand_roles'),
        ('tasks', '0002_add_shortcut_fields'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='FeatureGroup',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('name', models.CharField(max_length=200)),
                ('description', models.TextField(blank=True)),
                ('order', models.PositiveIntegerField(default=0)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('project', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='feature_groups', to='projects.project')),
                ('created_by', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='created_feature_groups', to=settings.AUTH_USER_MODEL)),
            ],
            options={'db_table': 'feature_groups', 'ordering': ['order', 'name']},
        ),
        migrations.AddConstraint(
            model_name='featuregroup',
            constraint=models.UniqueConstraint(fields=['project', 'name'], name='unique_group_per_project'),
        ),
        migrations.CreateModel(
            name='Feature',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('name', models.CharField(max_length=200)),
                ('summary', models.TextField(blank=True)),
                ('order', models.PositiveIntegerField(default=0)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('group', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='features', to='features.featuregroup')),
            ],
            options={'db_table': 'features', 'ordering': ['order', 'name']},
        ),
        migrations.AddConstraint(
            model_name='feature',
            constraint=models.UniqueConstraint(fields=['group', 'name'], name='unique_feature_per_group'),
        ),
        migrations.CreateModel(
            name='FeatureTestCase',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('title', models.CharField(max_length=300)),
                ('description', models.TextField(blank=True)),
                ('steps', models.JSONField(default=list)),
                ('expected_result', models.TextField(blank=True)),
                ('status', models.CharField(choices=[('pending', 'Pending'), ('pass', 'Pass'), ('fail', 'Fail')], default='pending', max_length=10)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('feature', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='test_cases', to='features.feature')),
            ],
            options={'db_table': 'feature_test_cases', 'ordering': ['created_at']},
        ),
        migrations.CreateModel(
            name='FeatureClassificationReview',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('proposed_group_name', models.CharField(max_length=200)),
                ('proposed_feature_name', models.CharField(max_length=200)),
                ('proposed_summary_update', models.TextField(blank=True)),
                ('proposed_test_cases', models.JSONField(default=list)),
                ('is_new_group', models.BooleanField(default=False)),
                ('is_new_feature', models.BooleanField(default=False)),
                ('ai_confidence', models.CharField(blank=True, max_length=10)),
                ('status', models.CharField(choices=[('pending', 'Pending'), ('approved', 'Approved'), ('rejected', 'Rejected')], default='pending', max_length=10)),
                ('rejection_reason', models.TextField(blank=True)),
                ('reviewed_at', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('task', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='feature_classification', to='tasks.task')),
                ('resolved_feature', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='classifications', to='features.feature')),
                ('reviewed_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='reviewed_classifications', to=settings.AUTH_USER_MODEL)),
            ],
            options={'db_table': 'feature_classification_reviews', 'ordering': ['-created_at']},
        ),
    ]
