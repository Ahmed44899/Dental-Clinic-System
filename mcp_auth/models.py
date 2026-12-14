import uuid

from django.conf import settings
from django.db import models


class ClinicAction(models.Model):
    """Durable, user-owned intent, optional agent confirmation and outcome.

    No bearer/refresh token is stored. The token database ID binds the intent
    to its originating grant. Execution always checks a current authorized grant.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    clinic = models.ForeignKey('clinics.Clinic', on_delete=models.PROTECT)
    application_id = models.PositiveBigIntegerField()
    grant_id = models.PositiveBigIntegerField()
    request_id = models.UUIDField()
    operation = models.CharField(max_length=40)
    payload = models.JSONField()
    target_version = models.CharField(max_length=64, blank=True)
    status = models.CharField(max_length=10, default='pending', choices=[
        (value, value) for value in ('pending', 'applied', 'rejected', 'failed')])
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'clinic', 'request_id'],
            name='unique_mcp_user_clinic_request')]
