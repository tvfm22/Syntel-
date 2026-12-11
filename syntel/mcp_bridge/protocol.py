"""Stateless MCP JSON-RPC 2.0 protocol dispatcher and tool registry."""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from django.core.exceptions import ValidationError

from mcp_bridge.auth import (
    McpAuthContext,
    McpAuthError,
    check_rate_limit,
    require_write_scope,
)
from mcp_bridge.safety import ProposalConflictError, record_tool_audit
from mcp_bridge.sql_guard import SqlGuardError

logger = logging.getLogger(__name__)

SUPPORTED_PROTOCOL_VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
DEFAULT_PROTOCOL_VERSION = '2025-06-18'
SERVER_INFO = {'name': 'syntel-mcp', 'version': '1.0.0'}
SERVER_INSTRUCTIONS = (
    'Syntel MCP server. All database write tools only create pending change proposals '
    'that require out-of-band human approval in the Syntel web UI.'
)

_FORBIDDEN_TOOL_NAMES = frozenset({'apply_change'})


@dataclass
class McpToolSpec:
    """Declarative specification for a registered MCP tool."""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[McpAuthContext, dict[str, Any], str], Any]
    requires_write: bool = False
    annotations: dict[str, Any] = field(default_factory=dict)


_TOOLS: dict[str, McpToolSpec] = {}


def register_tool(spec: McpToolSpec) -> None:
    """Register an MCP tool in the global registry (never allows direct-execution tools)."""
    name = (spec.name or '').strip()
    if not name:
        raise ValueError('Tool name cannot be empty.')
    if name in _FORBIDDEN_TOOL_NAMES:
        raise ValueError(f"Registering '{name}' is forbidden.")
    _TOOLS[name] = spec


def unregister_tool(name: str) -> None:
    """Remove a tool from the registry if present (primarily for test cleanup)."""
    _TOOLS.pop(name, None)


def get_registered_tools() -> dict[str, McpToolSpec]:
    """Return a shallow copy of the registered MCP tool mapping."""
    return dict(_TOOLS)


def _jsonrpc_result(msg_id: Any, result: Any) -> dict[str, Any]:
    return {'jsonrpc': '2.0', 'id': msg_id, 'result': result}


def _jsonrpc_error(
    msg_id: Any,
    code: int,
    message: str,
    data: Any = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {'code': code, 'message': message}
    if data is not None:
        error['data'] = data
    return {'jsonrpc': '2.0', 'id': msg_id, 'error': error}


def _tool_error_result(message: str) -> dict[str, Any]:
    return {
        'content': [{'type': 'text', 'text': message}],
        'isError': True,
    }


def _handle_initialize(msg_id: Any, params: dict[str, Any]) -> dict[str, Any]:
    client_version = params.get('protocolVersion')
    negotiated = (
        client_version
        if isinstance(client_version, str) and client_version in SUPPORTED_PROTOCOL_VERSIONS
        else DEFAULT_PROTOCOL_VERSION
    )
    return _jsonrpc_result(
        msg_id,
        {
            'protocolVersion': negotiated,
            'capabilities': {'tools': {'listChanged': False}},
            'serverInfo': dict(SERVER_INFO),
            'instructions': SERVER_INSTRUCTIONS,
        },
    )


def _handle_tools_list(msg_id: Any) -> dict[str, Any]:
    sorted_tools = [spec for _, spec in sorted(_TOOLS.items(), key=lambda item: item[0])]
    tools_payload = [
        {
            'name': spec.name,
            'description': spec.description,
            'inputSchema': spec.input_schema,
            'annotations': dict(spec.annotations),
        }
        for spec in sorted_tools
    ]
    return _jsonrpc_result(msg_id, {'tools': tools_payload})


def _handle_tools_call(
    msg_id: Any,
    params: dict[str, Any],
    ctx: McpAuthContext,
    base_url: str,
) -> dict[str, Any]:
    tool_name = params.get('name')
    arguments = params.get('arguments')
    if arguments is None:
        arguments = {}

    if not isinstance(tool_name, str) or not tool_name.strip() or not isinstance(arguments, dict):
        return _jsonrpc_error(msg_id, -32602, 'Invalid params')

    spec = _TOOLS.get(tool_name)
    if spec is None:
        return _jsonrpc_error(msg_id, -32602, f'Unknown tool: {tool_name}')

    started_at = time.monotonic()
    bucket = 'write' if spec.requires_write else 'read'

    try:
        check_rate_limit(ctx, bucket)
        if spec.requires_write:
            require_write_scope(ctx)
    except McpAuthError as exc:
        duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
        record_tool_audit(
            ctx,
            spec.name,
            arguments,
            status='denied',
            duration_ms=duration_ms,
            error_message=exc.message,
        )
        if exc.status_code == 429:
            raise
        return _jsonrpc_result(msg_id, _tool_error_result(exc.message))

    try:
        result = spec.handler(ctx, arguments, base_url)
    except McpAuthError as exc:
        duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
        record_tool_audit(
            ctx,
            spec.name,
            arguments,
            status='denied',
            duration_ms=duration_ms,
            error_message=exc.message,
        )
        if exc.status_code == 429:
            raise
        return _jsonrpc_result(msg_id, _tool_error_result(exc.message))
    except PermissionError as exc:
        duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
        record_tool_audit(
            ctx,
            spec.name,
            arguments,
            status='denied',
            duration_ms=duration_ms,
            error_message=str(exc),
        )
        return _jsonrpc_result(msg_id, _tool_error_result(str(exc)))
    except (ValueError, ValidationError, SqlGuardError, ProposalConflictError) as exc:
        duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
        record_tool_audit(
            ctx,
            spec.name,
            arguments,
            status='error',
            duration_ms=duration_ms,
            error_message=str(exc),
        )
        return _jsonrpc_result(msg_id, _tool_error_result(str(exc)))
    except Exception:
        duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
        logger.exception('Unexpected error executing MCP tool %s', spec.name)
        record_tool_audit(
            ctx,
            spec.name,
            arguments,
            status='error',
            duration_ms=duration_ms,
            error_message='Internal tool execution error',
        )
        return _jsonrpc_result(
            msg_id,
            _tool_error_result('خطای داخلی در اجرای ابزار رخ داد.'),
        )

    duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
    record_tool_audit(
        ctx,
        spec.name,
        arguments,
        status='ok',
        duration_ms=duration_ms,
    )
    return _jsonrpc_result(
        msg_id,
        {
            'content': [
                {
                    'type': 'text',
                    'text': json.dumps(result, ensure_ascii=False, default=str),
                }
            ],
            'structuredContent': result,
            'isError': False,
        },
    )


def handle_jsonrpc_message(
    message: Any,
    ctx: McpAuthContext,
    base_url: str,
) -> dict[str, Any] | None:
    """Validate and dispatch a single MCP JSON-RPC 2.0 request or notification."""
    if not isinstance(message, dict):
        return _jsonrpc_error(None, -32600, 'Invalid Request')

    has_id = 'id' in message
    msg_id = message.get('id')
    method = message.get('method')

    if message.get('jsonrpc') != '2.0' or not isinstance(method, str) or not method.strip():
        return _jsonrpc_error(msg_id if has_id else None, -32600, 'Invalid Request')

    params = message.get('params')
    if params is None:
        params = {}
    elif not isinstance(params, dict):
        if not has_id:
            return None
        return _jsonrpc_error(msg_id, -32602, 'Invalid params')

    if not has_id:
        return None

    if method == 'initialize':
        return _handle_initialize(msg_id, params)
    if method == 'ping':
        return _jsonrpc_result(msg_id, {})
    if method == 'tools/list':
        return _handle_tools_list(msg_id)
    if method == 'tools/call':
        return _handle_tools_call(msg_id, params, ctx, base_url)

    return _jsonrpc_error(msg_id, -32601, f'Method not found: {method}')
