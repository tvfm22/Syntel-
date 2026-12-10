"""Read-only SQL MCP tool delegating to sql_guard.execute_readonly_sql."""
from __future__ import annotations

from typing import Any

from mcp_bridge.auth import McpAuthContext
from mcp_bridge.protocol import McpToolSpec, register_tool
from mcp_bridge.sql_guard import execute_readonly_sql

_READ_ONLY_ANNOTATIONS = {'readOnlyHint': True, 'destructiveHint': False}


def _run_readonly_sql_handler(
    ctx: McpAuthContext,
    arguments: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    sql = arguments.get('sql')
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError('sql is required.')

    params = arguments.get('params')
    limit = arguments.get('limit', 200)
    if limit is None:
        limit = 200

    return execute_readonly_sql(ctx, sql, params=params, limit=limit)


def register_sql_tools() -> None:
    """Register the read-only SQL query MCP tool (global tokens only)."""
    register_tool(
        McpToolSpec(
            name='run_readonly_sql',
            description=(
                'Execute a read-only SELECT/WITH SQL query (restricted to global unrestricted tokens, '
                'capped at MCP_SQL_MAX_ROWS, with blocked tables and secret columns redacted).'
            ),
            input_schema={
                'type': 'object',
                'properties': {
                    'sql': {'type': 'string', 'description': 'Single SELECT or WITH SQL query.'},
                    'params': {
                        'oneOf': [{'type': 'array'}, {'type': 'object'}],
                        'description': 'Optional positional or named query parameters.',
                    },
                    'limit': {'type': 'integer', 'default': 200, 'minimum': 1, 'maximum': 200},
                },
                'required': ['sql'],
            },
            handler=_run_readonly_sql_handler,
            requires_write=False,
            annotations=dict(_READ_ONLY_ANNOTATIONS),
        )
    )
