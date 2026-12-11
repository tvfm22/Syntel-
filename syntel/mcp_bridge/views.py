"""HTTP views for MCP Bridge OAuth 2.1 discovery, registration, consent, and tokens."""
from __future__ import annotations

import base64
import binascii
import gzip
import io
import json
import logging
import zlib
from datetime import timedelta
from functools import wraps
from typing import Any
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit
from uuid import UUID

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from mcp_bridge.auth import (
    McpAuthError,
    authenticate_mcp_request,
    build_public_base_url,
    get_client_ip,
)
from mcp_bridge.models import (
    McpApiKey,
    McpAuditLog,
    McpOAuthClient,
    McpOAuthToken,
    McpPendingChange,
    McpSettings,
)
from mcp_bridge.oauth import (
    OAuthError,
    build_authorization_server_metadata,
    build_protected_resource_metadata,
    create_authorization_code,
    exchange_authorization_code,
    normalize_requested_scope,
    register_dynamic_client,
    revoke_token,
    rotate_refresh_token,
    validate_redirect_uri,
)
from mcp_bridge.policy import is_senior_mcp_user, resolve_allowed_cafes, scope_queryset_to_cafes
from mcp_bridge.protocol import (
    DEFAULT_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    handle_jsonrpc_message,
)
from mcp_bridge.safety import (
    ProposalConflictError,
    execute_pending_change,
    reject_pending_change,
)
from purchases.models import Cafe, User


def _oauth_gate(view_func):
    """Enforce MCP/OAuth feature flags (404) and HTTPS when DEBUG=False (403)."""

    @wraps(view_func)
    def _wrapped(request: HttpRequest, *args, **kwargs):
        if not (getattr(settings, 'MCP_ENABLED', False) and getattr(settings, 'MCP_OAUTH_ENABLED', False)):
            return JsonResponse({'error': 'not_found'}, status=404)
        if not settings.DEBUG and not request.is_secure():
            return JsonResponse(
                {'error': 'https_required', 'error_description': 'HTTPS is required.'},
                status=403,
            )
        return view_func(request, *args, **kwargs)

    return _wrapped


def _parse_oauth_body(request: HttpRequest) -> dict[str, str]:
    content_type = (request.content_type or '').split(';')[0].strip().lower()
    if content_type == 'application/json':
        try:
            parsed = json.loads(request.body.decode('utf-8') or '{}')
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OAuthError('invalid_request', 'Invalid JSON request body.') from exc
        if not isinstance(parsed, dict):
            raise OAuthError('invalid_request', 'JSON body must be an object.')
        return {str(k): '' if v is None else str(v) for k, v in parsed.items()}

    if request.POST:
        return {str(k): str(v) for k, v in request.POST.items()}

    if request.body:
        try:
            pairs = parse_qsl(request.body.decode('utf-8'), keep_blank_values=True)
            return {k: v for k, v in pairs}
        except UnicodeDecodeError as exc:
            raise OAuthError('invalid_request', 'Invalid request encoding.') from exc
    return {}


def _build_redirect_url(redirect_uri: str, params: dict[str, str]) -> str:
    parts = urlsplit(redirect_uri)
    query_pairs = parse_qsl(parts.query, keep_blank_values=True)
    for key, val in params.items():
        if val != '':
            query_pairs.append((key, val))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query_pairs), ''))


def _oauth_error_json(exc: OAuthError, *, no_store: bool = False) -> JsonResponse:
    response = JsonResponse(
        {'error': exc.error, 'error_description': exc.description},
        status=exc.status_code,
    )
    if no_store:
        response['Cache-Control'] = 'no-store'
        response['Pragma'] = 'no-cache'
    return response


def _is_global_capable(user: User) -> bool:
    return bool(
        getattr(user, 'is_superuser', False)
        or (
            getattr(user, 'cafe_id', None) is None
            and getattr(user, 'role', None) in User.CAFE_SELECTION_ROLES
        )
    )


def _extract_authorize_params(request: HttpRequest) -> dict[str, str]:
    # Prefer URL query string on browser POSTs so hidden inputs cannot alter OAuth params.
    if request.method == 'POST' and 'client_id' in request.GET:
        source = request.GET
    elif request.method == 'POST':
        source = request.POST
    else:
        source = request.GET
    keys = (
        'client_id',
        'redirect_uri',
        'response_type',
        'scope',
        'code_challenge',
        'code_challenge_method',
        'state',
    )
    return {key: (source.get(key) or '').strip() for key in keys}


def _validate_authorize_request(params: dict[str, str]) -> tuple[McpOAuthClient, str]:
    client = McpOAuthClient.objects.filter(client_id=params['client_id'], is_active=True).first()
    if client is None:
        raise OAuthError('invalid_client', 'Unknown or inactive client_id.')

    redirect_uri = params['redirect_uri']
    if redirect_uri not in (client.redirect_uris or []):
        raise OAuthError('invalid_redirect_uri', 'Unregistered redirect_uri.')
    validate_redirect_uri(redirect_uri)

    if params['response_type'] != 'code':
        raise OAuthError('unsupported_response_type', 'response_type must be code.')
    code_challenge = params['code_challenge']
    if params['code_challenge_method'] != 'S256' or not code_challenge or len(code_challenge) > 128:
        raise OAuthError('invalid_request', 'Valid S256 code_challenge is required.')

    return client, normalize_requested_scope(params['scope'])


def _resolve_consent_cafes(
    request: HttpRequest,
    user: User,
    active_cafes: list[Cafe],
    is_global_user: bool,
) -> list[int]:
    if not is_global_user:
        _, allowed_cafe_ids = resolve_allowed_cafes(user, None)
        return allowed_cafe_ids

    cafe_scope_mode = (request.POST.get('cafe_scope_mode') or '').strip()
    raw_cafe_ids = request.POST.getlist('cafe_ids')
    if cafe_scope_mode == 'all' or (not raw_cafe_ids and cafe_scope_mode != 'selected'):
        return []

    active_ids = {cafe.id for cafe in active_cafes}
    selected_ids: list[int] = []
    for raw_cid in raw_cafe_ids:
        try:
            cid = int(raw_cid)
        except (TypeError, ValueError) as exc:
            raise OAuthError('invalid_request', 'Invalid cafe_ids value.') from exc
        if cid in active_ids:
            selected_ids.append(cid)
    if not selected_ids:
        raise OAuthError('invalid_request', 'Select at least one active cafe.')

    _, allowed_cafe_ids = resolve_allowed_cafes(user, selected_ids)
    return allowed_cafe_ids


@_oauth_gate
@require_GET
def well_known_protected_resource(request: HttpRequest) -> JsonResponse:
    """Serve RFC 9728 OAuth 2.0 Protected Resource Metadata."""
    metadata = build_protected_resource_metadata(build_public_base_url(request))
    return JsonResponse(metadata, status=200)


@_oauth_gate
@require_GET
def well_known_authorization_server(request: HttpRequest) -> JsonResponse:
    """Serve RFC 8414 OAuth 2.0 Authorization Server Metadata."""
    metadata = build_authorization_server_metadata(build_public_base_url(request))
    return JsonResponse(metadata, status=200)


@csrf_exempt
@_oauth_gate
@require_POST
def oauth_register(request: HttpRequest) -> JsonResponse:
    """RFC 7591 Dynamic Client Registration endpoint."""
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse(
            {'error': 'invalid_request', 'error_description': 'Invalid JSON payload.'},
            status=400,
        )
    if not isinstance(payload, dict):
        return JsonResponse(
            {'error': 'invalid_request', 'error_description': 'JSON payload must be an object.'},
            status=400,
        )

    try:
        client_data = register_dynamic_client(payload, get_client_ip(request))
    except OAuthError as exc:
        return _oauth_error_json(exc)
    return JsonResponse(client_data, status=201)


@_oauth_gate
@login_required(login_url='/login/')
@require_http_methods(['GET', 'POST'])
def oauth_authorize(request: HttpRequest) -> HttpResponse:
    """OAuth 2.1 Authorization & Persian Consent endpoint (senior users only)."""
    user = request.user
    if not isinstance(user, User) or not is_senior_mcp_user(user):
        return HttpResponse('دسترسی MCP فقط برای کاربران ارشد مجاز است.', status=403)

    params = _extract_authorize_params(request)
    try:
        client, requested_scope = _validate_authorize_request(params)
    except OAuthError as exc:
        return _oauth_error_json(exc)

    redirect_uri = params['redirect_uri']
    state = params['state']
    is_global_user = _is_global_capable(user)
    active_cafes = list(Cafe.objects.filter(is_active=True).order_by('name'))

    if request.method == 'GET':
        bound_cafe = None
        if not is_global_user and user.cafe_id is not None:
            bound_cafe = Cafe.objects.filter(pk=user.cafe_id, is_active=True).first()
        return render(
            request,
            'mcp_bridge/oauth_consent.html',
            {
                'client': client,
                'redirect_uri': redirect_uri,
                'response_type': params['response_type'],
                'raw_scope': params['scope'],
                'requested_scope': requested_scope,
                'code_challenge': params['code_challenge'],
                'code_challenge_method': params['code_challenge_method'],
                'state': state,
                'is_global_user': is_global_user,
                'cafes': active_cafes,
                'bound_cafe': bound_cafe,
            },
        )

    if (request.POST.get('decision') or '').strip() != 'approve':
        deny_params = {'error': 'access_denied'}
        if state:
            deny_params['state'] = state
        return HttpResponseRedirect(_build_redirect_url(redirect_uri, deny_params))

    # Scope may only stay equal or downgrade from read_write -> read_only.
    chosen_scope = normalize_requested_scope(request.POST.get('granted_scope', requested_scope))
    granted_scope = 'read_only' if requested_scope == 'read_only' else chosen_scope

    try:
        allowed_cafe_ids = _resolve_consent_cafes(request, user, active_cafes, is_global_user)
    except OAuthError as exc:
        return _oauth_error_json(exc)

    raw_code = create_authorization_code(
        client=client,
        user=user,
        redirect_uri=redirect_uri,
        scope=granted_scope,
        allowed_cafe_ids=allowed_cafe_ids,
        code_challenge=params['code_challenge'],
    )
    approve_params = {'code': raw_code}
    if state:
        approve_params['state'] = state
    return HttpResponseRedirect(_build_redirect_url(redirect_uri, approve_params))


def _extract_oauth_client_id(request: HttpRequest, data: dict[str, str]) -> str:
    """Extract client_id from form/JSON body or HTTP Basic Authorization header (RFC 6749 §2.3.1)."""
    client_id = (data.get('client_id') or '').strip()
    if client_id:
        return client_id
    auth_header = (request.headers.get('Authorization') or '').strip()
    if auth_header.lower().startswith('basic '):
        encoded = auth_header[6:].strip()
        try:
            decoded = base64.b64decode(encoded).decode('utf-8')
        except (binascii.Error, UnicodeDecodeError):
            return ''
        if ':' in decoded:
            raw_id = decoded.split(':', 1)[0]
            return unquote_plus(raw_id).strip()
    return ''


@csrf_exempt
@_oauth_gate
@require_POST
def oauth_token(request: HttpRequest) -> JsonResponse:
    """OAuth 2.1 Token endpoint supporting authorization_code (PKCE) and refresh_token."""
    try:
        data = _parse_oauth_body(request)
    except OAuthError as exc:
        return _oauth_error_json(exc, no_store=True)

    grant_type = (data.get('grant_type') or '').strip()
    client_id = _extract_oauth_client_id(request, data)

    try:
        if grant_type == 'authorization_code':
            result = exchange_authorization_code(
                client_id=client_id,
                code=(data.get('code') or '').strip(),
                redirect_uri=(data.get('redirect_uri') or '').strip(),
                code_verifier=(data.get('code_verifier') or '').strip(),
            )
        elif grant_type == 'refresh_token':
            result = rotate_refresh_token(
                client_id=client_id,
                refresh_token=(data.get('refresh_token') or '').strip(),
            )
        else:
            raise OAuthError('unsupported_grant_type', 'Unsupported grant_type.')
    except OAuthError as exc:
        return _oauth_error_json(exc, no_store=True)

    response = JsonResponse(result, status=200)
    response['Cache-Control'] = 'no-store'
    response['Pragma'] = 'no-cache'
    return response


@csrf_exempt
@_oauth_gate
@require_POST
def oauth_revoke(request: HttpRequest) -> JsonResponse:
    """RFC 7009 OAuth Token Revocation endpoint."""
    try:
        data = _parse_oauth_body(request)
    except OAuthError:
        return JsonResponse({'revoked': True}, status=200)

    revoke_token(data.get('token', ''))
    return JsonResponse({'revoked': True}, status=200)


def _mcp_auth_error_response(request: HttpRequest, exc: McpAuthError) -> JsonResponse:
    response = JsonResponse(
        {'error': exc.code, 'message': exc.message},
        status=exc.status_code,
        json_dumps_params={'ensure_ascii': False},
    )
    if exc.include_www_authenticate:
        base_url = build_public_base_url(request)
        response['WWW-Authenticate'] = (
            f'Bearer resource_metadata="{base_url}/.well-known/oauth-protected-resource"'
        )
    return response


logger = logging.getLogger('mcp_bridge')
_MAX_MCP_DECOMPRESSED_BYTES = 10 * 1024 * 1024


def _read_raw_mcp_body(request: HttpRequest) -> bytes:
    """Read request body, falling back to wsgi.input when Transfer-Encoding: chunked omits Content-Length."""
    raw = request.body
    transfer_encoding = (request.headers.get('Transfer-Encoding') or '').strip().lower()
    if not raw and 'chunked' in transfer_encoding:
        wsgi_input = request.META.get('wsgi.input')
        if wsgi_input is not None:
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = wsgi_input.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_MCP_DECOMPRESSED_BYTES:
                    raise ValueError('MCP chunked payload exceeds 10MB limit.')
                chunks.append(chunk)
            raw = b''.join(chunks)
    return raw


def _decode_mcp_request_body(request: HttpRequest) -> bytes:
    """Return raw UTF-8 JSON bytes, reading chunked streams and decompressing gzip/deflate safely."""
    raw = _read_raw_mcp_body(request)
    encoding = (request.headers.get('Content-Encoding') or '').strip().lower()
    if encoding in ('gzip', 'x-gzip'):
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
            decompressed = gz.read(_MAX_MCP_DECOMPRESSED_BYTES + 1)
        if len(decompressed) > _MAX_MCP_DECOMPRESSED_BYTES:
            raise ValueError('Decompressed MCP payload exceeds 10MB limit.')
        return decompressed
    if encoding == 'deflate':
        decomp = zlib.decompressobj()
        decompressed = decomp.decompress(raw, _MAX_MCP_DECOMPRESSED_BYTES + 1)
        if len(decompressed) > _MAX_MCP_DECOMPRESSED_BYTES:
            raise ValueError('Decompressed MCP payload exceeds 10MB limit.')
        return decompressed
    return raw


@csrf_exempt
def mcp_endpoint(request: HttpRequest) -> HttpResponse:
    """Stateless Streamable HTTP MCP JSON-RPC endpoint (POST only, no SSE)."""
    try:
        ctx = authenticate_mcp_request(request)
    except McpAuthError as exc:
        return _mcp_auth_error_response(request, exc)

    if request.method != 'POST':
        response = HttpResponse(status=405)
        response['Allow'] = 'POST'
        return response

    try:
        raw_body = _decode_mcp_request_body(request)
        if not raw_body.strip():
            header_version = (request.headers.get('MCP-Protocol-Version') or '').strip()
            protocol_version = (
                header_version if header_version in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            )
            logger.info(
                'MCP empty POST probe accepted: accept=%r protocol_version=%r transfer_encoding=%r',
                request.headers.get('Accept', ''),
                header_version,
                request.headers.get('Transfer-Encoding', ''),
            )
            response = HttpResponse(status=202)
            response['MCP-Protocol-Version'] = protocol_version
            return response
        payload = json.loads(raw_body.decode('utf-8'))
    except (OSError, zlib.error, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning(
            'MCP JSON-RPC parse error: type=%s content_type=%r content_encoding=%r raw_len=%d',
            type(exc).__name__,
            request.content_type,
            request.headers.get('Content-Encoding', ''),
            len(request.body or b''),
        )
        return JsonResponse(
            {
                'jsonrpc': '2.0',
                'id': None,
                'error': {'code': -32700, 'message': 'Parse error'},
            },
            status=400,
        )

    base_url = build_public_base_url(request)
    try:
        rpc_response = handle_jsonrpc_message(payload, ctx, base_url)
    except McpAuthError as exc:
        return _mcp_auth_error_response(request, exc)

    header_version = (request.headers.get('MCP-Protocol-Version') or '').strip()
    protocol_version = (
        header_version if header_version in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
    )

    if rpc_response is None:
        response = HttpResponse(status=202)
        response['MCP-Protocol-Version'] = protocol_version
        return response

    if (
        isinstance(rpc_response.get('result'), dict)
        and isinstance(rpc_response['result'].get('protocolVersion'), str)
    ):
        protocol_version = rpc_response['result']['protocolVersion']

    response = JsonResponse(
        rpc_response,
        status=200,
        json_dumps_params={'ensure_ascii': False},
    )
    response['MCP-Protocol-Version'] = protocol_version
    return response


def _check_approval_cafe_access(user: User, pending: McpPendingChange) -> HttpResponse | None:
    """Return a 403 HttpResponse if user cannot access pending's cafe scope, else None."""
    is_global, allowed_cafe_ids = resolve_allowed_cafes(user, None)
    if pending.cafe_id is None:
        if not is_global:
            return HttpResponse('دسترسی به این پیشنهاد سراسری مجاز نیست.', status=403)
        return None
    if not is_global and pending.cafe_id not in allowed_cafe_ids:
        return HttpResponse('شما دسترسی مجاز به کافه این پیشنهاد را ندارید.', status=403)
    return None


def _format_diff_value(value: Any) -> str:
    if value is None:
        return '—'
    if isinstance(value, bool):
        return 'بله' if value else 'خیر'
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _build_diff_rows(diff_json: Any) -> list[dict[str, Any]]:
    """Normalize heterogeneous proposal diff entries into safe display rows."""
    if not isinstance(diff_json, list):
        return []

    rows: list[dict[str, Any]] = []
    for idx, entry in enumerate(diff_json, start=1):
        if not isinstance(entry, dict):
            rows.append(
                {
                    'index': idx,
                    'op': 'change',
                    'target': f'مورد {idx}',
                    'field_changes': [],
                    'before_text': '—',
                    'after_text': _format_diff_value(entry),
                }
            )
            continue

        op = str(entry.get('op') or entry.get('action') or 'change')
        target_parts: list[str] = []
        for key in ('model', 'entity', 'name', 'title', 'voucher_number', 'target'):
            val = entry.get(key)
            if val not in (None, ''):
                target_parts.append(str(val))
        if entry.get('id') is not None:
            target_parts.append(f"#{entry['id']}")
        target = ' — '.join(target_parts) if target_parts else f'مورد {idx}'

        before = entry.get('before')
        after = entry.get('after')
        field_changes: list[dict[str, Any]] = []

        if isinstance(before, dict) or isinstance(after, dict):
            before_dict = before if isinstance(before, dict) else {}
            after_dict = after if isinstance(after, dict) else {}
            all_keys = list(dict.fromkeys([*before_dict.keys(), *after_dict.keys()]))
            changed_keys = [k for k in all_keys if before_dict.get(k) != after_dict.get(k)]
            display_keys = changed_keys if (before_dict and after_dict and changed_keys) else all_keys
            for key in display_keys:
                field_changes.append(
                    {
                        'field': str(key),
                        'before': _format_diff_value(before_dict.get(key)) if key in before_dict else '—',
                        'after': _format_diff_value(after_dict.get(key)) if key in after_dict else '—',
                        'changed': before_dict.get(key) != after_dict.get(key),
                    }
                )
            rows.append(
                {
                    'index': idx,
                    'op': op,
                    'target': target,
                    'field_changes': field_changes,
                    'before_text': '',
                    'after_text': '',
                }
            )
        else:
            extra_after = after
            if extra_after is None and before is None:
                fallback = {
                    k: v
                    for k, v in entry.items()
                    if k not in ('op', 'action', 'id', 'name', 'model', 'entity', 'title', 'target')
                }
                extra_after = fallback if fallback else None
            rows.append(
                {
                    'index': idx,
                    'op': op,
                    'target': target,
                    'field_changes': [],
                    'before_text': _format_diff_value(before),
                    'after_text': _format_diff_value(extra_after),
                }
            )

    return rows


@login_required(login_url='/login/')
@require_GET
def approval_list_view(request: HttpRequest) -> HttpResponse:
    """List pending and historical MCP change proposals scoped to the user's allowed cafes."""
    user = request.user
    if not isinstance(user, User) or not is_senior_mcp_user(user):
        return HttpResponse('دسترسی تایید تغییرات MCP فقط برای کاربران ارشد مجاز است.', status=403)

    is_global, allowed_cafe_ids = resolve_allowed_cafes(user, None)
    qs = (
        McpPendingChange.objects.select_related('cafe', 'proposed_by', 'approved_by')
        .order_by('-created_at')
    )
    qs = scope_queryset_to_cafes(qs, is_global, allowed_cafe_ids)

    valid_statuses = {choice[0] for choice in McpPendingChange.STATUS_CHOICES}
    status_filter = (request.GET.get('status') or '').strip()
    if status_filter in valid_statuses:
        qs = qs.filter(status=status_filter)
    else:
        status_filter = ''

    mcp_settings = McpSettings.get_solo()
    return render(
        request,
        'mcp_bridge/approval_list.html',
        {
            'proposals': list(qs[:100]),
            'status_filter': status_filter,
            'status_choices': McpPendingChange.STATUS_CHOICES,
            'mcp_settings': mcp_settings,
            'now': timezone.now(),
        },
    )


@login_required(login_url='/login/')
@require_GET
def approval_detail_view(request: HttpRequest, proposal_id: UUID) -> HttpResponse:
    """Inspect a single MCP change proposal diff and present the approve/reject form."""
    user = request.user
    if not isinstance(user, User) or not is_senior_mcp_user(user):
        return HttpResponse('دسترسی تایید تغییرات MCP فقط برای کاربران ارشد مجاز است.', status=403)

    pending = get_object_or_404(
        McpPendingChange.objects.select_related('cafe', 'proposed_by', 'approved_by', 'api_key'),
        pk=proposal_id,
    )
    denied = _check_approval_cafe_access(user, pending)
    if denied is not None:
        return denied

    now = timezone.now()
    is_expired = pending.expires_at <= now
    can_decide = pending.status == 'pending_approval' and not is_expired
    mcp_settings = McpSettings.get_solo()
    execution_result_pretty = (
        json.dumps(pending.execution_result_json, ensure_ascii=False, indent=2)
        if pending.execution_result_json
        else ''
    )

    return render(
        request,
        'mcp_bridge/approval_detail.html',
        {
            'pending': pending,
            'diff_rows': _build_diff_rows(pending.diff_json),
            'is_expired': is_expired,
            'can_decide': can_decide,
            'mcp_settings': mcp_settings,
            'execution_result_pretty': execution_result_pretty,
        },
    )


@login_required(login_url='/login/')
@require_POST
def approval_decide_view(request: HttpRequest, proposal_id: UUID) -> HttpResponse:
    """Handle out-of-band human approve/reject POST with CSRF and conflict protection."""
    user = request.user
    if not isinstance(user, User) or not is_senior_mcp_user(user):
        return HttpResponse('دسترسی تایید تغییرات MCP فقط برای کاربران ارشد مجاز است.', status=403)

    pending = get_object_or_404(
        McpPendingChange.objects.select_related('cafe'),
        pk=proposal_id,
    )
    denied = _check_approval_cafe_access(user, pending)
    if denied is not None:
        return denied

    decision = (request.POST.get('decision') or '').strip()
    ip_address = get_client_ip(request)

    try:
        if decision == 'approve':
            execute_pending_change(proposal_id, user, ip_address=ip_address)
            messages.success(request, 'تغییرات با موفقیت اعمال شد.')
        elif decision == 'reject':
            rejection_reason = (request.POST.get('rejection_reason') or '').strip()
            reject_pending_change(
                proposal_id,
                user,
                rejection_reason=rejection_reason,
                ip_address=ip_address,
            )
            messages.info(request, 'پیشنهاد رد شد.')
        else:
            messages.error(request, 'عملیات درخواستی نامعتبر است.')
    except ProposalConflictError as exc:
        messages.error(request, str(exc))
    except PermissionError as exc:
        return HttpResponse(str(exc), status=403)

    return redirect('mcp_bridge:mcp_approval_detail', proposal_id=proposal_id)


def _attach_fallback_cafe(request: HttpRequest) -> None:
    """Ensure request.cafe is populated so dashboard_layout.html sidebar URLs always resolve."""
    current_cafe = getattr(request, 'cafe', None)
    if current_cafe is not None and getattr(current_cafe, 'is_active', False):
        return
    selected_id = request.session.get('selected_cafe_id')
    if selected_id and Cafe.objects.filter(pk=selected_id, is_active=True).exists():
        return
    user_cafe = getattr(request.user, 'cafe', None)
    if user_cafe is not None and getattr(user_cafe, 'is_active', False):
        request.cafe = user_cafe
        return
    fallback_cafe = Cafe.objects.filter(is_active=True).order_by('id').first()
    if fallback_cafe is not None:
        request.cafe = fallback_cafe


@login_required(login_url='/login/')
@require_GET
def mcp_dashboard_view(request: HttpRequest) -> HttpResponse:
    """Native MCP Management Panel inside Syntel's Admin/Manager Dashboard UI."""
    user = request.user
    if not isinstance(user, User) or not is_senior_mcp_user(user):
        return HttpResponse('دسترسی پنل مدیریت MCP فقط برای کاربران ارشد مجاز است.', status=403)

    _attach_fallback_cafe(request)

    new_raw_key = request.session.pop('_mcp_new_raw_key', None)
    is_global, allowed_cafe_ids = resolve_allowed_cafes(user, None)
    now = timezone.now()

    if is_global:
        available_cafes = list(Cafe.objects.filter(is_active=True).order_by('name'))
        api_keys = list(
            McpApiKey.objects.select_related('user')
            .prefetch_related('allowed_cafes')
            .order_by('-created_at')
        )
        oauth_tokens = list(
            McpOAuthToken.objects.select_related('client', 'user')
            .filter(revoked_at__isnull=True, rotated_at__isnull=True)
            .order_by('-created_at')
        )
    else:
        available_cafes = list(
            Cafe.objects.filter(pk__in=allowed_cafe_ids, is_active=True).order_by('name')
        )
        api_keys = list(
            McpApiKey.objects.select_related('user')
            .prefetch_related('allowed_cafes')
            .filter(user=user)
            .order_by('-created_at')
        )
        oauth_tokens = list(
            McpOAuthToken.objects.select_related('client', 'user')
            .filter(user=user, revoked_at__isnull=True, rotated_at__isnull=True)
            .order_by('-created_at')
        )

    pending_qs = McpPendingChange.objects.filter(
        status='pending_approval',
        expires_at__gt=now,
    )
    pending_count = scope_queryset_to_cafes(pending_qs, is_global, allowed_cafe_ids).count()

    logs_qs = McpAuditLog.objects.select_related('acting_user', 'cafe', 'api_key').order_by('-created_at')
    recent_logs = list(scope_queryset_to_cafes(logs_qs, is_global, allowed_cafe_ids)[:10])

    return render(
        request,
        'mcp_bridge/dashboard.html',
        {
            'mcp_endpoint_url': f'{build_public_base_url(request)}/mcp/',
            'mcp_enabled': bool(getattr(settings, 'MCP_ENABLED', False)),
            'mcp_oauth_enabled': bool(getattr(settings, 'MCP_OAUTH_ENABLED', False)),
            'mcp_settings': McpSettings.get_solo(),
            'is_global': is_global,
            'available_cafes': available_cafes,
            'api_keys': api_keys,
            'oauth_tokens': oauth_tokens,
            'pending_count': pending_count,
            'recent_logs': recent_logs,
            'new_raw_key': new_raw_key,
            'now': now,
        },
    )


@login_required(login_url='/login/')
@require_POST
def mcp_dashboard_settings_view(request: HttpRequest) -> HttpResponse:
    """Update global MCP Kill Switch and Read-Only Mode (global senior admins only)."""
    user = request.user
    if not isinstance(user, User) or not is_senior_mcp_user(user):
        return HttpResponse('دسترسی تغییر تنظیمات MCP فقط برای کاربران ارشد مجاز است.', status=403)

    is_global, _ = resolve_allowed_cafes(user, None)
    if not is_global:
        return HttpResponse('تغییر تنظیمات سراسری MCP فقط برای مدیران ارشد سراسری مجاز است.', status=403)

    truthy = {'on', 'true', '1', 'yes'}
    is_enabled = (request.POST.get('is_enabled') or '').strip().lower() in truthy
    read_only_mode = (request.POST.get('read_only_mode') or '').strip().lower() in truthy

    mcp_settings = McpSettings.get_solo()
    mcp_settings.is_enabled = is_enabled
    mcp_settings.read_only_mode = read_only_mode
    mcp_settings.save()

    messages.success(request, 'تنظیمات سراسری MCP با موفقیت ذخیره شد.')
    return redirect('mcp_bridge:mcp_dashboard')


@login_required(login_url='/login/')
@require_POST
def mcp_dashboard_key_create_view(request: HttpRequest) -> HttpResponse:
    """Create a new MCP API key scoped to the user's allowed cafes and reveal token once."""
    user = request.user
    if not isinstance(user, User) or not is_senior_mcp_user(user):
        return HttpResponse('دسترسی ساخت کلید MCP فقط برای کاربران ارشد مجاز است.', status=403)

    name = (request.POST.get('name') or '').strip()
    if not name or len(name) > 150:
        messages.error(request, 'نام کلید API الزامی است و باید حداکثر ۱۵۰ کاراکتر باشد.')
        return redirect('mcp_bridge:mcp_dashboard')

    scope = (request.POST.get('scope') or '').strip()
    if scope not in ('read_only', 'read_write'):
        messages.error(request, 'سطح دسترسی انتخاب‌شده نامعتبر است.')
        return redirect('mcp_bridge:mcp_dashboard')

    expires_at = None
    raw_expires_days = (request.POST.get('expires_days') or '').strip()
    if raw_expires_days:
        try:
            expires_days = int(raw_expires_days)
        except ValueError:
            messages.error(request, 'تعداد روز انقضا باید عدد صحیح مثبت باشد.')
            return redirect('mcp_bridge:mcp_dashboard')
        if expires_days < 1 or expires_days > 3650:
            messages.error(request, 'تعداد روز انقضا باید بین ۱ تا ۳۶۵۰ روز باشد.')
            return redirect('mcp_bridge:mcp_dashboard')
        expires_at = timezone.now() + timedelta(days=expires_days)

    parsed_cafe_ids: list[int] = []
    for raw_cid in request.POST.getlist('cafe_ids'):
        raw_cid_clean = raw_cid.strip()
        if not raw_cid_clean:
            continue
        try:
            parsed_cafe_ids.append(int(raw_cid_clean))
        except ValueError:
            messages.error(request, 'شناسه کافه نامعتبر است.')
            return redirect('mcp_bridge:mcp_dashboard')

    _, clamped_cafe_ids = resolve_allowed_cafes(user, parsed_cafe_ids or None)

    raw_token, key_prefix, key_hash = McpApiKey.generate_key()
    key = McpApiKey.objects.create(
        name=name,
        key_prefix=key_prefix,
        key_hash=key_hash,
        user=user,
        scope=scope,
        is_active=True,
        expires_at=expires_at,
    )
    if clamped_cafe_ids:
        key.allowed_cafes.set(Cafe.objects.filter(pk__in=clamped_cafe_ids, is_active=True))

    request.session['_mcp_new_raw_key'] = {
        'raw_token': raw_token,
        'name': key.name,
        'scope': key.scope,
    }
    messages.success(request, f'کلید API «{key.name}» با موفقیت ایجاد شد. توکن را همین الان ذخیره کنید.')
    return redirect('mcp_bridge:mcp_dashboard')


@login_required(login_url='/login/')
@require_POST
def mcp_dashboard_key_toggle_view(request: HttpRequest, key_id: int) -> HttpResponse:
    """Activate or revoke an MCP API key (owner or global senior admin)."""
    user = request.user
    if not isinstance(user, User) or not is_senior_mcp_user(user):
        return HttpResponse('دسترسی تغییر وضعیت کلید MCP فقط برای کاربران ارشد مجاز است.', status=403)

    key = get_object_or_404(McpApiKey, pk=key_id)
    is_global, _ = resolve_allowed_cafes(user, None)
    if not is_global and key.user_id != user.id:
        return HttpResponse('شما مجاز به تغییر کلید کاربران دیگر نیستید.', status=403)

    key.is_active = not key.is_active
    key.save(update_fields=['is_active'])

    if key.is_active:
        messages.success(request, f'کلید «{key.name}» فعال شد.')
    else:
        messages.info(request, f'کلید «{key.name}» غیرفعال (لغو) شد.')
    return redirect('mcp_bridge:mcp_dashboard')


@login_required(login_url='/login/')
@require_POST
def mcp_dashboard_oauth_revoke_view(request: HttpRequest, token_id: int) -> HttpResponse:
    """Revoke an active OAuth 2.1 session and its entire refresh-token family."""
    user = request.user
    if not isinstance(user, User) or not is_senior_mcp_user(user):
        return HttpResponse('دسترسی لغو نشست OAuth فقط برای کاربران ارشد مجاز است.', status=403)

    tok = get_object_or_404(McpOAuthToken.objects.select_related('client'), pk=token_id)
    is_global, _ = resolve_allowed_cafes(user, None)
    if not is_global and tok.user_id != user.id:
        return HttpResponse('شما مجاز به لغو نشست کاربران دیگر نیستید.', status=403)

    McpOAuthToken.objects.filter(
        family_id=tok.family_id,
        revoked_at__isnull=True,
    ).update(revoked_at=timezone.now())

    messages.info(request, f'نشست OAuth کلاینت «{tok.client.client_name}» به‌طور کامل لغو شد.')
    return redirect('mcp_bridge:mcp_dashboard')
