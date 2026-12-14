"""Disposable browser walkthrough of real OAuth linking, using synthetic data.

Run inside the local Docker image. No existing DB or clinic credentials are used.
The local client is a teaching stand-in for ChatGPT, not a ChatGPT connection.
"""
import argparse
import asyncio
import base64
from html import escape
from html.parser import HTMLParser
from http.cookiejar import CookieJar
import hashlib
import json
import os
import re
from pathlib import Path
import secrets
import sys
import tempfile
import threading
from types import ModuleType
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import (
    HTTPCookieProcessor, HTTPRedirectHandler, ProxyHandler, Request, build_opener,
)
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = 'http://127.0.0.1:8001'
RESOURCE = ORIGIN + '/mcp'
CALLBACK = ORIGIN + '/learning/callback/'
USERNAME = 'oauth-learner'
PASSWORD = 'DemoOnly-OAuth!2026'  # Public synthetic credential, never a real account.


class LocalRedirectsOnly(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if (target.scheme, target.netloc) != ('http', '127.0.0.1:8001'):
            raise ValueError('The learning client refuses redirects outside its loopback origin.')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass  # Do not print callback authorization codes or request URLs.


class ThreadedServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def validate_chatgpt_callback(value):
    """Accept one exact known ChatGPT callback form, never an arbitrary redirect."""
    if not re.fullmatch(
        r'https://chatgpt\.com/(?:connector/oauth/[A-Za-z0-9_-]+|connector_platform_oauth_redirect)',
        value,
    ):
        raise ValueError('Expected an exact HTTPS ChatGPT OAuth callback without query or fragment.')
    return value


def initialize_database(directory, *, chatgpt_callback=None):
    if chatgpt_callback is not None:
        validate_chatgpt_callback(chatgpt_callback)
    sys.path.insert(0, str(ROOT))
    db = Path(directory) / 'synthetic.sqlite3'
    # Set overrides before importing Django/settings. In particular DATABASE_URL
    # wins over any hosted DB_* configuration or .env values.
    os.environ.update({
        'DJANGO_SETTINGS_MODULE': 'dental_clinic.settings',
        'DATABASE_URL': 'sqlite:///' + str(db),
        'DB_HOST': '', 'DB_SECRET_ARN': '',
        'DEBUG': 'True', 'ENABLE_SILK': 'False',
        'SECRET_KEY': secrets.token_urlsafe(64),
        'ALLOWED_HOSTS': '127.0.0.1,localhost',
        'CHATGPT_MCP_ENABLED': 'True', 'CHATGPT_MCP_ISSUER': ORIGIN,
        'CLOUDINARY_URL': '', 'CLOUDINARY_CLOUD_NAME': '',
        'CLOUDINARY_API_KEY': '', 'CLOUDINARY_API_SECRET': '',
        'XRAY_CLOUD_UPLOAD_ENABLED': 'False', 'DJANGO_HTTPS_ENABLED': 'False',
        # Development-only exception confined to this process and loopback URLs.
        'OAUTHLIB_INSECURE_TRANSPORT': '1',
    })
    import django
    django.setup()
    from django.conf import settings
    from django.db import connection
    from django.core.management import call_command
    from django.contrib.auth import get_user_model
    from clinics.models import Clinic, ClinicMembership
    from oauth2_provider.models import get_application_model

    if (connection.settings_dict['ENGINE'] != 'django.db.backends.sqlite3'
            or Path(connection.settings_dict['NAME']).resolve() != db.resolve()):
        raise RuntimeError('Refusing to migrate anything except the newly allocated demo database.')
    settings.MEDIA_ROOT = Path(directory) / 'media'
    settings.OAUTH2_PROVIDER = {
        **settings.OAUTH2_PROVIDER,
        'ALLOWED_REDIRECT_URI_SCHEMES': ['http', 'https'],
        'ALLOW_LOCALHOST_LOOPBACK': True,
        'COMPLIANT_BCP_RFC9700_REDIRECT_URI_SCHEME': False,
    }
    if chatgpt_callback:
        # Demo-only opt-in. Existing production settings/clients are unchanged.
        settings.OAUTH2_PROVIDER['OAUTH2_TOKEN_ENDPOINT_AUTH_METHODS_SUPPORTED'] = [
            'none', 'client_secret_post', 'client_secret_basic',
        ]
    from oauth2_provider.settings import oauth2_settings
    oauth2_settings.reload()  # Apply only this disposable process's loopback callback settings.
    call_command('migrate', verbosity=0)
    user = get_user_model().objects.create_user(username=USERNAME, password=PASSWORD)
    own = Clinic.objects.create(name='Learning Clinic A', slug='learning-a')
    ClinicMembership.objects.create(user=user, clinic=own, role='receptionist')
    other = get_user_model().objects.create_user(username='other-learning-user')
    hidden = Clinic.objects.create(name='Learning Clinic B', slug='learning-b')
    ClinicMembership.objects.create(user=other, clinic=hidden, role='admin')
    Application = get_application_model()
    from datetime import datetime, time, timedelta
    from zoneinfo import ZoneInfo
    from appointments.models import Appointment
    from patients.models import PatientProfile
    demo_zone = ZoneInfo('Africa/Cairo')
    demo_day = datetime.now(demo_zone).date() + timedelta(days=1)
    # Synthetic schedules are seeded ONLY after the temporary-DB safety check.
    for index, target in enumerate((own, own, hidden), start=1):
        dentist = get_user_model().objects.create_user(
            username=f'learning-dentist-{index}', first_name='Learning', last_name=f'Dentist {index}',
        )
        ClinicMembership.objects.create(user=dentist, clinic=target, role='dentist')
        patient = PatientProfile.objects.create(
            clinic=target, full_name=f'Learning Patient {"A" if target.pk == own.pk else "B"} {index}',
            medical_notes='Synthetic medical note: must never appear in MCP output.',
        )
        Appointment.objects.create(clinic=target, patient=patient, dentist=dentist,
            date_time=datetime.combine(demo_day, time(9 + index), tzinfo=demo_zone))
    client_secret = secrets.token_urlsafe(48)
    application = Application.objects.create(
        name='Local OAuth Learning Client', client_id='local-oauth-learning-client',
        client_secret=client_secret, client_type=Application.CLIENT_CONFIDENTIAL,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris=CALLBACK, skip_authorization=False,
    )
    call_command('audit_clinic_ownership')
    if chatgpt_callback:
        Application.objects.create(
            name='ChatGPT Learning (public PKCE client)', client_id='chatgpt-learning',
            client_secret='', client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=chatgpt_callback, skip_authorization=False,
        )
    return application.client_id, client_secret, demo_day.isoformat()


class LearningClient:
    def __init__(self, client_id, client_secret, demo_day):
        self.client_id = client_id
        self.client_secret = client_secret
        self.demo_day = demo_day
        self.http = build_opener(ProxyHandler({}), LocalRedirectsOnly())

    def mcp_probe(self, token):
        """Use the official SDK client over real loopback HTTP, not a mock."""
        import anyio
        import httpx
        from datetime import timedelta
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        async def probe():
            with anyio.fail_after(15):
                async with httpx.AsyncClient(
                    headers={'Authorization': 'Bearer ' + token},
                    trust_env=False, follow_redirects=False, timeout=10,
                ) as http:
                    async with streamable_http_client(RESOURCE, http_client=http) as streams:
                        async with ClientSession(streams[0], streams[1],
                                                 read_timeout_seconds=timedelta(seconds=10)) as session:
                            initialized = await session.initialize()
                            assert initialized.serverInfo.name == 'dental-clinic'
                            tools = await session.list_tools()
                            assert {'list_my_clinics', 'list_appointments'} <= {tool.name for tool in tools.tools}
                            result = await session.call_tool('list_my_clinics', {})
                            assert not result.isError and result.structuredContent is not None
                            clinics = result.structuredContent['clinics']
                            visits = await session.call_tool('list_appointments', {
                                'clinic_id': clinics[0]['id'], 'date_from': self.demo_day,
                                'date_to': self.demo_day, 'timezone': 'Africa/Cairo', 'limit': 10,
                            })
                            assert not visits.isError and visits.structuredContent is not None
                            assert len(visits.structuredContent['appointments']) == 2
                            return {'clinics': clinics, 'appointment_probe': visits.structuredContent}
        try:
            return asyncio.run(probe())
        except Exception:
            raise ValueError('MCP learning probe failed.') from None

    def page(self, title, content, status=200):
        from django.http import HttpResponse
        response = HttpResponse(
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>Local OAuth learning demo</title>'
            '<style>body{font:17px/1.6 system-ui;max-width:760px;margin:48px auto;padding:0 24px;'
            'color:#193247;background:#f5f8fb}h1{line-height:1.2}button{font:inherit;padding:10px 18px;'
            'cursor:pointer}pre{white-space:pre-wrap;background:white;padding:20px;border-radius:10px}'
            '.label{font-size:14px;color:#526879}</style></head><body>'
            '<p class="label">LOCAL DEMO · SYNTHETIC ACCOUNTS · NOT CONNECTED TO CHATGPT</p>'
            f'<h1>{escape(title)}</h1>{content}'
            '<p><a href="/learning/">Return to the learning page</a></p></body></html>',
            status=status,
        )
        response['Cache-Control'] = 'no-store'
        response['Referrer-Policy'] = 'same-origin'
        return response

    def home(self, request):
        from django.middleware.csrf import get_token
        csrf = escape(get_token(request), quote=True)
        return self.page('Follow an OAuth account-linking journey',
            '<p>This small client stands in for ChatGPT. You will sign in on the clinic page '
            'and decide whether to allow read-only account and limited schedule access.</p>'
            '<ol><li>Sign in.</li><li>Approve or cancel.</li><li>The client exchanges a one-time '
            'code for a token.</li><li>It reads your allowed clinic and revokes the token.</li></ol>'
            f'<p>Demo username: <strong>{USERNAME}</strong><br>Demo password: <code>{PASSWORD}</code></p>'
            '<p>These credentials work only in this disposable local database. Do not enter '
            'your real clinic password.</p>'
            '<form method="post" action="/learning/start/">'
            f'<input type="hidden" name="csrfmiddlewaretoken" value="{csrf}">'
            '<button type="submit">Start account linking</button></form>')

    def start(self, request):
        from django.http import HttpResponseNotAllowed, HttpResponseRedirect
        if request.method != 'POST':
            return HttpResponseNotAllowed(['POST'])
        verifier = secrets.token_urlsafe(48)
        state = secrets.token_urlsafe(32)
        request.session['oauth_learning'] = {'verifier': verifier, 'state': state}
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        query = urlencode({
            'client_id': self.client_id, 'response_type': 'code', 'redirect_uri': CALLBACK,
            'scope': 'clinic:read appointments:read', 'resource': RESOURCE, 'state': state,
            'code_challenge': challenge, 'code_challenge_method': 'S256',
        })
        response = HttpResponseRedirect('/mcp/oauth/authorize/?' + query)
        response['Cache-Control'] = 'no-store'
        response['Referrer-Policy'] = 'same-origin'
        return response

    def api(self, path, *, data=None, token=None):
        headers = {'Accept': 'application/json'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        encoded = urlencode(data).encode() if data is not None else None
        req = Request(ORIGIN + path, data=encoded, headers=headers)
        with self.http.open(req, timeout=10) as response:
            body = response.read(65537)
            if len(body) > 65536:
                raise ValueError('Demo response exceeded its expected size.')
            return json.loads(body) if body else {}

    def callback(self, request):
        pending = request.session.get('oauth_learning')
        supplied_state = request.GET.get('state', '')
        if not pending or not secrets.compare_digest(supplied_state, pending['state']):
            return self.page('Callback rejected', '<p>The state did not match this browser journey.</p>', 400)
        if request.GET.get('iss') != ORIGIN:
            return self.page('Callback rejected', '<p>The authorization issuer did not match.</p>', 400)
        request.session.pop('oauth_learning')
        if request.GET.get('error'):
            return self.page('Access declined', '<p>You did not approve access. No token was issued.</p>')
        code = request.GET.get('code', '')
        if not code:
            return self.page('Callback rejected', '<p>No authorization code was provided.</p>', 400)
        tokens = None
        try:
            tokens = self.api('/mcp/oauth/token/', data={
                'grant_type': 'authorization_code', 'client_id': self.client_id,
                'client_secret': self.client_secret, 'redirect_uri': CALLBACK,
                'resource': RESOURCE, 'code': code, 'code_verifier': pending['verifier'],
            })
            profile = self.api('/mcp/account/', token=tokens['access_token'])
            clinic_result = self.mcp_probe(tokens['access_token'])
            assert clinic_result['clinics'] == profile['clinics']
        except (HTTPError, OSError, ValueError, KeyError):
            return self.page('Demo request failed', '<p>Start a new journey. Do not retry the old code.</p>', 400)
        finally:
            if tokens:
                try:
                    self.api('/mcp/oauth/revoke/', data={
                        'client_id': self.client_id, 'client_secret': self.client_secret,
                        'token': tokens['refresh_token'], 'token_type_hint': 'refresh_token',
                    })
                except (HTTPError, OSError, ValueError, KeyError):
                    # Demo-only token expires in five minutes; never claim revocation succeeded.
                    return self.page('Revocation needs inspection',
                                     '<p>The demo could not confirm token revocation.</p>', 500)
        try:
            self.api('/mcp/account/', token=tokens['access_token'])
        except HTTPError as error:
            if error.code != 401:
                return self.page('Unexpected response', '<p>Revocation check needs inspection.</p>', 500)
        else:
            return self.page('Unexpected response', '<p>The revoked token was still accepted.</p>', 500)
        return self.page('Account-linking demo complete',
            '<p>You signed in and approved read-only access. The local client exchanged '
            'the code, used the token, and received this limited account response:</p>'
            '<pre>' + escape(json.dumps(profile, indent=2)) + '</pre>'
            '<h2>MCP tool completed: list_my_clinics</h2>'
            '<p>The official MCP client initialized, discovered the tool, and called it '
            'through /mcp using the same authorized identity.</p>'
            '<pre>' + escape(json.dumps(clinic_result, indent=2)) + '</pre>'
            '<h2>MCP tool completed: list_appointments</h2>'
            '<p>The appointment probe above contains two fictional visits in Learning Clinic A '
            'and no notes, contact details or billing. Times use explicit Africa/Cairo dates.</p>'
            '<p><strong>Token revoked:</strong> a second account request correctly returned HTTP 401.</p>'
            '<p>No tokens or client secret are printed in this page. The callback URL '
            'contains a now-consumed one-use code; do not share real callback URLs. '
            'This was a local simulation of the client role, not a real ChatGPT connection.</p>')


class HiddenInputs(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.values = {}
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'input' and attrs.get('type') == 'hidden' and attrs.get('name'):
            self.values[attrs['name']] = attrs.get('value', '')


def self_test():
    """Exercise real HTTP, redirects, CSRF, login, consent, token exchange and revoke."""
    client = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()), LocalRedirectsOnly())

    def get(path):
        with client.open(ORIGIN + path, timeout=15) as response:
            assert response.headers['Referrer-Policy'] == 'same-origin'
            return response.geturl(), response.read().decode()

    def post(url, data):
        req = Request(url, data=urlencode(data).encode(),
                      headers={'Origin': ORIGIN, 'Referer': url})
        try:
            with client.open(req, timeout=15) as response:
                assert response.headers['Referrer-Policy'] == 'same-origin'
                return response.geturl(), response.read().decode()
        except HTTPError as error:
            body = error.read(65536).decode(errors='replace')
            for safe_reason in ('state did not match', 'issuer did not match', 'No authorization code'):
                if safe_reason in body:
                    raise AssertionError(f'Demo callback rejected: {safe_reason}') from None
            raise

    _, home = get('/learning/')
    # Even a valid form token must not bypass origin or token verification.
    for invalid_origin, form in (
        ('null', HiddenInputs(home).values),
        ('https://untrusted.example', HiddenInputs(home).values),
        (ORIGIN, {}),
    ):
        request = Request(ORIGIN + '/learning/start/', data=urlencode(form).encode(),
                          headers={'Origin': invalid_origin})
        try:
            client.open(request, timeout=15)
        except HTTPError as error:
            assert error.code == 403
        else:
            raise AssertionError('An invalid CSRF request was accepted.')
    current, login = post(ORIGIN + '/learning/start/', HiddenInputs(home).values)
    assert urlsplit(current).path == '/mcp/oauth/login/'
    current, consent = post(current, {
        **HiddenInputs(login).values, 'username': USERNAME, 'password': PASSWORD,
    })
    assert urlsplit(current).path == '/mcp/oauth/authorize/'
    assert 'Allow listed access' in consent
    _, denied = post(current, HiddenInputs(consent).values)
    assert 'Access declined' in denied
    _, home = get('/learning/')
    current, consent = post(ORIGIN + '/learning/start/', HiddenInputs(home).values)
    assert urlsplit(current).path == '/mcp/oauth/authorize/'
    _, success = post(current, {**HiddenInputs(consent).values, 'allow': 'Authorize'})
    assert 'Account-linking demo complete' in success
    assert 'Learning Clinic A' in success and 'Learning Clinic B' not in success
    assert 'Token revoked:' in success
    assert 'MCP tool completed: list_my_clinics' in success
    assert 'MCP tool completed: list_appointments' in success
    assert 'Learning Patient A' in success and 'Learning Patient B' not in success
    assert 'Synthetic medical note:' not in success
    try:
        get('/learning/callback/?state=wrong&code=wrong')
    except HTTPError as error:
        assert error.code == 400
    else:
        raise AssertionError('A forged callback was accepted.')
    try:
        get('/mcp/account/')
    except HTTPError as error:
        assert error.code == 401 and 'resource_metadata=' in error.headers['WWW-Authenticate']
    else:
        raise AssertionError('Unauthenticated account access was accepted.')
    print('PASS: real HTTP login, CSRF, cancel, consent, PKCE exchange, own-clinic-only read, revocation and forged-callback rejection.', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test', action='store_true')
    parser.add_argument('--container', action='store_true')
    parser.add_argument('--enable-writes', action='store_true',
                        help='Synthetic demo only: enable direct agent writes with in-chat risk confirmations.')
    parser.add_argument('--chatgpt-callback', type=validate_chatgpt_callback,
                        help='Opt into a public PKCE client for this exact ChatGPT callback only.')
    parser.add_argument('--duration-minutes', type=int, choices=(30, 60, 120), default=30)
    args = parser.parse_args()
    if args.container and not Path('/.dockerenv').exists():
        parser.error('--container is only allowed inside Docker; otherwise bind loopback.')
    with tempfile.TemporaryDirectory(prefix='dental-oauth-learning-') as directory:
        client_id, secret, demo_day = initialize_database(directory, chatgpt_callback=args.chatgpt_callback)
        from django.conf import settings
        if args.enable_writes:
            settings.CHATGPT_MCP_WRITES_ENABLED = True
        from django.contrib.staticfiles.handlers import StaticFilesHandler
        from django.core.handlers.wsgi import WSGIHandler
        from django.urls import path
        from dental_clinic.urls import urlpatterns

        demo = LearningClient(client_id, secret, demo_day)
        routes = ModuleType('oauth_learning_urls')
        routes.urlpatterns = [
            path('learning/', demo.home), path('learning/start/', demo.start),
            path('learning/callback/', demo.callback),
        ] + urlpatterns
        settings.ROOT_URLCONF = routes
        host = '0.0.0.0' if args.container else '127.0.0.1'
        with make_server(host, 8001, StaticFilesHandler(WSGIHandler()),
                         server_class=ThreadedServer, handler_class=QuietHandler) as server:
            if args.self_test:
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    self_test()
                finally:
                    server.shutdown()
                    worker.join(timeout=10)
            else:
                timer = threading.Timer(args.duration_minutes * 60, server.shutdown)
                timer.daemon = True
                timer.start()
                print(f'Learning demo: {ORIGIN}/learning/\nUsername: {USERNAME}\n'
                      f'DEMO-ONLY password: {PASSWORD}\nStops automatically after {args.duration_minutes} minutes.', flush=True)
                if args.chatgpt_callback:
                    print('ChatGPT client: chatgpt-learning; public with required PKCE S256; '
                          'only the supplied callback is registered.', flush=True)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
                finally:
                    timer.cancel()


if __name__ == '__main__':
    main()
