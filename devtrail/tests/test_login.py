from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import User

LOGIN_URL = '/api/auth/login'
LOGOUT_URL = '/api/auth/logout'
REFRESH_URL = '/api/auth/token/refresh'


def _create_user():
    return User.objects.create_user(
        username='testuser',
        email='test@example.com',
        phone='+10000000001',
        first_name='Test',
        last_name='User',
        password='SecurePass1!',
    )


class LoginTest(APITestCase):
    def test_correct_credentials_return_tokens(self):
        _create_user()
        response = self.client.post(LOGIN_URL, {'username': 'testuser', 'password': 'SecurePass1!'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('access', response.data)
        self.assertIn('refresh', response.data)

    def test_wrong_password_rejected(self):
        _create_user()
        response = self.client.post(LOGIN_URL, {'username': 'testuser', 'password': 'wrongpass'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_nonexistent_username_rejected(self):
        response = self.client.post(LOGIN_URL, {'username': 'nobody', 'password': 'pass'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_logout_blacklists_refresh_token(self):
        _create_user()
        login_response = self.client.post(LOGIN_URL, {'username': 'testuser', 'password': 'SecurePass1!'}, format='json')
        access = login_response.data['access']
        refresh = login_response.data['refresh']

        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')
        logout_response = self.client.post(LOGOUT_URL, {'refresh': refresh}, format='json')
        self.assertEqual(logout_response.status_code, status.HTTP_200_OK)

    def test_blacklisted_token_cannot_refresh(self):
        _create_user()
        login_response = self.client.post(LOGIN_URL, {'username': 'testuser', 'password': 'SecurePass1!'}, format='json')
        access = login_response.data['access']
        refresh = login_response.data['refresh']

        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')
        self.client.post(LOGOUT_URL, {'refresh': refresh}, format='json')

        self.client.credentials()
        refresh_response = self.client.post(REFRESH_URL, {'refresh': refresh}, format='json')
        self.assertEqual(refresh_response.status_code, status.HTTP_401_UNAUTHORIZED)
