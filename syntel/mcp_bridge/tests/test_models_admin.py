import hashlib
from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.test import RequestFactory

from purchases.middleware import CafeMiddleware

User = get_user_model()


class TestMcpBridgeConfiguration:
    def test_mcp_bridge_in_installed_apps(self):
        assert 'mcp_bridge' in settings.INSTALLED_APPS

    def test_mcp_default_settings(self):
        assert settings.MCP_ENABLED is False
        assert settings.MCP_OAUTH_ENABLED is False
        assert settings.MCP_MAX_BATCH_ROWS == 500
        assert settings.MCP_PENDING_TTL_SECONDS == 1800
        assert settings.MCP_SQL_MAX_ROWS == 200
        assert settings.MCP_SQL_TIMEOUT_SECONDS == 10
        assert settings.MCP_RATE_LIMIT_READ_PER_MIN == 60
        assert settings.MCP_RATE_LIMIT_WRITE_PER_MIN == 15
        assert isinstance(settings.MCP_PUBLIC_BASE_URL, str)
        assert isinstance(settings.MCP_OAUTH_ALLOWED_REDIRECT_HOSTS, list)
        assert 'mcp_bridge' in settings.LOGGING['loggers']

    def test_cafe_middleware_exempt_paths(self):
        assert '/mcp/' in CafeMiddleware.EXEMPT_PATHS
        assert '/.well-known/' in CafeMiddleware.EXEMPT_PATHS


@pytest.mark.django_db
class TestMcpBridgeModels:
    def test_mcp_settings_get_solo_returns_singleton_pk_1(self):
        from mcp_bridge.models import McpSettings

        solo = McpSettings.get_solo()
        assert solo.pk == 1
        assert solo.is_enabled is True
        assert solo.read_only_mode is False
        assert solo.updated_at is not None

        solo_again = McpSettings.get_solo()
        assert solo_again.pk == 1
        assert McpSettings.objects.count() == 1

    def test_mcp_api_key_generate_key(self):
        from mcp_bridge.models import McpApiKey

        raw, prefix, digest = McpApiKey.generate_key()
        assert raw.startswith('syntel_mcp_')
        assert prefix == raw[:16]
        assert len(prefix) <= 24
        assert digest == hashlib.sha256(raw.encode()).hexdigest()
        assert len(digest) == 64

    def test_mcp_models_creation_and_defaults(self):
        from datetime import timedelta
        from django.utils import timezone
        from purchases.models import Cafe
        from mcp_bridge.models import (
            McpApiKey,
            McpAuditLog,
            McpOAuthClient,
            McpOAuthCode,
            McpOAuthToken,
            McpPendingChange,
        )

        cafe = Cafe.objects.create(name='Test Cafe', code='test_cafe')
        user = User.objects.create_user(username='mcp_tester', password='secret', role='manager')
        raw, prefix, digest = McpApiKey.generate_key()
        api_key = McpApiKey.objects.create(
            name='Claude Key',
            key_prefix=prefix,
            key_hash=digest,
            user=user,
        )
        api_key.allowed_cafes.add(cafe)
        assert api_key.scope == 'read_only'
        assert api_key.is_active is True

        client = McpOAuthClient.objects.create(
            client_id='claude-web',
            client_name='Claude Web',
            redirect_uris=['https://claude.ai/api/mcp/auth_callback'],
            grant_types=['authorization_code', 'refresh_token'],
        )
        assert client.token_endpoint_auth_method == 'none'
        assert client.is_active is True

        now = timezone.now()
        code = McpOAuthCode.objects.create(
            code_hash='a' * 64,
            client=client,
            user=user,
            redirect_uri='https://claude.ai/api/mcp/auth_callback',
            scope='read_only',
            code_challenge='challenge123',
            expires_at=now + timedelta(minutes=5),
        )
        assert code.code_challenge_method == 'S256'
        assert code.allowed_cafe_ids == []

        token = McpOAuthToken.objects.create(
            access_token_hash='b' * 64,
            refresh_token_hash='c' * 64,
            client=client,
            user=user,
            scope='read_write',
            access_expires_at=now + timedelta(hours=1),
        )
        assert token.family_id is not None

        pending = McpPendingChange.objects.create(
            proposal_type='price_update',
            cafe=cafe,
            proposed_by=user,
            api_key=api_key,
            human_summary='Update espresso price',
            expected_state_hash='d' * 64,
            expires_at=now + timedelta(minutes=30),
        )
        assert pending.id is not None
        assert pending.status == 'pending_approval'
        assert pending.payload_json == {}
        assert pending.diff_json == []
        assert pending.warnings_json == []
        assert pending.execution_result_json == {}

        audit = McpAuditLog.objects.create(
            acting_user=user,
            api_key=api_key,
            cafe=cafe,
            pending_change=pending,
            tool_name='propose_price_update',
            status='ok',
            duration_ms=42,
        )
        assert audit.arguments_redacted == {}
        assert audit.diff_json == []


@pytest.mark.django_db
class TestMcpBridgeAdmin:
    def _make_admin_request(self, user):
        rf = RequestFactory()
        request = rf.post('/admin/mcp_bridge/mcpapikey/add/')
        request.user = user
        SessionMiddleware(lambda req: None).process_request(request)
        request.session.save()
        setattr(request, '_messages', FallbackStorage(request))
        return request

    def test_mcp_audit_log_admin_is_strictly_read_only(self):
        from mcp_bridge.admin import McpAuditLogAdmin
        from mcp_bridge.models import McpAuditLog

        user = User.objects.create_superuser(username='admin_ro', email='a@b.com', password='secret')
        request = self._make_admin_request(user)
        model_admin = McpAuditLogAdmin(McpAuditLog, admin.site)

        assert model_admin.has_add_permission(request) is False
        assert model_admin.has_change_permission(request) is False
        assert model_admin.has_delete_permission(request) is False

    def test_mcp_settings_admin_enforces_singleton(self):
        from mcp_bridge.admin import McpSettingsAdmin
        from mcp_bridge.models import McpSettings

        user = User.objects.create_superuser(username='admin_solo', email='s@b.com', password='secret')
        request = self._make_admin_request(user)
        model_admin = McpSettingsAdmin(McpSettings, admin.site)

        assert model_admin.has_add_permission(request) is True
        assert model_admin.has_delete_permission(request) is False

        McpSettings.get_solo()
        assert model_admin.has_add_permission(request) is False

    def test_mcp_api_key_admin_save_model_generates_key_and_warns(self):
        from mcp_bridge.admin import McpApiKeyAdmin
        from mcp_bridge.models import McpApiKey

        superuser = User.objects.create_superuser(username='admin_key', email='k@b.com', password='secret')
        owner = User.objects.create_user(username='key_owner', password='secret', role='manager')
        request = self._make_admin_request(superuser)
        model_admin = McpApiKeyAdmin(McpApiKey, admin.site)

        obj = McpApiKey(name='Admin Created Key', user=owner, scope='read_only')
        with patch('mcp_bridge.admin.messages.warning') as mock_warn:
            model_admin.save_model(request, obj, form=None, change=False)

        obj.refresh_from_db()
        assert obj.key_prefix.startswith('syntel_mcp_')
        assert len(obj.key_prefix) == 16
        assert len(obj.key_hash) == 64
        mock_warn.assert_called_once()
        warned_msg = mock_warn.call_args[0][1]
        assert obj.key_prefix in warned_msg

        # On edit (change=True), key_hash/prefix must not be regenerated
        old_prefix = obj.key_prefix
        old_hash = obj.key_hash
        obj.name = 'Renamed Key'
        with patch('mcp_bridge.admin.messages.warning') as mock_warn_edit:
            model_admin.save_model(request, obj, form=None, change=True)

        obj.refresh_from_db()
        assert obj.key_prefix == old_prefix
        assert obj.key_hash == old_hash
        mock_warn_edit.assert_not_called()
