import hashlib

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F
from oauth2_provider.models import get_grant_model, get_refresh_token_model
from oauth2_provider.oauth2_validators import OAuth2Validator
from clinics.models import ClinicMembership


def may_link(user):
    return bool(user and user.is_active and ClinicMembership.objects.filter(
        user_id=user.pk, is_active=True, clinic__is_active=True,
    ).exists())


class ClinicOAuthValidator(OAuth2Validator):
    """Narrow the provider to user-delegated, audience-bound read access."""

    def validate_code(self, client_id, code, client, request, *args, **kwargs):
        owner_id = get_grant_model().objects.filter(code=code, application=client).values_list(
            'user_id', flat=True).first()
        if not self._lock_owner(owner_id):
            return False
        # Use the provider's validation after the lock, not the initial lookup.
        return (super().validate_code(client_id, code, client, request, *args, **kwargs)
                and request.user.pk == owner_id and may_link(request.user))

    def validate_refresh_token(self, refresh_token, client, request, *args, **kwargs):
        checksum = hashlib.sha256(refresh_token.encode('utf-8')).hexdigest()
        owner_id = get_refresh_token_model().objects.filter(token_checksum=checksum).order_by(
            F('revoked').desc(nulls_first=True)).values_list('user_id', flat=True).first()
        if not self._lock_owner(owner_id):
            return False
        return (super().validate_refresh_token(refresh_token, client, request, *args, **kwargs)
                and request.user.pk == owner_id and may_link(request.user))

    @staticmethod
    def _lock_owner(owner_id):
        # The token view owns the transaction through provider validation,
        # credential consumption and issuance. Fail closed outside that boundary.
        if owner_id is None or not transaction.get_connection().in_atomic_block:
            return False
        return get_user_model().objects.select_for_update().filter(pk=owner_id).values_list(
            'pk', flat=True).first() is not None

    def validate_grant_type(self, client_id, grant_type, client, request, *args, **kwargs):
        if grant_type not in {'authorization_code', 'refresh_token'}:
            return False
        return super().validate_grant_type(client_id, grant_type, client, request, *args, **kwargs)

    def validate_bearer_token(self, token, scopes, request):
        if not super().validate_bearer_token(token, scopes, request):
            return False
        stored = self._load_access_token(token)
        # DOT permits audience-less tokens generally. This resource never does.
        if stored is None or stored.resource != [settings.CHATGPT_MCP_RESOURCE]:
            return False
        return bool(stored.user_id and stored.user.is_active)
