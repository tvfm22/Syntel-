import json
import sqlite3
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.utils import timezone

from mcp_bridge.auth import McpAuthContext, McpAuthError
from mcp_bridge.models import McpApiKey, McpAuditLog, McpPendingChange, McpSettings
from mcp_bridge.safety import (
    ProposalConflictError,
    build_approval_url,
    compute_canonical_hash,
    create_pending_change,
    create_pre_change_backup,
    execute_pending_change,
    get_proposal_handler,
    record_tool_audit,
    register_proposal_handler,
    reject_pending_change,
)
from purchases.models import Cafe

User = get_user_model()


@pytest.fixture
def cafes(db):
    c1 = Cafe.objects.create(name='Cafe Alpha', code='alpha')
    c2 = Cafe.objects.create(name='Cafe Beta', code='beta')
    return c1, c2


@pytest.fixture
def ceo_user(db):
    return User.objects.create_user(username='ceo_safety', password='pw', role='ceo', cafe=None)


@pytest.fixture
def manager_alpha(db, cafes):
    c1, _ = cafes
    return User.objects.create_user(username='mgr_alpha', password='pw', role='manager', cafe=c1)


@pytest.fixture
def manager_beta(db, cafes):
    _, c2 = cafes
    return User.objects.create_user(username='mgr_beta', password='pw', role='manager', cafe=c2)


@pytest.fixture
def requester_alpha(db, cafes):
    c1, _ = cafes
    return User.objects.create_user(username='req_alpha', password='pw', role='requester', cafe=c1)


@pytest.fixture
def write_ctx(db, ceo_user):
    _, prefix, digest = McpApiKey.generate_key()
    api_key = McpApiKey.objects.create(
        name='safety-key',
        key_prefix=prefix,
        key_hash=digest,
        user=ceo_user,
        scope='read_write',
    )
    return McpAuthContext(
        user=ceo_user,
        scope='read_write',
        is_global=True,
        allowed_cafe_ids=[],
        api_key=api_key,
        oauth_token=None,
        ip_address='192.168.1.50',
    )


@pytest.fixture
def read_only_ctx(db, ceo_user):
    return McpAuthContext(
        user=ceo_user,
        scope='read_only',
        is_global=True,
        allowed_cafe_ids=[],
        api_key=None,
        oauth_token=None,
        ip_address='192.168.1.51',
    )


def test_compute_canonical_hash_deterministic_and_handles_decimals():
    h1 = compute_canonical_hash({'b': Decimal('12.50'), 'a': [1, 2]})
    h2 = compute_canonical_hash({'a': [1, 2], 'b': Decimal('12.50')})
    assert h1 == h2
    assert len(h1) == 64


def test_build_approval_url_normalizes_trailing_slash():
    url = build_approval_url('1234-5678', 'https://syntel.example.com/')
    assert url == 'https://syntel.example.com/mcp/approvals/1234-5678/'


@pytest.mark.django_db
class TestCreatePendingChange:
    def test_creates_proposal_and_returns_approval_url(self, write_ctx, cafes):
        c1, _ = cafes
        register_proposal_handler(
            'test_create_proposal',
            executor=lambda p, u: {'ok': True},
            state_hasher=lambda payload, cafe: compute_canonical_hash(payload),
        )
        assert get_proposal_handler('test_create_proposal') is not None

        payload = {'items': [{'name': 'Sugar'}]}
        expected_hash = compute_canonical_hash(payload)

        result = create_pending_change(
            write_ctx,
            proposal_type='test_create_proposal',
            cafe=c1,
            reason='Add missing catalog item',
            human_summary='افزودن ۱ قلم به کاتالوگ',
            payload=payload,
            diff=[{'action': 'create', 'name': 'Sugar'}],
            warnings=['minor warning'],
            record_count=1,
            expected_state_hash=expected_hash,
            base_url='https://mcp.syntel.ir/',
        )

        assert result['status'] == 'pending_approval'
        assert result['approval_url'] == f"https://mcp.syntel.ir/mcp/approvals/{result['proposal_id']}/"
        assert result['record_count'] == 1
        assert result['human_summary'] == 'افزودن ۱ قلم به کاتالوگ'
        assert result['diff'] == [{'action': 'create', 'name': 'Sugar'}]
        assert result['warnings'] == ['minor warning']

        pending = McpPendingChange.objects.get(pk=result['proposal_id'])
        assert pending.status == 'pending_approval'
        assert pending.cafe == c1
        assert pending.proposed_by == write_ctx.user
        assert pending.api_key == write_ctx.api_key
        assert pending.expected_state_hash == expected_hash

    def test_enforces_write_scope(self, read_only_ctx, cafes):
        c1, _ = cafes
        register_proposal_handler(
            'test_scope_check',
            executor=lambda p, u: {'ok': True},
            state_hasher=lambda payload, cafe: 'h',
        )

        with pytest.raises(McpAuthError) as exc_info:
            create_pending_change(
                read_only_ctx,
                proposal_type='test_scope_check',
                cafe=c1,
                reason='r',
                human_summary='s',
                payload={},
                diff=[],
                warnings=[],
                record_count=1,
                expected_state_hash='h',
                base_url='https://mcp.syntel.ir',
            )
        assert exc_info.value.code == 'insufficient_scope'

    @override_settings(MCP_MAX_BATCH_ROWS=5)
    def test_enforces_max_batch_rows(self, write_ctx, cafes):
        c1, _ = cafes
        register_proposal_handler(
            'test_batch_limit',
            executor=lambda p, u: {'ok': True},
            state_hasher=lambda payload, cafe: 'h',
        )

        with pytest.raises(ValueError):
            create_pending_change(
                write_ctx,
                proposal_type='test_batch_limit',
                cafe=c1,
                reason='bulk',
                human_summary='bulk',
                payload={},
                diff=[],
                warnings=[],
                record_count=6,
                expected_state_hash='h',
                base_url='https://mcp.syntel.ir',
            )

    def test_unknown_proposal_type_raises_value_error(self, write_ctx, cafes):
        c1, _ = cafes
        with pytest.raises(ValueError):
            create_pending_change(
                write_ctx,
                proposal_type='definitely_unregistered_handler_xyz',
                cafe=c1,
                reason='r',
                human_summary='s',
                payload={},
                diff=[],
                warnings=[],
                record_count=1,
                expected_state_hash='h',
                base_url='https://mcp.syntel.ir',
            )


@pytest.mark.django_db
class TestExecutePendingChange:
    def test_stale_state_hash_raises_conflict_without_running_executor(
        self, write_ctx, ceo_user, cafes, tmp_path
    ):
        c1, _ = cafes
        calls = []
        current_state = {'price': 100}

        register_proposal_handler(
            'test_stale_hash',
            executor=lambda p, u: calls.append(p.id) or {'applied': True},
            state_hasher=lambda payload, cafe: compute_canonical_hash(current_state),
            requires_backup=True,
        )

        created = create_pending_change(
            write_ctx,
            proposal_type='test_stale_hash',
            cafe=c1,
            reason='update price',
            human_summary='بروزرسانی قیمت',
            payload={'new_price': 120},
            diff=[{'field': 'price', 'old': 100, 'new': 120}],
            warnings=[],
            record_count=1,
            expected_state_hash=compute_canonical_hash(current_state),
            base_url='https://mcp.syntel.ir',
        )

        # Simulate concurrent external mutation before approval
        current_state['price'] = 110

        with override_settings(BACKUPS_DIR=tmp_path):
            with pytest.raises(ProposalConflictError):
                execute_pending_change(created['proposal_id'], ceo_user, ip_address='10.0.0.1')

        assert calls == []
        pending = McpPendingChange.objects.get(pk=created['proposal_id'])
        assert pending.status == 'pending_approval'
        assert not McpAuditLog.objects.filter(pending_change=pending).exists()

    def test_valid_execution_runs_once_creates_backup_and_blocks_double_execution(
        self, write_ctx, ceo_user, cafes, tmp_path
    ):
        c1, _ = cafes
        calls = []

        def _executor(pending, approver):
            calls.append((pending.id, approver.id))
            return {'updated': 1}

        register_proposal_handler(
            'test_single_exec',
            executor=_executor,
            state_hasher=lambda payload, cafe: compute_canonical_hash({'ok': 1}),
            requires_backup=True,
        )

        created = create_pending_change(
            write_ctx,
            proposal_type='test_single_exec',
            cafe=c1,
            reason='apply once',
            human_summary='اعمال یک‌باره',
            payload={'k': 'v'},
            diff=[{'k': 'v'}],
            warnings=[],
            record_count=1,
            expected_state_hash=compute_canonical_hash({'ok': 1}),
            base_url='https://mcp.syntel.ir',
        )

        with override_settings(BACKUPS_DIR=tmp_path):
            applied = execute_pending_change(created['proposal_id'], ceo_user, ip_address='10.0.0.9')

        assert len(calls) == 1
        assert applied.status == 'applied'
        assert applied.approved_by == ceo_user
        assert applied.resolved_at is not None
        assert applied.execution_result_json == {'updated': 1}
        assert applied.backup_path.startswith('mcp_pre_change/')
        assert (tmp_path / applied.backup_path).is_file()

        audit = McpAuditLog.objects.get(pending_change=applied)
        assert audit.status == 'applied'
        assert audit.acting_user == write_ctx.user
        assert audit.approved_by == ceo_user
        assert audit.api_key == write_ctx.api_key
        assert audit.cafe == c1
        assert audit.tool_name == 'approve:test_single_exec'
        assert audit.backup_path == applied.backup_path
        assert audit.ip_address == '10.0.0.9'

        # Second execution (double-click) must raise ProposalConflictError and not re-run executor
        with override_settings(BACKUPS_DIR=tmp_path):
            with pytest.raises(ProposalConflictError):
                execute_pending_change(created['proposal_id'], ceo_user, ip_address='10.0.0.9')

        assert len(calls) == 1

    def test_automatic_backup_triggers_for_batch_gt_5_and_skips_when_small_and_not_required(
        self, write_ctx, ceo_user, cafes, tmp_path
    ):
        c1, _ = cafes
        register_proposal_handler(
            'test_optional_backup',
            executor=lambda p, u: {'count': p.record_count},
            state_hasher=lambda payload, cafe: 'fixed-hash',
            requires_backup=False,
        )

        small = create_pending_change(
            write_ctx,
            proposal_type='test_optional_backup',
            cafe=c1,
            reason='small',
            human_summary='کوچک',
            payload={'n': 5},
            diff=[],
            warnings=[],
            record_count=5,
            expected_state_hash='fixed-hash',
            base_url='https://mcp.syntel.ir',
        )
        large = create_pending_change(
            write_ctx,
            proposal_type='test_optional_backup',
            cafe=c1,
            reason='large',
            human_summary='بزرگ',
            payload={'n': 6},
            diff=[],
            warnings=[],
            record_count=6,
            expected_state_hash='fixed-hash',
            base_url='https://mcp.syntel.ir',
        )

        with override_settings(BACKUPS_DIR=tmp_path):
            small_applied = execute_pending_change(small['proposal_id'], ceo_user)
            large_applied = execute_pending_change(large['proposal_id'], ceo_user)

        assert small_applied.backup_path == ''
        assert large_applied.backup_path.startswith('mcp_pre_change/')
        assert (tmp_path / large_applied.backup_path).is_file()

    def test_expired_proposal_persists_expired_status_and_raises_conflict(
        self, write_ctx, ceo_user, cafes
    ):
        c1, _ = cafes
        calls = []
        register_proposal_handler(
            'test_expired_handler',
            executor=lambda p, u: calls.append(p.id) or {},
            state_hasher=lambda payload, cafe: 'h',
        )

        created = create_pending_change(
            write_ctx,
            proposal_type='test_expired_handler',
            cafe=c1,
            reason='old',
            human_summary='قدیمی',
            payload={},
            diff=[],
            warnings=[],
            record_count=1,
            expected_state_hash='h',
            base_url='https://mcp.syntel.ir',
        )
        McpPendingChange.objects.filter(pk=created['proposal_id']).update(
            expires_at=timezone.now() - timedelta(seconds=10)
        )

        with pytest.raises(ProposalConflictError):
            execute_pending_change(created['proposal_id'], ceo_user)

        assert calls == []
        pending = McpPendingChange.objects.get(pk=created['proposal_id'])
        assert pending.status == 'expired'
        assert pending.resolved_at is not None

    def test_read_only_mode_blocks_execution(self, write_ctx, ceo_user, cafes):
        c1, _ = cafes
        calls = []
        register_proposal_handler(
            'test_ro_exec',
            executor=lambda p, u: calls.append(p.id) or {},
            state_hasher=lambda payload, cafe: 'h',
        )

        created = create_pending_change(
            write_ctx,
            proposal_type='test_ro_exec',
            cafe=c1,
            reason='r',
            human_summary='s',
            payload={},
            diff=[],
            warnings=[],
            record_count=1,
            expected_state_hash='h',
            base_url='https://mcp.syntel.ir',
        )

        solo = McpSettings.get_solo()
        solo.read_only_mode = True
        solo.save()

        with pytest.raises(ProposalConflictError):
            execute_pending_change(created['proposal_id'], ceo_user)

        assert calls == []
        assert McpPendingChange.objects.get(pk=created['proposal_id']).status == 'pending_approval'

    def test_non_senior_and_wrong_cafe_manager_denied(
        self, write_ctx, requester_alpha, manager_alpha, manager_beta, cafes, tmp_path
    ):
        c1, _ = cafes
        register_proposal_handler(
            'test_authz_exec',
            executor=lambda p, u: {'ok': True},
            state_hasher=lambda payload, cafe: 'h',
        )

        created = create_pending_change(
            write_ctx,
            proposal_type='test_authz_exec',
            cafe=c1,
            reason='r',
            human_summary='s',
            payload={},
            diff=[],
            warnings=[],
            record_count=1,
            expected_state_hash='h',
            base_url='https://mcp.syntel.ir',
        )

        with pytest.raises(PermissionError):
            execute_pending_change(created['proposal_id'], requester_alpha)

        with pytest.raises(PermissionError):
            execute_pending_change(created['proposal_id'], manager_beta)

        with pytest.raises(PermissionError):
            reject_pending_change(created['proposal_id'], requester_alpha)

        with pytest.raises(PermissionError):
            reject_pending_change(created['proposal_id'], manager_beta)

        # Same-cafe manager succeeds
        with override_settings(BACKUPS_DIR=tmp_path):
            applied = execute_pending_change(created['proposal_id'], manager_alpha)
        assert applied.status == 'applied'
        assert applied.approved_by == manager_alpha


@pytest.mark.django_db
class TestPreChangeBackup:
    def test_file_backed_sqlite_creates_sqlite3_backup(self, write_ctx, cafes, tmp_path):
        c1, _ = cafes
        register_proposal_handler(
            'test_sqlite_backup',
            executor=lambda p, u: {},
            state_hasher=lambda payload, cafe: 'h',
        )
        created = create_pending_change(
            write_ctx,
            proposal_type='test_sqlite_backup',
            cafe=c1,
            reason='r',
            human_summary='s',
            payload={'x': 1},
            diff=[{'x': 1}],
            warnings=[],
            record_count=1,
            expected_state_hash='h',
            base_url='https://mcp.syntel.ir',
        )
        pending = McpPendingChange.objects.get(pk=created['proposal_id'])

        src_db = tmp_path / 'source.sqlite3'
        conn = sqlite3.connect(str(src_db))
        conn.execute('CREATE TABLE t (id INTEGER PRIMARY KEY, val TEXT)')
        conn.execute("INSERT INTO t (val) VALUES ('ok')")
        conn.commit()
        conn.close()

        backups_dir = tmp_path / 'backups'
        with override_settings(BACKUPS_DIR=backups_dir):
            with patch.dict(connection.settings_dict, {'NAME': str(src_db)}):
                with patch.object(connection, 'vendor', 'sqlite'):
                    rel_path = create_pre_change_backup(pending)

        assert rel_path == f'mcp_pre_change/{pending.id}.sqlite3'
        backup_file = backups_dir / rel_path
        assert backup_file.is_file()

        check_conn = sqlite3.connect(str(backup_file))
        rows = check_conn.execute('SELECT val FROM t').fetchall()
        check_conn.close()
        assert rows == [('ok',)]

    def test_non_sqlite_or_memory_creates_json_snapshot(self, write_ctx, cafes, tmp_path):
        c1, _ = cafes
        register_proposal_handler(
            'test_json_backup',
            executor=lambda p, u: {},
            state_hasher=lambda payload, cafe: 'h',
        )
        created = create_pending_change(
            write_ctx,
            proposal_type='test_json_backup',
            cafe=c1,
            reason='r',
            human_summary='s',
            payload={'field': 'value'},
            diff=[{'field': 'value'}],
            warnings=[],
            record_count=1,
            expected_state_hash='h',
            base_url='https://mcp.syntel.ir',
        )
        pending = McpPendingChange.objects.get(pk=created['proposal_id'])

        backups_dir = tmp_path / 'backups'
        with override_settings(BACKUPS_DIR=backups_dir):
            with patch.object(connection, 'vendor', 'postgresql'):
                rel_path = create_pre_change_backup(pending)

        assert rel_path == f'mcp_pre_change/{pending.id}.json'
        data = json.loads((backups_dir / rel_path).read_text(encoding='utf-8'))
        assert data['proposal_id'] == str(pending.id)
        assert data['proposal_type'] == 'test_json_backup'
        assert data['cafe_id'] == c1.id
        assert data['diff'] == [{'field': 'value'}]
        assert data['payload'] == {'field': 'value'}


@pytest.mark.django_db
class TestRejectPendingChange:
    def test_reject_sets_status_reason_and_writes_audit_log(self, write_ctx, ceo_user, cafes):
        c1, _ = cafes
        register_proposal_handler(
            'test_reject_handler',
            executor=lambda p, u: {},
            state_hasher=lambda payload, cafe: 'h',
        )
        created = create_pending_change(
            write_ctx,
            proposal_type='test_reject_handler',
            cafe=c1,
            reason='r',
            human_summary='s',
            payload={},
            diff=[{'a': 1}],
            warnings=[],
            record_count=1,
            expected_state_hash='h',
            base_url='https://mcp.syntel.ir',
        )

        rejected = reject_pending_change(
            created['proposal_id'],
            ceo_user,
            rejection_reason='قیمت تایید نشد',
            ip_address='',
        )

        assert rejected.status == 'rejected'
        assert rejected.approved_by == ceo_user
        assert rejected.resolved_at is not None
        assert rejected.rejection_reason == 'قیمت تایید نشد'

        audit = McpAuditLog.objects.get(pending_change=rejected)
        assert audit.status == 'rejected'
        assert audit.approved_by == ceo_user
        assert audit.acting_user == write_ctx.user
        assert audit.ip_address is None

        # Second rejection raises ProposalConflictError
        with pytest.raises(ProposalConflictError):
            reject_pending_change(created['proposal_id'], ceo_user, rejection_reason='again')


@pytest.mark.django_db
class TestRecordToolAudit:
    def test_redacts_sensitive_keys_and_normalizes_empty_ip(self, write_ctx, cafes):
        c1, _ = cafes
        write_ctx.ip_address = ''

        log = record_tool_audit(
            write_ctx,
            tool_name='query_model',
            arguments={
                'model': 'Product',
                'password': 'super-secret-password',
                'token_hash': 'abcdef123456',
                'nested': {
                    'client_secret_hash': 'secret-hash',
                    'safe': 'visible',
                },
            },
            status='ok',
            duration_ms=42,
            cafe=c1,
        )

        assert log.tool_name == 'query_model'
        assert log.status == 'ok'
        assert log.duration_ms == 42
        assert log.cafe == c1
        assert log.ip_address is None
        assert 'password' not in log.arguments_redacted
        assert 'token_hash' not in log.arguments_redacted
        assert 'client_secret_hash' not in log.arguments_redacted['nested']
        assert log.arguments_redacted['model'] == 'Product'
        assert log.arguments_redacted['nested']['safe'] == 'visible'
