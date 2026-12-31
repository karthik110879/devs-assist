from django.contrib import admin
from .models import Project, ProjectMember


class ProjectMemberInline(admin.TabularInline):
    model = ProjectMember
    extra = 0
    fields = ('user', 'role', 'invited_by', 'joined_at')
    readonly_fields = ('joined_at',)


@admin.register(Project)
class ProjectAdmin(admin.ModelAdmin):
    list_display = ('name', 'created_by', 'is_active', 'member_count', 'created_at')
    list_filter = ('is_active',)
    search_fields = ('name', 'created_by__username')
    readonly_fields = ('id', 'created_at', 'updated_at')
    inlines = [ProjectMemberInline]

    def member_count(self, obj):
        return obj.members.count()
    member_count.short_description = 'Members'


@admin.register(ProjectMember)
class ProjectMemberAdmin(admin.ModelAdmin):
    list_display = ('user', 'project', 'role', 'invited_by', 'joined_at')
    list_filter = ('role', 'project')
    search_fields = ('user__username', 'project__name')
    readonly_fields = ('joined_at',)
