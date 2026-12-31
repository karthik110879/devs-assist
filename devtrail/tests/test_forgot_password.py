from unittest.mock import patch
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import User, PasswordResetSession
from accounts.otp import hash_otp


def _make_user(**kwargs):
    defaults = dict(
        username='testuser',
        email='test@example.com',
        phone='+10000000001',
        first_name='Test',
        last_name='User',
    )
    defaults.update(kwargs)
    user = User.objects.create_user(password='OldPass1!', **defaults)
    return user


class ForgotPasswordInitiateTest(APITestCase):
    def setUp(self):
        self.user = _make_user()
        self.url = '/api/auth/forgot-password/initiate'

    @patch('accounts.views.send_sms_otp')
    @patch('accounts.views.send_email_otp')
    def test_valid_email_creates_session_and_sends_otps(self, mock_email, mock_sms):
        resp = self.client.post(self.url, {'identifier': 'test@example.com'})
        self.assertEqual(resp.status_code, 200)
        self.assertIn('reset_token', resp.data)
        self.assertEqual(PasswordResetSession.objects.filter(user=self.user).count(), 1)
        mock_email.assert_called_once()
        mock_sms.assert_called_once()

    @patch('accounts.views.send_sms_otp')
    @patch('accounts.views.send_email_otp')
    def test_valid_phone_creates_session(self, mock_email, mock_sms):
        resp = self.client.post(self.url, {'identifier': '+10000000001'})
        self.assertEqual(resp.status_code, 200)
        self.assertIn('reset_token', resp.data)

    def test_unknown_identifier_rejected(self):
        resp = self.client.post(self.url, {'identifier': 'nobody@nowhere.com'})
        self.assertEqual(resp.status_code, 400)

    @patch('accounts.views.send_sms_otp')
    @patch('accounts.views.send_email_otp')
    def test_old_sessions_cleaned_up_on_new_request(self, mock_email, mock_sms):
        # Create an existing stale session
        PasswordResetSession.objects.create(
            user=self.user,
            email_otp_hash='x',
            phone_otp_hash='x',
            expires_at=timezone.now(),
        )
        self.client.post(self.url, {'identifier': 'test@example.com'})
        # Only one session should exist — the new one
        self.assertEqual(PasswordResetSession.objects.filter(user=self.user).count(), 1)


class ForgotPasswordVerifyOTPTest(APITestCase):
    def setUp(self):
        self.user = _make_user()
        self.email_otp = '123456'
        self.phone_otp = '654321'
        self.session = PasswordResetSession.objects.create(
            user=self.user,
            email_otp_hash=hash_otp(self.email_otp),
            phone_otp_hash=hash_otp(self.phone_otp),
            expires_at=timezone.now() + timezone.timedelta(minutes=10),
        )
        self.url = '/api/auth/forgot-password/verify-otp'

    def test_correct_otps_verify_successfully(self):
        resp = self.client.post(self.url, {
            'reset_token': str(self.session.reset_token),
            'email_otp': self.email_otp,
            'phone_otp': self.phone_otp,
        })
        self.assertEqual(resp.status_code, 200)
        self.session.refresh_from_db()
        self.assertTrue(self.session.otp_verified)

    def test_wrong_email_otp_rejected(self):
        resp = self.client.post(self.url, {
            'reset_token': str(self.session.reset_token),
            'email_otp': '000000',
            'phone_otp': self.phone_otp,
        })
        self.assertEqual(resp.status_code, 400)

    def test_wrong_phone_otp_rejected(self):
        resp = self.client.post(self.url, {
            'reset_token': str(self.session.reset_token),
            'email_otp': self.email_otp,
            'phone_otp': '000000',
        })
        self.assertEqual(resp.status_code, 400)

    def test_expired_session_rejected(self):
        self.session.expires_at = timezone.now() - timezone.timedelta(seconds=1)
        self.session.save()
        resp = self.client.post(self.url, {
            'reset_token': str(self.session.reset_token),
            'email_otp': self.email_otp,
            'phone_otp': self.phone_otp,
        })
        self.assertEqual(resp.status_code, 400)

    def test_invalid_token_rejected(self):
        resp = self.client.post(self.url, {
            'reset_token': '00000000-0000-0000-0000-000000000000',
            'email_otp': self.email_otp,
            'phone_otp': self.phone_otp,
        })
        self.assertEqual(resp.status_code, 400)


class ForgotPasswordResetTest(APITestCase):
    def setUp(self):
        self.user = _make_user()
        self.session = PasswordResetSession.objects.create(
            user=self.user,
            email_otp_hash='x',
            phone_otp_hash='x',
            otp_verified=True,
            expires_at=timezone.now() + timezone.timedelta(minutes=10),
        )
        self.url = '/api/auth/forgot-password/reset'

    def test_happy_path_resets_password(self):
        resp = self.client.post(self.url, {
            'reset_token': str(self.session.reset_token),
            'new_password': 'NewSecurePass1!',
            'confirm_password': 'NewSecurePass1!',
        })
        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('NewSecurePass1!'))
        # Session deleted after use
        self.assertFalse(PasswordResetSession.objects.filter(pk=self.session.reset_token).exists())

    def test_session_deleted_after_reset(self):
        self.client.post(self.url, {
            'reset_token': str(self.session.reset_token),
            'new_password': 'NewSecurePass1!',
            'confirm_password': 'NewSecurePass1!',
        })
        self.assertFalse(PasswordResetSession.objects.filter(pk=self.session.reset_token).exists())

    def test_passwords_mismatch_rejected(self):
        resp = self.client.post(self.url, {
            'reset_token': str(self.session.reset_token),
            'new_password': 'NewSecurePass1!',
            'confirm_password': 'Different1!',
        })
        self.assertEqual(resp.status_code, 400)

    def test_weak_password_rejected(self):
        resp = self.client.post(self.url, {
            'reset_token': str(self.session.reset_token),
            'new_password': 'weak',
            'confirm_password': 'weak',
        })
        self.assertEqual(resp.status_code, 400)

    def test_cannot_reset_without_otp_verified(self):
        self.session.otp_verified = False
        self.session.save()
        resp = self.client.post(self.url, {
            'reset_token': str(self.session.reset_token),
            'new_password': 'NewSecurePass1!',
            'confirm_password': 'NewSecurePass1!',
        })
        self.assertEqual(resp.status_code, 400)

    def test_expired_session_rejected(self):
        self.session.expires_at = timezone.now() - timezone.timedelta(seconds=1)
        self.session.save()
        resp = self.client.post(self.url, {
            'reset_token': str(self.session.reset_token),
            'new_password': 'NewSecurePass1!',
            'confirm_password': 'NewSecurePass1!',
        })
        self.assertEqual(resp.status_code, 400)

    def test_can_login_with_new_password_after_reset(self):
        self.client.post(self.url, {
            'reset_token': str(self.session.reset_token),
            'new_password': 'NewSecurePass1!',
            'confirm_password': 'NewSecurePass1!',
        })
        login_resp = self.client.post('/api/auth/login', {
            'username': 'testuser',
            'password': 'NewSecurePass1!',
        })
        self.assertEqual(login_resp.status_code, 200)
        self.assertIn('access', login_resp.data)
