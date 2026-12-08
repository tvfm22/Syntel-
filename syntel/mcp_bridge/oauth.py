"""OAuth 2.1 + PKCE (S256) + Dynamic Client Registration (RFC 7591) for MCP Bridge."""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import uuid
from datetime import datetime, timedelta
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from mcp_bridge.models import McpOAuthClient, McpOAuthCode, McpOAuthToken
from mcp_bridge.policy import is_senior_mcp_user
from purchases.models import User

_CODE_TTL_SECONDS = 60
_ACCESS_TOKEN_TTL_SECONDS = 3600
_REFRESH_TOKEN_TTL_DAYS = 30
_DCR_RATE_LIMIT_PER_HOUR = 10
_DCR_RATE_LIMIT_WINDOW_SECONDS = 3600
_LOOPBACK_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})
_SUPPORTED_GRANT_TYPES = ('authorization_code', 'refresh_token')
_PKCE_VERIFIER_RE = re.compile(r'^[A-Za-z0-9\-._~]{43,128}$')


class OAuthError(Exception):
    """Structured OAuth 2.1 error mapped to an RFC-compliant JSON/HTTP error."""

    def __init__(self, error: str, description: str = '', status_code: int = 400) -> None:
        self.error = error
        self.description = description
        self.status_code = status_code
        super().__init__(description or error)


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def build_protected_resource_metadata(base_url: str) -> dict:
    """Return RFC 9728 OAuth 2.0 Protected Resource Metadata."""
    base = base_url.rstrip('/')
    return {
        'resource': f'{base}/mcp/',
        'authorization_servers': [base],
        'scopes_supported': ['mcp:read', 'mcp:write'],
        'bearer_methods_supported': ['header'],
    }


def build_authorization_server_metadata(base_url: str) -> dict:
    """Return RFC 8414 OAuth 2.0 Authorization Server Metadata."""
    base = base_url.rstrip('/')
    return {
        'issuer': base,
        'authorization_endpoint': f'{base}/mcp/oauth/authorize',
        'token_endpoint': f'{base}/mcp/oauth/token',
        'registration_endpoint': f'{base}/mcp/oauth/register',
        'revocation_endpoint': f'{base}/mcp/oauth/revoke',
        'response_types_supported': ['code'],
        'grant_types_supported': ['authorization_code', 'refresh_token'],
        'code_challenge_methods_supported': ['S256'],
        'token_endpoint_auth_methods_supported': ['none'],
        'scopes_supported': ['mcp:read', 'mcp:write'],
    }


def _host_matches_allowlist(hostname: str, allowed_hosts: list[str]) -> bool:
    if hostname in _LOOPBACK_HOSTS:
        return True
    for raw_entry in allowed_hosts:
        entry = raw_entry.strip().lower()
        if not entry:
            continue
        if entry.startswith('.'):
            if hostname.endswith(entry) or hostname == entry[1:]:
                return True
        elif hostname == entry:
            return True
    return False


def validate_redirect_uri(uri: str) -> str:
    """Validate an OAuth 2.1 redirect URI (HTTPS or loopback HTTP, no fragments)."""
    if not isinstance(uri, str):
        raise OAuthError('invalid_redirect_uri', 'Redirect URI must be a string.')

    cleaned = uri.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned) or '\\' in cleaned or len(cleaned) > 500:
        raise OAuthError('invalid_redirect_uri', 'Redirect URI is empty or malformed.')

    if '#' in cleaned:
        raise OAuthError('invalid_redirect_uri', 'Redirect URI must not contain a fragment.')

    try:
        parsed = urlparse(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise OAuthError('invalid_redirect_uri', 'Redirect URI is malformed.') from exc

    if port is not None and not (1 <= port <= 65535):
        raise OAuthError('invalid_redirect_uri', 'Redirect URI port is out of range.')

    if parsed.fragment or parsed.username is not None or parsed.password is not None:
        raise OAuthError('invalid_redirect_uri', 'Redirect URI contains disallowed components.')

    scheme = (parsed.scheme or '').lower()
    hostname = (parsed.hostname or '').lower()
    if not parsed.netloc or not hostname:
        raise OAuthError('invalid_redirect_uri', 'Redirect URI must include a valid host.')

    if scheme == 'http':
        if hostname not in _LOOPBACK_HOSTS:
            raise OAuthError(
                'invalid_redirect_uri',
                'HTTP redirect URIs are only permitted for loopback hosts.',
            )
    elif scheme != 'https':
        raise OAuthError(
            'invalid_redirect_uri',
            'Redirect URI scheme must be https or loopback http.',
        )

    raw_allowed = getattr(settings, 'MCP_OAUTH_ALLOWED_REDIRECT_HOSTS', None) or []
    allowed_hosts = [h.strip() for h in raw_allowed if isinstance(h, str) and h.strip()]
    if allowed_hosts and not _host_matches_allowlist(hostname, allowed_hosts):
        raise OAuthError(
            'invalid_redirect_uri',
            'Redirect URI host is not in MCP_OAUTH_ALLOWED_REDIRECT_HOSTS.',
        )

    return cleaned


def _check_dcr_rate_limit(client_ip: str) -> None:
    cache_key = f'mcp_oauth_dcr_rl:{client_ip or "127.0.0.1"}'
    if cache.add(cache_key, 1, timeout=_DCR_RATE_LIMIT_WINDOW_SECONDS):
        count = 1
    else:
        try:
            count = cache.incr(cache_key)
        except ValueError:
            cache.set(cache_key, 1, timeout=_DCR_RATE_LIMIT_WINDOW_SECONDS)
            count = 1

    if count > _DCR_RATE_LIMIT_PER_HOUR:
        raise OAuthError(
            'too_many_requests',
            'تعداد درخواست‌های ثبت کلاینت بیش از حد مجاز است.',
            status_code=429,
        )


def register_dynamic_client(payload: dict, client_ip: str) -> dict:
    """Register a public PKCE OAuth client via RFC 7591 with per-IP rate limiting."""
    _check_dcr_rate_limit(client_ip)

    if not isinstance(payload, dict):
        raise OAuthError('invalid_request', 'Request body must be a JSON object.')

    raw_uris = payload.get('redirect_uris')
    if not isinstance(raw_uris, list) or not raw_uris:
        raise OAuthError('invalid_redirect_uri', 'redirect_uris must be a non-empty list.')
    validated_uris = [validate_redirect_uri(uri) for uri in raw_uris]

    auth_method = payload.get('token_endpoint_auth_method', 'none')
    if auth_method != 'none':
        raise OAuthError(
            'invalid_request',
            'Only public PKCE clients (token_endpoint_auth_method="none") are supported.',
        )

    raw_grants = payload.get('grant_types')
    if raw_grants is None:
        grant_types = list(_SUPPORTED_GRANT_TYPES)
    else:
        if (
            not isinstance(raw_grants, list)
            or not raw_grants
            or not all(isinstance(g, str) and g in _SUPPORTED_GRANT_TYPES for g in raw_grants)
            or 'authorization_code' not in raw_grants
        ):
            raise OAuthError('invalid_request', 'Unsupported or incomplete grant_types.')
        grant_types = list(dict.fromkeys(raw_grants))

    raw_name = payload.get('client_name')
    if raw_name is not None and not isinstance(raw_name, str):
        raise OAuthError('invalid_request', 'client_name must be a string.')
    client_name = ((raw_name or '').strip() or 'MCP Client')[:200]

    client_id = f'mcp_cli_{secrets.token_urlsafe(16)}'
    client = McpOAuthClient.objects.create(
        client_id=client_id,
        client_name=client_name,
        redirect_uris=validated_uris,
        grant_types=grant_types,
        token_endpoint_auth_method='none',
    )
    return {
        'client_id': client.client_id,
        'client_name': client.client_name,
        'redirect_uris': client.redirect_uris,
        'grant_types': client.grant_types,
        'token_endpoint_auth_method': client.token_endpoint_auth_method,
    }


def verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    """Verify an RFC 7636 S256 PKCE code_verifier against code_challenge."""
    if not isinstance(code_verifier, str) or not isinstance(code_challenge, str):
        return False
    if not code_challenge or not _PKCE_VERIFIER_RE.match(code_verifier):
        return False

    digest = hashlib.sha256(code_verifier.encode('ascii')).digest()
    expected = base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')
    return hmac.compare_digest(expected, code_challenge)


def normalize_requested_scope(raw_scope: str | None) -> str:
    """Map OAuth scope strings to internal 'read_write' or 'read_only'."""
    tokens = set((raw_scope or '').strip().split())
    if 'mcp:write' in tokens or 'read_write' in tokens:
        return 'read_write'
    return 'read_only'


def create_authorization_code(
    client: McpOAuthClient,
    user: User,
    redirect_uri: str,
    scope: str,
    allowed_cafe_ids: list[int],
    code_challenge: str,
) -> str:
    """Persist a single-use SHA-256 hashed authorization code with a 60s TTL."""
    raw_code = secrets.token_urlsafe(32)
    clean_scope = normalize_requested_scope(scope)
    clean_cafes = sorted({int(cid) for cid in (allowed_cafe_ids or []) if cid is not None})
    McpOAuthCode.objects.create(
        code_hash=_sha256_hex(raw_code),
        client=client,
        user=user,
        redirect_uri=redirect_uri,
        scope=clean_scope,
        allowed_cafe_ids=clean_cafes,
        code_challenge=code_challenge,
        code_challenge_method='S256',
        expires_at=timezone.now() + timedelta(seconds=_CODE_TTL_SECONDS),
    )
    return raw_code


def _issue_token_pair(
    *,
    client: McpOAuthClient,
    user: User,
    scope: str,
    allowed_cafe_ids: list[int],
    family_id: uuid.UUID,
    now: datetime,
) -> dict:
    raw_access = 'syntel_oauth_' + secrets.token_urlsafe(32)
    raw_refresh = 'syntel_rt_' + secrets.token_urlsafe(32)
    McpOAuthToken.objects.create(
        family_id=family_id,
        access_token_hash=_sha256_hex(raw_access),
        refresh_token_hash=_sha256_hex(raw_refresh),
        client=client,
        user=user,
        scope=scope,
        allowed_cafe_ids=list(allowed_cafe_ids),
        access_expires_at=now + timedelta(seconds=_ACCESS_TOKEN_TTL_SECONDS),
        refresh_expires_at=now + timedelta(days=_REFRESH_TOKEN_TTL_DAYS),
    )
    return {
        'access_token': raw_access,
        'token_type': 'Bearer',
        'expires_in': _ACCESS_TOKEN_TTL_SECONDS,
        'refresh_token': raw_refresh,
        'scope': scope,
    }


def exchange_authorization_code(
    client_id: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
) -> dict:
    """Atomically exchange a PKCE-verified authorization code for an access/refresh token pair."""
    if not client_id or not code or not redirect_uri or not code_verifier:
        raise OAuthError('invalid_request', 'Missing required authorization_code parameters.')

    now = timezone.now()
    code_digest = _sha256_hex(code)

    with transaction.atomic():
        auth_code = (
            McpOAuthCode.objects.select_for_update()
            .select_related('client', 'user')
            .filter(code_hash=code_digest)
            .first()
        )
        if auth_code is None:
            raise OAuthError('invalid_grant', 'Invalid authorization code.')
        if auth_code.used_at is not None:
            raise OAuthError('invalid_grant', 'Authorization code has already been used.')
        if auth_code.expires_at <= now:
            raise OAuthError('invalid_grant', 'Authorization code expired.')
        if not hmac.compare_digest(auth_code.client.client_id, client_id) or not auth_code.client.is_active:
            raise OAuthError('invalid_grant', 'Authorization code client mismatch or inactive.')
        if auth_code.client.grant_types and 'authorization_code' not in auth_code.client.grant_types:
            raise OAuthError('unauthorized_client', 'Client is not authorized for authorization_code.')
        if not hmac.compare_digest(auth_code.redirect_uri, redirect_uri):
            raise OAuthError('invalid_grant', 'Redirect URI mismatch.')
        if not is_senior_mcp_user(auth_code.user):
            raise OAuthError('invalid_grant', 'User is no longer authorized for MCP access.')
        if auth_code.code_challenge_method != 'S256' or not verify_pkce_s256(
            code_verifier, auth_code.code_challenge
        ):
            raise OAuthError('invalid_grant', 'Invalid PKCE code_verifier.')

        auth_code.used_at = now
        auth_code.save(update_fields=['used_at'])

        return _issue_token_pair(
            client=auth_code.client,
            user=auth_code.user,
            scope=auth_code.scope,
            allowed_cafe_ids=list(auth_code.allowed_cafe_ids or []),
            family_id=uuid.uuid4(),
            now=now,
        )


def rotate_refresh_token(client_id: str, refresh_token: str) -> dict:
    """Atomically rotate a refresh token and revoke its entire family on replay."""
    if not client_id or not refresh_token:
        raise OAuthError('invalid_request', 'client_id and refresh_token are required.')

    now = timezone.now()
    refresh_digest = _sha256_hex(refresh_token)
    replay_detected = False

    with transaction.atomic():
        tok = (
            McpOAuthToken.objects.select_for_update()
            .select_related('client', 'user')
            .filter(refresh_token_hash=refresh_digest)
            .first()
        )
        if tok is None:
            raise OAuthError('invalid_grant', 'Invalid refresh token.')
        if not hmac.compare_digest(tok.client.client_id, client_id):
            raise OAuthError('invalid_grant', 'Refresh token client mismatch.')

        # Replay detection commits BEFORE raising so transaction rollback does not undo revocation.
        if tok.rotated_at is not None or tok.revoked_at is not None:
            McpOAuthToken.objects.filter(
                family_id=tok.family_id,
                revoked_at__isnull=True,
            ).update(revoked_at=now)
            replay_detected = True
        else:
            if not tok.client.is_active:
                raise OAuthError('invalid_grant', 'OAuth client is inactive.')
            if tok.client.grant_types and 'refresh_token' not in tok.client.grant_types:
                raise OAuthError('unauthorized_client', 'Client is not authorized for refresh_token.')
            if not is_senior_mcp_user(tok.user):
                raise OAuthError('invalid_grant', 'User is no longer authorized for MCP access.')
            if tok.refresh_expires_at is None or tok.refresh_expires_at <= now:
                raise OAuthError('invalid_grant', 'Refresh token expired.')

            tok.rotated_at = now
            tok.save(update_fields=['rotated_at'])
            return _issue_token_pair(
                client=tok.client,
                user=tok.user,
                scope=tok.scope,
                allowed_cafe_ids=list(tok.allowed_cafe_ids or []),
                family_id=tok.family_id,
                now=now,
            )

    if replay_detected:
        raise OAuthError('invalid_grant', 'Refresh token replay detected; token family revoked.')

    raise OAuthError('invalid_grant', 'Unable to rotate refresh token.')  # pragma: no cover


def revoke_token(token: str) -> None:
    """Revoke a matching access or refresh token (and entire family for refresh tokens)."""
    cleaned = (token or '').strip()
    if not cleaned:
        return

    digest = _sha256_hex(cleaned)
    now = timezone.now()

    refresh_match = McpOAuthToken.objects.filter(refresh_token_hash=digest).first()
    if refresh_match is not None:
        McpOAuthToken.objects.filter(
            family_id=refresh_match.family_id,
            revoked_at__isnull=True,
        ).update(revoked_at=now)
        return

    McpOAuthToken.objects.filter(
        access_token_hash=digest,
        revoked_at__isnull=True,
    ).update(revoked_at=now)
