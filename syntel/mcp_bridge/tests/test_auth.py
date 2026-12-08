import hashlib
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, override_settings
from django.utils import timezone

from mcp_bridge.auth import (
    McpAuthContext,
    McpAuthError,
    authenticate_mcp_request,
    build_public_base_url,
    check_rate_limit,
    get_client_ip,
    require_write_scope,
)
from mcp_bridge.models import McpApiKey, McpOAuthClient, McpOAuthToken, McpSettings
from purchases.models import Cafe

User = get_user_model()

LOCMEM_CACHE = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'mcp-auth-tests',
    }
}


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _make_request(
    rf: RequestFactory,
    *,
    auth_header: str | None = None,
    secure: bool = True,
    remote_addr: str = '10.0.0.5',
    forwarded_for: str | None = None,
    host: str = 'mcp.syntel.local',
):
    extra = {'REMOTE_ADDR': remote_addr, 'HTTP_HOST': host}
    if secure:
        extra['wsgi.url_scheme'] = 'https'
    if forwarded_for is not None:
        extra['HTTP_X_FORWARDED_FOR'] = forwarded_for
    if auth_header is not None:
        extra['HTTP_AUTHORIZATION'] = auth_header
    return rf.post('/mcp/', data='{}', content_type='application/json', **extra)


@pytest.fixture
def rf():
    return RequestFactory()


@pytest.fixture
def cafes(db):
    c1 = Cafe.objects.create(name='Cafe Alpha', code='alpha')
    c2 = Cafe.objects.create(name='Cafe Beta', code='beta')
    return c1, c2


@pytest.fixture
def senior_ceo(db):
    return User.objects.create_user(username='ceo_auth', password='pw', role='ceo', cafe=None)


@pytest.fixture
def cafe_manager(db, cafes):
    c1, _ = cafes
    return User.objects.create_user(username='mgr_auth', password='pw', role='manager', cafe=c1)


@pytest.fixture
def requester_user(db, cafes):
    c1, _ = cafes
    return User.objects.create_user(username='req_auth', password='pw', role='requester', cafe=c1)


@pytest.mark.django_db
class TestEnvironmentAndKillSwitch:
    @override_settings(MCP_ENABLED=False, DEBUG=True)
    def test_mcp_disabled_returns_404(self, rf, senior_ceo):
        raw, prefix, digest = McpApiKey.generate_key()
        McpApiKey.objects.create(name='k', key_prefix=prefix, key_hash=digest, user=senior_ceo)
        req = _make_request(rf, auth_header=f'Bearer {raw}')

        with pytest.raises(McpAuthError) as exc_info:
            authenticate_mcp_request(req)

        assert exc_info.value.status_code == 404
        assert exc_info.value.code == 'mcp_disabled'

    @override_settings(MCP_ENABLED=True, DEBUG=False)
    def test_https_enforced_when_not_debug(self, rf, senior_ceo):
        raw, prefix, digest = McpApiKey.generate_key()
        McpApiKey.objects.create(name='k', key_prefix=prefix, key_hash=digest, user=senior_ceo)

        http_req = _make_request(rf, auth_header=f'Bearer {raw}', secure=False)
        with pytest.raises(McpAuthError) as exc_info:
            authenticate_mcp_request(http_req)
        assert exc_info.value.status_code == 403
        assert exc_info.value.code == 'https_required'

        https_req = _make_request(rf, auth_header=f'Bearer {raw}', secure=True)
        ctx = authenticate_mcp_request(https_req)
        assert ctx.user == senior_ceo

    @override_settings(MCP_ENABLED=True, DEBUG=True)
    def test_kill_switch_disabled_returns_503(self, rf, senior_ceo):
        solo = McpSettings.get_solo()
        solo.is_enabled = False
        solo.save()

        raw, prefix, digest = McpApiKey.generate_key()
        McpApiKey.objects.create(name='k', key_prefix=prefix, key_hash=digest, user=senior_ceo)
        req = _make_request(rf, auth_header=f'Bearer {raw}')

        with pytest.raises(McpAuthError) as exc_info:
            authenticate_mcp_request(req)

        assert exc_info.value.status_code == 503
        assert exc_info.value.code == 'mcp_kill_switch'


@pytest.mark.django_db
class TestBearerAndApiKeyAuth:
    @pytest.fixture(autouse=True)
    def _enable_mcp(self, settings):
        settings.MCP_ENABLED = True
        settings.DEBUG = True

    @pytest.mark.parametrize(
        'header',
        [None, '', 'Basic dXNlcjpwYXNz', 'Bearer', 'Bearer   ', 'Bearer tok extra', 'Token abc'],
    )
    def test_missing_or_malformed_bearer_returns_401_with_www_authenticate(self, rf, header):
        req = _make_request(rf, auth_header=header)
        with pytest.raises(McpAuthError) as exc_info:
            authenticate_mcp_request(req)
        assert exc_info.value.status_code == 401
        assert exc_info.value.code == 'unauthorized'
        assert exc_info.value.include_www_authenticate is True

    def test_unknown_token_returns_401_with_www_authenticate(self, rf):
        req = _make_request(rf, auth_header='Bearer syntel_mcp_does_not_exist')
        with pytest.raises(McpAuthError) as exc_info:
            authenticate_mcp_request(req)
        assert exc_info.value.status_code == 401
        assert exc_info.value.code == 'invalid_token'
        assert exc_info.value.include_www_authenticate is True

    def test_valid_global_api_key_authenticates_and_updates_last_used(self, rf, senior_ceo):
        raw, prefix, digest = McpApiKey.generate_key()
        key = McpApiKey.objects.create(
            name='CEO Global Key',
            key_prefix=prefix,
            key_hash=digest,
            user=senior_ceo,
            scope='read_write',
        )
        req = _make_request(rf, auth_header=f'Bearer {raw}', forwarded_for='203.0.113.9, 10.0.0.1')

        ctx = authenticate_mcp_request(req)

        assert isinstance(ctx, McpAuthContext)
        assert ctx.user == senior_ceo
        assert ctx.scope == 'read_write'
        assert ctx.is_global is True
        assert ctx.allowed_cafe_ids == []
        assert ctx.api_key == key
        assert ctx.oauth_token is None
        assert ctx.ip_address == '203.0.113.9'

        key.refresh_from_db()
        assert key.last_used_at is not None
        assert key.last_ip == '203.0.113.9'

    def test_valid_cafe_scoped_api_key_respects_user_and_key_cafes(self, rf, cafes, senior_ceo, cafe_manager):
        c1, c2 = cafes
        raw_ceo, p1, d1 = McpApiKey.generate_key()
        key_ceo = McpApiKey.objects.create(name='CEO Scoped', key_prefix=p1, key_hash=d1, user=senior_ceo)
        key_ceo.allowed_cafes.add(c2)

        ctx_ceo = authenticate_mcp_request(_make_request(rf, auth_header=f'Bearer {raw_ceo}'))
        assert ctx_ceo.is_global is False
        assert ctx_ceo.allowed_cafe_ids == [c2.id]

        # Manager bound to c1: even if key lists c1 and c2, policy narrows to [c1.id]
        raw_mgr, p2, d2 = McpApiKey.generate_key()
        key_mgr = McpApiKey.objects.create(name='Mgr Key', key_prefix=p2, key_hash=d2, user=cafe_manager)
        key_mgr.allowed_cafes.add(c1, c2)

        ctx_mgr = authenticate_mcp_request(_make_request(rf, auth_header=f'Bearer {raw_mgr}'))
        assert ctx_mgr.is_global is False
        assert ctx_mgr.allowed_cafe_ids == [c1.id]

    def test_inactive_or_expired_api_key_returns_401(self, rf, senior_ceo):
        raw_inactive, p1, d1 = McpApiKey.generate_key()
        McpApiKey.objects.create(
            name='Inactive',
            key_prefix=p1,
            key_hash=d1,
            user=senior_ceo,
            is_active=False,
        )
        with pytest.raises(McpAuthError) as exc1:
            authenticate_mcp_request(_make_request(rf, auth_header=f'Bearer {raw_inactive}'))
        assert exc1.value.status_code == 401
        assert exc1.value.include_www_authenticate is True

        raw_expired, p2, d2 = McpApiKey.generate_key()
        McpApiKey.objects.create(
            name='Expired',
            key_prefix=p2,
            key_hash=d2,
            user=senior_ceo,
            expires_at=timezone.now() - timedelta(seconds=1),
        )
        with pytest.raises(McpAuthError) as exc2:
            authenticate_mcp_request(_make_request(rf, auth_header=f'Bearer {raw_expired}'))
        assert exc2.value.status_code == 401
        assert exc2.value.include_www_authenticate is True

    def test_non_senior_user_api_key_returns_403(self, rf, requester_user):
        raw, prefix, digest = McpApiKey.generate_key()
        McpApiKey.objects.create(name='Req Key', key_prefix=prefix, key_hash=digest, user=requester_user)

        with pytest.raises(McpAuthError) as exc_info:
            authenticate_mcp_request(_make_request(rf, auth_header=f'Bearer {raw}'))
        assert exc_info.value.status_code == 403
        assert exc_info.value.code == 'forbidden_role'


@pytest.mark.django_db
class TestOAuthTokenAuth:
    @pytest.fixture(autouse=True)
    def _enable_mcp(self, settings):
        settings.MCP_ENABLED = True
        settings.DEBUG = True

    def _create_oauth_token(
        self,
        *,
        user,
        raw_access='oauth_access_token_1',
        scope='read_write',
        allowed_cafe_ids=None,
        client_active=True,
        revoked_at=None,
        rotated_at=None,
        expires_delta=timedelta(hours=1),
    ):
        client = McpOAuthClient.objects.create(
            client_id=f'client-{raw_access[:8]}',
            client_name='Claude Desktop',
            redirect_uris=['http://localhost/callback'],
            grant_types=['authorization_code', 'refresh_token'],
            is_active=client_active,
        )
        return McpOAuthToken.objects.create(
            access_token_hash=_sha256(raw_access),
            refresh_token_hash=_sha256(f'refresh_{raw_access}'),
            client=client,
            user=user,
            scope=scope,
            allowed_cafe_ids=allowed_cafe_ids or [],
            access_expires_at=timezone.now() + expires_delta,
            revoked_at=revoked_at,
            rotated_at=rotated_at,
        )

    def test_valid_oauth_token_authenticates(self, rf, cafes, senior_ceo):
        c1, _ = cafes
        tok = self._create_oauth_token(
            user=senior_ceo,
            raw_access='oauth_valid_tok',
            scope='read_write',
            allowed_cafe_ids=[c1.id],
        )
        ctx = authenticate_mcp_request(_make_request(rf, auth_header='Bearer oauth_valid_tok'))

        assert ctx.user == senior_ceo
        assert ctx.scope == 'read_write'
        assert ctx.is_global is False
        assert ctx.allowed_cafe_ids == [c1.id]
        assert ctx.api_key is None
        assert ctx.oauth_token == tok

    def test_revoked_rotated_expired_and_inactive_client_oauth_tokens_return_401(self, rf, senior_ceo):
        now = timezone.now()
        self._create_oauth_token(user=senior_ceo, raw_access='tok_revoked', revoked_at=now)
        self._create_oauth_token(user=senior_ceo, raw_access='tok_rotated', rotated_at=now)
        self._create_oauth_token(
            user=senior_ceo,
            raw_access='tok_expired',
            expires_delta=timedelta(seconds=-10),
        )
        self._create_oauth_token(user=senior_ceo, raw_access='tok_inactive_client', client_active=False)

        for raw in ('tok_revoked', 'tok_rotated', 'tok_expired', 'tok_inactive_client'):
            with pytest.raises(McpAuthError) as exc_info:
                authenticate_mcp_request(_make_request(rf, auth_header=f'Bearer {raw}'))
            assert exc_info.value.status_code == 401
            assert exc_info.value.include_www_authenticate is True

    def test_non_senior_user_oauth_token_returns_403(self, rf, requester_user):
        self._create_oauth_token(user=requester_user, raw_access='tok_requester')
        with pytest.raises(McpAuthError) as exc_info:
            authenticate_mcp_request(_make_request(rf, auth_header='Bearer tok_requester'))
        assert exc_info.value.status_code == 403
        assert exc_info.value.code == 'forbidden_role'


@pytest.mark.django_db
class TestWriteScopeAndRateLimit:
    def test_require_write_scope_blocks_read_only_key_and_global_read_only_mode(self, senior_ceo):
        ro_ctx = McpAuthContext(
            user=senior_ceo,
            scope='read_only',
            is_global=True,
            allowed_cafe_ids=[],
            api_key=None,
            oauth_token=None,
            ip_address='127.0.0.1',
        )
        with pytest.raises(McpAuthError) as exc1:
            require_write_scope(ro_ctx)
        assert exc1.value.status_code == 403
        assert exc1.value.code == 'insufficient_scope'

        rw_ctx = McpAuthContext(
            user=senior_ceo,
            scope='read_write',
            is_global=True,
            allowed_cafe_ids=[],
            api_key=None,
            oauth_token=None,
            ip_address='127.0.0.1',
        )
        require_write_scope(rw_ctx)

        solo = McpSettings.get_solo()
        solo.read_only_mode = True
        solo.save()

        with pytest.raises(McpAuthError) as exc2:
            require_write_scope(rw_ctx)
        assert exc2.value.status_code == 403
        assert exc2.value.code == 'read_only_mode'

    @override_settings(
        CACHES=LOCMEM_CACHE,
        MCP_RATE_LIMIT_READ_PER_MIN=3,
        MCP_RATE_LIMIT_WRITE_PER_MIN=2,
    )
    def test_check_rate_limit_enforces_read_and_write_thresholds(self, senior_ceo):
        cache.clear()
        raw, prefix, digest = McpApiKey.generate_key()
        key = McpApiKey.objects.create(name='RL Key', key_prefix=prefix, key_hash=digest, user=senior_ceo)
        ctx = McpAuthContext(
            user=senior_ceo,
            scope='read_write',
            is_global=True,
            allowed_cafe_ids=[],
            api_key=key,
            oauth_token=None,
            ip_address='127.0.0.1',
        )

        # Read bucket: 3 allowed, 4th raises 429
        for _ in range(3):
            check_rate_limit(ctx, 'read')
        with pytest.raises(McpAuthError) as exc_read:
            check_rate_limit(ctx, 'read')
        assert exc_read.value.status_code == 429
        assert exc_read.value.code == 'rate_limited'

        # Write bucket is independent: 2 allowed, 3rd raises 429
        for _ in range(2):
            check_rate_limit(ctx, 'write')
        with pytest.raises(McpAuthError) as exc_write:
            check_rate_limit(ctx, 'write')
        assert exc_write.value.status_code == 429
        assert exc_write.value.code == 'rate_limited'

    @override_settings(
        CACHES=LOCMEM_CACHE,
        MCP_RATE_LIMIT_READ_PER_MIN=1,
        MCP_RATE_LIMIT_WRITE_PER_MIN=1,
    )
    def test_check_rate_limit_keys_oauth_and_user_and_rejects_bad_bucket(self, senior_ceo):
        cache.clear()
        client = McpOAuthClient.objects.create(
            client_id='rl-client',
            client_name='RL Client',
            redirect_uris=['http://localhost/cb'],
            grant_types=['authorization_code'],
        )
        tok = McpOAuthToken.objects.create(
            access_token_hash=_sha256('rl_oauth_tok'),
            client=client,
            user=senior_ceo,
            scope='read_only',
            access_expires_at=timezone.now() + timedelta(hours=1),
        )
        oauth_ctx = McpAuthContext(
            user=senior_ceo,
            scope='read_only',
            is_global=True,
            allowed_cafe_ids=[],
            api_key=None,
            oauth_token=tok,
            ip_address='127.0.0.1',
        )
        check_rate_limit(oauth_ctx, 'read')
        with pytest.raises(McpAuthError) as exc_oauth:
            check_rate_limit(oauth_ctx, 'read')
        assert exc_oauth.value.status_code == 429

        user_ctx = McpAuthContext(
            user=senior_ceo,
            scope='read_only',
            is_global=True,
            allowed_cafe_ids=[],
            api_key=None,
            oauth_token=None,
            ip_address='127.0.0.1',
        )
        check_rate_limit(user_ctx, 'read')
        with pytest.raises(McpAuthError) as exc_user:
            check_rate_limit(user_ctx, 'read')
        assert exc_user.value.status_code == 429

        with pytest.raises(ValueError):
            check_rate_limit(user_ctx, 'invalid')  # type: ignore[arg-type]


class TestRequestHelpers:
    def test_get_client_ip_priority_and_fallback(self, rf):
        req_xff = _make_request(rf, remote_addr='10.0.0.2', forwarded_for='198.51.100.42, 10.0.0.1')
        assert get_client_ip(req_xff) == '198.51.100.42'

        req_remote = _make_request(rf, remote_addr='10.0.0.7', forwarded_for=None)
        assert get_client_ip(req_remote) == '10.0.0.7'

        req_empty = rf.get('/mcp/')
        req_empty.META.pop('REMOTE_ADDR', None)
        assert get_client_ip(req_empty) == '127.0.0.1'

    def test_get_client_ip_rejects_malformed_and_supports_ipv6(self, rf):
        req_unknown = _make_request(rf, remote_addr='10.0.0.9', forwarded_for='unknown, 10.0.0.1')
        assert get_client_ip(req_unknown) == '10.0.0.9'

        req_port = _make_request(rf, remote_addr='not-an-ip', forwarded_for='1.2.3.4:8080')
        assert get_client_ip(req_port) == '127.0.0.1'

        req_ipv6 = _make_request(rf, remote_addr='10.0.0.2', forwarded_for='2001:0db8::1, 10.0.0.1')
        assert get_client_ip(req_ipv6) == '2001:db8::1'

    @override_settings(MCP_PUBLIC_BASE_URL='https://mcp.syntel.ir/')
    def test_build_public_base_url_prefers_setting_and_strips_slash(self, rf):
        req = _make_request(rf, host='internal:8000', secure=False)
        assert build_public_base_url(req) == 'https://mcp.syntel.ir'

    @override_settings(MCP_PUBLIC_BASE_URL='', ALLOWED_HOSTS=['example.com'])
    def test_build_public_base_url_falls_back_to_request_host(self, rf):
        req = _make_request(rf, host='example.com:8443', secure=True)
        assert build_public_base_url(req) == 'https://example.com:8443'
