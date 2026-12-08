"""Out-of-band safety engine, automatic pre-change backup, and MCP audit logging."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from mcp_bridge.auth import McpAuthContext, require_write_scope
from mcp_bridge.models import McpAuditLog, McpPendingChange, McpSettings
from mcp_bridge.policy import is_senior_mcp_user, redact_record_dict, resolve_allowed_cafes
from purchases.models import Cafe, User
from purchases.views.backups import _sqlite_online_backup


class ProposalConflictError(Exception):
    """Raised when a pending change cannot be applied or rejected due to state conflict."""


ExecutorFn = Callable[[McpPendingChange, User], dict[str, Any]]
StateHashFn = Callable[[dict[str, Any], Cafe | None], str]


@dataclass(frozen=True)
class ProposalHandler:
    """Registered execution and optimistic-concurrency state hash handler for a proposal type."""

    proposal_type: str
    executor: ExecutorFn
    state_hasher: StateHashFn
    requires_backup: bool = False


_PROPOSAL_HANDLERS: dict[str, ProposalHandler] = {}

_AUTO_BACKUP_RECORD_THRESHOLD = 5


def register_proposal_handler(
    proposal_type: str,
    executor: ExecutorFn,
    state_hasher: StateHashFn,
    *,
    requires_backup: bool = False,
) -> None:
    """Register an executor and state hasher for a proposal type."""
    normalized = (proposal_type or '').strip()
    if not normalized:
        raise ValueError('Proposal type cannot be empty.')
    _PROPOSAL_HANDLERS[normalized] = ProposalHandler(
        proposal_type=normalized,
        executor=executor,
        state_hasher=state_hasher,
        requires_backup=requires_backup,
    )


def get_proposal_handler(proposal_type: str) -> ProposalHandler | None:
    """Return the registered ProposalHandler for proposal_type, or None."""
    return _PROPOSAL_HANDLERS.get((proposal_type or '').strip())


def compute_canonical_hash(obj: Any) -> str:
    """Return a deterministic SHA-256 hex digest of a JSON-serializable object."""
    serialized = json.dumps(
        obj,
        sort_keys=True,
        ensure_ascii=False,
        default=str,
        separators=(',', ':'),
    )
    return hashlib.sha256(serialized.encode('utf-8')).hexdigest()


def build_approval_url(proposal_id: str | UUID, base_url: str) -> str:
    """Build the out-of-band Django approval URL for a pending change."""
    return f"{base_url.rstrip('/')}/mcp/approvals/{proposal_id}/"


def _normalize_ip(ip_address: str | None) -> str | None:
    """Validate and normalize an IP address for GenericIPAddressField (empty/invalid -> None)."""
    raw = (ip_address or '').strip()
    if not raw:
        return None
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return None


def _ensure_senior_approver(user: User | None) -> None:
    if not is_senior_mcp_user(user):
        raise PermissionError('فقط کاربران ارشد مجاز به تایید یا رد پیشنهاد هستند.')


def _ensure_approver_cafe_access(user: User, cafe: Cafe | None) -> None:
    is_global, allowed_cafe_ids = resolve_allowed_cafes(user, None)
    if cafe is None:
        if not is_global:
            raise PermissionError('تایید پیشنهاد سراسری فقط برای کاربران با دسترسی سراسری مجاز است.')
        return
    if not is_global and cafe.id not in allowed_cafe_ids:
        raise PermissionError('شما دسترسی مجاز به کافه این پیشنهاد را ندارید.')


def create_pending_change(
    ctx: McpAuthContext,
    *,
    proposal_type: str,
    cafe: Cafe | None,
    reason: str,
    human_summary: str,
    payload: dict[str, Any],
    diff: list[dict[str, Any]],
    warnings: list[str],
    record_count: int,
    expected_state_hash: str,
    base_url: str,
) -> dict[str, Any]:
    """Stage a pending change for out-of-band human approval (never mutates domain tables)."""
    require_write_scope(ctx)

    max_batch_rows = int(getattr(settings, 'MCP_MAX_BATCH_ROWS', 500))
    if record_count < 0 or record_count > max_batch_rows:
        raise ValueError(
            f'تعداد رکوردهای پیشنهاد ({record_count}) از سقف مجاز ({max_batch_rows}) بیشتر است.'
        )

    if get_proposal_handler(proposal_type) is None:
        raise ValueError(f'نوع پیشنهاد نامعتبر یا ثبت‌نشده است: {proposal_type}')

    ttl_seconds = int(getattr(settings, 'MCP_PENDING_TTL_SECONDS', 1800))
    expires_at = timezone.now() + timedelta(seconds=ttl_seconds)

    pending = McpPendingChange.objects.create(
        proposal_type=proposal_type,
        cafe=cafe,
        proposed_by=ctx.user,
        api_key=ctx.api_key,
        status='pending_approval',
        reason=reason,
        human_summary=human_summary,
        payload_json=payload,
        diff_json=diff,
        warnings_json=warnings,
        record_count=record_count,
        expected_state_hash=expected_state_hash,
        expires_at=expires_at,
    )

    return {
        'proposal_id': str(pending.id),
        'status': pending.status,
        'expires_at': pending.expires_at.isoformat(),
        'approval_url': build_approval_url(pending.id, base_url),
        'human_summary': pending.human_summary,
        'record_count': pending.record_count,
        'diff': pending.diff_json,
        'warnings': pending.warnings_json,
    }


def create_pre_change_backup(pending: McpPendingChange) -> str:
    """Create an automatic pre-change backup (SQLite online backup or JSON snapshot)."""
    backup_dir = Path(settings.BACKUPS_DIR) / 'mcp_pre_change'
    backup_dir.mkdir(parents=True, exist_ok=True)

    if connection.vendor == 'sqlite':
        db_name = str(connection.settings_dict.get('NAME') or '')
        if db_name and db_name != ':memory:' and not db_name.startswith('file:'):
            src_path = Path(db_name)
            if src_path.is_file():
                target_sqlite = backup_dir / f'{pending.id}.sqlite3'
                _sqlite_online_backup(src_path, target_sqlite)
                return f'mcp_pre_change/{pending.id}.sqlite3'

    target_json = backup_dir / f'{pending.id}.json'
    snapshot = {
        'proposal_id': str(pending.id),
        'proposal_type': pending.proposal_type,
        'cafe_id': pending.cafe_id,
        'created_at': (
            pending.created_at.isoformat() if pending.created_at else timezone.now().isoformat()
        ),
        'diff': pending.diff_json,
        'payload': pending.payload_json,
    }
    target_json.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2, default=str),
        encoding='utf-8',
    )
    return f'mcp_pre_change/{pending.id}.json'


def execute_pending_change(
    proposal_id: str | UUID,
    approving_user: User,
    ip_address: str = '',
) -> McpPendingChange:
    """Execute an approved pending change out-of-band with row lock, hash check, backup, and audit."""
    _ensure_senior_approver(approving_user)

    if McpSettings.get_solo().read_only_mode:
        raise ProposalConflictError('حالت فقط-خواندنی سراسری فعال است.')

    started_at = time.monotonic()
    expired = False

    with transaction.atomic():
        pending = (
            McpPendingChange.objects.select_for_update()
            .select_related('cafe', 'proposed_by', 'api_key')
            .get(pk=proposal_id)
        )

        _ensure_approver_cafe_access(approving_user, pending.cafe)

        if pending.status != 'pending_approval':
            raise ProposalConflictError('این پیشنهاد قبلاً پردازش شده است.')

        now = timezone.now()
        if pending.expires_at <= now:
            pending.status = 'expired'
            pending.resolved_at = now
            pending.save(update_fields=['status', 'resolved_at'])
            expired = True
        else:
            handler = get_proposal_handler(pending.proposal_type)
            if handler is None:
                raise ProposalConflictError(
                    f'پردازشگر ثبت‌شده‌ای برای نوع پیشنهاد «{pending.proposal_type}» یافت نشد.'
                )

            current_hash = handler.state_hasher(pending.payload_json, pending.cafe)
            if current_hash != pending.expected_state_hash:
                raise ProposalConflictError(
                    'داده‌های هدف پس از ثبت پیشنهاد تغییر کرده‌اند؛ لطفاً پیشنهاد جدیدی ایجاد کنید.'
                )

            backup_rel = ''
            if handler.requires_backup or pending.record_count > _AUTO_BACKUP_RECORD_THRESHOLD:
                backup_rel = create_pre_change_backup(pending)

            result = handler.executor(pending, approving_user)
            if result is None:
                result = {}

            resolved_at = timezone.now()
            pending.status = 'applied'
            pending.approved_by = approving_user
            pending.resolved_at = resolved_at
            pending.execution_result_json = result
            pending.backup_path = backup_rel
            pending.save(
                update_fields=[
                    'status',
                    'approved_by',
                    'resolved_at',
                    'execution_result_json',
                    'backup_path',
                ]
            )

            duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
            McpAuditLog.objects.create(
                acting_user=pending.proposed_by,
                approved_by=approving_user,
                api_key=pending.api_key,
                cafe=pending.cafe,
                pending_change=pending,
                tool_name=f'approve:{pending.proposal_type}',
                diff_json=pending.diff_json,
                backup_path=backup_rel,
                status='applied',
                duration_ms=duration_ms,
                ip_address=_normalize_ip(ip_address),
            )

    if expired:
        raise ProposalConflictError('مهلت تایید این پیشنهاد به پایان رسیده است.')

    return pending


def reject_pending_change(
    proposal_id: str | UUID,
    rejecting_user: User,
    rejection_reason: str = '',
    ip_address: str = '',
) -> McpPendingChange:
    """Reject a pending change out-of-band and record an audit log entry."""
    _ensure_senior_approver(rejecting_user)

    started_at = time.monotonic()

    with transaction.atomic():
        pending = (
            McpPendingChange.objects.select_for_update()
            .select_related('cafe', 'proposed_by', 'api_key')
            .get(pk=proposal_id)
        )

        _ensure_approver_cafe_access(rejecting_user, pending.cafe)

        if pending.status != 'pending_approval':
            raise ProposalConflictError('این پیشنهاد قبلاً پردازش شده است.')

        now = timezone.now()
        pending.status = 'rejected'
        pending.approved_by = rejecting_user
        pending.resolved_at = now
        pending.rejection_reason = rejection_reason or ''
        pending.save(
            update_fields=[
                'status',
                'approved_by',
                'resolved_at',
                'rejection_reason',
            ]
        )

        duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
        McpAuditLog.objects.create(
            acting_user=pending.proposed_by,
            approved_by=rejecting_user,
            api_key=pending.api_key,
            cafe=pending.cafe,
            pending_change=pending,
            tool_name=f'reject:{pending.proposal_type}',
            diff_json=pending.diff_json,
            status='rejected',
            duration_ms=duration_ms,
            ip_address=_normalize_ip(ip_address),
        )

    return pending


def record_tool_audit(
    ctx: McpAuthContext,
    tool_name: str,
    arguments: dict[str, Any],
    status: str,
    duration_ms: int,
    cafe: Cafe | None = None,
    error_message: str = '',
) -> McpAuditLog:
    """Persist an append-only MCP tool call audit entry with sensitive keys redacted."""
    return McpAuditLog.objects.create(
        acting_user=ctx.user,
        api_key=ctx.api_key,
        cafe=cafe,
        tool_name=tool_name,
        arguments_redacted=redact_record_dict(arguments or {}),
        status=status,
        duration_ms=max(0, int(duration_ms)),
        ip_address=_normalize_ip(ctx.ip_address),
        error_message=error_message or '',
    )
