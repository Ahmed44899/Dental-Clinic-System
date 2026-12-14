"""Trusted-operator provisioning, not a public signup or invitation endpoint."""
import getpass
import warnings

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from clinics.provisioning import check_provisioning_ready, new_clinic_and_admin, provision_clinic


class Command(BaseCommand):
    help = 'Interactively create a clinic and a NEW clinic administrator atomically.'
    requires_migrations_checks = True

    def add_arguments(self, parser):
        parser.add_argument('--name', required=True)
        parser.add_argument('--slug', required=True)
        parser.add_argument('--username', required=True)
        parser.add_argument('--email', default='')

    def handle(self, *args, **options):
        details = {key: options[key] for key in ('name', 'slug', 'username', 'email')}
        try:
            check_provisioning_ready()
            clinic, user = new_clinic_and_admin(**details)
            self.stdout.write(f'Create clinic "{clinic.name}" ({clinic.slug}) with NEW admin "{user.username}".')
            self.stdout.write('Target: current Django settings, default database. No AWS or database is selected automatically.')
            if input('Type the clinic slug to confirm: ').strip() != clinic.slug:
                raise CommandError('Confirmation did not match; no changes made.')
            # Never fall back to echoing a password when no secure terminal exists.
            with warnings.catch_warnings():
                warnings.simplefilter('error', getpass.GetPassWarning)
                password = getpass.getpass('New administrator password: ')
                repeated = getpass.getpass('Repeat password: ')
            if password != repeated:
                raise CommandError('Passwords do not match; no changes made.')
            clinic, user = provision_clinic(**details, password=password)
        except ValidationError as error:
            raise CommandError('; '.join(error.messages)) from error
        except (EOFError, KeyboardInterrupt, getpass.GetPassWarning) as error:
            raise CommandError('Secure interactive input unavailable or cancelled; no changes made.') from error

        self.stdout.write(self.style.SUCCESS(
            f'Created clinic {clinic.pk} ({clinic.slug}) and administrator user {user.pk}. '
            'No platform-admin privileges granted.'
        ))
