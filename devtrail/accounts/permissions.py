from rest_framework.permissions import BasePermission


class IsActiveUser(BasePermission):
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and request.user.is_active)


class IsNotPending(BasePermission):
    message = "Your account is pending role assignment by an admin."

    def has_permission(self, request, view):
        return bool(
            request.user and request.user.is_authenticated
            and request.user.role != 'pending'
        )


class IsDeveloper(BasePermission):
    message = "Developer access required."

    def has_permission(self, request, view):
        return bool(
            request.user and request.user.is_authenticated
            and request.user.role == 'developer'
        )


class IsQA(BasePermission):
    message = "QA access required."

    def has_permission(self, request, view):
        return bool(
            request.user and request.user.is_authenticated
            and request.user.role == 'qa'
        )


class IsProduct(BasePermission):
    message = "Product access required."

    def has_permission(self, request, view):
        return bool(
            request.user and request.user.is_authenticated
            and request.user.role == 'product'
        )


class IsDeveloperOrProduct(BasePermission):
    def has_permission(self, request, view):
        return bool(
            request.user and request.user.is_authenticated
            and request.user.role in ('developer', 'product')
        )
