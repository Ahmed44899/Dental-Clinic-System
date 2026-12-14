"""Run on isolated PostgreSQL; SQLite cannot establish row-lock guarantees."""
import secrets
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, connections
from django.utils import timezone
from oauth2_provider.models import get_access_token_model

from appointments.models import Appointment
from clinics.models import ClinicMembership
from patients.models import PatientProfile
from mcp_auth.appointment_tools import AppointmentQueryError
from mcp_auth.models import ClinicAction
from mcp_auth.write_tools import prepare_action
from mcp_auth.test_writes import writer, writes_enabled, inputs
from mcp_auth.test_appointments import world
from mcp_auth.test_oauth import application, enabled_settings, member

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def postgres_only():
    if connection.vendor != 'postgresql':
        pytest.skip('PostgreSQL row-lock test; intentionally not claimed on SQLite.')


def race(jobs):
    ready = threading.Barrier(len(jobs))
    def execute(job):
        close_old_connections()
        try:
            ready.wait(timeout=10)
            return job()
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = [pool.submit(execute, job) for job in jobs]
        return [future.result(timeout=30) for future in futures]


def test_parallel_exact_retry_creates_one_patient(writer):
    args = inputs(writer, 'create_patient')
    def create():
        return prepare_action(writer.actor, writer.grant.pk, 'create_patient', args)
    outcomes = race([create, create])
    assert outcomes[0] == outcomes[1]
    assert ClinicAction.objects.filter(request_id=args['request_id']).count() == 1
    assert get_user_model()  # No identity substitution by worker threads.
    assert PatientProfile.objects.filter(clinic=writer.clinic, full_name=args['full_name']).count() == 1


def test_parallel_staff_creating_same_patient_gets_one_duplicate_warning(writer):
    second = get_user_model().objects.create_user(username='second-concurrent-registrar')
    ClinicMembership.objects.create(user=second, clinic=writer.clinic, role='receptionist')
    grant = get_access_token_model().objects.create(user=second, application=writer.grant.application,
        token=secrets.token_urlsafe(48), expires=timezone.now() + timedelta(minutes=5),
        scope='clinic:read patients:write', resource=writer.grant.resource)
    args = inputs(writer, 'create_patient')
    other_args = {**args, 'request_id': str(uuid.uuid4())}
    outcomes = race([
        lambda: prepare_action(writer.actor, writer.grant.pk, 'create_patient', args),
        lambda: prepare_action(second, grant.pk, 'create_patient', other_args),
    ])
    assert sorted(outcome['status'] for outcome in outcomes) == ['applied', 'confirmation_required']
    assert PatientProfile.objects.filter(clinic=writer.clinic, full_name=args['full_name']).count() == 1


def test_parallel_different_users_cannot_double_book_one_dentist(writer):
    second = get_user_model().objects.create_user(username='second-concurrent-booker')
    ClinicMembership.objects.create(user=second, clinic=writer.clinic, role='receptionist')
    grant = get_access_token_model().objects.create(user=second, application=writer.grant.application,
        token=secrets.token_urlsafe(48), expires=timezone.now() + timedelta(minutes=5),
        scope='clinic:read appointments:write', resource=[writer.grant.resource[0]])
    args = inputs(writer, 'book_appointment')
    other_args = {**args, 'request_id': str(__import__('uuid').uuid4())}
    def book(user, grant_id, params):
        try:
            return prepare_action(user, grant_id, 'book_appointment', params)['status']
        except AppointmentQueryError:
            return 'rejected'
    outcomes = race([lambda: book(writer.actor, writer.grant.pk, args),
                     lambda: book(second, grant.pk, other_args)])
    assert sorted(outcomes) == ['applied', 'rejected']
    assert Appointment.objects.filter(dentist=writer.one, date_time=args['date_time']).count() == 1
