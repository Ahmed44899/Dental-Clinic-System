"""Agent-only writes: direct success, scoped authority and retry safety."""
import uuid
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from django.utils import timezone
from oauth2_provider.models import get_access_token_model
from rest_framework.test import APIClient

from appointments.models import Appointment, Invoice, PaymentTransaction
from clinics.models import ClinicMembership
from patients.models import PatientProfile
from mcp_auth.models import ClinicAction
from mcp_auth.write_tools import prepare_action, confirm_action, get_action_status
from mcp_auth.appointment_tools import AppointmentQueryError
from mcp_auth.test_appointments import world
from mcp_auth.test_oauth import application, enabled_settings, member
from mcp_auth.test_read_tools import scoped_token
from mcp_auth.test_transport import rpc

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def writes_enabled(settings):
    settings.CHATGPT_MCP_WRITES_ENABLED = True


@pytest.fixture
def writer(client, world, application):
    world.token = scoped_token(client, world.actor, application, ['patients:write', 'appointments:write'])
    world.grant = get_access_token_model().objects.filter(user=world.actor).order_by('-pk').first()
    return world


def inputs(w, operation, **changes):
    fields = {'clinic_id': w.clinic.pk, 'request_id': str(uuid.uuid4())}
    when = (timezone.now() + timedelta(days=3)).replace(microsecond=0).astimezone(ZoneInfo('Africa/Cairo'))
    if operation == 'create_patient':
        fields.update(full_name='Fresh Synthetic Patient', phone='+20123456789', email='new@example.invalid')
    elif operation == 'update_patient_contact':
        fields.update(patient_id=w.patient.pk, phone='+20987654321')
    elif operation == 'book_appointment':
        fields.update(patient_id=w.patient.pk, dentist_id=w.one.pk, date_time=when.isoformat(),
                      timezone='Africa/Cairo', duration_minutes=30)
    elif operation == 'reschedule_appointment':
        fields.update(appointment_id=w.a.pk, date_time=when.isoformat(), timezone='Africa/Cairo', duration_minutes=30)
    elif operation == 'cancel_appointment':
        fields.update(appointment_id=w.a.pk)
    return {**fields, **changes}


def run(w, operation, **changes):
    return prepare_action(w.actor, w.grant.pk, operation, inputs(w, operation, **changes))


@pytest.mark.parametrize('operation', ['create_patient', 'update_patient_contact', 'book_appointment',
                                     'reschedule_appointment', 'cancel_appointment'])
def test_each_clear_write_executes_via_real_rpc_without_app_approval(client, writer, operation):
    args = inputs(writer, operation)
    result = rpc(client, writer.token, params={'name': operation, 'arguments': args}).json()['result']
    assert not result['isError'], result
    outcome = result['structuredContent']
    assert outcome['status'] == 'applied' and 'approval_url' not in outcome
    if operation == 'create_patient':
        assert PatientProfile.objects.get(pk=outcome['result']['patient_id']).full_name == args['full_name']
    elif operation == 'update_patient_contact':
        writer.patient.refresh_from_db()
        assert writer.patient.phone == args['phone']
    elif operation == 'book_appointment':
        assert Appointment.objects.filter(pk=outcome['result']['appointment_id']).exists()
        assert Invoice.objects.filter(appointment_id=outcome['result']['appointment_id']).count() == 1
    else:
        writer.a.refresh_from_db()
        assert writer.a.status == ('cancelled' if operation == 'cancel_appointment' else 'scheduled')
    status = rpc(client, writer.token, params={'name': 'get_action_status',
        'arguments': {'action_id': outcome['action_id']}}).json()['result']['structuredContent']
    assert status['status'] == 'applied'


@pytest.mark.parametrize('operation', ['create_patient', 'update_patient_contact', 'book_appointment',
                                     'reschedule_appointment', 'cancel_appointment'])
def test_exact_retries_return_same_outcome_once(writer, operation):
    args = inputs(writer, operation)
    first = prepare_action(writer.actor, writer.grant.pk, operation, args)
    assert first['status'] == 'applied'
    assert prepare_action(writer.actor, writer.grant.pk, operation, args) == first
    assert ClinicAction.objects.count() == 1
    changed = {**args, 'clinic_id': writer.other.pk}
    with pytest.raises(AppointmentQueryError):
        prepare_action(writer.actor, writer.grant.pk, operation, changed)


def test_request_id_cannot_be_reused_for_different_payload(writer):
    args = inputs(writer, 'create_patient')
    prepare_action(writer.actor, writer.grant.pk, 'create_patient', args)
    with pytest.raises(AppointmentQueryError, match='different action'):
        prepare_action(writer.actor, writer.grant.pk, 'create_patient', {**args, 'full_name': 'Changed'})


def test_duplicate_patient_challenge_is_confirmed_in_chat_tools_only(client, writer):
    before = PatientProfile.objects.count()
    pending = run(writer, 'create_patient', full_name=writer.patient.full_name)
    assert pending['status'] == 'confirmation_required'
    assert 'approval_url' not in pending and PatientProfile.objects.count() == before
    assert 'duplicate' in pending['result']['warning'].lower()
    args = {k: pending[k] for k in ('action_id', 'confirmation_token')}
    result = rpc(client, writer.token, params={'name': 'confirm_clinic_action', 'arguments': args}).json()['result']
    assert not result['isError'], result
    assert result['structuredContent']['status'] == 'applied'
    assert PatientProfile.objects.count() == before + 1
    assert confirm_action(writer.actor, writer.grant.pk, args)['status'] == 'applied'
    assert PatientProfile.objects.count() == before + 1


@pytest.mark.parametrize('blank', ['', '   '])
def test_clearing_contacts_requires_chat_confirmation(writer, blank):
    pending = run(writer, 'update_patient_contact', phone=blank, email=blank)
    assert pending['status'] == 'confirmation_required'
    writer.patient.refresh_from_db()
    assert writer.patient.phone == 'SECRET-PHONE'


def test_expiry_guard_blocks_scheduling_before_save(writer, monkeypatch):
    from mcp_auth import write_tools
    from types import SimpleNamespace

    check = write_tools.require_current_action
    def expired(action, grant):
        monkeypatch.setattr(write_tools, 'timezone', SimpleNamespace(now=lambda: action.expires_at))
        check(action, grant)

    pending = run(writer, 'book_appointment', is_emergency_overbook=True,
                  emergency_reason='Explicit emergency')
    before = Appointment.objects.count()
    monkeypatch.setattr(write_tools, 'require_current_action', expired)
    outcome = confirm_action(writer.actor, writer.grant.pk,
        {k: pending[k] for k in ('action_id', 'confirmation_token')})
    assert outcome['status'] == 'expired'
    assert Appointment.objects.count() == before


def test_emergency_conflict_needs_explicit_flag_reason_and_chat_confirmation(writer):
    first = run(writer, 'book_appointment')
    appointment = Appointment.objects.get(pk=first['result']['appointment_id'])
    shared = {'date_time': appointment.date_time.astimezone(ZoneInfo('Africa/Cairo')).isoformat()}
    with pytest.raises(AppointmentQueryError):
        run(writer, 'book_appointment', **shared)
    with pytest.raises(AppointmentQueryError):
        run(writer, 'book_appointment', **shared, is_emergency_overbook=True)
    pending = run(writer, 'book_appointment', **shared, is_emergency_overbook=True, emergency_reason='Explicit emergency')
    assert pending['status'] == 'confirmation_required'
    confirmed = confirm_action(writer.actor, writer.grant.pk,
        {k: pending[k] for k in ('action_id', 'confirmation_token')})
    assert confirmed['status'] == 'applied'
    assert Appointment.objects.get(pk=confirmed['result']['appointment_id']).is_emergency_overbook is True


def test_different_dentists_can_book_same_time(writer):
    first = run(writer, 'book_appointment')
    start = Appointment.objects.get(pk=first['result']['appointment_id']).date_time.astimezone(ZoneInfo('Africa/Cairo'))
    assert run(writer, 'book_appointment', dentist_id=writer.two.pk, date_time=start.isoformat())['status'] == 'applied'


def test_cancellation_requires_its_invoice(writer):
    Invoice.objects.filter(appointment=writer.a).delete()
    with pytest.raises(AppointmentQueryError, match='invoice unavailable'):
        run(writer, 'cancel_appointment')
    writer.a.refresh_from_db()
    assert writer.a.status == 'scheduled'


def test_paid_visit_cancel_is_flagged_and_ledger_is_preserved(writer):
    invoice = Invoice.objects.get(appointment=writer.a)
    PaymentTransaction.objects.create(invoice=invoice, clinic=writer.clinic,
        transaction_type='payment', amount=10, payment_method='cash', occurred_at=timezone.now())
    pending = run(writer, 'cancel_appointment')
    assert pending['status'] == 'confirmation_required'
    outcome = confirm_action(writer.actor, writer.grant.pk,
        {k: pending[k] for k in ('action_id', 'confirmation_token')})
    assert outcome['status'] == 'applied'
    assert PaymentTransaction.objects.filter(invoice=invoice).count() == 1


@pytest.mark.parametrize('operation', ['create_patient', 'update_patient_contact', 'book_appointment',
                                     'reschedule_appointment', 'cancel_appointment'])
def test_no_write_with_only_read_scope(client, writer, operation, application):
    token = scoped_token(client, writer.actor, application, ['patients:read', 'appointments:read'])
    denied = rpc(client, token, params={'name': operation, 'arguments': inputs(writer, operation)}).json()['result']
    assert denied['isError'] and 'mcp/www_authenticate' in denied['_meta']
    assert ClinicAction.objects.count() == 0


@pytest.mark.parametrize('operation', ['create_patient', 'update_patient_contact', 'book_appointment',
                                     'reschedule_appointment', 'cancel_appointment'])
def test_inactive_membership_and_cross_clinic_fail_closed(writer, operation):
    with pytest.raises(AppointmentQueryError):
        run(writer, operation, clinic_id=writer.other.pk)
    ClinicMembership.objects.filter(user=writer.actor).update(is_active=False)
    with pytest.raises(AppointmentQueryError):
        run(writer, operation)
    assert ClinicAction.objects.count() == 0


@pytest.mark.parametrize('changes', [{'clinic_id': True}, {'duration_minutes': True},
    {'dentist_id': 0}, {'date_time': '2026-12-01T10:00:00'}, {'timezone': 'Invalid/Zone'},
    {'date_time': '2026-12-01T10:00:00+00:00', 'timezone': 'Africa/Cairo'},
    {'patient_id': True}, {'confirmed': True}, {'status': 'completed'}])
def test_strict_booking_inputs_no_guessed_time_or_privileged_fields(writer, changes):
    with pytest.raises(AppointmentQueryError):
        run(writer, 'book_appointment', **changes)
    assert ClinicAction.objects.count() == 0


def test_dentist_permissions_do_not_use_global_role(writer):
    ClinicMembership.objects.filter(user=writer.actor).update(role='dentist')
    writer.actor.role = 'admin'
    writer.actor.is_superuser = True
    writer.actor.save()
    for operation in ('create_patient', 'book_appointment', 'reschedule_appointment', 'cancel_appointment'):
        with pytest.raises(AppointmentQueryError):
            run(writer, operation)
    assert run(writer, 'update_patient_contact')['status'] == 'applied'


def test_expired_revoked_and_mismatched_confirmations_do_not_mutate(writer):
    pending = run(writer, 'create_patient', full_name=writer.patient.full_name)
    args = {k: pending[k] for k in ('action_id', 'confirmation_token')}
    with pytest.raises(AppointmentQueryError):
        confirm_action(writer.actor, writer.grant.pk, {**args, 'confirmation_token': args['confirmation_token'] + 'x'})
    ClinicAction.objects.filter(pk=pending['action_id']).update(expires_at=timezone.now() - timedelta(seconds=1))
    assert confirm_action(writer.actor, writer.grant.pk, args)['status'] == 'expired'
    writer.grant.delete()
    with pytest.raises(AppointmentQueryError):
        confirm_action(writer.actor, writer.grant.pk, args)


def test_stale_contact_challenge_cannot_overwrite_newer_data(writer):
    pending = run(writer, 'update_patient_contact', phone='', email='')
    PatientProfile.objects.filter(pk=writer.patient.pk).update(phone='999999')
    with pytest.raises(AppointmentQueryError, match='changed'):
        confirm_action(writer.actor, writer.grant.pk,
            {k: pending[k] for k in ('action_id', 'confirmation_token')})
    writer.patient.refresh_from_db()
    assert writer.patient.phone == '999999'


def test_status_is_private_to_user_and_oauth_application(writer):
    outcome = run(writer, 'create_patient')
    args = {'action_id': outcome['action_id']}
    with pytest.raises(AppointmentQueryError):
        get_action_status(writer.actor, writer.grant.pk + 1000, args)
    with pytest.raises(AppointmentQueryError):
        get_action_status(writer.one, writer.grant.pk, args)


def test_base_scope_cannot_leak_pending_patient_payload_or_confirm(client, writer, application):
    pending = run(writer, 'update_patient_contact', phone='', email='')
    token = scoped_token(client, writer.actor, application, [])
    response = rpc(client, token, params={'name': 'get_action_status',
        'arguments': {'action_id': pending['action_id']}}).json()['result']
    data = response['structuredContent']
    assert 'confirmation_token' not in data and 'proposed_change' not in data and data['result'] == {}
    denied = rpc(client, token, params={'name': 'confirm_clinic_action',
        'arguments': {k: pending[k] for k in ('action_id', 'confirmation_token')}}).json()['result']
    assert denied['isError'] is True
    writer.patient.refresh_from_db()
    assert writer.patient.phone == 'SECRET-PHONE'


def test_writes_disabled_even_for_write_scoped_token(client, writer, settings):
    settings.CHATGPT_MCP_WRITES_ENABLED = False
    names = [t['name'] for t in rpc(client, writer.token, 'tools/list', {}).json()['result']['tools']]
    assert 'book_appointment' not in names and 'confirm_clinic_action' not in names
    assert rpc(client, writer.token, params={'name': 'book_appointment',
        'arguments': inputs(writer, 'book_appointment')}).json()['result']['isError']
    assert ClinicAction.objects.count() == 0


def test_rest_still_uses_same_scheduling_rules(writer):
    args = inputs(writer, 'book_appointment')
    api = APIClient()
    api.force_authenticate(writer.actor)
    response = api.post('/api/appointments/', {'patient': args['patient_id'],
        'dentist': args['dentist_id'], 'date_time': args['date_time'],
        'duration_minutes': 30}, format='json', HTTP_X_CLINIC_ID=str(writer.clinic.pk))
    assert response.status_code == 201, response.data
    with pytest.raises(AppointmentQueryError):
        prepare_action(writer.actor, writer.grant.pk, 'book_appointment', args)
