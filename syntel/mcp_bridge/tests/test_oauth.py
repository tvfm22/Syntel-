import base64
import hashlib
import json
import secrets
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, RequestFactory, override_settings
from django.utils import timezone

from mcp_bridge.auth import authenticate_mcp_request
from mcp_bridge.models import McpOAuthClient, McpOAuthCode, McpOAuthToken
from purchases.models import Cafe

User = get_user_model()

LOCMEM_CACHE = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'mcp-oauth-tests',
    }
}


def _make_pkce_pair(verifier: str | None = None) -> tuple[str, str]:
    code_verifier = verifier or secrets.token_urlsafe(48)
    digest = hashlib.sha256(code_verifier.encode('ascii')).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')
    return code_verifier, code_challenge


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _make_mcp_request(rf: RequestFactory, access_token: str):
    return rf.post(
        '/mcp/',
        data='{}',
        content_type='application/json',
        HTTP_AUTHORIZATION=f'Bearer {access_token}',
        HTTP_HOST='mcp.syntel.local',
        **{'wsgi.url_scheme': 'https'},
    )


@pytest.fixture
def cafes(db):
    c1 = Cafe.objects.create(name='کافه آلفا', code='alpha')
    c2 = Cafe.objects.create(name='کافه بتا', code='beta')
    return c1, c2


@pytest.fixture
def ceo_user(db):
    return User.objects.create_user(username='ceo_oauth', password='pw', role='ceo', cafe=None)


@pytest.fixture
def manager_user(db, cafes):
    c1, _ = cafes
    return User.objects.create_user(username='mgr_oauth', password='pw', role='manager', cafe=c1)


@pytest.fixture
def requester_user(db, cafes):
    c1, _ = cafes
    return User.objects.create_user(username='req_oauth', password='pw', role='requester', cafe=c1)


@pytest.fixture
def warehouse_user(db, cafes):
    c1, _ = cafes
    return User.objects.create_user(username='wh_oauth', password='pw', role='warehouse', cafe=c1)


@pytest.fixture
def purchasing_user(db, cafes):
    c1, _ = cafes
    return User.objects.create_user(username='pur_oauth', password='pw', role='purchasing', cafe=c1)


@pytest.fixture
def oauth_client(db):
    return McpOAuthClient.objects.create(
        client_id='mcp_cli_testclient',
        client_name='Claude Desktop',
        redirect_uris=['https://claude.ai/api/mcp/auth_callback', 'http://localhost:3000/cb'],
        grant_types=['authorization_code', 'refresh_token'],
        token_endpoint_auth_method='none',
    )


@pytest.mark.django_db
class TestOAuthFeatureFlagsAndHttpsGate:
    @pytest.mark.parametrize(
        'mcp_enabled,oauth_enabled',
        [(False, False), (False, True), (True, False)],
    )
    def test_disabled_flags_return_404_on_all_discovery_and_oauth_endpoints(
        self, client, mcp_enabled, oauth_enabled
    ):
        with override_settings(
            MCP_ENABLED=mcp_enabled,
            MCP_OAUTH_ENABLED=oauth_enabled,
            DEBUG=True,
        ):
            assert client.get('/.well-known/oauth-protected-resource').status_code == 404
            assert client.get('/.well-known/oauth-authorization-server').status_code == 404
            assert (
                client.post(
                    '/mcp/oauth/register',
                    data=json.dumps({'redirect_uris': ['http://localhost:3000/cb']}),
                    content_type='application/json',
                ).status_code
                == 404
            )
            assert client.get('/mcp/oauth/authorize').status_code == 404
            assert client.post('/mcp/oauth/token', data={'grant_type': 'authorization_code'}).status_code == 404
            assert client.post('/mcp/oauth/revoke', data={'token': 'abc'}).status_code == 404

    @override_settings(
        MCP_ENABLED=True,
        MCP_OAUTH_ENABLED=True,
        DEBUG=False,
        SECURE_SSL_REDIRECT=False,
        ALLOWED_HOSTS=['testserver', 'mcp.syntel.ir'],
    )
    def test_plain_http_returns_403_when_not_debug(self, client):
        assert client.get('/.well-known/oauth-protected-resource', secure=False).status_code == 403
        assert client.get('/.well-known/oauth-authorization-server', secure=False).status_code == 403
        assert (
            client.post(
                '/mcp/oauth/register',
                data=json.dumps({'redirect_uris': ['http://localhost:3000/cb']}),
                content_type='application/json',
                secure=False,
            ).status_code
            == 403
        )
        assert client.get('/mcp/oauth/authorize', secure=False).status_code == 403
        token_resp = client.post(
            '/mcp/oauth/token',
            data={'grant_type': 'authorization_code'},
            secure=False,
        )
        assert token_resp.status_code == 403
        assert client.post('/mcp/oauth/revoke', data={'token': 'abc'}, secure=False).status_code == 403

        # HTTPS succeeds
        assert client.get('/.well-known/oauth-protected-resource', secure=True).status_code == 200
        assert client.get('/.well-known/oauth-authorization-server', secure=True).status_code == 200


@pytest.mark.django_db
class TestDiscoveryMetadata:
    def test_metadata_builders_exact_structure(self):
        from mcp_bridge.oauth import (
            build_authorization_server_metadata,
            build_protected_resource_metadata,
        )

        prm = build_protected_resource_metadata('https://mcp.syntel.ir/')
        assert prm == {
            'resource': 'https://mcp.syntel.ir/mcp/',
            'authorization_servers': ['https://mcp.syntel.ir'],
            'scopes_supported': ['mcp:read', 'mcp:write'],
            'bearer_methods_supported': ['header'],
        }

        asm = build_authorization_server_metadata('https://mcp.syntel.ir/')
        assert asm == {
            'issuer': 'https://mcp.syntel.ir',
            'authorization_endpoint': 'https://mcp.syntel.ir/mcp/oauth/authorize',
            'token_endpoint': 'https://mcp.syntel.ir/mcp/oauth/token',
            'registration_endpoint': 'https://mcp.syntel.ir/mcp/oauth/register',
            'revocation_endpoint': 'https://mcp.syntel.ir/mcp/oauth/revoke',
            'response_types_supported': ['code'],
            'grant_types_supported': ['authorization_code', 'refresh_token'],
            'code_challenge_methods_supported': ['S256'],
            'token_endpoint_auth_methods_supported': ['none'],
            'scopes_supported': ['mcp:read', 'mcp:write'],
        }

    @override_settings(
        MCP_ENABLED=True,
        MCP_OAUTH_ENABLED=True,
        DEBUG=True,
        MCP_PUBLIC_BASE_URL='https://kuker.example.ir/',
    )
    def test_well_known_endpoints_return_rfc_9728_and_8414_json(self, client):
        r1 = client.get('/.well-known/oauth-protected-resource')
        assert r1.status_code == 200
        assert r1.json() == {
            'resource': 'https://kuker.example.ir/mcp/',
            'authorization_servers': ['https://kuker.example.ir'],
            'scopes_supported': ['mcp:read', 'mcp:write'],
            'bearer_methods_supported': ['header'],
        }

        r2 = client.get('/.well-known/oauth-authorization-server')
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2['issuer'] == 'https://kuker.example.ir'
        assert d2['authorization_endpoint'] == 'https://kuker.example.ir/mcp/oauth/authorize'
        assert d2['token_endpoint'] == 'https://kuker.example.ir/mcp/oauth/token'
        assert d2['registration_endpoint'] == 'https://kuker.example.ir/mcp/oauth/register'
        assert d2['revocation_endpoint'] == 'https://kuker.example.ir/mcp/oauth/revoke'
        assert d2['code_challenge_methods_supported'] == ['S256']
        assert d2['token_endpoint_auth_methods_supported'] == ['none']


@pytest.mark.django_db
class TestDynamicClientRegistration:
    @pytest.fixture(autouse=True)
    def _enable_oauth(self, settings):
        settings.MCP_ENABLED = True
        settings.MCP_OAUTH_ENABLED = True
        settings.DEBUG = True
        settings.CACHES = LOCMEM_CACHE
        cache.clear()

    @override_settings(MCP_OAUTH_ALLOWED_REDIRECT_HOSTS=[])
    def test_dcr_rejects_plain_http_non_localhost_and_fragments_and_bad_schemes(self, client):
        bad_uris = [
            'http://evil.example/cb',
            'http://localhost.evil.example/cb',
            'https://gemini.google.com/cb#fragment',
            'http://localhost:3000/cb#',
            'https:///missing-host',
            'javascript:alert(1)',
            'https://user:pass@gemini.google.com/cb',
        ]
        for uri in bad_uris:
            resp = client.post(
                '/mcp/oauth/register',
                data=json.dumps({'client_name': 'Bad Client', 'redirect_uris': [uri]}),
                content_type='application/json',
            )
            assert resp.status_code == 400, f'Expected 400 for {uri}, got {resp.status_code}'
            assert resp.json()['error'] == 'invalid_redirect_uri'

    @override_settings(MCP_OAUTH_ALLOWED_REDIRECT_HOSTS=[])
    def test_dcr_rejects_malformed_ipv6_invalid_ports_and_backslashes(self, client):
        malformed_uris = [
            'https://[invalid/cb',
            'https://claude.ai:abc/cb',
            'https://claude.ai:99999/cb',
            'https://evil.example\\@gemini.google.com/cb',
        ]
        for uri in malformed_uris:
            resp = client.post(
                '/mcp/oauth/register',
                data=json.dumps({'client_name': 'Malformed Client', 'redirect_uris': [uri]}),
                content_type='application/json',
            )
            assert resp.status_code == 400, f'Expected 400 for {uri}, got {resp.status_code}'
            assert resp.json()['error'] == 'invalid_redirect_uri'

    @override_settings(MCP_OAUTH_ALLOWED_REDIRECT_HOSTS=[])
    def test_dcr_accepts_https_and_loopback_uris_and_returns_201(self, client):
        resp = client.post(
            '/mcp/oauth/register',
            data=json.dumps({
                'client_name': 'Gemini Web',
                'redirect_uris': [
                    'https://gemini.google.com/cb',
                    'http://localhost:3000/cb',
                    'http://127.0.0.1:8080/cb',
                    'http://[::1]:8080/cb',
                ],
            }),
            content_type='application/json',
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data['client_id'].startswith('mcp_cli_')
        assert data['client_name'] == 'Gemini Web'
        assert data['redirect_uris'] == [
            'https://gemini.google.com/cb',
            'http://localhost:3000/cb',
            'http://127.0.0.1:8080/cb',
            'http://[::1]:8080/cb',
        ]
        assert data['grant_types'] == ['authorization_code', 'refresh_token']
        assert data['token_endpoint_auth_method'] == 'none'
        assert McpOAuthClient.objects.filter(client_id=data['client_id']).exists()

    @override_settings(MCP_OAUTH_ALLOWED_REDIRECT_HOSTS=['claude.ai'])
    def test_dcr_enforces_allowed_redirect_hosts_while_allowing_localhost(self, client):
        ok_claude = client.post(
            '/mcp/oauth/register',
            data=json.dumps({'redirect_uris': ['https://claude.ai/api/mcp/auth_callback']}),
            content_type='application/json',
        )
        assert ok_claude.status_code == 201

        ok_local = client.post(
            '/mcp/oauth/register',
            data=json.dumps({'redirect_uris': ['http://localhost:3000/cb']}),
            content_type='application/json',
        )
        assert ok_local.status_code == 201

        blocked = client.post(
            '/mcp/oauth/register',
            data=json.dumps({'redirect_uris': ['https://gemini.google.com/cb']}),
            content_type='application/json',
        )
        assert blocked.status_code == 400
        assert blocked.json()['error'] == 'invalid_redirect_uri'

        lookalike = client.post(
            '/mcp/oauth/register',
            data=json.dumps({'redirect_uris': ['https://evilclaude.ai/cb']}),
            content_type='application/json',
        )
        assert lookalike.status_code == 400

    @override_settings(MCP_OAUTH_ALLOWED_REDIRECT_HOSTS=[])
    def test_dcr_rejects_empty_redirect_uris_bad_auth_method_and_unsupported_grants(self, client):
        r1 = client.post(
            '/mcp/oauth/register',
            data=json.dumps({'redirect_uris': []}),
            content_type='application/json',
        )
        assert r1.status_code == 400

        r2 = client.post(
            '/mcp/oauth/register',
            data=json.dumps({
                'redirect_uris': ['https://gemini.google.com/cb'],
                'token_endpoint_auth_method': 'client_secret_basic',
            }),
            content_type='application/json',
        )
        assert r2.status_code == 400

        r3 = client.post(
            '/mcp/oauth/register',
            data=json.dumps({
                'redirect_uris': ['https://gemini.google.com/cb'],
                'grant_types': ['implicit'],
            }),
            content_type='application/json',
        )
        assert r3.status_code == 400

    @override_settings(MCP_OAUTH_ALLOWED_REDIRECT_HOSTS=[])
    def test_dcr_rate_limit_10_per_hour_per_ip(self, client):
        payload = json.dumps({'redirect_uris': ['http://localhost:3000/cb']})
        for i in range(10):
            resp = client.post(
                '/mcp/oauth/register',
                data=payload,
                content_type='application/json',
                REMOTE_ADDR='198.51.100.10',
            )
            assert resp.status_code == 201, f'Request {i + 1} unexpectedly failed: {resp.content}'

        limited = client.post(
            '/mcp/oauth/register',
            data=payload,
            content_type='application/json',
            REMOTE_ADDR='198.51.100.10',
        )
        assert limited.status_code == 429
        assert limited.json()['error'] == 'too_many_requests'

        # Different IP still has its own budget
        other_ip = client.post(
            '/mcp/oauth/register',
            data=payload,
            content_type='application/json',
            REMOTE_ADDR='198.51.100.11',
        )
        assert other_ip.status_code == 201


@pytest.mark.django_db
class TestAuthorizeConsentAndRoleGate:
    @pytest.fixture(autouse=True)
    def _enable_oauth(self, settings):
        settings.MCP_ENABLED = True
        settings.MCP_OAUTH_ENABLED = True
        settings.DEBUG = True

    def test_unauthenticated_redirects_to_login(self, client, oauth_client):
        _, challenge = _make_pkce_pair()
        resp = client.get(
            '/mcp/oauth/authorize',
            {
                'client_id': oauth_client.client_id,
                'redirect_uri': 'http://localhost:3000/cb',
                'response_type': 'code',
                'code_challenge': challenge,
                'code_challenge_method': 'S256',
                'state': 'st1',
            },
        )
        assert resp.status_code == 302
        assert '/login/' in resp['Location']

    @pytest.mark.parametrize('user_fixture', ['requester_user', 'warehouse_user', 'purchasing_user'])
    def test_non_senior_users_receive_403_on_get_and_post(
        self, client, request, oauth_client, user_fixture
    ):
        user = request.getfixturevalue(user_fixture)
        client.force_login(user)
        _, challenge = _make_pkce_pair()
        params = {
            'client_id': oauth_client.client_id,
            'redirect_uri': 'http://localhost:3000/cb',
            'response_type': 'code',
            'code_challenge': challenge,
            'code_challenge_method': 'S256',
            'state': 'st1',
        }
        get_resp = client.get('/mcp/oauth/authorize', params)
        assert get_resp.status_code == 403

        post_resp = client.post(
            '/mcp/oauth/authorize',
            {**params, 'decision': 'approve'},
        )
        assert post_resp.status_code == 403
        assert McpOAuthCode.objects.count() == 0

    def test_authorize_validates_client_redirect_response_type_and_pkce(
        self, client, ceo_user, oauth_client
    ):
        client.force_login(ceo_user)
        _, challenge = _make_pkce_pair()
        base = {
            'client_id': oauth_client.client_id,
            'redirect_uri': 'http://localhost:3000/cb',
            'response_type': 'code',
            'code_challenge': challenge,
            'code_challenge_method': 'S256',
            'state': 'xyz',
        }

        # Unknown client -> 400 (no redirect)
        assert client.get('/mcp/oauth/authorize', {**base, 'client_id': 'unknown'}).status_code == 400

        # Redirect URI not registered on client -> 400 (no open redirect!)
        bad_redir = client.get(
            '/mcp/oauth/authorize',
            {**base, 'redirect_uri': 'https://evil.example/cb'},
        )
        assert bad_redir.status_code == 400

        # Wrong response_type -> 400
        assert client.get('/mcp/oauth/authorize', {**base, 'response_type': 'token'}).status_code == 400

        # Plain PKCE rejected (only S256) -> 400
        assert (
            client.get('/mcp/oauth/authorize', {**base, 'code_challenge_method': 'plain'}).status_code
            == 400
        )

        # Missing code_challenge -> 400
        assert client.get('/mcp/oauth/authorize', {**base, 'code_challenge': ''}).status_code == 400

    def test_global_ceo_get_renders_persian_consent_with_theme_tokens_and_cafes(
        self, client, ceo_user, oauth_client, cafes
    ):
        c1, c2 = cafes
        client.force_login(ceo_user)
        _, challenge = _make_pkce_pair()
        resp = client.get(
            '/mcp/oauth/authorize',
            {
                'client_id': oauth_client.client_id,
                'redirect_uri': 'https://claude.ai/api/mcp/auth_callback',
                'response_type': 'code',
                'scope': 'mcp:read mcp:write',
                'code_challenge': challenge,
                'code_challenge_method': 'S256',
                'state': 'state123',
            },
        )
        assert resp.status_code == 200
        html = resp.content.decode('utf-8')
        assert 'dir="rtl"' in html
        assert oauth_client.client_name in html
        assert c1.name in html and c2.name in html
        assert '--bg-page' in html
        assert '--bg-card' in html
        assert '--text-primary' in html
        assert '--border-default' in html
        assert 'csrfmiddlewaretoken' in html
        assert 'read_only' in html
        assert 'read_write' in html

    def test_cafe_bound_manager_consent_does_not_show_other_cafe_checkboxes(
        self, client, manager_user, oauth_client, cafes
    ):
        c1, c2 = cafes
        client.force_login(manager_user)
        _, challenge = _make_pkce_pair()
        resp = client.get(
            '/mcp/oauth/authorize',
            {
                'client_id': oauth_client.client_id,
                'redirect_uri': 'http://localhost:3000/cb',
                'response_type': 'code',
                'scope': 'mcp:read',
                'code_challenge': challenge,
                'code_challenge_method': 'S256',
            },
        )
        assert resp.status_code == 200
        html = resp.content.decode('utf-8')
        assert c1.name in html
        assert c2.name not in html

    def test_post_requires_csrf_and_deny_redirects_with_access_denied(
        self, ceo_user, oauth_client
    ):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(ceo_user)
        _, challenge = _make_pkce_pair()
        params = {
            'client_id': oauth_client.client_id,
            'redirect_uri': 'http://localhost:3000/cb',
            'response_type': 'code',
            'scope': 'mcp:read',
            'code_challenge': challenge,
            'code_challenge_method': 'S256',
            'state': 'deny-state',
            'decision': 'approve',
        }
        no_csrf = csrf_client.post('/mcp/oauth/authorize', params)
        assert no_csrf.status_code == 403

        # With normal test client (CSRF checked via get first), deny redirects with error=access_denied
        get_resp = csrf_client.get('/mcp/oauth/authorize', params)
        csrf_token = csrf_client.cookies['csrftoken'].value
        deny_resp = csrf_client.post(
            '/mcp/oauth/authorize',
            {**params, 'decision': 'deny', 'csrfmiddlewaretoken': csrf_token},
        )
        assert get_resp.status_code == 200
        assert deny_resp.status_code == 302
        parsed = urlparse(deny_resp['Location'])
        qs = parse_qs(parsed.query)
        assert parsed.scheme == 'http' and parsed.netloc == 'localhost:3000'
        assert qs['error'] == ['access_denied']
        assert qs['state'] == ['deny-state']
        assert McpOAuthCode.objects.count() == 0


@pytest.mark.django_db
class TestPkceCodeExchangeRefreshRotationAndRevocation:
    @pytest.fixture(autouse=True)
    def _enable_oauth(self, settings):
        settings.MCP_ENABLED = True
        settings.MCP_OAUTH_ENABLED = True
        settings.DEBUG = True

    def test_verify_pkce_s256_unit_cases(self):
        from mcp_bridge.oauth import verify_pkce_s256

        verifier, challenge = _make_pkce_pair('a' * 43)
        assert verify_pkce_s256(verifier, challenge) is True
        assert verify_pkce_s256('a' * 128, _make_pkce_pair('a' * 128)[1]) is True

        # Wrong length (42 or 129)
        assert verify_pkce_s256('a' * 42, _make_pkce_pair('a' * 42)[1]) is False
        assert verify_pkce_s256('a' * 129, _make_pkce_pair('a' * 129)[1]) is False

        # Wrong verifier or padded challenge
        assert verify_pkce_s256('b' * 43, challenge) is False
        assert verify_pkce_s256(verifier, challenge + '=') is False

    def test_full_authorize_exchange_pkce_and_task3_auth_integration(
        self, client, ceo_user, oauth_client, cafes
    ):
        c1, c2 = cafes
        client.force_login(ceo_user)
        verifier, challenge = _make_pkce_pair()

        # Approve with scope downgrade (requested mcp:write -> downgraded to read_only) and cafe selection [c1.id]
        post_resp = client.post(
            '/mcp/oauth/authorize',
            {
                'client_id': oauth_client.client_id,
                'redirect_uri': 'http://localhost:3000/cb',
                'response_type': 'code',
                'scope': 'mcp:read mcp:write',
                'requested_scope': 'read_write',
                'granted_scope': 'read_only',
                'code_challenge': challenge,
                'code_challenge_method': 'S256',
                'state': 'abc-state',
                'cafe_scope_mode': 'selected',
                'cafe_ids': [str(c1.id)],
                'decision': 'approve',
            },
        )
        assert post_resp.status_code == 302
        qs = parse_qs(urlparse(post_resp['Location']).query)
        assert qs['state'] == ['abc-state']
        raw_code = qs['code'][0]

        code_row = McpOAuthCode.objects.get()
        assert code_row.code_hash == _sha256(raw_code)
        assert code_row.code_hash != raw_code
        assert code_row.scope == 'read_only'
        assert code_row.allowed_cafe_ids == [c1.id]

        # Wrong PKCE verifier fails 400
        bad_pkce = client.post(
            '/mcp/oauth/token',
            data={
                'grant_type': 'authorization_code',
                'client_id': oauth_client.client_id,
                'code': raw_code,
                'redirect_uri': 'http://localhost:3000/cb',
                'code_verifier': 'wrong_' + verifier,
            },
        )
        assert bad_pkce.status_code == 400
        assert bad_pkce.json()['error'] == 'invalid_grant'

        # Wrong redirect_uri fails 400
        bad_redir = client.post(
            '/mcp/oauth/token',
            data={
                'grant_type': 'authorization_code',
                'client_id': oauth_client.client_id,
                'code': raw_code,
                'redirect_uri': 'https://claude.ai/api/mcp/auth_callback',
                'code_verifier': verifier,
            },
        )
        assert bad_redir.status_code == 400

        # Valid token exchange via form-urlencoded succeeds
        tok_resp = client.post(
            '/mcp/oauth/token',
            data={
                'grant_type': 'authorization_code',
                'client_id': oauth_client.client_id,
                'code': raw_code,
                'redirect_uri': 'http://localhost:3000/cb',
                'code_verifier': verifier,
            },
        )
        assert tok_resp.status_code == 200
        assert 'no-store' in tok_resp.get('Cache-Control', '')
        tok_json = tok_resp.json()
        assert tok_json['access_token'].startswith('syntel_oauth_')
        assert tok_json['refresh_token'].startswith('syntel_rt_')
        assert tok_json['token_type'] == 'Bearer'
        assert tok_json['expires_in'] == 3600
        assert tok_json['scope'] == 'read_only'

        # Replaying authorization code fails 400
        replay_code = client.post(
            '/mcp/oauth/token',
            data=json.dumps({
                'grant_type': 'authorization_code',
                'client_id': oauth_client.client_id,
                'code': raw_code,
                'redirect_uri': 'http://localhost:3000/cb',
                'code_verifier': verifier,
            }),
            content_type='application/json',
        )
        assert replay_code.status_code == 400
        assert replay_code.json()['error'] == 'invalid_grant'

        # Issued access token authenticates via Task 3 authenticate_mcp_request!
        rf = RequestFactory()
        ctx = authenticate_mcp_request(_make_mcp_request(rf, tok_json['access_token']))
        assert ctx.user == ceo_user
        assert ctx.scope == 'read_only'
        assert ctx.is_global is False
        assert ctx.allowed_cafe_ids == [c1.id]

    def test_scope_escalation_blocked_and_manager_cafe_enforced(
        self, client, manager_user, oauth_client, cafes
    ):
        c1, c2 = cafes
        client.force_login(manager_user)
        verifier, challenge = _make_pkce_pair()

        # Request only mcp:read, malicious POST tries to pass granted_scope=read_write and cafe_ids=[c2.id]
        post_resp = client.post(
            '/mcp/oauth/authorize',
            {
                'client_id': oauth_client.client_id,
                'redirect_uri': 'http://localhost:3000/cb',
                'response_type': 'code',
                'scope': 'mcp:read',
                'granted_scope': 'read_write',
                'code_challenge': challenge,
                'code_challenge_method': 'S256',
                'cafe_ids': [str(c2.id)],
                'decision': 'approve',
            },
        )
        assert post_resp.status_code == 302
        raw_code = parse_qs(urlparse(post_resp['Location']).query)['code'][0]

        tok_resp = client.post(
            '/mcp/oauth/token',
            data=json.dumps({
                'grant_type': 'authorization_code',
                'client_id': oauth_client.client_id,
                'code': raw_code,
                'redirect_uri': 'http://localhost:3000/cb',
                'code_verifier': verifier,
            }),
            content_type='application/json',
        )
        assert tok_resp.status_code == 200
        tok_json = tok_resp.json()
        assert tok_json['scope'] == 'read_only'

        rf = RequestFactory()
        ctx = authenticate_mcp_request(_make_mcp_request(rf, tok_json['access_token']))
        assert ctx.is_global is False
        assert ctx.allowed_cafe_ids == [c1.id]

    def test_refresh_rotation_and_replay_detection_revokes_entire_family(
        self, client, ceo_user, oauth_client
    ):
        from mcp_bridge.auth import McpAuthError
        from mcp_bridge.oauth import create_authorization_code

        verifier, challenge = _make_pkce_pair()
        raw_code = create_authorization_code(
            client=oauth_client,
            user=ceo_user,
            redirect_uri='http://localhost:3000/cb',
            scope='read_write',
            allowed_cafe_ids=[],
            code_challenge=challenge,
        )
        r1 = client.post(
            '/mcp/oauth/token',
            data={
                'grant_type': 'authorization_code',
                'client_id': oauth_client.client_id,
                'code': raw_code,
                'redirect_uri': 'http://localhost:3000/cb',
                'code_verifier': verifier,
            },
        )
        assert r1.status_code == 200
        t1 = r1.json()
        tok1 = McpOAuthToken.objects.get(access_token_hash=_sha256(t1['access_token']))

        # Rotate refresh token (JSON body)
        r2 = client.post(
            '/mcp/oauth/token',
            data=json.dumps({
                'grant_type': 'refresh_token',
                'client_id': oauth_client.client_id,
                'refresh_token': t1['refresh_token'],
            }),
            content_type='application/json',
        )
        assert r2.status_code == 200
        t2 = r2.json()
        assert t2['access_token'] != t1['access_token']
        assert t2['refresh_token'] != t1['refresh_token']
        assert t2['scope'] == 'read_write'

        tok1.refresh_from_db()
        tok2 = McpOAuthToken.objects.get(access_token_hash=_sha256(t2['access_token']))
        assert tok1.rotated_at is not None
        assert tok2.family_id == tok1.family_id
        assert tok2.revoked_at is None

        rf = RequestFactory()
        # Old access token is invalidated immediately after rotation
        with pytest.raises(McpAuthError) as old_exc:
            authenticate_mcp_request(_make_mcp_request(rf, t1['access_token']))
        assert old_exc.value.status_code == 401

        # New access token works before replay
        ctx2 = authenticate_mcp_request(_make_mcp_request(rf, t2['access_token']))
        assert ctx2.user == ceo_user
        assert ctx2.is_global is True

        # Replay already-rotated refresh token -> 400 AND revokes ENTIRE family_id (persisted!)
        replay = client.post(
            '/mcp/oauth/token',
            data={
                'grant_type': 'refresh_token',
                'client_id': oauth_client.client_id,
                'refresh_token': t1['refresh_token'],
            },
        )
        assert replay.status_code == 400
        assert replay.json()['error'] == 'invalid_grant'

        tok1.refresh_from_db()
        tok2.refresh_from_db()
        assert tok1.revoked_at is not None
        assert tok2.revoked_at is not None

        # New access token fails auth after family revocation
        with pytest.raises(McpAuthError) as revoked_exc:
            authenticate_mcp_request(_make_mcp_request(rf, t2['access_token']))
        assert revoked_exc.value.status_code == 401

        # Attempting to rotate t2 also fails 400
        r3 = client.post(
            '/mcp/oauth/token',
            data={
                'grant_type': 'refresh_token',
                'client_id': oauth_client.client_id,
                'refresh_token': t2['refresh_token'],
            },
        )
        assert r3.status_code == 400

    def test_expired_code_and_unsupported_grant_type(self, client, ceo_user, oauth_client):
        from mcp_bridge.oauth import create_authorization_code

        verifier, challenge = _make_pkce_pair()
        raw_code = create_authorization_code(
            client=oauth_client,
            user=ceo_user,
            redirect_uri='http://localhost:3000/cb',
            scope='read_only',
            allowed_cafe_ids=[],
            code_challenge=challenge,
        )
        McpOAuthCode.objects.filter(code_hash=_sha256(raw_code)).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        expired_resp = client.post(
            '/mcp/oauth/token',
            data={
                'grant_type': 'authorization_code',
                'client_id': oauth_client.client_id,
                'code': raw_code,
                'redirect_uri': 'http://localhost:3000/cb',
                'code_verifier': verifier,
            },
        )
        assert expired_resp.status_code == 400
        assert expired_resp.json()['error'] == 'invalid_grant'

        bad_grant = client.post(
            '/mcp/oauth/token',
            data={'grant_type': 'client_credentials'},
        )
        assert bad_grant.status_code == 400
        assert bad_grant.json()['error'] == 'unsupported_grant_type'

    def test_revoke_endpoint_revokes_family_and_returns_200_for_unknown(
        self, client, ceo_user, oauth_client
    ):
        from mcp_bridge.auth import McpAuthError
        from mcp_bridge.oauth import create_authorization_code

        verifier, challenge = _make_pkce_pair()
        raw_code = create_authorization_code(
            client=oauth_client,
            user=ceo_user,
            redirect_uri='http://localhost:3000/cb',
            scope='read_only',
            allowed_cafe_ids=[],
            code_challenge=challenge,
        )
        r1 = client.post(
            '/mcp/oauth/token',
            data={
                'grant_type': 'authorization_code',
                'client_id': oauth_client.client_id,
                'code': raw_code,
                'redirect_uri': 'http://localhost:3000/cb',
                'code_verifier': verifier,
            },
        ).json()
        r2 = client.post(
            '/mcp/oauth/token',
            data={
                'grant_type': 'refresh_token',
                'client_id': oauth_client.client_id,
                'refresh_token': r1['refresh_token'],
            },
        ).json()

        rev = client.post('/mcp/oauth/revoke', data={'token': r2['refresh_token']})
        assert rev.status_code == 200

        tokens = list(McpOAuthToken.objects.all())
        assert len(tokens) == 2
        assert all(t.revoked_at is not None for t in tokens)

        rf = RequestFactory()
        with pytest.raises(McpAuthError) as exc_info:
            authenticate_mcp_request(_make_mcp_request(rf, r2['access_token']))
        assert exc_info.value.status_code == 401

        # Unknown token still returns 200 per RFC 7009
        unknown_rev = client.post('/mcp/oauth/revoke', data={'token': 'unknown-token-123'})
        assert unknown_rev.status_code == 200

    def test_authorize_inactive_senior_user_returns_403_and_query_string_prevents_scope_tamper(
        self, client, ceo_user, oauth_client
    ):
        _, challenge = _make_pkce_pair()
        # Query string specifies mcp:read; POST hidden input tries to escalate to mcp:write
        client.force_login(ceo_user)
        tamper_resp = client.post(
            '/mcp/oauth/authorize?client_id='
            + oauth_client.client_id
            + '&redirect_uri=http://localhost:3000/cb&response_type=code'
            + '&scope=mcp:read&code_challenge='
            + challenge
            + '&code_challenge_method=S256',
            {
                'client_id': oauth_client.client_id,
                'redirect_uri': 'http://localhost:3000/cb',
                'response_type': 'code',
                'scope': 'mcp:write',
                'granted_scope': 'read_write',
                'code_challenge': challenge,
                'code_challenge_method': 'S256',
                'decision': 'approve',
            },
        )
        assert tamper_resp.status_code == 302
        assert McpOAuthCode.objects.get().scope == 'read_only'

        # Inactive senior user session is rejected to /login/ by Django auth backend,
        # and direct view invocation with an inactive user returns 403 via is_senior_mcp_user.
        ceo_user.is_active = False
        ceo_user.save(update_fields=['is_active'])
        inactive_resp = client.get(
            '/mcp/oauth/authorize',
            {
                'client_id': oauth_client.client_id,
                'redirect_uri': 'http://localhost:3000/cb',
                'response_type': 'code',
                'code_challenge': challenge,
                'code_challenge_method': 'S256',
            },
        )
        assert inactive_resp.status_code == 302
        assert '/login/' in inactive_resp['Location']

        from mcp_bridge.views import oauth_authorize

        rf = RequestFactory()
        req = rf.get(
            '/mcp/oauth/authorize',
            {
                'client_id': oauth_client.client_id,
                'redirect_uri': 'http://localhost:3000/cb',
                'response_type': 'code',
                'code_challenge': challenge,
                'code_challenge_method': 'S256',
            },
        )
        req.user = ceo_user
        with override_settings(MCP_ENABLED=True, MCP_OAUTH_ENABLED=True, DEBUG=True):
            assert oauth_authorize(req).status_code == 403

    def test_refresh_client_mismatch_and_deactivated_client_fail_400(
        self, client, ceo_user, oauth_client
    ):
        from mcp_bridge.oauth import create_authorization_code

        verifier, challenge = _make_pkce_pair()
        raw_code = create_authorization_code(
            client=oauth_client,
            user=ceo_user,
            redirect_uri='http://localhost:3000/cb',
            scope='read_only',
            allowed_cafe_ids=[],
            code_challenge=challenge,
        )
        tok_pair = client.post(
            '/mcp/oauth/token',
            data={
                'grant_type': 'authorization_code',
                'client_id': oauth_client.client_id,
                'code': raw_code,
                'redirect_uri': 'http://localhost:3000/cb',
                'code_verifier': verifier,
            },
        ).json()

        mismatch = client.post(
            '/mcp/oauth/token',
            data={
                'grant_type': 'refresh_token',
                'client_id': 'other_client',
                'refresh_token': tok_pair['refresh_token'],
            },
        )
        assert mismatch.status_code == 400
        assert mismatch.json()['error'] == 'invalid_grant'

        oauth_client.is_active = False
        oauth_client.save(update_fields=['is_active'])
        inactive = client.post(
            '/mcp/oauth/token',
            data={
                'grant_type': 'refresh_token',
                'client_id': oauth_client.client_id,
                'refresh_token': tok_pair['refresh_token'],
            },
        )
        assert inactive.status_code == 400
        assert inactive.json()['error'] == 'invalid_grant'
