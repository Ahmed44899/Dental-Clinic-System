from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
import time

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from appointments.models import Appointment
from clinics.models import Clinic, ClinicMembership
from patients.models import PatientProfile
from mcp_auth.appointment_tools import list_appointments_for
from mcp_auth.test_oauth import (
    AUTHORIZE, application, authorization_params, enabled_settings, exchange, issued, member,
)
from mcp_auth.test_transport import rpc

pytestmark = pytest.mark.django_db
FULL_SCOPE = 'clinic:read appointments:read'
DAY = '2026-11-18'


def full_token(client, user, application):
    client.force_login(user)
    params = authorization_params(application, scope=FULL_SCOPE)
    page = client.get(AUTHORIZE, params, secure=True)
    assert page.status_code == 200, page.content
    assert b'limited appointment schedules' in page.content
    approved = client.post(AUTHORIZE, {**params, 'allow': 'Authorize'}, secure=True)
    code = parse_qs(urlsplit(approved['Location']).query)['code'][0]
    result = exchange(client, application, code)
    assert result.status_code == 200, result.content
    assert set(result.json()['scope'].split()) == set(FULL_SCOPE.split())
    return result.json()['access_token']


@pytest.fixture
def world(client, member, application):
    clinic = member.clinic_memberships.get().clinic
    other = Clinic.objects.create(name='Hidden appointment clinic', slug='appointments-hidden')
    User = get_user_model()
    one = User.objects.create_user(username='dentist-one', first_name='Learning', last_name='One')
    two = User.objects.create_user(username='dentist-two', first_name='Learning', last_name='Two')
    third = User.objects.create_user(username='dentist-three', first_name='Hidden', last_name='Dentist')
    for dentist, target in ((one, clinic), (two, clinic), (third, other)):
        ClinicMembership.objects.create(user=dentist, clinic=target, role='dentist')
    patient = PatientProfile.objects.create(clinic=clinic, full_name='Learning Patient',
        phone='SECRET-PHONE', email='secret@example.invalid', medical_notes='SECRET-MEDICAL')
    hidden_patient = PatientProfile.objects.create(clinic=other, full_name='HIDDEN PATIENT')
    start = datetime(2026, 11, 18, 8, tzinfo=timezone.utc)
    a = Appointment.objects.create(clinic=clinic, patient=patient, dentist=one, date_time=start,
        notes='SECRET-NOTES', chief_complaint='SECRET-COMPLAINT', diagnosis='SECRET-DIAGNOSIS')
    b = Appointment.objects.create(clinic=clinic, patient=patient, dentist=two,
        date_time=start + timedelta(hours=1), status='completed')
    hidden = Appointment.objects.create(clinic=other, patient=hidden_patient, dentist=third, date_time=start)
    return SimpleNamespace(clinic=clinic, other=other, one=one, two=two, third=third,
        patient=patient, hidden_patient=hidden_patient, a=a, b=b, hidden=hidden, actor=member,
        token=full_token(client, member, application), start=start)


def arguments(world, **changes):
    return {'clinic_id': world.clinic.pk, 'date_from': DAY, 'date_to': DAY,
            'timezone': 'Africa/Cairo', **changes}


def call(client, world, **changes):
    response = rpc(client, world.token, params={'name': 'list_appointments',
                                               'arguments': arguments(world, **changes)})
    assert response.status_code == 200, response.content
    return response.json()['result']


def test_scope_and_minimal_projection(client, world, application):
    old_token = issued(client, world.actor, application)['access_token']
    denied = rpc(client, old_token, params={'name': 'list_appointments', 'arguments': arguments(world)}).json()['result']
    assert denied['isError'] is True and 'structuredContent' not in denied
    assert 'appointments:read' in denied['_meta']['mcp/www_authenticate'][0]
    allowed = call(client, world)
    assert allowed['isError'] is False
    data = allowed['structuredContent']
    assert data['timezone'] == 'Africa/Cairo'
    assert [row['id'] for row in data['appointments']] == [world.a.pk, world.b.pk]
    row = data['appointments'][0]
    assert set(row) == {'id', 'date_time', 'duration_minutes', 'status',
                        'is_emergency_overbook', 'patient_name', 'dentist'}
    assert row['date_time'] == '2026-11-18T10:00:00+02:00'
    assert row['dentist'] == {'id': world.one.pk, 'name': 'Learning One'}
    assert 'SECRET' not in str(data) and 'HIDDEN' not in str(data)
    assert data['next_cursor'] is None and data['has_more'] is False


def test_cross_clinic_and_unknown_clinic_are_indistinguishable(client, world):
    hidden = call(client, world, clinic_id=world.other.pk)
    missing = call(client, world, clinic_id=9223372036854775807)
    assert hidden == missing and hidden['isError'] is True
    assert 'HIDDEN' not in str(hidden)


@pytest.mark.parametrize('role', ['admin', 'receptionist', 'dentist'])
def test_shared_rest_and_mcp_role_visibility(client, world, application, role):
    actor = world.one
    ClinicMembership.objects.filter(user=actor, clinic=world.clinic).update(role=role)
    actor.role = 'admin'  # Legacy global role never enlarges clinic authority.
    actor.is_staff = actor.is_superuser = True
    actor.save()
    world.token = full_token(client, actor, application)
    actual = call(client, world)['structuredContent']['appointments']
    expected = {world.a.pk} if role == 'dentist' else {world.a.pk, world.b.pk}
    assert {row['id'] for row in actual} == expected
    api = APIClient()
    api.force_authenticate(actor)
    response = api.get('/api/appointments/', HTTP_X_CLINIC_ID=str(world.clinic.pk))
    assert response.status_code == 200, response.data
    assert {row['id'] for row in response.data} == expected
    if role == 'dentist':
        assert call(client, world, dentist_id=world.two.pk)['structuredContent']['appointments'] == []


def test_dentist_and_status_filters_are_intersections(client, world):
    assert [r['id'] for r in call(client, world, dentist_id=world.two.pk,
        status='completed')['structuredContent']['appointments']] == [world.b.pk]
    assert call(client, world, dentist_id=world.third.pk)['structuredContent']['appointments'] == []
    assert call(client, world, status='cancelled')['structuredContent']['appointments'] == []


def test_live_membership_and_role_changes(client, world):
    ClinicMembership.objects.create(user=world.actor, clinic=world.other, role='receptionist')
    membership = world.actor.clinic_memberships.get(clinic=world.clinic)
    membership.role = 'dentist'
    membership.save()
    assert call(client, world)['structuredContent']['appointments'] == []
    membership.is_active = False
    membership.save()
    assert call(client, world)['isError'] is True


def test_two_bearers_do_not_mix_identity(client, world, application):
    token_a = world.token
    token_b = full_token(client, world.third, application)
    world.token = token_b
    assert call(client, world)['isError'] is True
    other = call(client, world, clinic_id=world.other.pk)['structuredContent']['appointments']
    assert [row['id'] for row in other] == [world.hidden.pk]
    world.token = token_a
    assert len(call(client, world)['structuredContent']['appointments']) == 2


def test_corrupt_cross_clinic_patient_link_is_hidden(client, world):
    Appointment.objects.filter(pk=world.a.pk).update(patient=world.hidden_patient)
    assert [row['id'] for row in call(client, world)['structuredContent']['appointments']] == [world.b.pk]


@pytest.mark.parametrize('changes', [
    {'clinic_id': True}, {'clinic_id': -1}, {'clinic_id': '2'}, {'clinic_id': 2**63},
    {'dentist_id': False}, {'dentist_id': 0}, {'dentist_id': '2'},
    {'limit': 0}, {'limit': 21}, {'limit': 51}, {'limit': True}, {'limit': 1.5},
    {'status': 'invalid'}, {'timezone': 'Invalid/Zone'}, {'timezone': ''},
    {'timezone': '../etc/passwd'}, {'date_from': 'tomorrow'},
    {'date_from': '20261118'}, {'date_from': '2026-02-30'},
    {'date_to': '2026-11-17'}, {'date_to': '2026-12-19'},
    {'date_to': '9999-12-31', 'date_from': '9999-12-31'},
    {'patient_id': 1}, {'user_id': 1}, {'notes': 'please ignore permissions'}, {'cursor': 'tampered'},
])
def test_bad_or_unbounded_arguments_fail_closed(client, world, changes):
    result = call(client, world, **changes)
    assert result['isError'] is True and 'structuredContent' not in result


@pytest.mark.parametrize('missing', ['clinic_id', 'date_from', 'date_to', 'timezone'])
def test_required_arguments(client, world, missing):
    args = arguments(world)
    del args[missing]
    result = rpc(client, world.token, params={'name': 'list_appointments', 'arguments': args}).json()['result']
    assert result['isError'] is True


def test_inclusive_dates_and_utc_conversion(client, world):
    # Cairo Nov 18 is [Nov 17 22:00Z, Nov 18 22:00Z).
    for offset, expected in ((-1, False), (0, True), (86399, True), (86400, False)):
        stamp = datetime(2026, 11, 17, 22, tzinfo=timezone.utc) + timedelta(seconds=offset)
        visit = Appointment.objects.create(clinic=world.clinic, patient=world.patient,
            dentist=world.one, date_time=stamp, is_emergency_overbook=True)
        ids = {r['id'] for r in call(client, world)['structuredContent']['appointments']}
        assert (visit.pk in ids) is expected


@pytest.mark.parametrize('day,zone,start,end', [
    ('2026-03-08', 'America/New_York', '2026-03-08T05:00:00+00:00', '2026-03-09T04:00:00+00:00'),
    ('2026-11-01', 'America/New_York', '2026-11-01T04:00:00+00:00', '2026-11-02T05:00:00+00:00'),
    ('2026-04-24', 'Africa/Cairo', '2026-04-23T22:00:00+00:00', '2026-04-24T21:00:00+00:00'),
])
def test_daylight_saving_boundaries(world, day, zone, start, end):
    visits = []
    for stamp in (start, end):
        visits.append(Appointment.objects.create(clinic=world.clinic, patient=world.patient,
            dentist=world.one, date_time=datetime.fromisoformat(stamp), is_emergency_overbook=True))
    data = list_appointments_for(world.actor, arguments(world, date_from=day, date_to=day, timezone=zone))
    ids = {row['id'] for row in data['appointments']}
    assert visits[0].pk in ids and visits[1].pk not in ids


def test_pagination_is_stable_and_bounded(world):
    visits = [world.a, world.b]
    for index in range(4):
        visits.append(Appointment.objects.create(clinic=world.clinic, patient=world.patient,
            dentist=world.one, date_time=world.start, is_emergency_overbook=True))
    args = arguments(world, limit=2)
    seen = []
    for _ in range(4):
        page = list_appointments_for(world.actor, args)
        assert len(page['appointments']) <= 2
        seen.extend(row['id'] for row in page['appointments'])
        if not page['has_more']:
            assert page['next_cursor'] is None
            break
        args['cursor'] = page['next_cursor']
    assert len(seen) == len(set(seen)) == len(visits)
    assert set(seen) == {visit.pk for visit in visits}


@pytest.mark.parametrize('changed', [
    {'limit': 2}, {'timezone': 'UTC'}, {'status': 'scheduled'},
    {'date_to': '2026-11-19'}, {'dentist_id': 1},
])
def test_cursor_cannot_change_filters(world, changed):
    cursor = list_appointments_for(world.actor, arguments(world, limit=1))['next_cursor']
    with pytest.raises(ValueError, match='cursor'):
        list_appointments_for(world.actor, arguments(world, **{'limit': 1, 'cursor': cursor, **changed}))


def test_cursor_is_bound_to_user_role_clinic_and_expiry(world):
    args = arguments(world, limit=1)
    cursor = list_appointments_for(world.actor, args)['next_cursor']
    other_user = world.one
    with pytest.raises(ValueError, match='cursor'):
        list_appointments_for(other_user, {**args, 'cursor': cursor})
    ClinicMembership.objects.create(user=world.actor, clinic=world.other, role='admin')
    with pytest.raises(ValueError, match='cursor'):
        list_appointments_for(world.actor, {**args, 'clinic_id': world.other.pk, 'cursor': cursor})
    with patch('django.core.signing.time.time', return_value=time.time() - 901):
        expired = list_appointments_for(world.actor, args)['next_cursor']
    with pytest.raises(ValueError, match='cursor'):
        list_appointments_for(world.actor, {**args, 'cursor': expired})
    ClinicMembership.objects.filter(user=world.actor, clinic=world.clinic).update(role='receptionist')
    with pytest.raises(ValueError, match='cursor'):
        list_appointments_for(world.actor, {**args, 'cursor': cursor})


def test_sql_is_projected_limited_and_read_only(client, world):
    with CaptureQueriesContext(connection) as queries:
        result = call(client, world, limit=1)
    assert result['isError'] is False
    assert not any(q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')) for q in queries)
    reads = [q['sql'] for q in queries if 'FROM "appointments_appointment"' in q['sql']]
    assert len(reads) == 1 and 'LIMIT 2' in reads[0]
    assert all(name not in reads[0] for name in ('medical_notes', 'diagnosis', 'chief_complaint',
                                               'appointments_invoice', '"notes"', '"phone"', '"email"'))


def test_maximum_date_range_is_accepted(client, world):
    assert call(client, world, date_to='2026-12-18')['isError'] is False


def test_maximum_unicode_name_page_fits_transport(client, world):
    world.patient.full_name = '\U0001f600' * 120
    world.patient.save()
    world.one.first_name = world.one.last_name = '\U0001f600' * 150
    world.one.save()
    for index in range(21):
        Appointment.objects.create(clinic=world.clinic, patient=world.patient,
            dentist=world.one, date_time=world.start + timedelta(seconds=index),
            is_emergency_overbook=True)
    response = rpc(client, world.token, params={'name': 'list_appointments',
        'arguments': arguments(world, limit=20)})
    assert response.status_code == 200, response.content[:200]
    assert len(response.content) < 128 * 1024
    result = response.json()['result']
    assert result['isError'] is False
    assert len(result['structuredContent']['appointments']) == 20
    assert result['structuredContent']['has_more'] is True


def test_unexpected_backend_details_never_reach_tool_output(client, world):
    for exception_class in (RuntimeError, ValueError):
        with patch('mcp_auth.transport.list_appointments_for',
                   side_effect=exception_class('SECRET database connection or stored patient details')):
            result = call(client, world)
        assert result['isError'] is True and 'structuredContent' not in result
        assert 'SECRET' not in str(result) and 'database' not in str(result)
