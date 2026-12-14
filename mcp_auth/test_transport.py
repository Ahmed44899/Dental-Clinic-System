import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone
from oauth2_provider.models import get_access_token_model
from rest_framework_simplejwt.tokens import RefreshToken

from clinics.models import Clinic, ClinicMembership
from mcp_auth.test_oauth import (  # Reuse the real authorization/code exchange, not mock tokens.
    ISSUER, RESOURCE, application, enabled_settings, issued, member,
)

pytestmark = pytest.mark.django_db
ACCEPT = 'application/json, text/event-stream'
INIT = {'protocolVersion': '2025-06-18', 'capabilities': {},
        'clientInfo': {'name': 'clinic-test-client', 'version': '1.0.0'}}


@pytest.fixture
def token(client, member, application):
    return issued(client, member, application)['access_token']


def rpc(client, token, method='tools/call', params=None, **headers):
    if params is None:
        params = {'name': 'list_my_clinics', 'arguments': {}}
    return client.post('/mcp', json.dumps({'jsonrpc': '2.0', 'id': 1,
        'method': method, 'params': params}), content_type='application/json',
        secure=True, **{'HTTP_AUTHORIZATION': 'Bearer ' + token, 'HTTP_ACCEPT': ACCEPT,
                       'HTTP_MCP_PROTOCOL_VERSION': '2025-06-18', **headers})


def test_initialize_discover_and_call(client, token, member):
    initialized = rpc(client, token, 'initialize', INIT)
    assert initialized.status_code == 200, initialized.content
    result = initialized.json()['result']
    assert result['protocolVersion'] == '2025-06-18'
    assert result['serverInfo']['name'] == 'dental-clinic'
    assert set(result['capabilities']) <= {'tools', 'experimental'}
    assert 'tools' in result['capabilities']
    assert not result['capabilities'].get('experimental')
    listed = rpc(client, token, 'tools/list', {})
    assert listed.status_code == 200, listed.content
    tools = listed.json()['result']['tools']
    from mcp_auth.read_tools import READ_TOOLS
    assert [tool['name'] for tool in tools] == ['list_my_clinics', 'list_appointments', *[t.name for t in READ_TOOLS]]
    assert tools[0]['inputSchema']['additionalProperties'] is False
    assert tools[0]['annotations']['readOnlyHint'] is True
    assert tools[0]['_meta']['securitySchemes'][0]['scopes'] == ['clinic:read']
    called = rpc(client, token)
    assert called.status_code == 200, called.content
    result = called.json()['result']
    assert result['isError'] is False
    assert result['structuredContent'] == {'clinics': [{
        'id': member.clinic_memberships.get().clinic_id,
        'name': 'OAuth Test Clinic', 'role': 'admin',
    }]}
    assert json.loads(result['content'][0]['text']) == result['structuredContent']
    assert called['Cache-Control'] == 'no-store'
    assert 'Mcp-Session-Id' not in called


def test_large_read_returns_a_bounded_tool_error(client, token):
    with patch('mcp_auth.transport.MAX_READ_RESULT_BYTES', 8):
        response = rpc(client, token)
    assert response.status_code == 200
    result = response.json()['result']
    assert result['isError'] is True
    assert 'structuredContent' not in result
    assert 'Result too large' in result['content'][0]['text']


def test_no_cookie_or_jwt_authentication(client, member):
    client.force_login(member)
    for auth in ('', 'Bearer invalid', 'Bearer ' + str(RefreshToken.for_user(member).access_token)):
        response = client.post('/mcp', '{}', content_type='application/json', secure=True,
                               HTTP_AUTHORIZATION=auth, HTTP_ACCEPT=ACCEPT)
        assert response.status_code == 401
        assert 'resource_metadata=' in response['WWW-Authenticate']


def test_disabled_returns_404(client, settings):
    settings.CHATGPT_MCP_ENABLED = False
    assert client.post('/mcp', '{}', content_type='application/json', secure=True).status_code == 404


@pytest.mark.parametrize('origin', ['null', 'https://evil.example', ISSUER + '.evil.example'])
def test_untrusted_origins_rejected(client, token, origin):
    assert rpc(client, token, HTTP_ORIGIN=origin).status_code == 403


def test_trusted_origin_and_csrf_machine_endpoint(token):
    client = Client(enforce_csrf_checks=True)
    assert rpc(client, token, HTTP_ORIGIN=ISSUER).status_code == 200


def test_isolation_and_live_membership(client, token, member):
    other = Clinic.objects.create(name='Other private clinic', slug='mcp-other')
    other_user = get_user_model().objects.create_user(username='mcp-other-user')
    ClinicMembership.objects.create(user=other_user, clinic=other, role='admin')
    response = rpc(client, token, HTTP_X_CLINIC_ID=str(other.pk))
    assert 'Other private clinic' not in response.content.decode()
    second = Clinic.objects.create(name='Second own clinic', slug='mcp-second')
    membership = ClinicMembership.objects.create(user=member, clinic=second, role='dentist')
    clinics = rpc(client, token).json()['result']['structuredContent']['clinics']
    assert {c['id'] for c in clinics} == {second.pk, member.clinic_memberships.first().clinic_id}
    membership.is_active = False
    membership.save()
    assert len(rpc(client, token).json()['result']['structuredContent']['clinics']) == 1
    member.clinic_memberships.update(is_active=False)
    assert rpc(client, token).status_code == 403


@pytest.mark.parametrize('change', ['clinic', 'user', 'expired', 'audience', 'scope', 'revoked'])
def test_access_changes_take_effect(client, token, member, change):
    stored = get_access_token_model().objects.get(user=member)
    if change == 'clinic':
        Clinic.objects.filter(memberships__user=member).update(is_active=False)
    elif change == 'user':
        get_user_model().objects.filter(pk=member.pk).update(is_active=False)
    elif change == 'expired':
        stored.expires = timezone.now() - timedelta(seconds=1)
        stored.save()
    elif change == 'audience':
        stored.resource = ['https://wrong.example/mcp']
        stored.save()
    elif change == 'scope':
        stored.scope = ''
        stored.save()
    else:
        stored.delete()
    assert rpc(client, token).status_code in (401, 403)


@pytest.mark.parametrize('arguments', [{'clinic_id': 123}, {'user_id': 1}, {'anything': True}])
def test_arguments_cannot_select_identity(client, token, arguments):
    result = rpc(client, token, params={'name': 'list_my_clinics', 'arguments': arguments})
    assert result.status_code == 200
    assert result.json()['result']['isError'] is True
    assert 'structuredContent' not in result.json()['result']


def test_unknown_tool_and_method(client, token):
    response = rpc(client, token, params={'name': 'book_appointment', 'arguments': {}})
    assert response.json()['result']['isError'] is True
    # The SDK rejects an unknown protocol message during schema validation.
    assert rpc(client, token, 'patients/list', {}).json()['error']['code'] == -32602
    assert rpc(client, token, 'resources/list', {}).json()['error']['code'] == -32601


@pytest.mark.parametrize('method', ['get', 'delete', 'put', 'patch', 'head'])
def test_unsupported_http_methods(client, token, method):
    response = getattr(client, method)('/mcp', secure=True,
                                     HTTP_AUTHORIZATION='Bearer ' + token, HTTP_ACCEPT=ACCEPT)
    assert response.status_code == 405


def test_protocol_errors_and_limits(client, token):
    headers = {'HTTP_AUTHORIZATION': 'Bearer ' + token, 'HTTP_ACCEPT': ACCEPT}
    assert client.post('/mcp', 'not-json', content_type='application/json',
                       secure=True, **headers).status_code == 400
    assert client.post('/mcp', '[]', content_type='application/json',
                       secure=True, **headers).status_code == 400
    assert client.post('/mcp', 'x' * 16385, content_type='application/json',
                       secure=True, **headers).status_code == 413
    assert client.post('/mcp', '{}', content_type='text/plain',
                       secure=True, **headers).status_code == 415
    assert rpc(client, token, HTTP_ACCEPT='text/html').status_code == 406
    assert rpc(client, token, HTTP_MCP_PROTOCOL_VERSION='unsupported').status_code == 400
    assert client.post('/mcp?access_token=fake', '{}', content_type='application/json',
                       secure=True, **headers).status_code == 401
    assert client.post('/mcp?clinic_id=1', '{}', content_type='application/json',
                       secure=True, **headers).status_code == 400


def test_two_users_do_not_share_mcp_identity(client, token, member, application):
    other = get_user_model().objects.create_user(username='mcp-second-identity')
    clinic = Clinic.objects.create(name='Private second identity', slug='mcp-identity-two')
    ClinicMembership.objects.create(user=other, clinic=clinic, role='receptionist')
    second_token = issued(client, other, application)['access_token']
    second_result = rpc(client, second_token).json()['result']['structuredContent']['clinics']
    assert second_result == [{'id': clinic.pk, 'name': clinic.name, 'role': 'receptionist'}]
    # The browser session is now user two, but bearer one still means user one.
    first_result = rpc(client, token).json()['result']['structuredContent']['clinics']
    assert first_result == [{'id': member.clinic_memberships.get().clinic_id,
                             'name': 'OAuth Test Clinic', 'role': 'admin'}]


def test_notifications_and_ping(client, token):
    response = client.post('/mcp', json.dumps({'jsonrpc': '2.0',
        'method': 'notifications/initialized'}), content_type='application/json', secure=True,
        HTTP_AUTHORIZATION='Bearer ' + token, HTTP_ACCEPT=ACCEPT,
        HTTP_MCP_PROTOCOL_VERSION='2025-06-18')
    assert response.status_code == 202 and response.content == b''
    assert rpc(client, token, 'ping', {}).json()['result'] == {}
