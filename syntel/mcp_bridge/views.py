"""HTTP views for MCP Bridge OAuth 2.1 discovery, registration, consent, and tokens."""
from __future__ import annotations

import json
from functools import wraps
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from mcp_bridge.auth import (
    McpAuthError,
    authenticate_mcp_request,
    build_public_base_url,
    get_client_ip,
)
from mcp_bridge.models import McpOAuthClient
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
from mcp_bridge.policy import is_senior_mcp_user, resolve_allowed_cafes
from mcp_bridge.protocol import (
    DEFAULT_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    handle_jsonrpc_message,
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
    client_id = (data.get('client_id') or '').strip()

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
        payload = json.loads(request.body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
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
