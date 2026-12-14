"""Scheduling persistence shared by REST and human-approved MCP actions."""
from django.db import transaction
from rest_framework.exceptions import PermissionDenied, ValidationError

from accounts.models import CustomUser
from clinics.access import resolve_membership
from .models import Appointment, Invoice, PaymentTransaction
from .querysets import visible_appointment_queryset


def save_scheduled_appointment(serializer, *, user, clinic, expected_version=None, version_function=None,
                               before_save=None):
    """Lock the old/new dentist, reload, and validate against current state.

    PostgreSQL row locks serialize competing bookings for the same dentist,
    including that dentist's bookings in other clinics. Separate dentists can
    still book concurrently. SQLite does not prove these concurrency guarantees.
    """
    with transaction.atomic():
        membership = resolve_membership(user, clinic.pk)
        if serializer.context.get('request'):
            serializer.context['request'].clinic_membership = membership
        existing = serializer.instance
        new_dentist = serializer.validated_data.get('dentist', existing.dentist if existing else None)
        if existing is None and membership.role not in {'admin', 'receptionist'}:
            raise PermissionDenied('Your clinic role cannot create appointments.')
        if existing and 'status' in serializer.validated_data:
            # Payment validation reads the appointment status while holding the
            # invoice lock. Take that same lock before changing status, and
            # before acquiring any dentist/appointment locks in this service.
            lock_appointment_invoice(existing.pk, clinic.pk)
        dentist_ids = {new_dentist.pk}
        if existing:
            dentist_ids.add(existing.dentist_id)
        # Stable lock order for reassignment across two dentists.
        list(CustomUser.objects.select_for_update().filter(pk__in=dentist_ids).order_by('pk'))
        locked = None
        if existing:
            locked = Appointment.objects.select_for_update().get(pk=existing.pk)
            if expected_version and version_function(locked) != expected_version:
                raise ValidationError({'detail': 'Appointment changed; reload before retrying.'})
            if locked.dentist_id not in dentist_ids:
                raise ValidationError({'detail': 'Appointment changed; reload before retrying.'})
            if not visible_appointment_queryset(membership).filter(pk=locked.pk).exists():
                raise PermissionDenied('Appointment unavailable or not permitted.')
        # Do not use stale validation or implicit values from before the lock.
        fresh = type(serializer)(instance=locked, data=serializer.initial_data,
            partial=serializer.partial, context=serializer.context)
        fresh.is_valid(raise_exception=True)
        if locked:
            patient = fresh.validated_data.get('patient', locked.patient)
            if locked.xrays.exclude(patient_id=patient.pk).exists():
                raise ValidationError({'patient': 'The patient cannot change while this appointment has X-rays for another patient.'})
        if before_save is not None:
            before_save()
        if locked:
            result = fresh.save()
        else:
            result = fresh.save(created_by=user, clinic=clinic)
        serializer.instance = result
        return result


def lock_appointment_invoice(appointment_id, clinic_id):
    """Acquire the ledger's synchronization lock or refuse an unsafe update."""
    invoice = Invoice.objects.select_for_update().filter(
        appointment_id=appointment_id, clinic_id=clinic_id,
    ).only('pk').first()
    if invoice is None:
        raise ValidationError({'detail': 'Appointment invoice unavailable; review the appointment before changing its status.'})
    return invoice


def validate_ledger_entry(invoice, data):
    """Validate while the caller holds the invoice lock; never moves money."""
    amount = data['amount']
    if data['transaction_type'] == PaymentTransaction.TYPE_PAYMENT:
        # Fetch after the invoice lock was acquired. A select_related() join
        # used by the caller may have read the status before a lock wait.
        status = Appointment.objects.values_list('status', flat=True).get(pk=invoice.appointment_id)
        if status == 'cancelled':
            raise ValidationError({'transaction_type': 'Payments cannot be recorded for a cancelled appointment.'})
        if invoice.total <= 0:
            raise ValidationError({'amount': 'Add at least one invoice line item before recording payment.'})
        if amount > invoice.balance:
            raise ValidationError({'amount': 'Payment cannot exceed the outstanding balance.'})
    elif amount > invoice.net_paid:
        raise ValidationError({'amount': 'Refund cannot exceed the net amount collected.'})


def require_editable_line_items(invoice):
    """Called with the invoice row locked, so ledger writes cannot race edits."""
    if invoice.transactions.exists():
        raise ValidationError({'detail': 'Line items cannot change after a payment or refund is recorded.'})
