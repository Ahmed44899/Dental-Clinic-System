from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import Client
from django.urls import reverse

from clinics.models import Clinic, ClinicMembership

pytestmark = pytest.mark.django_db
PASSWORD = 'Temporary-synthetic%5684-frost'


def submitted_data(**changes):
    return {
        'name': 'Learning Dental Practice', 'slug': 'learning-dental-practice',
        'username': 'learning-owner', 'email': 'owner@example.test',
        'password': PASSWORD, 'password_confirmation': PASSWORD, **changes,
    }


@pytest.fixture
def operator():
    return get_user_model().objects.create_superuser('platform-operator', password=PASSWORD)


def test_platform_admin_creates_empty_clinic_and_scoped_admin(operator):
    client = Client(enforce_csrf_checks=True)
    client.force_login(operator)
    url = reverse('admin:create_clinic')
    assert url in client.get(reverse('admin:index')).content.decode()
    form = client.get(url)
    assert form.status_code == 200
    assert b'csrfmiddlewaretoken' in form.content
    assert client.post(url, submitted_data()).status_code == 403
    assert not Clinic.objects.filter(slug='learning-dental-practice').exists()

    response = client.post(url, submitted_data(), follow=True,
                           HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value)
    assert response.redirect_chain == [(reverse('admin:index'), 302)]
    assert b'Created Learning Dental Practice' in response.content
    clinic = Clinic.objects.get(slug='learning-dental-practice')
    membership = clinic.memberships.select_related('user').get()
    user = membership.user
    assert membership.role == ClinicMembership.Role.ADMIN and membership.is_active
    assert user.username == 'learning-owner' and user.check_password(PASSWORD)
    assert user.is_active and not user.is_staff and not user.is_superuser
    assert user.clinic_memberships.count() == 1
    assert PASSWORD.encode() not in response.content


@pytest.mark.parametrize('staff', [None, False, True])
def test_anonymous_and_non_platform_users_cannot_get_or_post(client, staff):
    if staff is not None:
        user = get_user_model().objects.create_user('clinic-admin', is_staff=staff, role='admin')
        clinic = Clinic.objects.create(name='Existing clinic', slug='existing-clinic')
        ClinicMembership.objects.create(user=user, clinic=clinic, role=ClinicMembership.Role.ADMIN)
        client.force_login(user)
    url = reverse('admin:create_clinic')
    for response in [client.get(url), client.post(url, submitted_data())]:
        assert response.status_code == 302
        assert response['Location'].startswith(reverse('admin:login'))
    assert not Clinic.objects.filter(slug='learning-dental-practice').exists()
    assert not get_user_model().objects.filter(username='learning-owner').exists()


@pytest.mark.parametrize('changes,message', [
    ({'password_confirmation': 'different'}, b'Passwords do not match'),
    ({'password': '123', 'password_confirmation': '123'}, b'too short'),
    ({'username': 'PLATFORM-OPERATOR'}, b'Username already exists'),
])
def test_invalid_inputs_do_not_create_a_clinic(client, operator, changes, message):
    client.force_login(operator)
    response = client.post(reverse('admin:create_clinic'), submitted_data(**changes))
    assert response.status_code == 200
    assert message in response.content
    assert PASSWORD.encode() not in response.content
    assert not Clinic.objects.filter(slug='learning-dental-practice').exists()


def test_failed_membership_rolls_back_web_provisioning(client, operator):
    client.force_login(operator)
    with patch('clinics.provisioning.ClinicMembership.objects.create',
               side_effect=IntegrityError('synthetic')):
        response = client.post(reverse('admin:create_clinic'), submitted_data())
    assert response.status_code == 200
    assert b'all writes were rolled back' in response.content
    assert not Clinic.objects.filter(slug='learning-dental-practice').exists()
    assert not get_user_model().objects.filter(username='learning-owner').exists()
