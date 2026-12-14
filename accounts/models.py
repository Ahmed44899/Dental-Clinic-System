from django.contrib.auth.models import AbstractUser
from django.db import models, router, transaction


class CustomUser(AbstractUser):
    ROLE_CHOICES = [
        ('dentist', 'Dentist'),
        ('receptionist', 'Receptionist'),
        ('admin', 'Admin'),
    ]

    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='receptionist')
    phone = models.CharField(max_length=30, blank=True)
    specialization = models.CharField(max_length=120, blank=True)  # for dentists only
    license_number = models.CharField(max_length=50, blank=True, null=True, unique=True)

    def save(self, *, force_insert=False, force_update=False, using=None, update_fields=None):
        if update_fields is not None:
            update_fields = frozenset(update_fields)
        options = dict(force_insert=force_insert, force_update=force_update,
                       using=using, update_fields=update_fields)
        if self._state.adding or (update_fields is not None and 'password' not in update_fields):
            return super().save(**options)
        # Hold the same user lock as the OAuth exchange until both pre_save
        # revocation and the password write are committed (or rolled back).
        database = using or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=database):
            type(self)._base_manager.using(database).select_for_update().filter(
                pk=self.pk).values_list('pk', flat=True).first()
            options['using'] = database
            return super().save(**options)

    def __str__(self):
        return f'{self.get_full_name()} ({self.role})'

    # Convenience properties — very useful in views and serializers
    @property
    def is_dentist(self):
        return self.role == 'dentist'

    @property
    def is_receptionist(self):
        return self.role == 'receptionist'
