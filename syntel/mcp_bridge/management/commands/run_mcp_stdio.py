"""Optional local stdio MCP server runner for senior Syntel users."""
from __future__ import annotations

import json
import sys

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from mcp_bridge.auth import McpAuthContext, McpAuthError
from mcp_bridge.policy import is_senior_mcp_user, resolve_allowed_cafes
from mcp_bridge.protocol import handle_jsonrpc_message
from purchases.models import User


class Command(BaseCommand):
    help = 'Run the Syntel MCP server over newline-delimited JSON-RPC stdin/stdout.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--username',
            required=True,
            help='Senior Syntel username to bind to this stdio MCP session.',
        )
        parser.add_argument(
            '--scope',
            default='read_only',
            choices=['read_only', 'read_write'],
            help='Access scope for this stdio session (default: read_only).',
        )
        parser.add_argument(
            '--base-url',
            default='',
            help='Public base URL used when building out-of-band approval links.',
        )

    def handle(self, *args, **options):
        username = (options['username'] or '').strip()
        scope = options['scope']
        base_url = (
            (options.get('base_url') or '').strip()
            or (getattr(settings, 'MCP_PUBLIC_BASE_URL', '') or '').strip()
            or 'http://localhost:8000'
        ).rstrip('/')

        user = User.objects.filter(username=username).first()
        if user is None:
            raise CommandError(f'کاربر یافت نشد: {username}')
        if not is_senior_mcp_user(user):
            raise CommandError('دسترسی MCP فقط برای کاربران ارشد مجاز است.')

        is_global, allowed_cafe_ids = resolve_allowed_cafes(user, None)
        ctx = McpAuthContext(
            user=user,
            scope=scope,
            is_global=is_global,
            allowed_cafe_ids=allowed_cafe_ids,
            api_key=None,
            oauth_token=None,
            ip_address='127.0.0.1',
        )

        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue

            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                err = {
                    'jsonrpc': '2.0',
                    'id': None,
                    'error': {'code': -32700, 'message': 'Parse error'},
                }
                sys.stdout.write(json.dumps(err, ensure_ascii=False) + '\n')
                sys.stdout.flush()
                continue

            try:
                response = handle_jsonrpc_message(payload, ctx, base_url)
            except McpAuthError as exc:
                msg_id = payload.get('id') if isinstance(payload, dict) else None
                code = -32029 if exc.status_code == 429 else -32001
                response = {
                    'jsonrpc': '2.0',
                    'id': msg_id,
                    'error': {'code': code, 'message': exc.message},
                }

            if response is not None:
                sys.stdout.write(json.dumps(response, ensure_ascii=False, default=str) + '\n')
                sys.stdout.flush()
