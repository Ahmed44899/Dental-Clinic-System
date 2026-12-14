"""Cross-clinic, scope, pagination, privacy and read-only regression coverage."""
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from appointments.models import Invoice, InvoiceLineItem, PaymentTransaction
from clinics.models import ClinicMembership
from patients.models import PatientProfile
from xrays.models import XRay
from mcp_auth.appointment_tools import AppointmentQueryError
from mcp_auth.read_tools import READ_TOOLS, TOOL_SCOPES, read_tool_for
from mcp_auth.read_tools import invoice_for
from mcp_auth.test_appointments import world
from mcp_auth.test_oauth import (AUTHORIZE, application, authorization_params,
    enabled_settings, exchange, member)
from mcp_auth.test_transport import rpc

pytestmark = pytest.mark.django_db


def args(w, name, **changes):
    result = {'clinic_id': w.clinic.pk}
    if name in {'get_patient_contact', 'list_xrays'}:
        result['patient_id'] = w.patient.pk
    if name in {'get_invoice', 'list_invoice_items', 'list_payment_transactions'}:
        result['appointment_id'] = w.a.pk
    if name == 'get_financial_report':
        result.update(date_from='2026-11-18', date_to='2026-11-18', currency='USD')
    return {**result, **changes}


def direct(w, name, **changes):
    return read_tool_for(w.actor, name, args(w, name, **changes))


def scoped_token(client, user, application, scopes):
    client.force_login(user)
    params = authorization_params(application, scope='clinic:read ' + ' '.join(scopes))
    assert client.get(AUTHORIZE, params, secure=True).status_code == 200
    approved = client.post(AUTHORIZE, {**params, 'allow': 'Authorize'}, secure=True)
    code = parse_qs(urlsplit(approved['Location']).query)['code'][0]
    response = exchange(client, application, code)
    assert response.status_code == 200, response.content
    assert set(response.json()['scope'].split()) == {'clinic:read', *scopes}
    return response.json()['access_token']


@pytest.fixture
def ledger(world):
    invoice = Invoice.objects.get(appointment=world.a)
    item = InvoiceLineItem.objects.create(clinic=world.clinic, invoice=invoice,
        description='Learning charge', quantity=2, unit_price=Decimal('25.00'))
    payment = PaymentTransaction.objects.create(clinic=world.clinic, invoice=invoice,
        transaction_type='payment', amount=Decimal('30.00'), payment_method='cash',
        notes='SECRET-PAYMENT', reference='SECRET-REFERENCE', occurred_at=world.start)
    XRay.objects.create(clinic=world.clinic, patient=world.patient, appointment=world.a,
        description='SECRET-XRAY', image_cloud='https://private.example/SECRET-IMAGE')
    return invoice, item, payment


@pytest.mark.parametrize('descriptor', READ_TOOLS, ids=lambda t: t.name)
def test_each_tool_has_separate_real_oauth_consent(client, world, application, descriptor):
    params = {'name': descriptor.name, 'arguments': args(world, descriptor.name)}
    denied = rpc(client, world.token, params=params).json()['result']
    scope = TOOL_SCOPES[descriptor.name]
    assert denied['isError'] is True and 'structuredContent' not in denied
    assert scope in denied['_meta']['mcp/www_authenticate'][0]
    token = scoped_token(client, world.actor, application, [scope])
    result = rpc(client, token, params=params).json()['result']
    assert result['isError'] is False, result
    assert result['structuredContent']['clinic_id'] == world.clinic.pk


@pytest.mark.parametrize('descriptor', READ_TOOLS, ids=lambda t: t.name)
def test_each_tool_rejects_cross_clinic_and_global_superuser(world, descriptor):
    world.actor.is_superuser = world.actor.is_staff = True
    world.actor.save()
    errors = []
    for clinic_id in (world.other.pk, 9223372036854775807):
        with pytest.raises(AppointmentQueryError) as error:
            direct(world, descriptor.name, clinic_id=clinic_id)
        errors.append(str(error.value))
    assert errors[0] == errors[1]


@pytest.mark.parametrize('descriptor', READ_TOOLS, ids=lambda t: t.name)
def test_every_tool_rechecks_active_membership(world, descriptor):
    ClinicMembership.objects.filter(user=world.actor).update(is_active=False)
    with pytest.raises(AppointmentQueryError):
        direct(world, descriptor.name)


@pytest.mark.parametrize('descriptor', READ_TOOLS, ids=lambda t: t.name)
@pytest.mark.parametrize('change', [{'clinic_id': True}, {'user_id': 1}, {'clinic_id': 0}, {'clinic_id': '2'}])
def test_strict_identity_and_id_validation(world, descriptor, change):
    with pytest.raises(AppointmentQueryError):
        direct(world, descriptor.name, **change)


def test_patient_minimal_fields_and_contact_explicit(world):
    names = direct(world, 'search_patients')
    assert names['items'] == [{'id': world.patient.pk, 'full_name': world.patient.full_name}]
    assert 'SECRET' not in str(names) and 'HIDDEN' not in str(names)
    contact = direct(world, 'get_patient_contact')['patient']
    assert set(contact) == {'id', 'full_name', 'phone', 'email'}
    assert contact['phone'] == 'SECRET-PHONE'
    with pytest.raises(AppointmentQueryError):
        direct(world, 'get_patient_contact', patient_id=world.hidden_patient.pk)
    assert direct(world, 'search_patients', query='SECRET-PHONE')['items'] == names['items']


def test_staff_roles_come_from_clinic_memberships(world):
    world.one.role = 'admin'
    world.one.save()
    result = direct(world, 'list_dentists')['items']
    assert {r['id'] for r in result} == {world.one.pk, world.two.pk}
    assert {r['role'] for r in result} == {'dentist'}
    assert all(set(r) == {'id', 'name', 'role', 'specialization'} for r in result)
    ClinicMembership.objects.filter(user=world.two).update(is_active=False)
    assert [r['id'] for r in direct(world, 'list_dentists')['items']] == [world.one.pk]


def test_billing_amounts_and_xray_privacy(world, ledger):
    invoice = direct(world, 'get_invoice')
    assert invoice['total'] == '50.00' and invoice['net_paid'] == '30.00'
    assert invoice['balance'] == '20.00' and invoice['status'] == 'partial'
    assert direct(world, 'list_invoice_items')['items'][0]['total'] == '50.00'
    for name in ('get_invoice', 'list_invoice_items', 'list_payment_transactions', 'list_xrays'):
        assert 'SECRET' not in str(direct(world, name))
    xrays = direct(world, 'list_xrays')['items']
    assert len(xrays) == 1 and 'image_cloud' not in xrays[0]


def test_invoice_uses_one_query_for_multiple_charges_and_transactions(world, ledger):
    invoice, _, _ = ledger
    InvoiceLineItem.objects.create(clinic=world.clinic, invoice=invoice,
        description='Second charge', quantity=1, unit_price=Decimal('10.00'))
    for kind, amount in [('payment', '15.00'), ('refund', '5.00')]:
        PaymentTransaction.objects.create(clinic=world.clinic, invoice=invoice,
            transaction_type=kind, amount=Decimal(amount), payment_method='cash',
            occurred_at=world.start)
    membership = ClinicMembership.objects.select_related('clinic').get(user=world.actor, clinic=world.clinic)
    with CaptureQueriesContext(connection) as captured:
        totals = invoice_for(membership, world.a.pk, with_totals=True)
    assert len(captured) == 1
    assert (totals.charge_total, totals.payment_total, totals.refund_total) == (
        Decimal('60.00'), Decimal('45.00'), Decimal('5.00'))
    result = direct(world, 'get_invoice')
    assert result['net_paid'] == '40.00' and result['balance'] == '20.00'


@pytest.mark.parametrize('role', ['admin', 'receptionist', 'dentist'])
def test_billing_and_xray_role_visibility(world, ledger, role):
    ClinicMembership.objects.filter(user=world.actor).update(role=role)
    if role == 'dentist':
        with pytest.raises(AppointmentQueryError):
            direct(world, 'get_invoice')
        assert direct(world, 'list_xrays')['items'] == []
        world.actor = world.one
    assert direct(world, 'get_invoice')['balance'] == '20.00'
    assert len(direct(world, 'list_xrays')['items']) == 1
    with pytest.raises(AppointmentQueryError):
        direct(world, 'get_invoice', appointment_id=world.hidden.pk)


def test_corrupt_parent_graphs_fail_closed(world, ledger):
    XRay.objects.create(clinic=world.clinic, patient=world.patient, appointment=world.hidden)
    assert len(direct(world, 'list_xrays')['items']) == 1
    world.a.patient = world.hidden_patient
    world.a.save(update_fields=['patient'])
    with pytest.raises(AppointmentQueryError):
        direct(world, 'get_invoice')
    assert direct(world, 'list_xrays')['items'] == []
    with pytest.raises(AppointmentQueryError):
        direct(world, 'get_financial_report')


def test_report_reuses_rest_totals_and_never_mixes_currencies(world, ledger):
    result = direct(world, 'get_financial_report')
    assert result['summary']['collections'] == '30.00'
    assert result['summary']['outstanding'] == '20.00'
    assert direct(world, 'get_financial_report', currency='EGP')['summary']['collections'] == '0.00'
    world.actor = world.two
    assert direct(world, 'get_financial_report', dentist_id=world.one.pk)['summary']['collections'] == '0.00'


@pytest.mark.parametrize('changes', [
    {'date_from': '20261118'}, {'date_to': '2027-01-01'}, {'currency': 'EUR'},
    {'date_from': None}, {'date_to': '2026-11-17'}, {'dentist_id': True},
])
def test_report_rejects_invalid_filters(world, changes):
    with pytest.raises(AppointmentQueryError):
        direct(world, 'get_financial_report', **changes)


def test_report_refuses_large_volume_not_partial_totals(world, ledger):
    invoice = ledger[0]
    InvoiceLineItem.objects.bulk_create([InvoiceLineItem(clinic=world.clinic,
        invoice=invoice, description='Synthetic', unit_price=1) for _ in range(501)])
    with pytest.raises(AppointmentQueryError, match='processing limit'):
        direct(world, 'get_financial_report')


def test_report_rejects_wrong_clinic_child_rows(world, ledger):
    InvoiceLineItem.objects.filter(pk=ledger[1].pk).update(clinic=world.other)
    with pytest.raises(AppointmentQueryError, match='ownership'):
        direct(world, 'get_financial_report')


def test_signed_pagination_and_sql_limit(world):
    PatientProfile.objects.bulk_create([PatientProfile(clinic=world.clinic, full_name=f'P {i}') for i in range(23)])
    with CaptureQueriesContext(connection) as queries:
        first = direct(world, 'search_patients', limit=2)
    assert first['has_more'] is True and len(first['items']) == 2
    assert any('LIMIT 3' in q['sql'].upper() for q in queries)
    next_page = direct(world, 'search_patients', limit=2, cursor=first['next_cursor'])
    assert not {r['id'] for r in first['items']} & {r['id'] for r in next_page['items']}
    for change in ({'limit': 3}, {'query': 'P'}, {'cursor': first['next_cursor'] + 'bad'}):
        with pytest.raises(AppointmentQueryError):
            direct(world, 'search_patients', **{'limit': 2, 'cursor': first['next_cursor'], **change})
    with pytest.raises(AppointmentQueryError):
        direct(world, 'list_staff', limit=2, cursor=first['next_cursor'])
    with patch('django.core.signing.time.time', return_value=0):
        expired = direct(world, 'search_patients', limit=2)['next_cursor']
    with pytest.raises(AppointmentQueryError):
        direct(world, 'search_patients', limit=2, cursor=expired)


@pytest.mark.parametrize('changes', [{'limit': True}, {'limit': 21}, {'query': []}, {'query': 'x' * 101}])
def test_collection_filters_bounded(world, changes):
    with pytest.raises(AppointmentQueryError):
        direct(world, 'search_patients', **changes)


def test_read_tools_execute_no_writes(world, ledger):
    with CaptureQueriesContext(connection) as queries:
        for descriptor in READ_TOOLS:
            direct(world, descriptor.name)
    assert not any(q['sql'].lstrip().upper().startswith(('INSERT ', 'UPDATE ', 'DELETE ')) for q in queries)


def test_unexpected_backend_error_is_not_exposed(client, world, application):
    token = scoped_token(client, world.actor, application, ['patients:read'])
    with patch('mcp_auth.transport.read_tool_for', side_effect=RuntimeError('SECRET-DB-HOST')):
        result = rpc(client, token, params={'name': 'search_patients',
            'arguments': args(world, 'search_patients')}).json()['result']
    assert result['isError'] is True and 'SECRET' not in str(result)
