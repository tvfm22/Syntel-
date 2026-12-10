"""Tests for the native MCP Management Panel inside Syntel's Admin/Manager Dashboard UI."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from mcp_bridge.models import (
    McpApiKey,
    McpAuditLog,
    McpOAuthClient,
    McpOAuthToken,
    McpPendingChange,
    McpSettings,
)
from purchases.models import Cafe, Category, Product, Unit

User = get_user_model()

LOCMEM_CACHE = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'mcp-dashboard-ui-tests',
    }
}


def _mcp_rpc(client: Client, token: str, method: str, params: dict | None = None, req_id: int = 1):
    body: dict = {'jsonrpc': '2.0', 'id': req_id, 'method': method}
    if params is not None:
        body['params'] = params
    return client.post(
        '/mcp/',
        data=json.dumps(body),
        content_type='application/json',
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )


@pytest.fixture(autouse=True)
def _setup_mcp(db, settings):
    settings.MCP_ENABLED = True
    settings.MCP_OAUTH_ENABLED = True
    settings.CACHES = LOCMEM_CACHE
    settings.DEBUG = True
    cache.clear()
    settings_obj = McpSettings.get_solo()
    settings_obj.is_enabled = True
    settings_obj.read_only_mode = False
    settings_obj.save()
    yield
    cache.clear()


@pytest.fixture
def cafe_a(db):
    return Cafe.objects.create(name='کافه آلفا', code='alpha')


@pytest.fixture
def cafe_b(db):
    return Cafe.objects.create(name='کافه بتا', code='beta')


@pytest.fixture
def admin_user(db):
    return User.objects.create_user(
        username='admin_mcp_ui',
        password='StrongPassword123!',
        role='admin',
        cafe=None,
    )


@pytest.fixture
def ceo_user(db):
    return User.objects.create_user(
        username='ceo_mcp_ui',
        password='StrongPassword123!',
        role='ceo',
        cafe=None,
    )


@pytest.fixture
def manager_b(db, cafe_b):
    return User.objects.create_user(
        username='mgr_beta_ui',
        password='StrongPassword123!',
        role='manager',
        cafe=cafe_b,
    )


@pytest.fixture
def requester_a(db, cafe_a):
    return User.objects.create_user(
        username='req_alpha_ui',
        password='StrongPassword123!',
        role='requester',
        cafe=cafe_a,
    )


@pytest.fixture
def warehouse_a(db, cafe_a):
    return User.objects.create_user(
        username='wh_alpha_ui',
        password='StrongPassword123!',
        role='warehouse',
        cafe=cafe_a,
    )


@pytest.fixture
def oauth_client(db):
    return McpOAuthClient.objects.create(
        client_id='test-claude-client',
        client_name='Claude Desktop',
        redirect_uris=['https://claude.ai/api/mcp/auth_callback'],
        grant_types=['authorization_code', 'refresh_token'],
        is_active=True,
    )


@pytest.fixture
def product_a(db, cafe_a):
    unit = Unit.objects.create(cafe=cafe_a, name='کیلوگرم')
    category = Category.objects.create(cafe=cafe_a, name='قهوه')
    return Product.objects.create(
        cafe=cafe_a,
        name='دانه اسپرسو',
        unit=unit,
        category=category,
        base_unit_price=Decimal('500000'),
        smallest_unit='گرم',
    )


@pytest.mark.django_db
class TestMcpDashboardAccessAndSidebar:
    @pytest.mark.parametrize('user_fixture', ['requester_a', 'warehouse_a'])
    def test_non_senior_users_receive_403_on_dashboard_and_all_posts(
        self,
        request,
        user_fixture,
        admin_user,
        oauth_client,
        cafe_a,
    ):
        user = request.getfixturevalue(user_fixture)
        raw, prefix, key_hash = McpApiKey.generate_key()
        key = McpApiKey.objects.create(
            name='Admin Key',
            key_prefix=prefix,
            key_hash=key_hash,
            user=admin_user,
            scope='read_only',
            is_active=True,
        )
        tok = McpOAuthToken.objects.create(
            client=oauth_client,
            user=admin_user,
            access_token_hash=hashlib.sha256(b'tok-non-senior').hexdigest(),
            scope='read_only',
            access_expires_at=timezone.now() + timedelta(hours=1),
        )

        client = Client()
        client.force_login(user)

        assert client.get('/mcp/dashboard/').status_code == 403
        assert client.post('/mcp/dashboard/settings/', {'is_enabled': 'on'}).status_code == 403
        assert client.post('/mcp/dashboard/keys/create/', {'name': 'X', 'scope': 'read_only'}).status_code == 403
        assert client.post(f'/mcp/dashboard/keys/{key.id}/toggle/').status_code == 403
        assert client.post(f'/mcp/dashboard/oauth/{tok.id}/revoke/').status_code == 403

    @pytest.mark.parametrize('user_fixture', ['admin_user', 'ceo_user'])
    def test_admin_and_ceo_see_sidebar_links_and_open_dashboard_200(
        self,
        request,
        user_fixture,
        cafe_a,
    ):
        user = request.getfixturevalue(user_fixture)
        client = Client()
        client.force_login(user)

        resp = client.get('/mcp/dashboard/')
        assert resp.status_code == 200
        html = resp.content.decode('utf-8')
        assert 'اتصال هوشمند (MCP)' in html
        assert 'تایید تغییرات MCP' in html
        assert '/mcp/dashboard/' in html
        assert '/mcp/approvals/' in html
        assert '/mcp/' in html


@pytest.mark.django_db
class TestMcpDashboardApiKeys:
    def test_create_key_shows_raw_token_once_and_authenticates_mcp_then_toggle_revokes(
        self,
        admin_user,
        cafe_a,
    ):
        client = Client()
        client.force_login(admin_user)

        create_resp = client.post(
            '/mcp/dashboard/keys/create/',
            {
                'name': 'کلید تست داشبورد',
                'scope': 'read_write',
                'expires_days': '30',
            },
        )
        assert create_resp.status_code == 302
        assert create_resp['Location'] == '/mcp/dashboard/'

        key = McpApiKey.objects.get(name='کلید تست داشبورد')
        assert key.user_id == admin_user.id
        assert key.scope == 'read_write'
        assert key.expires_at is not None

        # First GET shows the raw token once
        first_get = client.get('/mcp/dashboard/')
        assert first_get.status_code == 200
        new_raw_key = first_get.context['new_raw_key']
        assert new_raw_key is not None
        raw_token = new_raw_key['raw_token']
        assert raw_token.startswith('syntel_mcp_')
        assert raw_token in first_get.content.decode('utf-8')

        # Second GET no longer shows the raw token
        second_get = client.get('/mcp/dashboard/')
        assert second_get.status_code == 200
        assert second_get.context['new_raw_key'] is None
        assert raw_token not in second_get.content.decode('utf-8')

        # Raw token authenticates POST /mcp/ ping -> 200
        api_client = Client()
        ping_ok = _mcp_rpc(api_client, raw_token, 'ping')
        assert ping_ok.status_code == 200
        assert ping_ok.json()['result'] == {}

        # Toggle key -> revokes it -> POST /mcp/ returns 401
        toggle_resp = client.post(f'/mcp/dashboard/keys/{key.id}/toggle/')
        assert toggle_resp.status_code == 302
        key.refresh_from_db()
        assert key.is_active is False

        ping_revoked = _mcp_rpc(api_client, raw_token, 'ping')
        assert ping_revoked.status_code == 401


@pytest.mark.django_db
class TestMcpDashboardGlobalSettingsAndKillSwitch:
    def test_global_admin_toggle_kill_switch_and_read_only_mode(
        self,
        admin_user,
        cafe_a,
        product_a,
    ):
        raw, prefix, key_hash = McpApiKey.generate_key()
        McpApiKey.objects.create(
            name='RW Key',
            key_prefix=prefix,
            key_hash=key_hash,
            user=admin_user,
            scope='read_write',
            is_active=True,
        )

        client = Client()
        client.force_login(admin_user)
        api_client = Client()

        # Disable MCP via Kill Switch (checkbox unchecked)
        resp_kill = client.post('/mcp/dashboard/settings/', {})
        assert resp_kill.status_code == 302
        settings_obj = McpSettings.get_solo()
        assert settings_obj.is_enabled is False
        assert settings_obj.read_only_mode is False

        # Immediately returns 503 on /mcp/
        rpc_503 = _mcp_rpc(api_client, raw, 'ping')
        assert rpc_503.status_code == 503

        # Re-enable MCP with read_only_mode=True
        resp_ro = client.post(
            '/mcp/dashboard/settings/',
            {'is_enabled': 'on', 'read_only_mode': 'on'},
        )
        assert resp_ro.status_code == 302
        settings_obj = McpSettings.get_solo()
        assert settings_obj.is_enabled is True
        assert settings_obj.read_only_mode is True

        # Ping succeeds, but write tool is blocked
        assert _mcp_rpc(api_client, raw, 'ping').status_code == 200
        write_resp = _mcp_rpc(
            api_client,
            raw,
            'tools/call',
            {
                'name': 'propose_product_changes',
                'arguments': {
                    'cafe_code': cafe_a.code,
                    'reason': 'تست حالت فقط خواندنی',
                    'operations': [
                        {'op': 'update', 'id': product_a.id, 'data': {'base_unit_price': '550000'}}
                    ],
                },
            },
        )
        assert write_resp.status_code == 200
        rpc_data = write_resp.json()
        assert rpc_data['result'].get('isError') is True


@pytest.mark.django_db
class TestMcpDashboardRestrictedManagerIsolation:
    def test_restricted_manager_cannot_toggle_global_settings_other_keys_or_expand_cafes(
        self,
        admin_user,
        manager_b,
        cafe_a,
        cafe_b,
    ):
        _, prefix, key_hash = McpApiKey.generate_key()
        admin_key = McpApiKey.objects.create(
            name='Admin Secret Key',
            key_prefix=prefix,
            key_hash=key_hash,
            user=admin_user,
            scope='read_write',
            is_active=True,
        )

        client = Client()
        client.force_login(manager_b)

        # Can open dashboard (200)
        dash_resp = client.get('/mcp/dashboard/')
        assert dash_resp.status_code == 200
        assert dash_resp.context['is_global'] is False

        # 403 on global settings toggle
        assert client.post('/mcp/dashboard/settings/', {'is_enabled': 'on'}).status_code == 403

        # 403 on toggling another user's key
        assert client.post(f'/mcp/dashboard/keys/{admin_key.id}/toggle/').status_code == 403
        admin_key.refresh_from_db()
        assert admin_key.is_active is True

        # Cannot expand allowed_cafes beyond their own cafe (cafe_b)
        create_resp = client.post(
            '/mcp/dashboard/keys/create/',
            {
                'name': 'Manager Clamped Key',
                'scope': 'read_only',
                'cafe_ids': [str(cafe_a.id), str(cafe_b.id)],
            },
        )
        assert create_resp.status_code == 302
        mgr_key = McpApiKey.objects.get(name='Manager Clamped Key')
        assert list(mgr_key.allowed_cafes.values_list('id', flat=True)) == [cafe_b.id]

        # Even attempting ONLY cafe_a never grants cafe_a
        create_resp_2 = client.post(
            '/mcp/dashboard/keys/create/',
            {
                'name': 'Manager Other Cafe Attempt',
                'scope': 'read_only',
                'cafe_ids': [str(cafe_a.id)],
            },
        )
        assert create_resp_2.status_code == 302
        mgr_key_2 = McpApiKey.objects.get(name='Manager Other Cafe Attempt')
        assert cafe_a.id not in list(mgr_key_2.allowed_cafes.values_list('id', flat=True))


@pytest.mark.django_db
class TestMcpDashboardOAuthRevokeAndCsrf:
    def test_revoking_oauth_token_revokes_entire_family(
        self,
        admin_user,
        manager_b,
        oauth_client,
        cafe_a,
    ):
        family_id = uuid.uuid4()
        tok1 = McpOAuthToken.objects.create(
            family_id=family_id,
            client=oauth_client,
            user=admin_user,
            access_token_hash=hashlib.sha256(b'access-1').hexdigest(),
            refresh_token_hash=hashlib.sha256(b'refresh-1').hexdigest(),
            scope='read_write',
            access_expires_at=timezone.now() + timedelta(hours=1),
            rotated_at=timezone.now() - timedelta(minutes=5),
        )
        tok2 = McpOAuthToken.objects.create(
            family_id=family_id,
            client=oauth_client,
            user=admin_user,
            access_token_hash=hashlib.sha256(b'access-2').hexdigest(),
            refresh_token_hash=hashlib.sha256(b'refresh-2').hexdigest(),
            scope='read_write',
            access_expires_at=timezone.now() + timedelta(hours=1),
        )
        other_family_tok = McpOAuthToken.objects.create(
            client=oauth_client,
            user=admin_user,
            access_token_hash=hashlib.sha256(b'access-other').hexdigest(),
            scope='read_only',
            access_expires_at=timezone.now() + timedelta(hours=1),
        )

        # Restricted manager cannot revoke admin's token
        mgr_client = Client()
        mgr_client.force_login(manager_b)
        assert mgr_client.post(f'/mcp/dashboard/oauth/{tok2.id}/revoke/').status_code == 403

        # Admin revokes tok2 -> revokes entire family (tok1 and tok2), not other_family_tok
        admin_client = Client()
        admin_client.force_login(admin_user)
        resp = admin_client.post(f'/mcp/dashboard/oauth/{tok2.id}/revoke/')
        assert resp.status_code == 302

        tok1.refresh_from_db()
        tok2.refresh_from_db()
        other_family_tok.refresh_from_db()
        assert tok1.revoked_at is not None
        assert tok2.revoked_at is not None
        assert other_family_tok.revoked_at is None

    def test_csrf_enforced_on_all_dashboard_post_endpoints(
        self,
        admin_user,
        oauth_client,
        cafe_a,
    ):
        _, prefix, key_hash = McpApiKey.generate_key()
        key = McpApiKey.objects.create(
            name='CSRF Key',
            key_prefix=prefix,
            key_hash=key_hash,
            user=admin_user,
            scope='read_only',
            is_active=True,
        )
        tok = McpOAuthToken.objects.create(
            client=oauth_client,
            user=admin_user,
            access_token_hash=hashlib.sha256(b'csrf-tok').hexdigest(),
            scope='read_only',
            access_expires_at=timezone.now() + timedelta(hours=1),
        )

        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(admin_user)

        assert csrf_client.post('/mcp/dashboard/settings/', {'is_enabled': 'on'}).status_code == 403
        assert csrf_client.post('/mcp/dashboard/keys/create/', {'name': 'X', 'scope': 'read_only'}).status_code == 403
        assert csrf_client.post(f'/mcp/dashboard/keys/{key.id}/toggle/').status_code == 403
        assert csrf_client.post(f'/mcp/dashboard/oauth/{tok.id}/revoke/').status_code == 403
