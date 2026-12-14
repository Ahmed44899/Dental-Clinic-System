from django.db import connection

from clinics.models import Clinic


def lock_patient_creation(clinic_id):
    """Serialize patient creation per clinic; call inside transaction.atomic()."""
    # PostgreSQL's weaker row lock still serializes competing creators but lets
    # unrelated rows reference this clinic through their foreign keys.
    Clinic.objects.select_for_update(
        no_key=connection.features.has_select_for_no_key_update,
    ).only('pk').get(pk=clinic_id)
