"""A password reset must also invalidate previously delegated OAuth access."""
from django.conf import settings
from django.db import connections
from django.db.models.signals import pre_save
from django.dispatch import receiver
from oauth2_provider.models import (
    get_access_token_model, get_grant_model, get_refresh_token_model,
)


@receiver(pre_save, sender=settings.AUTH_USER_MODEL, dispatch_uid='mcp_auth.password_revocation')
def revoke_on_password_change(sender, instance, using, raw=False, update_fields=None, **kwargs):
    if raw or instance._state.adding or (update_fields is not None and 'password' not in update_fields):
        return
    old = sender.objects.using(using).filter(pk=instance.pk).values_list('password', flat=True).first()
    if old is None or old == instance.password:
        return
    models = (get_grant_model(), get_access_token_model(), get_refresh_token_model())
    # The code may be installed before the separate OAuth deployment migration.
    # Password changes must still work on a database without provider tables.
    tables = set(connections[using].introspection.table_names())
    if not all(model._meta.db_table in tables for model in models):
        return
    for model in models:
        model.objects.using(using).filter(user_id=instance.pk).delete()
