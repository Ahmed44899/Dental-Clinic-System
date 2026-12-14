"""Public-client checks for the opt-in fictional ChatGPT demo only."""
import pytest
from oauth2_provider.models import get_access_token_model

from mcp_auth.test_oauth import (
    ACCOUNT, CALLBACK, RESOURCE, TOKEN, VERIFIER, account, application,
    authorize, enabled_settings, exchange, member,
)
from tools.oauth_learning_demo import validate_chatgpt_callback

pytestmark = pytest.mark.django_db


@pytest.fixture
def public_application(application, settings):
    application.client_type = application.CLIENT_PUBLIC
    application.client_secret = ''
    application.save()
    settings.OAUTH2_PROVIDER = {
        **settings.OAUTH2_PROVIDER,
        'OAUTH2_TOKEN_ENDPOINT_AUTH_METHODS_SUPPORTED': [
            'none', 'client_secret_post', 'client_secret_basic',
        ],
    }
    return application


def public_exchange(client, application, code, **changes):
    data = dict(grant_type='authorization_code', client_id=application.client_id,
                code=code, redirect_uri=CALLBACK, code_verifier=VERIFIER, resource=RESOURCE)
    data.update(changes)
    return client.post(TOKEN, data, secure=True)


def test_public_client_requires_real_consent_and_pkce(client, member, public_application):
    code = authorize(client, member, public_application)
    response = public_exchange(client, public_application, code)
    assert response.status_code == 200, response.content
    tokens = response.json()
    assert account(client, tokens['access_token']).json()['username'] == member.username
    assert public_exchange(client, public_application, code).status_code == 400
    result = client.post('/mcp', {
        'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
        'params': {'name': 'list_my_clinics', 'arguments': {}},
    }, content_type='application/json', secure=True,
        HTTP_AUTHORIZATION='Bearer ' + tokens['access_token'],
        HTTP_ACCEPT='application/json, text/event-stream',
        HTTP_MCP_PROTOCOL_VERSION='2025-06-18')
    assert result.status_code == 200, result.content
    assert result.json()['result']['structuredContent']['clinics'] == [
        {'id': member.clinic_memberships.get().clinic_id, 'name': 'OAuth Test Clinic', 'role': 'admin'},
    ]
    refreshed = client.post(TOKEN, {
        'grant_type': 'refresh_token', 'client_id': public_application.client_id,
        'refresh_token': tokens['refresh_token'], 'resource': RESOURCE,
    }, secure=True)
    assert refreshed.status_code == 200, refreshed.content
    assert refreshed.json()['refresh_token'] != tokens['refresh_token']


@pytest.mark.parametrize('change', [
    {'code_verifier': ''}, {'code_verifier': 'b' * 64},
    {'redirect_uri': CALLBACK + '-different'}, {'client_id': 'unregistered-client'},
    {'resource': 'https://wrong.example/mcp'},
])
def test_public_client_invalid_exchange_denied(client, member, public_application, change):
    code = authorize(client, member, public_application)
    response = public_exchange(client, public_application, code, **change)
    assert response.status_code in (400, 401)
    assert not get_access_token_model().objects.exists()


def test_confidential_client_still_requires_its_secret(client, member, application):
    code = authorize(client, member, application)
    assert exchange(client, application, code, client_secret='').status_code in (400, 401)
    assert not get_access_token_model().objects.exists()


@pytest.mark.parametrize('callback', [
    'http://chatgpt.com/connector/oauth/abc',
    'https://chatgpt.com.evil.example/connector/oauth/abc',
    'https://chatgpt.com@evil.example/connector/oauth/abc',
    'https://chatgpt.com/connector/oauth/abc?next=evil',
    'https://chatgpt.com/connector/oauth/abc#fragment',
    'https://chatgpt.com/connector/oauth/',
    'https://chatgpt.com/other/path',
    'https://chatgpt.com/connector/oauth/abc\n',
])
def test_learning_callback_rejects_other_destinations(callback):
    with pytest.raises(ValueError):
        validate_chatgpt_callback(callback)


@pytest.mark.parametrize('callback', [
    'https://chatgpt.com/connector/oauth/synthetic-callback',
    'https://chatgpt.com/connector_platform_oauth_redirect',
])
def test_learning_callback_accepts_exact_supported_form(callback):
    assert validate_chatgpt_callback(callback) == callback
