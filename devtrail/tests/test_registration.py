from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import PendingRegistration, User
from accounts.otp import hash_otp, otp_expiry


INITIATE_URL = '/api/auth/register/initiate'
VERIFY_URL = '/api/auth/register/verify-otp'
RESEND_URL = '/api/auth/register/resend-otp'
COMPLETE_URL = '/api/auth/register/complete'

STEP1_DATA = {
    'first_name': 'Alice',
    'last_name': 'Smith',
    'email': 'alice@example.com',
    'phone': '+10000000001',
}


def _create_verified_pending(email='alice@example.com', phone='+10000000001',
                               email_otp='123456', phone_otp='654321'):
    pending = PendingRegistration.objects.create(
        first_name='Alice', last_name='Smith',
        email=email, phone=phone,
        email_otp_hash=hash_otp(email_otp),
        phone_otp_hash=hash_otp(phone_otp),
        email_verified=True, phone_verified=True,
        expires_at=otp_expiry(),
    )
    return pending


class RegistrationInitiateTest(APITestCase):
    @patch('accounts.views.send_email_otp')
    @patch('accounts.views.send_sms_otp')
    def test_initiate_creates_pending_and_returns_session_token(self, mock_sms, mock_email):
        response = self.client.post(INITIATE_URL, STEP1_DATA, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn('registration_token', response.data)
        self.assertEqual(PendingRegistration.objects.count(), 1)
        mock_email.assert_called_once()
        mock_sms.assert_called_once()

    @patch('accounts.views.send_email_otp')
    @patch('accounts.views.send_sms_otp')
    def test_duplicate_email_rejected(self, mock_sms, mock_email):
        User.objects.create_user(
            username='bob', email='alice@example.com', phone='+19999999999',
            first_name='Bob', last_name='Jones', password='Pass1234',
        )
        response = self.client.post(INITIATE_URL, STEP1_DATA, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch('accounts.views.send_email_otp')
    @patch('accounts.views.send_sms_otp')
    def test_duplicate_phone_rejected(self, mock_sms, mock_email):
        User.objects.create_user(
            username='carol', email='carol@example.com', phone='+10000000001',
            first_name='Carol', last_name='Jones', password='Pass1234',
        )
        response = self.client.post(INITIATE_URL, STEP1_DATA, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class VerifyOTPTest(APITestCase):
    def _make_pending(self, email_otp='123456', phone_otp='654321'):
        return PendingRegistration.objects.create(
            first_name='Alice', last_name='Smith',
            email='alice@example.com', phone='+10000000001',
            email_otp_hash=hash_otp(email_otp),
            phone_otp_hash=hash_otp(phone_otp),
            expires_at=otp_expiry(),
        )

    def test_correct_otps_verify_successfully(self):
        pending = self._make_pending()
        response = self.client.post(VERIFY_URL, {
            'registration_token': str(pending.registration_token),
            'email_otp': '123456',
            'phone_otp': '654321',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        pending.refresh_from_db()
        self.assertTrue(pending.email_verified)
        self.assertTrue(pending.phone_verified)

    def test_wrong_otp_rejected(self):
        pending = self._make_pending()
        response = self.client.post(VERIFY_URL, {
            'registration_token': str(pending.registration_token),
            'email_otp': '000000',
            'phone_otp': '654321',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_expired_session_rejected(self):
        pending = PendingRegistration.objects.create(
            first_name='Alice', last_name='Smith',
            email='alice@example.com', phone='+10000000001',
            email_otp_hash=hash_otp('123456'),
            phone_otp_hash=hash_otp('654321'),
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        response = self.client.post(VERIFY_URL, {
            'registration_token': str(pending.registration_token),
            'email_otp': '123456',
            'phone_otp': '654321',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class RegistrationCompleteTest(APITestCase):
    def test_happy_path_creates_user_and_returns_jwt(self):
        pending = _create_verified_pending()
        response = self.client.post(COMPLETE_URL, {
            'registration_token': str(pending.registration_token),
            'username': 'alice123',
            'password': 'SecurePass1!',
            'confirm_password': 'SecurePass1!',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn('access', response.data)
        self.assertIn('refresh', response.data)
        self.assertEqual(User.objects.filter(username='alice123').count(), 1)
        self.assertEqual(PendingRegistration.objects.count(), 0)

    def test_complete_before_verify_rejected(self):
        pending = PendingRegistration.objects.create(
            first_name='Alice', last_name='Smith',
            email='alice@example.com', phone='+10000000001',
            email_otp_hash=hash_otp('123456'), phone_otp_hash=hash_otp('654321'),
            email_verified=False, phone_verified=False,
            expires_at=otp_expiry(),
        )
        response = self.client.post(COMPLETE_URL, {
            'registration_token': str(pending.registration_token),
            'username': 'alice123',
            'password': 'SecurePass1!',
            'confirm_password': 'SecurePass1!',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_passwords_mismatch_rejected(self):
        pending = _create_verified_pending()
        response = self.client.post(COMPLETE_URL, {
            'registration_token': str(pending.registration_token),
            'username': 'alice123',
            'password': 'SecurePass1!',
            'confirm_password': 'DifferentPass1',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_weak_password_rejected(self):
        pending = _create_verified_pending(email='b@example.com', phone='+10000000002')
        response = self.client.post(COMPLETE_URL, {
            'registration_token': str(pending.registration_token),
            'username': 'alice123',
            'password': 'weakpass',
            'confirm_password': 'weakpass',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_duplicate_username_rejected(self):
        User.objects.create_user(
            username='alice123', email='other@example.com', phone='+19999999998',
            first_name='Other', last_name='User', password='Pass1234',
        )
        pending = _create_verified_pending(email='c@example.com', phone='+10000000003')
        response = self.client.post(COMPLETE_URL, {
            'registration_token': str(pending.registration_token),
            'username': 'alice123',
            'password': 'SecurePass1!',
            'confirm_password': 'SecurePass1!',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
