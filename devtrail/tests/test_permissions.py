from rest_framework.test import APITestCase
from rest_framework import status
from django.contrib.auth import get_user_model
from projects.models import Project, ProjectMember

User = get_user_model()

ME_URL = '/api/me'


def make_user(username, **kwargs):
    return User.objects.create_user(
        username=username,
        email=f'{username}@example.com',
        phone=f'+1000000{abs(hash(username)) % 10000:04d}',
        first_name='Test',
        last_name='User',
        password='SecurePass1!',
        **kwargs,
    )


class MePermissionTest(APITestCase):
    def setUp(self):
        self.user = make_user('meuser')
        self.client.force_authenticate(user=self.user)

    def test_authenticated_user_can_access_me(self):
        response = self.client.get(ME_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_unauthenticated_returns_401(self):
        self.client.force_authenticate(user=None)
        response = self.client.get(ME_URL)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class ProjectPermissionTest(APITestCase):
    def setUp(self):
        self.creator = make_user('creator')
        self.dev = make_user('devuser')
        self.qa = make_user('qauser')
        self.outsider = make_user('outsider')

        self.project = Project.objects.create(name='Alpha', created_by=self.creator)
        ProjectMember.objects.create(project=self.project, user=self.creator, role='developer')
        ProjectMember.objects.create(project=self.project, user=self.dev, role='developer')
        ProjectMember.objects.create(project=self.project, user=self.qa, role='qa')

    def _url(self, suffix=''):
        return f'/api/projects/{self.project.id}/{suffix}'

    def test_member_can_view_project(self):
        self.client.force_authenticate(user=self.dev)
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_outsider_cannot_view_project(self):
        self.client.force_authenticate(user=self.outsider)
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_creator_can_add_member(self):
        make_user('newmember')
        self.client.force_authenticate(user=self.creator)
        response = self.client.post(
            self._url('members/'),
            {'username': 'newmember', 'role': 'qa'},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_non_creator_cannot_add_member(self):
        make_user('newmember2')
        self.client.force_authenticate(user=self.dev)
        response = self.client.post(
            self._url('members/'),
            {'username': 'newmember2', 'role': 'qa'},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_creator_can_change_role(self):
        self.client.force_authenticate(user=self.creator)
        response = self.client.patch(
            self._url(f'members/{self.qa.id}/'),
            {'role': 'developer'},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['role'], 'developer')

    def test_member_can_view_own_role(self):
        self.client.force_authenticate(user=self.dev)
        response = self.client.get(self._url('membership/'))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['role'], 'developer')

    def test_member_cannot_change_own_role(self):
        self.client.force_authenticate(user=self.qa)
        response = self.client.patch(
            self._url(f'members/{self.qa.id}/'),
            {'role': 'developer'},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_duplicate_member_rejected(self):
        self.client.force_authenticate(user=self.creator)
        response = self.client.post(
            self._url('members/'),
            {'username': 'devuser', 'role': 'qa'},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_me_does_not_expose_global_role(self):
        self.client.force_authenticate(user=self.dev)
        response = self.client.get(ME_URL)
        self.assertNotIn('role', response.data)
