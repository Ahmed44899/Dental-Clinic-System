import base64
import hashlib
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone
from oauth2_provider.models import get_access_token_model, get_application_model
from rest_framework_simplejwt.tokens import RefreshToken

from clinics.models import Clinic, ClinicMembership
from mcp_auth.checks import check_mcp_configuration


pytestmark = pytest.mark.django_db
ISSUER = 'https://testserver'
RESOURCE = ISSUER + '/mcp'
CALLBACK = 'https://chatgpt.com/connector/oauth/synthetic-callback'
SECRET = 'synthetic-client-secret-not-a-real-credential'
VERIFIER = 'a' * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip('=')
AUTHORIZE = '/mcp/oauth/authorize/'
TOKEN = '/mcp/oauth/token/'
ACCOUNT = '/mcp/account/'


@pytest.fixture(autouse=True)
def enabled_settings(settings):
    settings.CHATGPT_MCP_ENABLED = True
    settings.CHATGPT_MCP_ISSUER = ISSUER
    settings.CHATGPT_MCP_RESOURCE = RESOURCE
    settings.OAUTH2_PROVIDER = {
        **django_settings.OAUTH2_PROVIDER,
        'OIDC_ISS_ENDPOINT': ISSUER,
        'OAUTH2_PROTECTED_RESOURCE_IDENTIFIER': RESOURCE,
        'OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS': [ISSUER],
        'ALWAYS_RELOAD_OAUTHLIB_CORE': True,
    }


@pytest.fixture
def member():
    user = get_user_model().objects.create_user(
        username='oauth-member', password='Synthetic-login!2026',
        is_staff=False, is_superuser=False,
    )
    clinic = Clinic.objects.create(name='OAuth Test Clinic', slug='oauth-test')
    ClinicMembership.objects.create(user=user, clinic=clinic, role='admin')
    return user


@pytest.fixture
def application():
    Application = get_application_model()
    return Application.objects.create(
        name='ChatGPT test client', client_id='synthetic-client', client_secret=SECRET,
        client_type=Application.CLIENT_CONFIDENTIAL,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris=CALLBACK, skip_authorization=False,
    )


def authorization_params(application, **changes):
    data = dict(
        response_type='code', client_id=application.client_id,
        redirect_uri=CALLBACK, scope='clinic:read', state='synthetic-state',
        resource=RESOURCE, code_challenge=CHALLENGE, code_challenge_method='S256',
    )
    data.update(changes)
    return data


def authorize(client, member, application):
    client.force_login(member)
    params = authorization_params(application)
    page = client.get(AUTHORIZE, params, secure=True)
    assert page.status_code == 200, page.content
    assert b'Allow listed access' in page.content
    assert 'code=' not in page.get('Location', '')
    approved = client.post(AUTHORIZE, {**params, 'allow': 'Authorize'}, secure=True)
    assert approved.status_code == 302, approved.content
    query = parse_qs(urlsplit(approved['Location']).query)
    assert query['state'] == ['synthetic-state']
    assert query['iss'] == [ISSUER]
    return query['code'][0]


def exchange(client, application, code, **changes):
    data = dict(grant_type='authorization_code', client_id=application.client_id,
                client_secret=SECRET, code=code, redirect_uri=CALLBACK,
                code_verifier=VERIFIER, resource=RESOURCE)
    data.update(changes)
    return client.post(TOKEN, data, secure=True)


def issued(client, member, application):
    response = exchange(client, application, authorize(client, member, application))
    assert response.status_code == 200, response.content
    return response.json()


def account(client, token):
    return client.get(ACCOUNT, secure=True, HTTP_AUTHORIZATION='Bearer ' + token)


@pytest.mark.parametrize('path', [
    '/.well-known/oauth-authorization-server', '/.well-known/oauth-protected-resource',
    '/.well-known/oauth-protected-resource/mcp', '/mcp/oauth/login/', ACCOUNT,
    AUTHORIZE, TOKEN, '/mcp/oauth/revoke/',
])
def test_disabled_feature_returns_404(client, settings, path):
    settings.CHATGPT_MCP_ENABLED = False
    assert client.get(path, secure=True).status_code == 404


def test_discovery_is_read_only_and_uses_pinned_issuer(client):
    data = client.get('/.well-known/oauth-authorization-server', secure=True).json()
    assert data['issuer'] == ISSUER
    assert data['authorization_endpoint'] == ISSUER + AUTHORIZE
    assert data['token_endpoint'] == ISSUER + TOKEN
    assert data['code_challenge_methods_supported'] == ['S256']
    assert data['grant_types_supported'] == ['authorization_code', 'refresh_token']
    assert data['response_types_supported'] == ['code']
    assert set(data['scopes_supported']) == {'clinic:read', 'appointments:read',
        'patients:read', 'staff:read', 'xrays:read', 'billing:read', 'reports:read',
        'patients:write', 'appointments:write', 'billing:write'}
    assert 'registration_endpoint' not in data
    resource = client.get('/.well-known/oauth-protected-resource/mcp', secure=True).json()
    assert resource['resource'] == RESOURCE
    assert resource['authorization_servers'] == [ISSUER]
    assert resource['bearer_methods_supported'] == ['header']


def test_authorization_redirects_to_dedicated_login(client, application):
    response = client.get(AUTHORIZE, authorization_params(application), secure=True)
    assert response.status_code == 302
    assert urlsplit(response['Location']).path == '/mcp/oauth/login/'


def test_complete_code_pkce_flow_returns_only_own_memberships(client, member, application):
    other = Clinic.objects.create(name='Other Clinic', slug='other-oauth')
    other_user = get_user_model().objects.create_user(username='other-oauth-user')
    ClinicMembership.objects.create(clinic=other, user=other_user, role='admin')
    tokens = issued(client, member, application)
    assert tokens['expires_in'] == 300
    assert tokens['scope'] == 'clinic:read'
    response = account(client, tokens['access_token'])
    assert response.status_code == 200
    data = response.json()
    assert set(data) == {'id', 'username', 'clinics'}
    assert data['username'] == member.username
    assert data['clinics'] == [{
        'id': member.clinic_memberships.get().clinic_id,
        'name': 'OAuth Test Clinic', 'role': 'admin',
    }]
    assert response['Cache-Control'] == 'no-store'
    assert response['Referrer-Policy'] == 'same-origin'
    malicious_header = client.get(ACCOUNT, secure=True,
        HTTP_AUTHORIZATION='Bearer ' + tokens['access_token'], HTTP_X_CLINIC_ID=str(other.pk))
    assert malicious_header.json() == data
    stored = get_access_token_model().objects.get(user=member)
    assert stored.resource == [RESOURCE]
    assert stored.token != tokens['access_token']  # Hashed at rest by the provider.


def test_oauth_token_is_not_a_website_jwt(client, member, application):
    tokens = issued(client, member, application)
    result = client.get('/api/accounts/me/', secure=True,
                        HTTP_AUTHORIZATION='Bearer ' + tokens['access_token'])
    assert result.status_code == 401
    legacy_jwt = str(RefreshToken.for_user(member).access_token)
    assert account(client, legacy_jwt).status_code == 401


def test_session_and_query_token_do_not_replace_bearer_auth(client, member, application):
    tokens = issued(client, member, application)
    result = client.get(ACCOUNT, secure=True)
    assert result.status_code == 401
    assert 'resource_metadata=' in result['WWW-Authenticate']
    assert client.get(ACCOUNT, {'access_token': tokens['access_token']}, secure=True).status_code == 401


@pytest.mark.parametrize('change', [
    {'code_challenge': '', 'code_challenge_method': ''},
    {'code_challenge': VERIFIER, 'code_challenge_method': 'plain'},
    {'scope': 'appointments:write'},
    {'redirect_uri': 'https://attacker.example/callback'},
    {'response_type': 'token'},
])
def test_invalid_authorization_never_issues_code(client, member, application, change):
    client.force_login(member)
    response = client.get(AUTHORIZE, authorization_params(application, **change), secure=True)
    assert response.status_code in {200, 302, 400}
    assert 'code=' not in response.get('Location', '')
    from oauth2_provider.models import get_grant_model
    assert get_grant_model().objects.count() == 0


@pytest.mark.parametrize('resource', ['', 'https://attacker.example/mcp'])
def test_authorization_rejects_missing_or_wrong_resource(client, member, application, resource):
    client.force_login(member)
    response = client.get(AUTHORIZE, authorization_params(application, resource=resource), secure=True)
    assert response.status_code == 400
    assert response.json()['error'] == 'invalid_target'


@pytest.mark.parametrize('change', [
    {'code_verifier': 'b' * 64}, {'code_verifier': ''},
    {'client_secret': 'wrong-synthetic-secret'},
    {'redirect_uri': 'https://attacker.example/callback'},
    {'resource': ''}, {'resource': 'https://attacker.example/mcp'},
])
def test_invalid_exchange_never_issues_token(client, member, application, change):
    code = authorize(client, member, application)
    response = exchange(client, application, code, **change)
    assert response.status_code in {400, 401}
    assert get_access_token_model().objects.count() == 0


def test_code_cannot_be_replayed_and_cancel_does_not_issue_code(client, member, application):
    code = authorize(client, member, application)
    assert exchange(client, application, code).status_code == 200
    assert exchange(client, application, code).status_code == 400
    denied = client.post(AUTHORIZE, authorization_params(application), secure=True)
    denied_params = parse_qs(urlsplit(denied['Location']).query)
    assert denied_params['error'] == ['access_denied']
    assert denied_params['iss'] == [ISSUER]
    assert denied_params['state'] == ['synthetic-state']


def test_anonymous_prompt_none_error_identifies_issuer(client, application):
    response = client.get(AUTHORIZE, authorization_params(application, prompt='none'), secure=True)
    assert response.status_code == 302
    params = parse_qs(urlsplit(response['Location']).query)
    assert params['error'] == ['login_required']
    assert params['iss'] == [ISSUER]
    assert params['state'] == ['synthetic-state']


@pytest.mark.parametrize('grant_type', ['password', 'client_credentials', 'implicit'])
def test_unsupported_grants_are_disabled(client, grant_type):
    response = client.post(TOKEN, {'grant_type': grant_type, 'resource': RESOURCE}, secure=True)
    assert response.status_code == 400
    assert response.json()['error'] == 'unsupported_grant_type'


@pytest.mark.parametrize('mutation', ['expired', 'wrong_audience', 'no_audience', 'missing_scope'])
def test_resource_rejects_invalid_tokens(client, member, application, mutation):
    tokens = issued(client, member, application)
    stored = get_access_token_model().objects.get(user=member)
    if mutation == 'expired':
        stored.expires = timezone.now() - timedelta(seconds=1)
    elif mutation == 'wrong_audience':
        stored.resource = [ISSUER + '/other']
    elif mutation == 'no_audience':
        stored.resource = []
    else:
        stored.scope = ''
    stored.save()
    assert account(client, tokens['access_token']).status_code in {401, 403}


@pytest.mark.parametrize('mutation', ['membership_inactive', 'clinic_inactive', 'user_inactive', 'deleted'])
def test_revocation_of_membership_is_immediate(client, member, application, mutation):
    tokens = issued(client, member, application)
    membership = member.clinic_memberships.get()
    if mutation == 'membership_inactive':
        membership.is_active = False
        membership.save()
    elif mutation == 'clinic_inactive':
        membership.clinic.is_active = False
        membership.clinic.save()
    elif mutation == 'user_inactive':
        member.is_active = False
        member.save()
    else:
        membership.delete()
    assert account(client, tokens['access_token']).status_code in {401, 403}


def test_refresh_rotation_and_revocation(client, member, application):
    tokens = issued(client, member, application)
    data = dict(grant_type='refresh_token', refresh_token=tokens['refresh_token'],
                client_id=application.client_id, client_secret=SECRET, resource=RESOURCE)
    response = client.post(TOKEN, data, secure=True)
    assert response.status_code == 200, response.content
    rotated = response.json()
    assert rotated['refresh_token'] != tokens['refresh_token']
    assert account(client, rotated['access_token']).status_code == 200
    revoked = client.post('/mcp/oauth/revoke/', {
        'token': rotated['refresh_token'], 'token_type_hint': 'refresh_token',
        'client_id': application.client_id, 'client_secret': SECRET,
    }, secure=True)
    assert revoked.status_code == 200
    assert account(client, rotated['access_token']).status_code == 401
    assert client.post(TOKEN, {**data, 'refresh_token': rotated['refresh_token']}, secure=True).status_code == 400


def test_memberless_superuser_cannot_link(client, application):
    user = get_user_model().objects.create_superuser(username='unassigned-platform', password='Synthetic-test!12')
    client.force_login(user)
    assert client.get(AUTHORIZE, authorization_params(application), secure=True).status_code == 403


def test_memberless_user_gets_generic_login_error_without_session(client):
    user = get_user_model().objects.create_user(username='no-membership', password='Synthetic-login!2026')
    response = client.post('/mcp/oauth/login/', {
        'username': user.username, 'password': 'Synthetic-login!2026',
    }, secure=True)
    assert response.status_code == 200
    assert b'Please enter a correct username and password' in response.content
    assert b'%(username)' not in response.content
    assert '_auth_user_id' not in client.session


def test_login_csrf_redirect_safety_and_throttle(member):
    csrf_client = Client(enforce_csrf_checks=True)
    assert csrf_client.post('/mcp/oauth/login/', {
        'username': member.username, 'password': 'Synthetic-login!2026',
    }, secure=True).status_code == 403
    client = Client()
    response = client.post('/mcp/oauth/login/', {
        'username': member.username, 'password': 'Synthetic-login!2026',
        'next': 'https://attacker.example/',
    }, secure=True)
    assert response.status_code == 302
    assert response['Location'] == '/mcp/oauth/status/'
    client.logout()
    statuses = [client.post('/mcp/oauth/login/', {
        'username': 'unknown-user', 'password': 'wrong-synthetic-password',
    }, secure=True).status_code for _ in range(6)]
    assert statuses[-1] == 429


def test_account_endpoint_has_no_write_method(client, member, application):
    tokens = issued(client, member, application)
    assert client.post(ACCOUNT, {}, secure=True,
        HTTP_AUTHORIZATION='Bearer ' + tokens['access_token']).status_code == 405


def test_password_reset_revokes_access_and_refresh(client, member, application):
    tokens = issued(client, member, application)
    member.set_password('Replacement-synthetic!2026')
    member.save(update_fields=['password'])
    assert account(client, tokens['access_token']).status_code == 401
    response = client.post(TOKEN, {
        'grant_type': 'refresh_token', 'refresh_token': tokens['refresh_token'],
        'client_id': application.client_id, 'client_secret': SECRET, 'resource': RESOURCE,
    }, secure=True)
    assert response.status_code == 400


def test_profile_edit_preserves_token(client, member, application):
    tokens = issued(client, member, application)
    member.first_name = 'Updated'
    member.save(update_fields=['first_name'])
    assert account(client, tokens['access_token']).status_code == 200


def test_password_change_revokes_pending_consent_and_allows_new_consent(client, member, application):
    from oauth2_provider.models import get_grant_model

    authorize(client, member, application)
    assert get_grant_model().objects.filter(user=member).exists()
    member.set_password('Fresh-synthetic-password!2026')
    member.save(update_fields=['password'])
    assert not get_grant_model().objects.filter(user=member).exists()
    assert account(client, issued(client, member, application)['access_token']).status_code == 200


@pytest.mark.parametrize('step', ['exchange', 'refresh'])
def test_membership_revoked_before_issuance_is_rejected(client, member, application, step):
    code = authorize(client, member, application)
    if step == 'refresh':
        result = exchange(client, application, code)
        assert result.status_code == 200
        refresh = result.json()['refresh_token']
    member.clinic_memberships.update(is_active=False)
    if step == 'exchange':
        result = exchange(client, application, code)
    else:
        result = client.post(TOKEN, {
            'grant_type': 'refresh_token', 'refresh_token': refresh,
            'client_id': application.client_id, 'client_secret': SECRET, 'resource': RESOURCE,
        }, secure=True)
    assert result.status_code == 400


@pytest.mark.parametrize('bypass', ['auto', 'skip'])
def test_consent_cannot_be_bypassed(client, member, application, bypass):
    client.force_login(member)
    params = authorization_params(application)
    if bypass == 'auto':
        params['approval_prompt'] = 'auto'
    else:
        application.skip_authorization = True
        application.save()
    assert client.get(AUTHORIZE, params, secure=True).status_code == 400


@pytest.mark.parametrize('issuer', ['http://public.example', 'https://user:pass@example.test',
                                    'https://example.test/path', 'https://example.test?query=1'])
def test_insecure_issuer_is_rejected(settings, issuer):
    settings.CHATGPT_MCP_ISSUER = issuer
    settings.CHATGPT_MCP_RESOURCE = issuer + '/mcp'
    settings.DEBUG = False
    assert check_mcp_configuration(None)[0].id == 'mcp_auth.E001'
