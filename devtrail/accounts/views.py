import hashlib
import hmac

import requests as http_requests
from django.conf import settings
from django.db import models
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken

from .crypto import decrypt_token, encrypt_token
from .models import PendingRegistration, PasswordResetSession, User
from .otp import generate_otp, hash_otp, otp_expiry, send_email_otp, send_sms_otp, verify_otp
from .serializers import (
    ForgotPasswordInitiateSerializer,
    ForgotPasswordVerifyOTPSerializer,
    ForgotPasswordResetSerializer,
    LoginSerializer,
    MeSerializer,
    RegistrationCompleteSerializer,
    RegistrationInitiateSerializer,
    ResendOTPSerializer,
    VerifyOTPSerializer,
)


def _get_tokens(user):
    refresh = RefreshToken.for_user(user)
    return {
        'access': str(refresh.access_token),
        'refresh': str(refresh),
    }


class RegistrationInitiateView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = RegistrationInitiateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        email = data['email']
        phone = data['phone']

        # If an unexpired pending session exists for this email/phone, resume it
        # instead of creating a duplicate. The user likely closed the app mid-flow.
        existing = PendingRegistration.objects.filter(
            email=email, phone=phone
        ).first()

        if existing and not existing.is_expired:
            return Response(
                {
                    'registration_token': str(existing.registration_token),
                    'message': (
                        'A verification session is already in progress. '
                        'Please check your email and phone for the OTPs. '
                        'Use resend-otp if you did not receive them.'
                    ),
                    'resumed': True,
                },
                status=status.HTTP_200_OK,
            )

        # Delete any expired (or stale) pending rows for this email or phone
        # so the user can start fresh without being blocked.
        PendingRegistration.objects.filter(
            models.Q(email=email) | models.Q(phone=phone)
        ).delete()

        email_otp = generate_otp()
        phone_otp = generate_otp()

        pending = PendingRegistration.objects.create(
            first_name=data['first_name'],
            last_name=data['last_name'],
            email=email,
            phone=phone,
            email_otp_hash=hash_otp(email_otp),
            phone_otp_hash=hash_otp(phone_otp),
            expires_at=otp_expiry(),
        )

        send_email_otp(email, email_otp)
        send_sms_otp(phone, phone_otp)

        return Response(
            {'registration_token': str(pending.registration_token), 'message': 'OTPs sent to your email and phone.'},
            status=status.HTTP_201_CREATED,
        )


class VerifyOTPView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = VerifyOTPSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            pending = PendingRegistration.objects.get(registration_token=data['registration_token'])
        except PendingRegistration.DoesNotExist:
            return Response({'error': "Invalid registration token."}, status=status.HTTP_400_BAD_REQUEST)

        if pending.is_expired:
            return Response({'error': 'Session has expired. Please start registration again.'}, status=status.HTTP_400_BAD_REQUEST)

        if not verify_otp(data['email_otp'], pending.email_otp_hash):
            return Response({'error': 'Invalid email OTP.'}, status=status.HTTP_400_BAD_REQUEST)

        if not verify_otp(data['phone_otp'], pending.phone_otp_hash):
            return Response({'error': 'Invalid phone OTP.'}, status=status.HTTP_400_BAD_REQUEST)

        pending.email_verified = True
        pending.phone_verified = True
        pending.save(update_fields=['email_verified', 'phone_verified'])

        return Response(
            {'registration_token': str(pending.registration_token), 'message': 'Email and phone verified successfully.'},
            status=status.HTTP_200_OK,
        )


class ResendOTPView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = ResendOTPSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            pending = PendingRegistration.objects.get(registration_token=data['registration_token'])
        except PendingRegistration.DoesNotExist:
            return Response({'error': "Invalid registration token."}, status=status.HTTP_400_BAD_REQUEST)

        if pending.is_expired:
            return Response({'error': 'Session has expired. Please start registration again.'}, status=status.HTTP_400_BAD_REQUEST)

        email_otp = generate_otp()
        phone_otp = generate_otp()

        pending.email_otp_hash = hash_otp(email_otp)
        pending.phone_otp_hash = hash_otp(phone_otp)
        pending.email_verified = False
        pending.phone_verified = False
        pending.expires_at = otp_expiry()
        pending.save(update_fields=['email_otp_hash', 'phone_otp_hash', 'email_verified', 'phone_verified', 'expires_at'])

        send_email_otp(pending.email, email_otp)
        send_sms_otp(pending.phone, phone_otp)

        return Response({'message': 'New OTPs sent to your email and phone.'}, status=status.HTTP_200_OK)


class RegistrationCompleteView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = RegistrationCompleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            pending = PendingRegistration.objects.get(registration_token=data['registration_token'])
        except PendingRegistration.DoesNotExist:
            return Response({'error': "Invalid registration token."}, status=status.HTTP_400_BAD_REQUEST)

        if pending.is_expired:
            return Response({'error': 'Session has expired. Please start registration again.'}, status=status.HTTP_400_BAD_REQUEST)

        if not (pending.email_verified and pending.phone_verified):
            return Response({'error': 'Email and phone must be verified before completing registration.'}, status=status.HTTP_400_BAD_REQUEST)

        user = User.objects.create_user(
            username=data['username'],
            email=pending.email,
            first_name=pending.first_name,
            last_name=pending.last_name,
            phone=pending.phone,
            password=data['password'],
        )

        pending.delete()

        tokens = _get_tokens(user)
        return Response(
            {
                **tokens,
                'user': {'username': user.username, 'email': user.email},
            },
            status=status.HTTP_201_CREATED,
        )


class LoginView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data['user']
        tokens = _get_tokens(user)
        return Response(tokens, status=status.HTTP_200_OK)


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        refresh_token = request.data.get('refresh')
        if not refresh_token:
            return Response({'error': 'Refresh token is required.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            token = RefreshToken(refresh_token)
            token.blacklist()
        except Exception:
            return Response({'error': 'Invalid or already blacklisted token.'}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'message': 'Logged out successfully.'}, status=status.HTTP_200_OK)


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        serializer = MeSerializer(request.user)
        return Response(serializer.data)


# ---------------------------------------------------------------------------
# Forgot password — 3-step flow
# ---------------------------------------------------------------------------

class ForgotPasswordInitiateView(APIView):
    """
    Step 1 — POST { identifier: email_or_phone }
    Finds the account and sends OTPs to both email and phone.
    Returns reset_token to carry through the flow.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = ForgotPasswordInitiateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.context['user']

        # Clean up any old reset sessions for this user
        PasswordResetSession.objects.filter(user=user).delete()

        email_otp = generate_otp()
        phone_otp = generate_otp()

        session = PasswordResetSession.objects.create(
            user=user,
            email_otp_hash=hash_otp(email_otp),
            phone_otp_hash=hash_otp(phone_otp),
            expires_at=otp_expiry(),
        )

        send_email_otp(user.email, email_otp)
        send_sms_otp(user.phone, phone_otp)

        return Response(
            {'reset_token': str(session.reset_token), 'message': 'OTPs sent to your email and phone.'},
            status=status.HTTP_200_OK,
        )


class ForgotPasswordVerifyOTPView(APIView):
    """
    Step 2 — POST { reset_token, email_otp, phone_otp }
    Verifies both OTPs and marks the session as verified.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = ForgotPasswordVerifyOTPSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            session = PasswordResetSession.objects.get(reset_token=data['reset_token'])
        except PasswordResetSession.DoesNotExist:
            return Response({'error': 'Invalid reset token.'}, status=status.HTTP_400_BAD_REQUEST)

        if session.is_expired:
            session.delete()
            return Response({'error': 'Reset session has expired. Please start again.'}, status=status.HTTP_400_BAD_REQUEST)

        if not verify_otp(data['email_otp'], session.email_otp_hash):
            return Response({'error': 'Invalid email OTP.'}, status=status.HTTP_400_BAD_REQUEST)

        if not verify_otp(data['phone_otp'], session.phone_otp_hash):
            return Response({'error': 'Invalid phone OTP.'}, status=status.HTTP_400_BAD_REQUEST)

        session.otp_verified = True
        session.save(update_fields=['otp_verified'])

        return Response(
            {'reset_token': str(session.reset_token), 'message': 'OTPs verified. You may now reset your password.'},
            status=status.HTTP_200_OK,
        )


class ForgotPasswordResetView(APIView):
    """
    Step 3 — POST { reset_token, new_password, confirm_password }
    Sets the new password. Session must be OTP-verified first.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = ForgotPasswordResetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            session = PasswordResetSession.objects.select_related('user').get(
                reset_token=data['reset_token']
            )
        except PasswordResetSession.DoesNotExist:
            return Response({'error': 'Invalid reset token.'}, status=status.HTTP_400_BAD_REQUEST)

        if session.is_expired:
            session.delete()
            return Response({'error': 'Reset session has expired. Please start again.'}, status=status.HTTP_400_BAD_REQUEST)

        if not session.otp_verified:
            return Response({'error': 'OTPs must be verified before resetting password.'}, status=status.HTTP_400_BAD_REQUEST)

        user = session.user
        user.set_password(data['new_password'])
        user.save(update_fields=['password'])

        # Delete the session — it's single use
        session.delete()

        return Response({'message': 'Password reset successfully. You can now log in with your new password.'}, status=status.HTTP_200_OK)


class ForgotPasswordResendOTPView(APIView):
    """
    Optional — POST { reset_token }
    Regenerates and resends OTPs if user didn't receive them.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        reset_token = request.data.get('reset_token')
        if not reset_token:
            return Response({'error': 'reset_token is required.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            session = PasswordResetSession.objects.select_related('user').get(reset_token=reset_token)
        except PasswordResetSession.DoesNotExist:
            return Response({'error': 'Invalid reset token.'}, status=status.HTTP_400_BAD_REQUEST)

        if session.is_expired:
            session.delete()
            return Response({'error': 'Reset session has expired. Please start again.'}, status=status.HTTP_400_BAD_REQUEST)

        email_otp = generate_otp()
        phone_otp = generate_otp()

        session.email_otp_hash = hash_otp(email_otp)
        session.phone_otp_hash = hash_otp(phone_otp)
        session.otp_verified = False
        session.expires_at = otp_expiry()
        session.save(update_fields=['email_otp_hash', 'phone_otp_hash', 'otp_verified', 'expires_at'])

        send_email_otp(session.user.email, email_otp)
        send_sms_otp(session.user.phone, phone_otp)

        return Response({'message': 'New OTPs sent to your email and phone.'}, status=status.HTTP_200_OK)


class GitHubAuthorizeView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        state = hmac.new(
            settings.SECRET_KEY.encode(),
            str(request.user.id).encode(),
            'sha256',
        ).hexdigest()

        params = {
            'client_id': settings.GITHUB_CLIENT_ID,
            'redirect_uri': settings.GITHUB_REDIRECT_URI,
            'scope': 'repo',
            'state': state,
        }
        query_string = '&'.join(f'{k}={v}' for k, v in params.items())
        auth_url = f"https://github.com/login/oauth/authorize?{query_string}"

        return Response({'auth_url': auth_url}, status=status.HTTP_200_OK)


class GitHubCallbackView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        code = request.query_params.get('code')
        state = request.query_params.get('state')

        if not code or not state:
            return Response({'error': 'Missing code or state parameter.'}, status=status.HTTP_400_BAD_REQUEST)

        expected_state = hmac.new(
            settings.SECRET_KEY.encode(),
            str(request.user.id).encode(),
            'sha256',
        ).hexdigest()

        if not hmac.compare_digest(state, expected_state):
            return Response({'error': 'Invalid state parameter.'}, status=status.HTTP_400_BAD_REQUEST)

        response = http_requests.post(
            'https://github.com/login/oauth/access_token',
            data={
                'client_id': settings.GITHUB_CLIENT_ID,
                'client_secret': settings.GITHUB_CLIENT_SECRET,
                'code': code,
                'redirect_uri': settings.GITHUB_REDIRECT_URI,
            },
            headers={'Accept': 'application/json'},
            timeout=10,
        )

        token_data = response.json()
        access_token = token_data.get('access_token')

        if not access_token:
            return Response({'error': 'Failed to obtain GitHub access token.'}, status=status.HTTP_400_BAD_REQUEST)

        request.user.github_access_token = encrypt_token(access_token)
        request.user.save(update_fields=['github_access_token'])

        return Response({'message': 'GitHub connected successfully.', 'github_connected': True}, status=status.HTTP_200_OK)


class GitHubDisconnectView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request):
        request.user.github_access_token = None
        request.user.save(update_fields=['github_access_token'])
        return Response({'message': 'GitHub disconnected successfully.'}, status=status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# GitHub API helper
# ---------------------------------------------------------------------------

GITHUB_API_BASE = 'https://api.github.com'


def _github_get(user, path, params=None):
    """
    Make an authenticated GET request to the GitHub API.
    Returns (data, error_response) — only one will be non-None.
    """
    if not user.github_access_token:
        return None, Response(
            {'error': 'GitHub account is not connected. Connect it via /api/me/github/authorize.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    token = decrypt_token(user.github_access_token)
    try:
        resp = http_requests.get(
            f'{GITHUB_API_BASE}{path}',
            headers={
                'Authorization': f'Bearer {token}',
                'Accept': 'application/vnd.github+json',
                'X-GitHub-Api-Version': '2022-11-28',
            },
            params=params,
            timeout=10,
        )
    except http_requests.RequestException:
        return None, Response(
            {'error': 'Could not reach GitHub. Try again later.'},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    if resp.status_code == 401:
        return None, Response(
            {'error': 'GitHub token is invalid or expired. Please reconnect your GitHub account.'},
            status=status.HTTP_401_UNAUTHORIZED,
        )
    if resp.status_code == 403:
        return None, Response(
            {'error': 'GitHub API rate limit exceeded or insufficient token scope.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if resp.status_code == 404:
        return None, Response(
            {'error': 'Resource not found on GitHub.'},
            status=status.HTTP_404_NOT_FOUND,
        )
    if not resp.ok:
        return None, Response(
            {'error': f'GitHub API error: {resp.status_code}'},
            status=status.HTTP_502_BAD_GATEWAY,
        )
    return resp.json(), None


# ---------------------------------------------------------------------------
# GitHub profile, repos, orgs
# ---------------------------------------------------------------------------

class GitHubProfileView(APIView):
    """GET /api/me/github/profile — the user's GitHub public profile."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        data, err = _github_get(request.user, '/user')
        if err:
            return err
        return Response({
            'github_username': data.get('login'),
            'name': data.get('name'),
            'avatar_url': data.get('avatar_url'),
            'bio': data.get('bio'),
            'public_repos': data.get('public_repos'),
            'followers': data.get('followers'),
            'following': data.get('following'),
            'github_url': data.get('html_url'),
        })


class GitHubRepoListView(APIView):
    """
    GET /api/me/github/repos
    Lists all repos the user has access to (public + private).
    Query params:
      - type: all | owner | member  (default: owner)
      - sort: created | updated | pushed | full_name  (default: updated)
      - per_page: 1-100  (default: 30)
      - page: page number  (default: 1)
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        params = {
            'type': request.query_params.get('type', 'owner'),
            'sort': request.query_params.get('sort', 'updated'),
            'per_page': min(int(request.query_params.get('per_page', 30)), 100),
            'page': request.query_params.get('page', 1),
        }
        data, err = _github_get(request.user, '/user/repos', params=params)
        if err:
            return err

        repos = [
            {
                'id': r.get('id'),
                'name': r.get('name'),
                'full_name': r.get('full_name'),
                'description': r.get('description'),
                'private': r.get('private'),
                'html_url': r.get('html_url'),
                'clone_url': r.get('clone_url'),
                'ssh_url': r.get('ssh_url'),
                'default_branch': r.get('default_branch'),
                'language': r.get('language'),
                'stars': r.get('stargazers_count'),
                'forks': r.get('forks_count'),
                'open_issues': r.get('open_issues_count'),
                'updated_at': r.get('updated_at'),
                'created_at': r.get('created_at'),
            }
            for r in data
        ]
        return Response({'repos': repos, 'count': len(repos)})


class GitHubRepoDetailView(APIView):
    """
    GET /api/me/github/repos/{owner}/{repo}
    Get details of a single repository.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, owner, repo):
        data, err = _github_get(request.user, f'/repos/{owner}/{repo}')
        if err:
            return err
        return Response({
            'id': data.get('id'),
            'name': data.get('name'),
            'full_name': data.get('full_name'),
            'description': data.get('description'),
            'private': data.get('private'),
            'html_url': data.get('html_url'),
            'clone_url': data.get('clone_url'),
            'ssh_url': data.get('ssh_url'),
            'default_branch': data.get('default_branch'),
            'language': data.get('language'),
            'stars': data.get('stargazers_count'),
            'forks': data.get('forks_count'),
            'open_issues': data.get('open_issues_count'),
            'topics': data.get('topics', []),
            'homepage': data.get('homepage'),
            'updated_at': data.get('updated_at'),
            'created_at': data.get('created_at'),
            'pushed_at': data.get('pushed_at'),
            'owner': {
                'username': data.get('owner', {}).get('login'),
                'avatar_url': data.get('owner', {}).get('avatar_url'),
            },
        })


class GitHubOrgListView(APIView):
    """GET /api/me/github/orgs — list the user's GitHub organisations."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        data, err = _github_get(request.user, '/user/orgs')
        if err:
            return err
        orgs = [
            {
                'id': o.get('id'),
                'login': o.get('login'),
                'description': o.get('description'),
                'avatar_url': o.get('avatar_url'),
                'url': o.get('url'),
            }
            for o in data
        ]
        return Response({'organisations': orgs, 'count': len(orgs)})


class ShortcutAuthorizeView(APIView):
    """POST — returns the Shortcut OAuth URL. Frontend redirects the user there."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        state = hmac.new(
            settings.SECRET_KEY.encode(),
            str(request.user.id).encode(),
            'sha256',
        ).hexdigest()

        params = {
            'client_id': settings.SHORTCUT_CLIENT_ID,
            'redirect_uri': settings.SHORTCUT_REDIRECT_URI,
            'response_type': 'code',
            'state': state,
        }
        query_string = '&'.join(f'{k}={v}' for k, v in params.items())
        auth_url = f"https://app.shortcut.com/oauth/authorize?{query_string}"
        return Response({'auth_url': auth_url}, status=status.HTTP_200_OK)


class ShortcutCallbackView(APIView):
    """GET — Shortcut redirects here after the user approves. Exchanges code for token."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        code = request.query_params.get('code')
        state = request.query_params.get('state')

        if not code or not state:
            return Response({'error': 'Missing code or state parameter.'}, status=status.HTTP_400_BAD_REQUEST)

        expected_state = hmac.new(
            settings.SECRET_KEY.encode(),
            str(request.user.id).encode(),
            'sha256',
        ).hexdigest()

        if not hmac.compare_digest(state, expected_state):
            return Response({'error': 'Invalid state parameter.'}, status=status.HTTP_400_BAD_REQUEST)

        response = http_requests.post(
            'https://app.shortcut.com/oauth/token',
            data={
                'client_id': settings.SHORTCUT_CLIENT_ID,
                'client_secret': settings.SHORTCUT_CLIENT_SECRET,
                'code': code,
                'redirect_uri': settings.SHORTCUT_REDIRECT_URI,
                'grant_type': 'authorization_code',
            },
            headers={'Accept': 'application/json'},
            timeout=10,
        )

        token_data = response.json()
        access_token = token_data.get('access_token')

        if not access_token:
            error = token_data.get('error_description', 'Failed to obtain Shortcut access token.')
            return Response({'error': error}, status=status.HTTP_400_BAD_REQUEST)

        request.user.shortcut_api_token = encrypt_token(access_token)
        request.user.save(update_fields=['shortcut_api_token'])

        return Response({'message': 'Shortcut connected successfully.', 'shortcut_connected': True})


class ShortcutDisconnectView(APIView):
    """DELETE — revokes and removes the Shortcut token."""
    permission_classes = [IsAuthenticated]

    def delete(self, request):
        if request.user.shortcut_api_token:
            # Best-effort revoke via Shortcut API — ignore errors
            try:
                token = decrypt_token(request.user.shortcut_api_token)
                http_requests.delete(
                    'https://app.shortcut.com/oauth/token',
                    data={
                        'client_id': settings.SHORTCUT_CLIENT_ID,
                        'client_secret': settings.SHORTCUT_CLIENT_SECRET,
                        'token': token,
                    },
                    timeout=5,
                )
            except Exception:
                pass
        request.user.shortcut_api_token = None
        request.user.save(update_fields=['shortcut_api_token'])
        return Response({'message': 'Shortcut disconnected.'}, status=status.HTTP_200_OK)
