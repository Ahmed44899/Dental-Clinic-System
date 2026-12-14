from clinics.api import clinic_for, membership_for
from .querysets import visible_appointment_queryset
from .services import save_scheduled_appointment, validate_ledger_entry, require_editable_line_items
from clinics.querysets import membership_prefetch
from .filters import AppointmentFilter

from rest_framework import generics, permissions
from rest_framework import filters
from django_filters.rest_framework import DjangoFilterBackend
from django.shortcuts import get_object_or_404
from django.db import transaction
from django.db.models import Prefetch
from rest_framework.exceptions import ValidationError
from accounts.permissions import (
    AppointmentAccessPermission,
    InvoiceAccessPermission,
    is_clinic_admin,
    is_dentist,
    is_receptionist,
)
from .models import Invoice, InvoiceLineItem, PaymentTransaction
from .serializers import (
    AppointmentSerializer,
    InvoiceLineItemSerializer,
    InvoiceSerializer,
    PaymentTransactionSerializer,
)


def ledger_prefetches(request, prefix=''):
    """Batch both ledger actors and their selected-clinic membership metadata."""
    clinic = clinic_for(request)
    return (
        Prefetch(
            prefix + 'line_items',
            queryset=InvoiceLineItem.objects.select_related('created_by').prefetch_related(
                membership_prefetch(clinic, 'created_by__clinic_memberships'),
            ),
        ),
        Prefetch(
            prefix + 'transactions',
            queryset=PaymentTransaction.objects.select_related('recorded_by').prefetch_related(
                membership_prefetch(clinic, 'recorded_by__clinic_memberships'),
            ),
        ),
    )


def invoice_queryset_for(request):
    user = request.user
    queryset = Invoice.objects.filter(clinic=clinic_for(request), appointment__clinic=clinic_for(request)).select_related(
        'appointment__dentist', 'appointment__patient'
    ).prefetch_related(
        *ledger_prefetches(request)
    )
    if is_dentist(request) and not is_clinic_admin(request):
        return queryset.filter(appointment__dentist=user)
    if is_clinic_admin(request) or is_receptionist(request):
        return queryset
    return queryset.none()


class AppointmentListCreateView(generics.ListCreateAPIView):
    serializer_class = AppointmentSerializer
    permission_classes = [AppointmentAccessPermission]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = AppointmentFilter
    search_fields = ['patient__full_name', 'dentist__first_name', 'chief_complaint']
    ordering_fields = ['date_time', 'created_at']

    def get_queryset(self):
        """
        select_related fetches related objects in ONE query instead of many.
        Without it, accessing appointment.patient triggers a new DB query
        for every single appointment in the list — this is called the N+1 problem.
        """
        queryset = visible_appointment_queryset(membership_for(self.request)).select_related(
            'patient', 'dentist', 'invoice'
        ).prefetch_related(
            membership_prefetch(clinic_for(self.request), 'dentist__clinic_memberships'),
            *ledger_prefetches(self.request, 'invoice__'),
        ).all()
        return queryset

    def perform_create(self, serializer):
        save_scheduled_appointment(serializer, user=self.request.user, clinic=clinic_for(self.request))


class AppointmentDetailView(generics.RetrieveUpdateAPIView):
    serializer_class = AppointmentSerializer
    permission_classes = [AppointmentAccessPermission]

    def get_queryset(self):
        queryset = visible_appointment_queryset(membership_for(self.request)).select_related(
            'patient', 'dentist', 'invoice'
        ).prefetch_related(
            membership_prefetch(clinic_for(self.request), 'dentist__clinic_memberships'),
            *ledger_prefetches(self.request, 'invoice__'),
        )
        return queryset

    def perform_update(self, serializer):
        save_scheduled_appointment(serializer, user=self.request.user, clinic=clinic_for(self.request))


class InvoiceDetailView(generics.RetrieveUpdateAPIView):
    """
    GET   /api/appointments/<id>/invoice/  → view invoice
    PATCH /api/appointments/<id>/invoice/  → update payment
    No create — invoice is auto-created by signal.
    No delete — financial records should never be deleted.
    """
    serializer_class = InvoiceSerializer
    permission_classes = [InvoiceAccessPermission]

    def get_queryset(self):
        return invoice_queryset_for(self.request)

    def get_object(self):
        invoice = get_object_or_404(
            self.get_queryset(),
            appointment_id=self.kwargs['pk'],
        )
        self.check_object_permissions(self.request, invoice)
        return invoice

    def perform_update(self, serializer):
        with transaction.atomic():
            invoice = get_object_or_404(
                Invoice.objects.select_for_update(), pk=serializer.instance.pk,
                clinic=clinic_for(self.request))
            # Currency validation has to see any charges or payments committed
            # while the request was waiting for the shared invoice lock.
            fresh = self.get_serializer(invoice, data=serializer.initial_data, partial=serializer.partial)
            fresh.is_valid(raise_exception=True)
            serializer.instance = fresh.save()


class InvoiceLineItemListCreateView(generics.ListCreateAPIView):
    serializer_class = InvoiceLineItemSerializer
    permission_classes = [InvoiceAccessPermission]

    def get_invoice(self, lock=False):
        queryset = invoice_queryset_for(self.request)
        if lock:
            queryset = queryset.select_for_update(of=('self',))
        invoice = get_object_or_404(
            queryset, appointment_id=self.kwargs['pk']
        )
        self.check_object_permissions(self.request, invoice)
        return invoice

    def get_queryset(self):
        return InvoiceLineItem.objects.filter(
            clinic=clinic_for(self.request),
            invoice=self.get_invoice()
        ).select_related('created_by').prefetch_related(
            membership_prefetch(clinic_for(self.request), 'created_by__clinic_memberships'),
        )

    def perform_create(self, serializer):
        with transaction.atomic():
            invoice = self.get_invoice(lock=True)
            serializer.save(invoice=invoice, created_by=self.request.user, clinic=invoice.clinic)


class InvoiceLineItemDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = InvoiceLineItemSerializer
    permission_classes = [InvoiceAccessPermission]
    lookup_url_kwarg = 'item_pk'

    def get_queryset(self):
        return InvoiceLineItem.objects.filter(
            clinic=clinic_for(self.request),
            invoice__in=invoice_queryset_for(self.request),
            invoice__appointment_id=self.kwargs['pk'],
        ).select_related('invoice__appointment', 'created_by').prefetch_related(
            membership_prefetch(clinic_for(self.request), 'created_by__clinic_memberships'),
        )

    def _lock_invoice_without_transactions(self, item):
        invoice = Invoice.objects.select_for_update().get(pk=item.invoice_id)
        require_editable_line_items(invoice)
        return invoice

    def perform_update(self, serializer):
        with transaction.atomic():
            original = serializer.instance
            invoice = self._lock_invoice_without_transactions(original)
            # Refresh after the lock: an MCP or REST request may have edited
            # or removed this row while this request was waiting.
            serializer.instance = get_object_or_404(
                InvoiceLineItem.objects, pk=original.pk, invoice=invoice, clinic=invoice.clinic)
            serializer.save()

    def perform_destroy(self, instance):
        with transaction.atomic():
            invoice = self._lock_invoice_without_transactions(instance)
            current = get_object_or_404(
                InvoiceLineItem.objects, pk=instance.pk, invoice=invoice, clinic=invoice.clinic)
            current.delete()


class PaymentTransactionListCreateView(generics.ListCreateAPIView):
    serializer_class = PaymentTransactionSerializer
    permission_classes = [InvoiceAccessPermission]

    def get_invoice(self, lock=False):
        queryset = invoice_queryset_for(self.request)
        if lock:
            queryset = queryset.select_for_update(of=('self',))
        invoice = get_object_or_404(
            queryset, appointment_id=self.kwargs['pk']
        )
        self.check_object_permissions(self.request, invoice)
        return invoice

    def get_queryset(self):
        return PaymentTransaction.objects.filter(
            clinic=clinic_for(self.request),
            invoice=self.get_invoice()
        ).select_related('recorded_by').prefetch_related(
            membership_prefetch(clinic_for(self.request), 'recorded_by__clinic_memberships'),
        )

    def perform_create(self, serializer):
        with transaction.atomic():
            invoice = self.get_invoice(lock=True)
            validate_ledger_entry(invoice, serializer.validated_data)
            serializer.save(invoice=invoice, recorded_by=self.request.user, clinic=invoice.clinic)
