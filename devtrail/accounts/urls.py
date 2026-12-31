from django.urls import path
from rest_framework_simplejwt.views import TokenRefreshView

from .views import (
    ForgotPasswordInitiateView,
    ForgotPasswordVerifyOTPView,
    ForgotPasswordResetView,
    ForgotPasswordResendOTPView,
    GitHubAuthorizeView,
    GitHubCallbackView,
    GitHubDisconnectView,
    GitHubOrgListView,
    GitHubProfileView,
    GitHubRepoDetailView,
    GitHubRepoListView,
    LoginView,
    LogoutView,
    MeView,
    RegistrationCompleteView,
    RegistrationInitiateView,
    ResendOTPView,
    ShortcutAuthorizeView,
    ShortcutCallbackView,
    ShortcutDisconnectView,
    VerifyOTPView,
)

urlpatterns = [
    # Registration
    path('auth/register/initiate', RegistrationInitiateView.as_view(), name='register-initiate'),
    path('auth/register/verify-otp', VerifyOTPView.as_view(), name='register-verify-otp'),
    path('auth/register/resend-otp', ResendOTPView.as_view(), name='register-resend-otp'),
    path('auth/register/complete', RegistrationCompleteView.as_view(), name='register-complete'),
    # Forgot password
    path('auth/forgot-password/initiate', ForgotPasswordInitiateView.as_view(), name='forgot-password-initiate'),
    path('auth/forgot-password/verify-otp', ForgotPasswordVerifyOTPView.as_view(), name='forgot-password-verify-otp'),
    path('auth/forgot-password/resend-otp', ForgotPasswordResendOTPView.as_view(), name='forgot-password-resend-otp'),
    path('auth/forgot-password/reset', ForgotPasswordResetView.as_view(), name='forgot-password-reset'),
    # Auth
    path('auth/login', LoginView.as_view(), name='login'),
    path('auth/logout', LogoutView.as_view(), name='logout'),
    path('auth/token/refresh', TokenRefreshView.as_view(), name='token-refresh'),
    # Profile
    path('me', MeView.as_view(), name='me'),
    # GitHub — connect / disconnect
    path('me/github/authorize', GitHubAuthorizeView.as_view(), name='github-authorize'),
    path('me/github/callback', GitHubCallbackView.as_view(), name='github-callback'),
    path('me/github/disconnect', GitHubDisconnectView.as_view(), name='github-disconnect'),
    # Shortcut — OAuth connect / disconnect
    path('me/shortcut/authorize', ShortcutAuthorizeView.as_view(), name='shortcut-authorize'),
    path('me/shortcut/callback', ShortcutCallbackView.as_view(), name='shortcut-callback'),
    path('me/shortcut/disconnect', ShortcutDisconnectView.as_view(), name='shortcut-disconnect'),
    # GitHub — data
    path('me/github/profile', GitHubProfileView.as_view(), name='github-profile'),
    path('me/github/repos', GitHubRepoListView.as_view(), name='github-repos'),
    path('me/github/repos/<str:owner>/<str:repo>', GitHubRepoDetailView.as_view(), name='github-repo-detail'),
    path('me/github/orgs', GitHubOrgListView.as_view(), name='github-orgs'),
]
