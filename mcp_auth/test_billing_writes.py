import uuid

import pytest

from appointments.models import Invoice, InvoiceLineItem, PaymentTransaction
from clinics.models import ClinicMembership
from mcp_auth.test_appointments import world
from mcp_auth.test_oauth import application, enabled_settings, member
from mcp_auth.test_read_tools import scoped_token
from mcp_auth.test_transport import rpc

pytestmark = pytest.mark.django_db


@pytest.fixture
def billing(client, world, application, settings):
    settings.CHATGPT_MCP_WRITES_ENABLED = True
    token = scoped_token(client, world.actor, application, ['billing:write'])
    invoice = Invoice.objects.get(appointment=world.a)
    InvoiceLineItem.objects.create(invoice=invoice, clinic=world.clinic,
        description='Synthetic service', unit_price=100)
    return client, world, token, invoice


def call(client, token, name, args):
    return rpc(client, token, params={'name': name, 'arguments': args}).json()['result']


def params(world, **extra):
    return {'clinic_id': world.clinic.pk, 'appointment_id': world.a.pk,
            'request_id': str(uuid.uuid4()), 'amount': '20.00',
            'currency': 'USD', 'payment_method': 'cash', **extra}


def test_payment_retry_refund_confirmation_and_duplicate_warning(billing):
    client, world, token, invoice = billing
    args = params(world)
    applied = call(client, token, 'record_payment', args)['structuredContent']
    assert applied['status'] == 'applied'
    assert call(client, token, 'record_payment', args)['structuredContent'] == applied
    duplicate = call(client, token, 'record_payment', params(world))['structuredContent']
    assert duplicate['status'] == 'confirmation_required'
    refund = call(client, token, 'record_refund', params(world, amount='5.00'))['structuredContent']
    assert refund['status'] == 'confirmation_required'
    assert invoice.transactions.count() == 1
    confirmation = {key: refund[key] for key in ('action_id', 'confirmation_token')}
    result = call(client, token, 'confirm_clinic_action', confirmation)['structuredContent']
    assert result['status'] == 'applied'
    assert call(client, token, 'confirm_clinic_action', confirmation)['structuredContent'] == result
    assert invoice.transactions.count() == 2
    assert str(invoice.net_paid) == '15.00'


@pytest.mark.parametrize('change', [
    {'amount': '0'}, {'amount': '101'}, {'amount': '1.001'},
    {'amount': '1e1'}, {'currency': 'EGP'}, {'payment_method': 'invalid'},
])
def test_invalid_payments_do_not_write(billing, change):
    client, world, token, invoice = billing
    assert call(client, token, 'record_payment', params(world, **change))['isError']
    assert not invoice.transactions.exists()


def test_billing_scope_clinic_and_role_are_required(billing, application):
    client, world, token, invoice = billing
    read_token = scoped_token(client, world.actor, application, ['billing:read'])
    assert call(client, read_token, 'record_payment', params(world))['isError']
    assert call(client, token, 'record_payment', params(world, clinic_id=world.other.pk))['isError']
    ClinicMembership.objects.filter(clinic=world.clinic, user=world.actor).update(role='dentist')
    assert call(client, token, 'record_payment', params(world))['isError']
    assert not invoice.transactions.exists()


def test_excess_refund_cancelled_visit_and_stale_confirmation(billing):
    client, world, token, invoice = billing
    assert call(client, token, 'record_refund', params(world))['isError']
    assert not call(client, token, 'record_payment', params(world))['isError']
    refund = call(client, token, 'record_refund', params(world, amount='5.00'))['structuredContent']
    assert not call(client, token, 'record_payment', params(world, amount='10.00'))['isError']
    assert call(client, token, 'confirm_clinic_action', {
        key: refund[key] for key in ('action_id', 'confirmation_token')})['isError']
    world.a.status = 'cancelled'
    world.a.save(update_fields=['status'])
    assert call(client, token, 'record_payment', params(world))['isError']
    assert invoice.transactions.filter(transaction_type=PaymentTransaction.TYPE_REFUND).count() == 0


def item_params(world, **changes):
    return {'clinic_id': world.clinic.pk, 'appointment_id': world.a.pk,
            'request_id': str(uuid.uuid4()), 'currency': 'USD', **changes}


def test_billing_workflow_reads_back_exact_balance_and_one_ledger_entry(
        client, world, application, settings):
    settings.CHATGPT_MCP_WRITES_ENABLED = True
    token = scoped_token(client, world.actor, application, ['billing:read', 'billing:write'])
    target = {'clinic_id': world.clinic.pk, 'appointment_id': world.a.pk}
    before = call(client, token, 'get_invoice', target)['structuredContent']
    assert before['total'] == before['balance'] == '0.00'

    charge_args = item_params(world, description='Fictional consultation',
                              quantity='1', unit_price='100.00')
    charge = call(client, token, 'add_invoice_item', charge_args)['structuredContent']
    assert charge['status'] == 'applied'
    after_charge = call(client, token, 'get_invoice', target)['structuredContent']
    assert after_charge['total'] == after_charge['balance'] == '100.00'

    payment_args = params(world, amount='40.00')
    payment = call(client, token, 'record_payment', payment_args)['structuredContent']
    assert payment['status'] == 'applied'
    assert call(client, token, 'record_payment', payment_args)['structuredContent'] == payment

    invoice = call(client, token, 'get_invoice', target)['structuredContent']
    assert invoice['invoice_id'] == before['invoice_id']
    assert {key: invoice[key] for key in ('currency', 'total', 'net_paid', 'balance', 'status')} == {
        'currency': 'USD', 'total': '100.00', 'net_paid': '40.00',
        'balance': '60.00', 'status': 'partial',
    }
    ledger = call(client, token, 'list_payment_transactions', target)['structuredContent']
    assert ledger['has_more'] is False
    assert [(row['id'], row['transaction_type'], row['amount']) for row in ledger['items']] == [
        (payment['result']['transaction_id'], 'payment', '40.00'),
    ]


def test_add_edit_and_remove_charge_with_idempotent_retries(billing):
    client, world, token, invoice = billing
    args = item_params(world, description='Synthetic extra', quantity='2', unit_price='10.50')
    added = call(client, token, 'add_invoice_item', args)['structuredContent']
    assert added['status'] == 'applied'
    assert call(client, token, 'add_invoice_item', args)['structuredContent'] == added
    assert invoice.line_items.count() == 2
    assert str(invoice.total.quantize(invoice.line_items.first().unit_price)) == '121.00'
    item_id = added['result']['item_id']
    updated = call(client, token, 'update_invoice_item', item_params(
        world, item_id=item_id, unit_price='12.00'))['structuredContent']
    assert updated['status'] == 'applied'
    assert invoice.line_items.get(pk=item_id).description == 'Synthetic extra'
    assert invoice.line_items.get(pk=item_id).unit_price == 12
    removal = call(client, token, 'remove_invoice_item', item_params(
        world, item_id=item_id))['structuredContent']
    assert removal['status'] == 'confirmation_required'
    assert invoice.line_items.filter(pk=item_id).exists()
    confirmation = {key: removal[key] for key in ('action_id', 'confirmation_token')}
    removed = call(client, token, 'confirm_clinic_action', confirmation)['structuredContent']
    assert removed['status'] == 'applied' and removed['result']['removed']
    assert call(client, token, 'confirm_clinic_action', confirmation)['structuredContent'] == removed
    assert invoice.line_items.count() == 1


def test_duplicate_charge_and_stale_removal_are_flagged(billing):
    client, world, token, invoice = billing
    matching = item_params(world, description='synthetic service', quantity='1.00', unit_price='100')
    assert call(client, token, 'add_invoice_item', matching)['structuredContent']['status'] == 'confirmation_required'
    item = invoice.line_items.first()
    args = item_params(world, item_id=item.pk)
    removal = call(client, token, 'remove_invoice_item', args)['structuredContent']
    updated = call(client, token, 'update_invoice_item', item_params(
        world, item_id=item.pk, description='Corrected'))['structuredContent']
    assert updated['status'] == 'applied'
    confirmation = {key: removal[key] for key in ('action_id', 'confirmation_token')}
    assert call(client, token, 'confirm_clinic_action', confirmation)['isError']
    assert invoice.line_items.get(pk=item.pk).description == 'Corrected'


def test_payment_blocks_pending_removal_and_new_edits(billing):
    client, world, token, invoice = billing
    item = invoice.line_items.first()
    removal = call(client, token, 'remove_invoice_item', item_params(
        world, item_id=item.pk))['structuredContent']
    assert not call(client, token, 'record_payment', params(world))['isError']
    confirmation = {key: removal[key] for key in ('action_id', 'confirmation_token')}
    assert call(client, token, 'confirm_clinic_action', confirmation)['isError']
    assert call(client, token, 'update_invoice_item', item_params(
        world, item_id=item.pk, quantity='2'))['isError']
    assert call(client, token, 'remove_invoice_item', item_params(world, item_id=item.pk))['isError']
    assert invoice.line_items.filter(pk=item.pk).exists()


@pytest.mark.parametrize('change', [
    {'quantity': '0'}, {'quantity': '0.001'}, {'unit_price': '-1'},
    {'unit_price': '1e2'}, {'currency': 'EGP'}, {'description': ' '},
])
def test_invalid_new_charge_is_not_saved(billing, change):
    client, world, token, invoice = billing
    args = item_params(world, **{'description': 'Extra', 'quantity': '1', 'unit_price': '10', **change})
    assert call(client, token, 'add_invoice_item', args)['isError']
    assert invoice.line_items.count() == 1


def test_charge_edit_requires_scope_and_matching_invoice(billing, application):
    client, world, token, invoice = billing
    item = invoice.line_items.first()
    args = item_params(world, item_id=item.pk, unit_price='10')
    read_token = scoped_token(client, world.actor, application, ['billing:read'])
    assert call(client, read_token, 'update_invoice_item', args)['isError']
    assert call(client, token, 'update_invoice_item', {**args, 'appointment_id': world.b.pk})['isError']
    assert call(client, token, 'update_invoice_item', {**args, 'clinic_id': world.other.pk})['isError']
    ClinicMembership.objects.filter(clinic=world.clinic, user=world.actor).update(role='dentist')
    assert call(client, token, 'update_invoice_item', args)['isError']
    item.refresh_from_db()
    assert item.unit_price == 100
