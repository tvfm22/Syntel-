"""Unified MCP authentication, senior role gate, kill switch, and rate limiting."""
from __future__ import annotations

import hashlib
import ipaddress
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest
from django.utils import timezone

from mcp_bridge.models import McpApiKey, McpOAuthToken, McpSettings
from mcp_bridge.policy import is_senior_mcp_user, resolve_allowed_cafes
from purchases.models import User

_RATE_LIMIT_WINDOW_SECONDS = 60


@dataclass
class McpAuthContext:
    """Resolved authentication and authorization context for an MCP request."""

    user: User
    scope: str
    is_global: bool
    allowed_cafe_ids: list[int]
    api_key: McpApiKey | None
    oauth_token: McpOAuthToken | None
    ip_address: str


class McpAuthError(Exception):
    """Structured authentication/authorization error mapped to an HTTP response."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        include_www_authenticate: bool = False,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.include_www_authenticate = include_www_authenticate
        super().__init__(message)


def _normalize_ip(candidate: str | None) -> str | None:
    raw = (candidate or '').strip()
    if not raw:
        return None
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return None


def get_client_ip(request: HttpRequest) -> str:
    """Extract and validate client IP honoring X-Forwarded-For, then REMOTE_ADDR."""
    forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if forwarded_for:
        first_ip = _normalize_ip(forwarded_for.split(',')[0])
        if first_ip is not None:
            return first_ip
    remote_addr = _normalize_ip(request.META.get('REMOTE_ADDR'))
    return remote_addr or '127.0.0.1'


def build_public_base_url(request: HttpRequest) -> str:
    """Return the canonical public base URL without a trailing slash."""
    configured = (getattr(settings, 'MCP_PUBLIC_BASE_URL', '') or '').strip().rstrip('/')
    if configured:
        return configured
    return f'{request.scheme}://{request.get_host()}'.rstrip('/')


def _extract_bearer_token(request: HttpRequest) -> str:
    auth_header = (request.headers.get('Authorization') or '').strip()
    parts = auth_header.split()
    if len(parts) != 2 or parts[0].lower() != 'bearer' or not parts[1]:
        raise McpAuthError(
            401,
            'unauthorized',
            'احراز هویت الزامی است.',
            include_www_authenticate=True,
        )
    return parts[1]


def _authenticate_api_key(
    api_key: McpApiKey,
    now: datetime,
    ip_address: str,
) -> McpAuthContext:
    if not api_key.is_active or (api_key.expires_at is not None and api_key.expires_at <= now):
        raise McpAuthError(
            401,
            'invalid_token',
            'توکن نامعتبر یا منقضی شده است.',
            include_www_authenticate=True,
        )
    if not is_senior_mcp_user(api_key.user):
        raise McpAuthError(
            403,
            'forbidden_role',
            'دسترسی MCP فقط برای کاربران ارشد مجاز است.',
        )

    explicit_cafes = list(api_key.allowed_cafes.values_list('id', flat=True)) or None
    is_global, allowed_cafe_ids = resolve_allowed_cafes(api_key.user, explicit_cafes)

    api_key.last_used_at = now
    api_key.last_ip = ip_address
    api_key.save(update_fields=['last_used_at', 'last_ip'])

    return McpAuthContext(
        user=api_key.user,
        scope=api_key.scope,
        is_global=is_global,
        allowed_cafe_ids=allowed_cafe_ids,
        api_key=api_key,
        oauth_token=None,
        ip_address=ip_address,
    )


def _authenticate_oauth_token(
    token: McpOAuthToken,
    now: datetime,
    ip_address: str,
) -> McpAuthContext:
    if (
        not token.client.is_active
        or token.revoked_at is not None
        or token.rotated_at is not None
        or token.access_expires_at <= now
    ):
        raise McpAuthError(
            401,
            'invalid_token',
            'توکن نامعتبر یا منقضی شده است.',
            include_www_authenticate=True,
        )
    if not is_senior_mcp_user(token.user):
        raise McpAuthError(
            403,
            'forbidden_role',
            'دسترسی MCP فقط برای کاربران ارشد مجاز است.',
        )

    explicit_cafes = list(token.allowed_cafe_ids) if token.allowed_cafe_ids else None
    is_global, allowed_cafe_ids = resolve_allowed_cafes(token.user, explicit_cafes)

    return McpAuthContext(
        user=token.user,
        scope=token.scope,
        is_global=is_global,
        allowed_cafe_ids=allowed_cafe_ids,
        api_key=None,
        oauth_token=token,
        ip_address=ip_address,
    )


def authenticate_mcp_request(request: HttpRequest) -> McpAuthContext:
    """Validate environment flags, HTTPS, kill switch, Bearer token, and senior role."""
    if not getattr(settings, 'MCP_ENABLED', False):
        raise McpAuthError(404, 'mcp_disabled', 'سرویس MCP غیرفعال است.')

    if not settings.DEBUG and not request.is_secure():
        raise McpAuthError(403, 'https_required', 'اتصال امن HTTPS الزامی است.')

    if not McpSettings.get_solo().is_enabled:
        raise McpAuthError(
            503,
            'mcp_kill_switch',
            'سرویس MCP به‌صورت موقت توسط ادمین متوقف شده است.',
        )

    raw_token = _extract_bearer_token(request)
    digest = hashlib.sha256(raw_token.encode('utf-8')).hexdigest()
    now = timezone.now()
    ip_address = get_client_ip(request)

    api_key = (
        McpApiKey.objects.select_related('user')
        .prefetch_related('allowed_cafes')
        .filter(key_hash=digest)
        .first()
    )
    if api_key is not None:
        return _authenticate_api_key(api_key, now, ip_address)

    oauth_token = (
        McpOAuthToken.objects.select_related('user', 'client')
        .filter(access_token_hash=digest)
        .first()
    )
    if oauth_token is not None:
        return _authenticate_oauth_token(oauth_token, now, ip_address)

    raise McpAuthError(
        401,
        'invalid_token',
        'توکن نامعتبر یا منقضی شده است.',
        include_www_authenticate=True,
    )


def require_write_scope(ctx: McpAuthContext) -> None:
    """Enforce global read-only mode and token write scope before staging proposals."""
    if McpSettings.get_solo().read_only_mode:
        raise McpAuthError(403, 'read_only_mode', 'حالت فقط-خواندنی سراسری فعال است.')
    if ctx.scope != 'read_write':
        raise McpAuthError(403, 'insufficient_scope', 'توکن فاقد مجوز ثبت پیشنهاد تغییر است.')


def _increment_rate_counter(cache_key: str) -> int:
    if cache.add(cache_key, 1, timeout=_RATE_LIMIT_WINDOW_SECONDS):
        return 1
    try:
        return cache.incr(cache_key)
    except ValueError:
        cache.set(cache_key, 1, timeout=_RATE_LIMIT_WINDOW_SECONDS)
        return 1


def check_rate_limit(ctx: McpAuthContext, bucket: Literal['read', 'write']) -> None:
    """Enforce per-token 60-second rate limits via django.core.cache."""
    if bucket == 'read':
        limit = int(getattr(settings, 'MCP_RATE_LIMIT_READ_PER_MIN', 60))
    elif bucket == 'write':
        limit = int(getattr(settings, 'MCP_RATE_LIMIT_WRITE_PER_MIN', 15))
    else:
        raise ValueError(f'Invalid rate limit bucket: {bucket}')

    if ctx.api_key is not None:
        identity = f'key:{ctx.api_key.pk}'
    elif ctx.oauth_token is not None:
        identity = f'oauth:{ctx.oauth_token.pk}'
    else:
        identity = f'user:{ctx.user.pk}'

    cache_key = f'mcp_rl:{bucket}:{identity}'
    count = _increment_rate_counter(cache_key)
    if count > limit:
        raise McpAuthError(429, 'rate_limited', 'تعداد درخواست‌ها بیش از حد مجاز است.')
