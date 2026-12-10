"""Read-only MCP pending-change status and audit log inspection tools."""
from __future__ import annotations

import uuid
from typing import Any

from django.conf import settings

from mcp_bridge.auth import McpAuthContext
from mcp_bridge.models import McpAuditLog, McpPendingChange
from mcp_bridge.policy import redact_record_dict, scope_queryset_to_cafes
from mcp_bridge.protocol import McpToolSpec, register_tool
from mcp_bridge.safety import build_approval_url

_READ_ONLY_ANNOTATIONS = {'readOnlyHint': True, 'destructiveHint': False}

_VALID_PROPOSAL_STATUSES = frozenset(choice[0] for choice in McpPendingChange.STATUS_CHOICES)
_VALID_AUDIT_STATUSES = frozenset(choice[0] for choice in McpAuditLog.STATUS_CHOICES)


def _clamp_limit(raw_limit: Any, default: int = 20) -> int:
    if raw_limit is None:
        parsed = default
    elif isinstance(raw_limit, bool):
        raise ValueError('Invalid integer value for limit.')
    else:
        try:
            parsed = int(raw_limit)
        except (TypeError, ValueError) as exc:
            raise ValueError('Invalid integer value for limit.') from exc
    max_rows = max(1, int(getattr(settings, 'MCP_SQL_MAX_ROWS', 200)))
    return max(1, min(parsed, max_rows))


def _serialize_pending_change(pending: McpPendingChange, base_url: str) -> dict[str, Any]:
    safe_diff = redact_record_dict({'diff': pending.diff_json})['diff']
    return {
        'proposal_id': str(pending.id),
        'proposal_type': pending.proposal_type,
        'status': pending.status,
        'cafe_code': pending.cafe.code if pending.cafe else None,
        'human_summary': pending.human_summary,
        'reason': pending.reason,
        'record_count': pending.record_count,
        'approval_url': build_approval_url(pending.id, base_url),
        'expires_at': pending.expires_at.isoformat() if pending.expires_at else None,
        'created_at': pending.created_at.isoformat() if pending.created_at else None,
        'resolved_at': pending.resolved_at.isoformat() if pending.resolved_at else None,
        'rejection_reason': pending.rejection_reason,
        'diff': safe_diff,
        'warnings': pending.warnings_json,
    }


def _get_pending_change_handler(
    ctx: McpAuthContext,
    arguments: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    raw_id = arguments.get('proposal_id')
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ValueError('proposal_id is required.')
    try:
        proposal_uuid = uuid.UUID(raw_id.strip())
    except ValueError as exc:
        raise ValueError(f'Invalid proposal_id UUID: {raw_id}') from exc

    scoped_qs = scope_queryset_to_cafes(
        McpPendingChange.objects.select_related('cafe'),
        ctx.is_global,
        ctx.allowed_cafe_ids,
    )
    pending = scoped_qs.filter(pk=proposal_uuid).first()
    if pending is None:
        if McpPendingChange.objects.filter(pk=proposal_uuid).exists():
            raise PermissionError('Access denied for this pending change proposal.')
        raise ValueError(f'Pending change proposal not found: {proposal_uuid}')

    return _serialize_pending_change(pending, base_url)


def _list_pending_changes_handler(
    ctx: McpAuthContext,
    arguments: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    status = arguments.get('status')
    if status is not None:
        if not isinstance(status, str) or status not in _VALID_PROPOSAL_STATUSES:
            raise ValueError(f'Invalid proposal status: {status}')

    limit = _clamp_limit(arguments.get('limit'), default=20)

    qs = scope_queryset_to_cafes(
        McpPendingChange.objects.select_related('cafe'),
        ctx.is_global,
        ctx.allowed_cafe_ids,
    ).order_by('-created_at')

    if status is not None:
        qs = qs.filter(status=status)

    total = qs.count()
    items = [_serialize_pending_change(p, base_url) for p in qs[:limit]]

    return {
        'total': total,
        'proposals': items,
    }


def _list_mcp_audit_logs_handler(
    ctx: McpAuthContext,
    arguments: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    status = arguments.get('status')
    if status is not None:
        if not isinstance(status, str) or status not in _VALID_AUDIT_STATUSES:
            raise ValueError(f'Invalid audit log status: {status}')

    limit = _clamp_limit(arguments.get('limit'), default=20)

    qs = scope_queryset_to_cafes(
        McpAuditLog.objects.select_related('acting_user', 'approved_by', 'cafe'),
        ctx.is_global,
        ctx.allowed_cafe_ids,
    ).order_by('-created_at', '-id')

    if status is not None:
        qs = qs.filter(status=status)

    total = qs.count()
    logs = [
        {
            'id': log.id,
            'created_at': log.created_at.isoformat() if log.created_at else None,
            'tool_name': log.tool_name,
            'status': log.status,
            'acting_user': log.acting_user.username if log.acting_user else None,
            'approved_by': log.approved_by.username if log.approved_by else None,
            'cafe_code': log.cafe.code if log.cafe else None,
            'duration_ms': log.duration_ms,
            'backup_path': log.backup_path,
            'error_message': log.error_message,
        }
        for log in qs[:limit]
    ]

    return {
        'total': total,
        'logs': logs,
    }


def register_status_tools() -> None:
    """Register read-only pending-change and audit log MCP tools."""
    register_tool(
        McpToolSpec(
            name='get_pending_change',
            description='Retrieve status, diff, warnings, and approval URL for a specific MCP pending change proposal.',
            input_schema={
                'type': 'object',
                'properties': {
                    'proposal_id': {'type': 'string', 'description': 'UUID of the pending change proposal.'},
                },
                'required': ['proposal_id'],
            },
            handler=_get_pending_change_handler,
            requires_write=False,
            annotations=dict(_READ_ONLY_ANNOTATIONS),
        )
    )
    register_tool(
        McpToolSpec(
            name='list_pending_changes',
            description='List recent MCP pending change proposals scoped to the caller cafes.',
            input_schema={
                'type': 'object',
                'properties': {
                    'status': {
                        'type': 'string',
                        'enum': sorted(_VALID_PROPOSAL_STATUSES),
                        'description': 'Optional status filter.',
                    },
                    'limit': {'type': 'integer', 'default': 20, 'minimum': 1, 'maximum': 200},
                },
            },
            handler=_list_pending_changes_handler,
            requires_write=False,
            annotations=dict(_READ_ONLY_ANNOTATIONS),
        )
    )
    register_tool(
        McpToolSpec(
            name='list_mcp_audit_logs',
            description='List recent MCP audit log entries scoped to the caller cafes.',
            input_schema={
                'type': 'object',
                'properties': {
                    'limit': {'type': 'integer', 'default': 20, 'minimum': 1, 'maximum': 200},
                    'status': {
                        'type': 'string',
                        'enum': sorted(_VALID_AUDIT_STATUSES),
                        'description': 'Optional status filter.',
                    },
                },
            },
            handler=_list_mcp_audit_logs_handler,
            requires_write=False,
            annotations=dict(_READ_ONLY_ANNOTATIONS),
        )
    )
