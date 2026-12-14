from functools import wraps
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.db import transaction
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.views import LoginView
from django.http import Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET
from oauth2_provider.decorators import protected_resource
from oauth2_provider.models import get_application_model
from oauth2_provider.views import (
    AuthorizationView, OAuthProtectedResourceMetadataView, OAuthServerMetadataView,
    RevokeTokenView, TokenView,
)
from rest_framework.throttling import AnonRateThrottle

from clinics.models import ClinicMembership
from .validators import ClinicOAuthValidator


def active_memberships(user):
    return ClinicMembership.objects.select_related('clinic').filter(
        user_id=user.pk, user__is_active=True, is_active=True, clinic__is_active=True,
    ).order_by('clinic_id')


class EnabledMixin:
    def dispatch(self, request, *args, **kwargs):
        if not settings.CHATGPT_MCP_ENABLED:
            raise Http404
        response = super().dispatch(request, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        # Preserve same-origin form checks without leaking URLs to other sites.
        response['Referrer-Policy'] = 'same-origin'
        return response

class ClinicLoginForm(AuthenticationForm):
    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if not active_memberships(user).exists():
            raise self.get_invalid_login_error()


class OAuthLoginThrottle(AnonRateThrottle):
    rate = '5/minute'
    scope = 'mcp_oauth_login'

    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': self.get_ident(request)}


class ClinicLoginView(EnabledMixin, LoginView):
    template_name = 'mcp_auth/login.html'
    authentication_form = ClinicLoginForm

    @method_decorator(sensitive_post_parameters('password'))
    def post(self, request, *args, **kwargs):
        if not OAuthLoginThrottle().allow_request(request, self):
            return HttpResponse('Too many sign-in attempts. Try again later.', status=429)
        return super().post(request, *args, **kwargs)

    def get_success_url(self):
        target = self.get_redirect_url()
        if target and urlsplit(target).path == reverse('oauth2_provider:authorize'):
            return target
        return reverse('mcp-link-status')


def invalid_resource(request):
    source = request.POST if request.method == 'POST' else request.GET
    if source.getlist('resource') != [settings.CHATGPT_MCP_RESOURCE]:
        return JsonResponse({'error': 'invalid_target'}, status=400)
    return None


class ClinicAuthorizationView(EnabledMixin, AuthorizationView):
    login_url = 'mcp-login'
    template_name = 'mcp_auth/authorize.html'

    def redirect(self, redirect_to, application):
        # Validate through DOT first. Its cancellation/prompt=none branches do
        # not add RFC 9207 iss, although the metadata advertises that protection.
        response = super().redirect(redirect_to, application)
        target = urlsplit(response['Location'])
        params = [(key, value) for key, value in parse_qsl(target.query, keep_blank_values=True)
                  if key != 'iss']
        params.append(('iss', settings.CHATGPT_MCP_ISSUER))
        response['Location'] = urlunsplit(target._replace(query=urlencode(params)))
        return response

    def get(self, request, *args, **kwargs):
        # A caller cannot turn the consent screen off with approval_prompt=auto.
        app = get_application_model().objects.filter(client_id=request.GET.get('client_id')).first()
        if request.GET.get('approval_prompt', 'force') != 'force' or (app and app.skip_authorization):
            return JsonResponse({'error': 'invalid_request'}, status=400)
        return super().get(request, *args, **kwargs)

    def dispatch(self, request, *args, **kwargs):
        if not settings.CHATGPT_MCP_ENABLED:
            raise Http404
        invalid = invalid_resource(request)
        if invalid is not None:
            return invalid
        if request.user.is_authenticated and not active_memberships(request.user).exists():
            return HttpResponseForbidden('An active clinic membership is required.')
        return super().dispatch(request, *args, **kwargs)


@method_decorator(csrf_exempt, name='dispatch')
class ClinicTokenView(EnabledMixin, TokenView):
    @transaction.atomic
    def post(self, request, *args, **kwargs):
        invalid = invalid_resource(request)
        if invalid is not None:
            return invalid
        if request.POST.get('grant_type') not in {'authorization_code', 'refresh_token'}:
            return JsonResponse({'error': 'unsupported_grant_type'}, status=400)
        return super().post(request, *args, **kwargs)


@method_decorator(csrf_exempt, name='dispatch')
class ClinicRevokeView(EnabledMixin, RevokeTokenView):
    pass


class ServerMetadataView(EnabledMixin, OAuthServerMetadataView):
    pass


class ResourceMetadataView(EnabledMixin, OAuthProtectedResourceMetadataView):
    pass


class LinkStatusView(EnabledMixin, View):
    def get(self, request):
        return HttpResponse('Sign-in step complete. Return to the authorization request to approve access.')


def enabled(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not settings.CHATGPT_MCP_ENABLED:
            raise Http404
        response = view(request, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        return response
    return wrapped


@enabled
@require_GET
@protected_resource(scopes=['clinic:read'], validator_cls=ClinicOAuthValidator,
                    advertise_metadata=True)
def account_context(request):
    # Bearer authentication is mandatory; the Django session alone never suffices.
    user = request.resource_owner
    memberships = active_memberships(user)
    if not memberships.exists():
        return HttpResponseForbidden('An active clinic membership is required.')
    return JsonResponse({
        'id': user.pk, 'username': user.username,
        'clinics': [{'id': m.clinic_id, 'name': m.clinic.name, 'role': m.role}
                    for m in memberships],
    })
