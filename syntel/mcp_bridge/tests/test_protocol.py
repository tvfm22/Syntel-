import hashlib
import io
import json
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone

from mcp_bridge.models import (
    McpApiKey,
    McpAuditLog,
    McpOAuthClient,
    McpOAuthToken,
    McpSettings,
)
from mcp_bridge.protocol import (
    DEFAULT_PROTOCOL_VERSION,
    SERVER_INFO,
    SUPPORTED_PROTOCOL_VERSIONS,
    McpToolSpec,
    get_registered_tools,
    register_tool,
    unregister_tool,
)
from mcp_bridge.safety import ProposalConflictError
from mcp_bridge.sql_guard import SqlGuardError
from purchases.models import Cafe

User = get_user_model()

LOCMEM_CACHE = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'mcp-protocol-tests',
    }
}


@pytest.fixture
def cafe(db):
    return Cafe.objects.create(name='Cafe Protocol', code='proto')


@pytest.fixture
def senior_ceo(db):
    return User.objects.create_user(username='ceo_proto', password='pw', role='ceo', cafe=None)


@pytest.fixture
def requester_user(db, cafe):
    return User.objects.create_user(username='req_proto', password='pw', role='requester', cafe=cafe)


@pytest.fixture
def read_only_key(db, senior_ceo):
    raw, prefix, digest = McpApiKey.generate_key()
    key = McpApiKey.objects.create(
        name='Read Only Key',
        key_prefix=prefix,
        key_hash=digest,
        user=senior_ceo,
        scope='read_only',
    )
    return raw, key


@pytest.fixture
def read_write_key(db, senior_ceo):
    raw, prefix, digest = McpApiKey.generate_key()
    key = McpApiKey.objects.create(
        name='Read Write Key',
        key_prefix=prefix,
        key_hash=digest,
        user=senior_ceo,
        scope='read_write',
    )
    return raw, key


@pytest.fixture
def dummy_tools():
    registered_names = []

    def _read_handler(ctx, arguments, base_url):
        return {
            'echo': arguments.get('query', ''),
            'user': ctx.user.username,
            'base_url': base_url,
        }

    def _write_handler(ctx, arguments, base_url):
        return {'staged': True, 'item': arguments.get('item', 'none')}

    def _error_handler(ctx, arguments, base_url):
        kind = arguments.get('kind', 'value')
        if kind == 'value':
            raise ValueError('bad value provided')
        if kind == 'validation':
            raise ValidationError('invalid field')
        if kind == 'sql':
            raise SqlGuardError('blocked sql')
        if kind == 'conflict':
            raise ProposalConflictError('proposal conflict')
        if kind == 'permission':
            raise PermissionError('no cafe access')
        raise RuntimeError('SECRET_INTERNAL_TRACE_12345')

    specs = [
        McpToolSpec(
            name='_test_dummy_read',
            description='Dummy read tool',
            input_schema={
                'type': 'object',
                'properties': {'query': {'type': 'string'}},
            },
            handler=_read_handler,
            requires_write=False,
            annotations={'readOnlyHint': True},
        ),
        McpToolSpec(
            name='_test_dummy_write',
            description='Dummy write proposal tool',
            input_schema={
                'type': 'object',
                'properties': {'item': {'type': 'string'}},
            },
            handler=_write_handler,
            requires_write=True,
            annotations={'readOnlyHint': False, 'destructiveHint': False},
        ),
        McpToolSpec(
            name='_test_dummy_error',
            description='Dummy error tool',
            input_schema={
                'type': 'object',
                'properties': {'kind': {'type': 'string'}},
            },
            handler=_error_handler,
            requires_write=False,
            annotations={'readOnlyHint': True},
        ),
    ]

    try:
        for spec in specs:
            register_tool(spec)
            registered_names.append(spec.name)
        yield registered_names
    finally:
        for name in registered_names:
            unregister_tool(name)


def _post_mcp(client, payload, token=None, *, secure=True, extra_headers=None):
    headers = {'HTTP_HOST': 'mcp.syntel.local'}
    if token is not None:
        headers['HTTP_AUTHORIZATION'] = f'Bearer {token}'
    if secure:
        headers['wsgi.url_scheme'] = 'https'
    if extra_headers:
        headers.update(extra_headers)
    body = payload if isinstance(payload, str) else json.dumps(payload)
    return client.post('/mcp/', data=body, content_type='application/json', **headers)


@pytest.fixture(autouse=True)
def _mcp_test_settings(settings):
    settings.ALLOWED_HOSTS = ['testserver', 'localhost', '127.0.0.1', 'mcp.syntel.local']
    settings.MCP_ENABLED = True
    settings.MCP_PUBLIC_BASE_URL = 'https://mcp.syntel.local'
    settings.DEBUG = True
    settings.CACHES = LOCMEM_CACHE
    cache.clear()
    yield
    cache.clear()


@pytest.mark.django_db
class TestMcpEndpointAuthAndHttp:
    @override_settings(MCP_ENABLED=False)
    def test_mcp_disabled_returns_404(self, client, read_only_key):
        raw, _ = read_only_key
        resp = _post_mcp(
            client,
            {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'},
            token=raw,
        )
        assert resp.status_code == 404

    def test_unauthenticated_post_returns_401_with_www_authenticate(self, client):
        resp = _post_mcp(
            client,
            {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'},
            token=None,
        )
        assert resp.status_code == 401
        assert 'WWW-Authenticate' in resp
        assert resp['WWW-Authenticate'] == (
            'Bearer resource_metadata="https://mcp.syntel.local/.well-known/oauth-protected-resource"'
        )

    @override_settings(DEBUG=False)
    def test_plain_http_in_prod_returns_403(self, client, read_only_key):
        raw, _ = read_only_key
        resp = _post_mcp(
            client,
            {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'},
            token=raw,
            secure=False,
        )
        assert resp.status_code == 403

    def test_kill_switch_returns_503(self, client, read_only_key):
        solo = McpSettings.get_solo()
        solo.is_enabled = False
        solo.save()

        raw, _ = read_only_key
        resp = _post_mcp(
            client,
            {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'},
            token=raw,
        )
        assert resp.status_code == 503

    def test_authenticated_get_and_delete_return_405_with_allow_post(self, client, read_only_key):
        raw, _ = read_only_key
        headers = {
            'HTTP_HOST': 'mcp.syntel.local',
            'HTTP_AUTHORIZATION': f'Bearer {raw}',
            'wsgi.url_scheme': 'https',
        }
        get_resp = client.get('/mcp/', **headers)
        assert get_resp.status_code == 405
        assert get_resp['Allow'] == 'POST'

        del_resp = client.delete('/mcp/', **headers)
        assert del_resp.status_code == 405
        assert del_resp['Allow'] == 'POST'

    def test_invalid_json_returns_400_parse_error(self, client, read_only_key):
        raw, _ = read_only_key
        resp = _post_mcp(client, '{not-valid-json', token=raw)
        assert resp.status_code == 400
        data = resp.json()
        assert data['jsonrpc'] == '2.0'
        assert data['id'] is None
        assert data['error']['code'] == -32700

    def test_malformed_jsonrpc_and_batch_array_return_invalid_request(self, client, read_only_key):
        raw, _ = read_only_key
        resp1 = _post_mcp(client, {'id': 1, 'method': 'ping'}, token=raw)
        assert resp1.status_code == 200
        assert resp1.json()['error']['code'] == -32600

        resp2 = _post_mcp(
            client,
            [{'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}],
            token=raw,
        )
        assert resp2.status_code == 200
        assert resp2.json()['error']['code'] == -32600

    def test_unknown_method_returns_minus_32601(self, client, read_only_key):
        raw, _ = read_only_key
        resp = _post_mcp(
            client,
            {'jsonrpc': '2.0', 'id': 9, 'method': 'unknown/method'},
            token=raw,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data['id'] == 9
        assert data['error']['code'] == -32601


@pytest.mark.django_db
class TestMcpLifecycleAndTools:
    def test_initialize_negotiates_protocol_version(self, client, read_only_key):
        raw, _ = read_only_key
        resp = _post_mcp(
            client,
            {
                'jsonrpc': '2.0',
                'id': 1,
                'method': 'initialize',
                'params': {'protocolVersion': '2025-03-26'},
            },
            token=raw,
        )
        assert resp.status_code == 200
        assert resp['MCP-Protocol-Version'] == '2025-03-26'
        body = resp.json()
        assert body['id'] == 1
        result = body['result']
        assert result['protocolVersion'] == '2025-03-26'
        assert result['serverInfo'] == SERVER_INFO
        assert result['serverInfo']['name'] == 'syntel-mcp'
        assert result['capabilities'] == {'tools': {'listChanged': False}}
        assert 'pending change proposals' in result['instructions']

        # Unsupported client version falls back to DEFAULT_PROTOCOL_VERSION
        resp_fallback = _post_mcp(
            client,
            {
                'jsonrpc': '2.0',
                'id': 2,
                'method': 'initialize',
                'params': {'protocolVersion': '1999-01-01'},
            },
            token=raw,
        )
        assert resp_fallback.status_code == 200
        assert resp_fallback.json()['result']['protocolVersion'] == DEFAULT_PROTOCOL_VERSION
        assert resp_fallback['MCP-Protocol-Version'] == DEFAULT_PROTOCOL_VERSION
        assert DEFAULT_PROTOCOL_VERSION in SUPPORTED_PROTOCOL_VERSIONS

    def test_notifications_initialized_returns_202(self, client, read_only_key):
        raw, _ = read_only_key
        resp = _post_mcp(
            client,
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            token=raw,
        )
        assert resp.status_code == 202
        assert resp.content == b''

    def test_ping_returns_200_empty_object(self, client, read_only_key):
        raw, _ = read_only_key
        resp = _post_mcp(
            client,
            {'jsonrpc': '2.0', 'id': 42, 'method': 'ping'},
            token=raw,
        )
        assert resp.status_code == 200
        assert resp.json() == {'jsonrpc': '2.0', 'id': 42, 'result': {}}

    def test_tools_list_includes_registered_and_never_apply_change(
        self, client, read_only_key, dummy_tools
    ):
        raw, _ = read_only_key
        resp = _post_mcp(
            client,
            {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'},
            token=raw,
        )
        assert resp.status_code == 200
        tools = resp.json()['result']['tools']
        names = [t['name'] for t in tools]
        assert '_test_dummy_read' in names
        assert '_test_dummy_write' in names
        assert 'apply_change' not in names

        with pytest.raises(ValueError):
            register_tool(
                McpToolSpec(
                    name='apply_change',
                    description='Forbidden',
                    input_schema={'type': 'object'},
                    handler=lambda ctx, args, base: {},
                    requires_write=True,
                )
            )
        assert 'apply_change' not in get_registered_tools()

    def test_tools_call_read_tool_success_and_audit(
        self, client, read_only_key, senior_ceo, dummy_tools
    ):
        raw, key = read_only_key
        resp = _post_mcp(
            client,
            {
                'jsonrpc': '2.0',
                'id': 10,
                'method': 'tools/call',
                'params': {'name': '_test_dummy_read', 'arguments': {'query': 'hello'}},
            },
            token=raw,
        )
        assert resp.status_code == 200
        result = resp.json()['result']
        assert result['isError'] is False
        expected = {
            'echo': 'hello',
            'user': senior_ceo.username,
            'base_url': 'https://mcp.syntel.local',
        }
        assert result['structuredContent'] == expected
        assert json.loads(result['content'][0]['text']) == expected

        log = McpAuditLog.objects.get(tool_name='_test_dummy_read')
        assert log.status == 'ok'
        assert log.acting_user == senior_ceo
        assert log.api_key == key

    def test_tools_call_write_tool_denied_for_read_only_key(
        self, client, read_only_key, dummy_tools
    ):
        raw, _ = read_only_key
        resp = _post_mcp(
            client,
            {
                'jsonrpc': '2.0',
                'id': 11,
                'method': 'tools/call',
                'params': {'name': '_test_dummy_write', 'arguments': {'item': 'coffee'}},
            },
            token=raw,
        )
        assert resp.status_code == 200
        result = resp.json()['result']
        assert result['isError'] is True
        assert result['content'][0]['type'] == 'text'

        log = McpAuditLog.objects.get(tool_name='_test_dummy_write')
        assert log.status == 'denied'
        assert log.error_message

    def test_tools_call_write_tool_succeeds_for_read_write_key(
        self, client, read_write_key, dummy_tools
    ):
        raw, _ = read_write_key
        resp = _post_mcp(
            client,
            {
                'jsonrpc': '2.0',
                'id': 12,
                'method': 'tools/call',
                'params': {'name': '_test_dummy_write', 'arguments': {'item': 'beans'}},
            },
            token=raw,
        )
        assert resp.status_code == 200
        result = resp.json()['result']
        assert result['isError'] is False
        assert result['structuredContent'] == {'staged': True, 'item': 'beans'}

        log = McpAuditLog.objects.get(tool_name='_test_dummy_write')
        assert log.status == 'ok'

    def test_tools_call_unknown_tool_returns_minus_32602(self, client, read_only_key):
        raw, _ = read_only_key
        resp = _post_mcp(
            client,
            {
                'jsonrpc': '2.0',
                'id': 13,
                'method': 'tools/call',
                'params': {'name': 'nonexistent_tool', 'arguments': {}},
            },
            token=raw,
        )
        assert resp.status_code == 200
        assert resp.json()['error']['code'] == -32602

    @override_settings(MCP_RATE_LIMIT_READ_PER_MIN=1)
    def test_tools_call_rate_limit_returns_429_and_audits_denied(
        self, client, read_only_key, dummy_tools
    ):
        raw, _ = read_only_key
        payload = {
            'jsonrpc': '2.0',
            'id': 14,
            'method': 'tools/call',
            'params': {'name': '_test_dummy_read', 'arguments': {}},
        }
        first = _post_mcp(client, payload, token=raw)
        assert first.status_code == 200

        second = _post_mcp(client, payload, token=raw)
        assert second.status_code == 429
        denied = McpAuditLog.objects.filter(tool_name='_test_dummy_read', status='denied')
        assert denied.count() == 1

    @pytest.mark.parametrize(
        'kind,expected_status,expected_substring',
        [
            ('value', 'error', 'bad value provided'),
            ('validation', 'error', 'invalid field'),
            ('sql', 'error', 'blocked sql'),
            ('conflict', 'error', 'proposal conflict'),
            ('permission', 'denied', 'no cafe access'),
        ],
    )
    def test_tools_call_known_exceptions_audited_and_returned_as_tool_error(
        self, client, read_only_key, dummy_tools, kind, expected_status, expected_substring
    ):
        raw, _ = read_only_key
        resp = _post_mcp(
            client,
            {
                'jsonrpc': '2.0',
                'id': 15,
                'method': 'tools/call',
                'params': {'name': '_test_dummy_error', 'arguments': {'kind': kind}},
            },
            token=raw,
        )
        assert resp.status_code == 200
        result = resp.json()['result']
        assert result['isError'] is True
        assert expected_substring in result['content'][0]['text']

        log = McpAuditLog.objects.filter(tool_name='_test_dummy_error').order_by('-id').first()
        assert log.status == expected_status

    def test_tools_call_unexpected_exception_does_not_leak_internal_error(
        self, client, read_only_key, dummy_tools
    ):
        raw, _ = read_only_key
        resp = _post_mcp(
            client,
            {
                'jsonrpc': '2.0',
                'id': 16,
                'method': 'tools/call',
                'params': {'name': '_test_dummy_error', 'arguments': {'kind': 'boom'}},
            },
            token=raw,
        )
        assert resp.status_code == 200
        result = resp.json()['result']
        assert result['isError'] is True
        assert 'SECRET_INTERNAL_TRACE_12345' not in result['content'][0]['text']
        log = McpAuditLog.objects.filter(tool_name='_test_dummy_error').order_by('-id').first()
        assert log.status == 'error'

    def test_oauth_access_token_works_seamlessly_against_mcp_endpoint(
        self, client, senior_ceo, dummy_tools
    ):
        oauth_client = McpOAuthClient.objects.create(
            client_id='mcp_cli_proto',
            client_name='Gemini Enterprise',
            redirect_uris=['https://gemini.google.com/callback'],
            grant_types=['authorization_code', 'refresh_token'],
            token_endpoint_auth_method='none',
        )
        raw_access = 'mcp_at_test_protocol_access_token'
        access_hash = hashlib.sha256(raw_access.encode('utf-8')).hexdigest()
        refresh_hash = hashlib.sha256(b'mcp_rt_test_protocol_refresh_token').hexdigest()
        now = timezone.now()
        McpOAuthToken.objects.create(
            client=oauth_client,
            user=senior_ceo,
            scope='read_only',
            allowed_cafe_ids=[],
            access_token_hash=access_hash,
            refresh_token_hash=refresh_hash,
            access_expires_at=now + timedelta(hours=1),
            refresh_expires_at=now + timedelta(days=30),
        )

        resp = _post_mcp(
            client,
            {
                'jsonrpc': '2.0',
                'id': 20,
                'method': 'tools/call',
                'params': {'name': '_test_dummy_read', 'arguments': {'query': 'oauth'}},
            },
            token=raw_access,
        )
        assert resp.status_code == 200
        result = resp.json()['result']
        assert result['isError'] is False
        assert result['structuredContent']['echo'] == 'oauth'
        assert result['structuredContent']['user'] == senior_ceo.username


@pytest.mark.django_db
class TestRunMcpStdioCommand:
    def test_rejects_non_senior_user(self, requester_user):
        with pytest.raises(CommandError):
            call_command('run_mcp_stdio', username=requester_user.username)

    def test_processes_jsonrpc_over_stdin_stdout(self, senior_ceo, monkeypatch):
        lines = [
            json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}}),
            json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}),
            json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'ping'}),
            '{bad json',
        ]
        fake_in = io.StringIO('\n'.join(lines) + '\n')
        fake_out = io.StringIO()
        monkeypatch.setattr('sys.stdin', fake_in)
        monkeypatch.setattr('sys.stdout', fake_out)

        call_command('run_mcp_stdio', username=senior_ceo.username, scope='read_only')

        out_lines = [line for line in fake_out.getvalue().splitlines() if line.strip()]
        assert len(out_lines) == 3  # initialize, ping, parse error (notification has no response)
        init_resp = json.loads(out_lines[0])
        ping_resp = json.loads(out_lines[1])
        err_resp = json.loads(out_lines[2])

        assert init_resp['id'] == 1
        assert init_resp['result']['serverInfo']['name'] == 'syntel-mcp'
        assert ping_resp == {'jsonrpc': '2.0', 'id': 2, 'result': {}}
        assert err_resp['error']['code'] == -32700
