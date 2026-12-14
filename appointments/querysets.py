"""Appointment visibility shared by REST and the Django-owned MCP tools."""
from .models import Appointment


def visible_appointment_queryset(membership):
    # The membership must come from resolve_membership/membership_for, which
    # verifies the active user and current membership for this request.
    queryset = Appointment.objects.filter(
        clinic_id=membership.clinic_id, patient__clinic_id=membership.clinic_id,
    )
    if not membership.is_active or not membership.clinic.is_active:
        return queryset.none()
    if membership.role == 'dentist':
        return queryset.filter(dentist_id=membership.user_id)
    if membership.role in ('admin', 'receptionist'):
        return queryset
    return queryset.none()
