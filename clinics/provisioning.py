"""Shared provisioning rules for trusted platform operators."""
from django.apps import apps
from django.contrib.auth import get_user_model, password_validation
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.recorder import MigrationRecorder

from clinics.models import Clinic, ClinicMembership
from clinics.ownership import audit_ownership


REQUIRED_MIGRATIONS = {
    ('clinics', '0003_audit_ownership'),
    ('patients', '0003_alter_patientprofile_clinic'),
    ('appointments', '0005_alter_appointment_clinic_alter_invoice_clinic_and_more'),
    ('xrays', '0004_alter_xray_clinic'),
}


def check_provisioning_ready():
    if not REQUIRED_MIGRATIONS.issubset(MigrationRecorder(connection).applied_migrations()):
        raise ValidationError('Apply all Phase 4 ownership migrations before creating clinics.')
    if audit_ownership(apps):
        raise ValidationError('Ownership audit failed. Run audit_clinic_ownership and resolve its findings.')


def validate_new_clinic_and_admin(clinic, user):
    # Case-insensitive prechecks avoid confusing lookalikes. Database uniqueness
    # remains the final defense for concurrent, exact duplicates.
    user_model = get_user_model()
    if Clinic.objects.filter(slug__iexact=clinic.slug).exists():
        raise ValidationError('Clinic slug already exists; no changes made.')
    if user_model.objects.filter(username__iexact=user.username).exists():
        raise ValidationError('Username already exists. Provisioning never attaches existing accounts.')
    clinic.full_clean()
    user.full_clean()


def new_clinic_and_admin(*, name, slug, username, email=''):
    user_model = get_user_model()
    clinic = Clinic(name=name.strip(), slug=slug.strip().lower())
    user = user_model(
        username=user_model.normalize_username(username.strip()),
        email=user_model.objects.normalize_email(email.strip()),
        role=ClinicMembership.Role.ADMIN, is_active=True, is_staff=False, is_superuser=False,
    )
    user.set_unusable_password()
    validate_new_clinic_and_admin(clinic, user)
    return clinic, user


def provision_clinic(*, name, slug, username, email='', password):
    clinic, user = new_clinic_and_admin(name=name, slug=slug, username=username, email=email)
    password_validation.validate_password(password, user)
    user.set_password(password)
    try:
        with transaction.atomic():
            check_provisioning_ready()
            validate_new_clinic_and_admin(clinic, user)
            clinic.save(force_insert=True)
            user.save(force_insert=True)
            ClinicMembership.objects.create(
                clinic=clinic, user=user, role=ClinicMembership.Role.ADMIN, is_active=True,
            )
    except IntegrityError as error:
        raise ValidationError('A database constraint prevented provisioning; all writes were rolled back.') from error
    return clinic, user
