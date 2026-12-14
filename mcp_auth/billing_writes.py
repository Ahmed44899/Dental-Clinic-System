"""Clinic-scoped invoice charges and ledger entries; no funds are moved."""
import hashlib
import re

from rest_framework.exceptions import ValidationError

from appointments.models import Invoice
from appointments.serializers import InvoiceLineItemSerializer, PaymentTransactionSerializer
from appointments.services import require_editable_line_items, validate_ledger_entry
from .appointment_tools import AppointmentQueryError


LEDGER_OPERATIONS = {'record_payment': 'payment', 'record_refund': 'refund'}
LINE_ITEM_OPERATIONS = {'add_invoice_item', 'update_invoice_item', 'remove_invoice_item'}
OPERATIONS = set(LEDGER_OPERATIONS) | LINE_ITEM_OPERATIONS
ITEM_FIELDS = {'description', 'procedure_code', 'quantity', 'unit_price'}


def validate_billing(membership, operation, payload):
    if membership.role not in {'admin', 'receptionist'}:
        raise AppointmentQueryError('Your clinic role does not permit ledger changes.')
    for key in ('amount', 'quantity', 'unit_price'):
        if key in payload and not re.fullmatch(r'[0-9]{1,10}(?:\.[0-9]{1,2})?', payload[key]):
            raise AppointmentQueryError('Use decimal strings with at most two decimal places, without commas.')
    # Lock the invoice, the same synchronization point used by REST ledger
    # and line-item writes. Do not take locks on joined patient/dentist rows.
    invoice = Invoice.objects.select_for_update(of=('self',)).filter(
        clinic_id=membership.clinic_id,
        appointment_id=payload['appointment_id'],
        appointment__clinic_id=membership.clinic_id,
        appointment__patient__clinic_id=membership.clinic_id,
    ).first()
    if invoice is None:
        raise AppointmentQueryError('Invoice unavailable or not permitted.')
    if invoice.currency != payload['currency']:
        raise AppointmentQueryError('Currency does not match the invoice. No conversion was performed.')
    if (invoice.line_items.exclude(clinic_id=membership.clinic_id).exists()
            or invoice.transactions.exclude(clinic_id=membership.clinic_id).exists()):
        raise AppointmentQueryError('Invoice ownership requires review.')
    if operation in LINE_ITEM_OPERATIONS:
        return validate_line_item(operation, invoice, payload)
    serializer = PaymentTransactionSerializer(data={
        'transaction_type': LEDGER_OPERATIONS[operation], 'amount': payload['amount'],
        'payment_method': payload['payment_method'],
    })
    try:
        serializer.is_valid(raise_exception=True)
        validate_ledger_entry(invoice, serializer.validated_data)
    except ValidationError as exc:
        raise AppointmentQueryError('Ledger entry not saved: ' + str(exc.detail)) from None
    latest = invoice.transactions.order_by('-pk').values_list('pk', flat=True).first()
    version = hashlib.sha256(repr((invoice.pk, invoice.currency,
        invoice.appointment.status, invoice.total, invoice.net_paid, latest)).encode()).hexdigest()
    return serializer, invoice, version


def billing_warning(operation, invoice, serializer):
    if operation == 'remove_invoice_item':
        return 'This permanently removes the specified charge from its invoice. Confirm the exact line item.'
    if operation == 'update_invoice_item':
        return ''
    if operation == 'add_invoice_item':
        fields = serializer.validated_data
        if invoice.line_items.filter(description__iexact=fields['description'],
                quantity=fields['quantity'], unit_price=fields['unit_price']).exists():
            return 'A matching charge is already on this invoice. Confirm this is a separate charge.'
        return ''
    if operation == 'record_refund':
        return 'Confirm that this refund was already issued outside the app. This records it in the ledger only.'
    data = serializer.validated_data
    if invoice.transactions.filter(transaction_type='payment', amount=data['amount'],
                                   payment_method=data['payment_method']).exists():
        return 'A matching amount and method already exist on this invoice. Confirm this is a separate payment.'
    return ''


def validate_line_item(operation, invoice, payload):
    fields = {key: value for key, value in payload.items() if key in ITEM_FIELDS}
    item = None
    try:
        if operation != 'add_invoice_item':
            item = invoice.line_items.filter(pk=payload['item_id'], clinic_id=invoice.clinic_id).first()
            if item is None:
                raise AppointmentQueryError('Invoice item unavailable or not permitted.')
            require_editable_line_items(invoice)
        if operation == 'update_invoice_item' and not fields:
            raise AppointmentQueryError('Supply at least one charge field to update.')
        serializer = InvoiceLineItemSerializer(instance=item, data=fields, partial=item is not None)
        serializer.is_valid(raise_exception=True)
    except ValidationError as exc:
        raise AppointmentQueryError('Invoice charge not changed: ' + str(exc.detail)) from None
    target = (item.pk, item.description, item.procedure_code, item.quantity, item.unit_price) if item else ()
    # Confirm against the same charge and duplicate state; a matching charge
    # added by a different worker also invalidates the old proposal.
    match_count = 0
    if operation == 'add_invoice_item':
        data = serializer.validated_data
        match_count = invoice.line_items.filter(description__iexact=data['description'],
            quantity=data['quantity'], unit_price=data['unit_price']).count()
    version = hashlib.sha256(repr((invoice.pk, invoice.currency, target, match_count)).encode()).hexdigest()
    return serializer, invoice, version


def save_billing(operation, serializer, invoice, user):
    context = {'appointment_id': invoice.appointment_id,
               'invoice_id': invoice.pk, 'currency': invoice.currency}
    if operation == 'remove_invoice_item':
        item_id = serializer.instance.pk
        serializer.instance.delete()
        return {**context, 'item_id': item_id, 'removed': True}
    if operation in LINE_ITEM_OPERATIONS:
        if operation == 'add_invoice_item':
            item = serializer.save(invoice=invoice, clinic=invoice.clinic, created_by=user)
        else:
            item = serializer.save()
        return {**context, 'item_id': item.pk}
    entry = serializer.save(invoice=invoice, clinic=invoice.clinic, recorded_by=user)
    return {**context, 'transaction_id': entry.pk, 'amount': str(entry.amount),
            'transaction_type': entry.transaction_type}
