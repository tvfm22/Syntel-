import json
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from mcp_bridge.models import McpApiKey, McpAuditLog, McpPendingChange
from purchases.models import (
    Cafe,
    Category,
    Department,
    Product,
    StockItem,
    StockTransaction,
    Unit,
    Warehouse,
    WarehouseVoucher,
    WarehouseVoucherItem,
)

User = get_user_model()

LOCMEM_CACHE = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'mcp-tools-read-tests',
    }
}

EXPECTED_READ_TOOLS = {
    'list_models',
    'describe_model',
    'list_cafes_and_reference_data',
    'query_records',
    'run_readonly_sql',
    'diagnose_vouchers',
    'get_pending_change',
    'list_pending_changes',
    'list_mcp_audit_logs',
}


@pytest.fixture(autouse=True)
def _mcp_settings():
    with override_settings(
        MCP_ENABLED=True,
        DEBUG=True,
        CACHES=LOCMEM_CACHE,
        MCP_RATE_LIMIT_READ_PER_MIN=200,
    ):
        cache.clear()
        yield
        cache.clear()


@pytest.fixture
def cafes(db):
    c1 = Cafe.objects.create(name='Cafe Alpha', code='alpha')
    c2 = Cafe.objects.create(name='Cafe Beta', code='beta')
    return c1, c2


@pytest.fixture
def ceo_user(db):
    return User.objects.create_user(
        username='ceo_read_tools',
        password='super-secret-ceo-password',
        role='ceo',
        cafe=None,
    )


@pytest.fixture
def alpha_manager(db, cafes):
    c1, _ = cafes
    return User.objects.create_user(
        username='mgr_alpha_read',
        password='super-secret-mgr-password',
        role='manager',
        cafe=c1,
    )


@pytest.fixture
def ceo_token(db, ceo_user):
    raw, prefix, digest = McpApiKey.generate_key()
    McpApiKey.objects.create(
        name='CEO Read Key',
        key_prefix=prefix,
        key_hash=digest,
        user=ceo_user,
        scope='read_only',
    )
    return raw


@pytest.fixture
def alpha_token(db, alpha_manager):
    raw, prefix, digest = McpApiKey.generate_key()
    McpApiKey.objects.create(
        name='Alpha Manager Key',
        key_prefix=prefix,
        key_hash=digest,
        user=alpha_manager,
        scope='read_only',
    )
    return raw


def _rpc_post(client, token, method, params=None, msg_id=1):
    payload = {'jsonrpc': '2.0', 'id': msg_id, 'method': method}
    if params is not None:
        payload['params'] = params
    resp = client.post(
        '/mcp/',
        data=json.dumps(payload),
        content_type='application/json',
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert resp.status_code == 200, f'Unexpected status {resp.status_code}: {resp.content}'
    return resp.json()


def _call_tool(client, token, name, arguments=None):
    data = _rpc_post(
        client,
        token,
        'tools/call',
        params={'name': name, 'arguments': arguments or {}},
    )
    assert 'result' in data, f'Expected JSON-RPC result, got: {data}'
    return data['result']


class TestToolsRegistrationAndDiscovery:
    def test_tools_list_includes_all_read_only_tools(self, client, ceo_token):
        data = _rpc_post(client, ceo_token, 'tools/list')
        tools = {t['name']: t for t in data['result']['tools']}
        assert EXPECTED_READ_TOOLS.issubset(tools.keys())
        for name in EXPECTED_READ_TOOLS:
            annotations = tools[name]['annotations']
            assert annotations.get('readOnlyHint') is True
            assert annotations.get('destructiveHint') is False

    def test_list_models_includes_product_and_excludes_mcp_api_key(
        self, client, ceo_token, alpha_token, cafes
    ):
        c1, c2 = cafes
        Product.objects.create(name='Alpha Espresso', cafe=c1)
        Product.objects.create(name='Beta Latte', cafe=c2)

        result = _call_tool(client, ceo_token, 'list_models')
        assert result['isError'] is False
        models_by_name = {m['model_name']: m for m in result['structuredContent']['models']}

        assert 'Product' in models_by_name
        assert 'McpApiKey' not in models_by_name
        assert 'McpOAuthToken' not in models_by_name
        assert models_by_name['Product']['tier'] == 'controlled_write'
        assert models_by_name['Product']['supports_deactivate'] is True
        assert models_by_name['Product']['count'] == 2

        # Scoped manager only sees their cafe's product count
        mgr_result = _call_tool(client, alpha_token, 'list_models')
        assert mgr_result['isError'] is False
        mgr_models = {m['model_name']: m for m in mgr_result['structuredContent']['models']}
        assert mgr_models['Product']['count'] == 1

        # Scoped manager asking for beta cafe gets error
        denied = _call_tool(client, alpha_token, 'list_models', {'cafe_code': 'beta'})
        assert denied['isError'] is True

    def test_describe_model_user_excludes_password_and_blocks_tier0(self, client, ceo_token):
        user_res = _call_tool(client, ceo_token, 'describe_model', {'model_name': 'User'})
        assert user_res['isError'] is False
        payload = user_res['structuredContent']
        assert payload['model_name'] == 'User'
        field_names = {f['name'] for f in payload['fields']}
        assert 'username' in field_names
        assert 'password' not in field_names
        assert 'password' not in user_res['content'][0]['text']

        blocked_res = _call_tool(client, ceo_token, 'describe_model', {'model_name': 'McpApiKey'})
        assert blocked_res['isError'] is True

        product_res = _call_tool(client, ceo_token, 'describe_model', {'model_name': 'Product'})
        assert product_res['isError'] is False
        prod_data = product_res['structuredContent']
        assert prod_data['model_name'] == 'Product'
        assert prod_data['supports_deactivate'] is True
        assert prod_data['tier'] == 'controlled_write'
        assert ['name', 'cafe'] in prod_data['unique_together']

    def test_list_cafes_and_reference_data_scoped(self, client, ceo_token, alpha_token, cafes):
        c1, c2 = cafes
        Warehouse.objects.create(name='Alpha Main', code='A-MAIN', cafe=c1)
        Warehouse.objects.create(name='Beta Main', code='B-MAIN', cafe=c2)
        Department.objects.create(name='Alpha Bar', cafe=c1)
        Department.objects.create(name='Beta Bar', cafe=c2)
        Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=c1)
        Unit.objects.create(name='لیتر', symbol='L', cafe=c2)
        Category.objects.create(name='Coffee', cafe=c1)
        Category.objects.create(name='Dairy', cafe=c2)

        ceo_res = _call_tool(client, ceo_token, 'list_cafes_and_reference_data')
        assert ceo_res['isError'] is False
        ceo_data = ceo_res['structuredContent']
        assert {c['code'] for c in ceo_data['cafes']} == {'alpha', 'beta'}
        assert {w['code'] for w in ceo_data['warehouses']} == {'A-MAIN', 'B-MAIN'}
        assert {d['name'] for d in ceo_data['departments']} == {'Alpha Bar', 'Beta Bar'}
        assert {u['name'] for u in ceo_data['units']} == {'کیلوگرم', 'لیتر'}
        assert {cat['name'] for cat in ceo_data['categories']} == {'Coffee', 'Dairy'}

        ceo_alpha = _call_tool(
            client, ceo_token, 'list_cafes_and_reference_data', {'cafe_code': 'alpha'}
        )
        assert ceo_alpha['isError'] is False
        assert {w['code'] for w in ceo_alpha['structuredContent']['warehouses']} == {'A-MAIN'}

        mgr_res = _call_tool(client, alpha_token, 'list_cafes_and_reference_data')
        assert mgr_res['isError'] is False
        mgr_data = mgr_res['structuredContent']
        assert {c['code'] for c in mgr_data['cafes']} == {'alpha'}
        assert {w['code'] for w in mgr_data['warehouses']} == {'A-MAIN'}
        assert {d['name'] for d in mgr_data['departments']} == {'Alpha Bar'}
        assert {u['name'] for u in mgr_data['units']} == {'کیلوگرم'}
        assert {cat['name'] for cat in mgr_data['categories']} == {'Coffee'}


class TestQueryRecordsTool:
    def test_query_records_filters_search_pagination_and_scoping(
        self, client, ceo_token, alpha_token, cafes
    ):
        c1, c2 = cafes
        Product.objects.create(name='Arabica Bean', cafe=c1, is_active=True, min_stock=10)
        Product.objects.create(name='Robusta Bean', cafe=c1, is_active=False, min_stock=5)
        Product.objects.create(name='Beta Arabica', cafe=c2, is_active=True, min_stock=20)

        # Search + filters + order_by + pagination
        res = _call_tool(
            client,
            ceo_token,
            'query_records',
            {
                'model_name': 'Product',
                'filters': {'is_active': True, 'min_stock__gte': 10},
                'search': 'Arabica',
                'order_by': '-min_stock',
                'limit': 1,
                'offset': 0,
            },
        )
        assert res['isError'] is False
        sc = res['structuredContent']
        assert sc['model_name'] == 'Product'
        assert sc['total'] == 2
        assert sc['limit'] == 1
        assert sc['offset'] == 0
        assert len(sc['records']) == 1
        assert sc['records'][0]['name'] == 'Beta Arabica'

        # Single-cafe manager is strictly scoped to cafe alpha
        mgr_res = _call_tool(
            client,
            alpha_token,
            'query_records',
            {'model_name': 'Product', 'search': 'Arabica'},
        )
        assert mgr_res['isError'] is False
        assert mgr_res['structuredContent']['total'] == 1
        assert mgr_res['structuredContent']['records'][0]['name'] == 'Arabica Bean'

        # Single-cafe manager cannot query cafe beta
        denied = _call_tool(
            client,
            alpha_token,
            'query_records',
            {'model_name': 'Product', 'cafe_code': 'beta'},
        )
        assert denied['isError'] is True

    def test_query_records_redacts_password_and_blocks_password_filter(self, client, ceo_token):
        res = _call_tool(client, ceo_token, 'query_records', {'model_name': 'User'})
        assert res['isError'] is False
        records = res['structuredContent']['records']
        assert len(records) >= 1
        for rec in records:
            assert 'password' not in rec
        assert 'super-secret-ceo-password' not in res['content'][0]['text']

        blocked_filter = _call_tool(
            client,
            ceo_token,
            'query_records',
            {'model_name': 'User', 'filters': {'password__icontains': 'pbkdf2'}},
        )
        assert blocked_filter['isError'] is True

        blocked_field = _call_tool(
            client,
            ceo_token,
            'query_records',
            {'model_name': 'User', 'fields': ['username', 'password']},
        )
        assert blocked_field['isError'] is True


class TestReadOnlySqlTool:
    def test_run_readonly_sql_global_allowed_and_restricted_denied(
        self, client, ceo_token, alpha_token, cafes
    ):
        res = _call_tool(
            client,
            ceo_token,
            'run_readonly_sql',
            {'sql': 'SELECT code, name FROM purchases_cafe ORDER BY code', 'limit': 10},
        )
        assert res['isError'] is False
        sc = res['structuredContent']
        assert sc['row_count'] == 2
        assert [r['code'] for r in sc['rows']] == ['alpha', 'beta']

        # Restricted manager cannot run raw SQL
        denied = _call_tool(
            client,
            alpha_token,
            'run_readonly_sql',
            {'sql': 'SELECT code FROM purchases_cafe'},
        )
        assert denied['isError'] is True

        # Write SQL is rejected even for global CEO
        write_attempt = _call_tool(
            client,
            ceo_token,
            'run_readonly_sql',
            {'sql': 'DELETE FROM purchases_cafe'},
        )
        assert write_attempt['isError'] is True


class TestDiagnoseVouchersTool:
    def test_diagnose_vouchers_detects_all_issue_types(
        self, client, ceo_token, alpha_token, cafes, ceo_user
    ):
        c1, c2 = cafes
        wh1 = Warehouse.objects.create(name='Main WH', code='W1', cafe=c1)
        wh2 = Warehouse.objects.create(name='Bar WH', code='W2', cafe=c1)
        unit_kg = Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=c1)
        unit_liter = Unit.objects.create(name='لیتر', symbol='L', cafe=c1)
        prod = Product.objects.create(name='Coffee Beans', cafe=c1, unit=unit_kg)

        # 1. tx_mismatch: finalized voucher with item but 0 stock_transactions
        v_tx = WarehouseVoucher.objects.create(
            cafe=c1,
            destination_warehouse=wh1,
            voucher_type='receipt',
            status='finalized',
            voucher_number='V-TX-001',
            created_by=ceo_user,
        )
        WarehouseVoucherItem.objects.create(
            voucher=v_tx, product=prod, unit=unit_kg, base_quantity=Decimal('5.0000')
        )

        # 2. invalid_values: same_source_destination + non_positive_quantity + incompatible_unit
        v_invalid = WarehouseVoucher.objects.create(
            cafe=c1,
            source_warehouse=wh1,
            destination_warehouse=wh1,
            voucher_type='transfer',
            status='draft',
            voucher_number='V-INV-001',
            created_by=ceo_user,
        )
        WarehouseVoucherItem.objects.create(
            voucher=v_invalid, product=prod, unit=unit_liter, base_quantity=Decimal('0')
        )

        # 3. stale_pending: draft voucher older than 7 days
        v_stale = WarehouseVoucher.objects.create(
            cafe=c1,
            destination_warehouse=wh2,
            voucher_type='receipt',
            status='submitted',
            voucher_number='V-STALE-001',
            created_by=ceo_user,
        )
        old_time = timezone.now() - timedelta(days=10)
        WarehouseVoucher.objects.filter(pk=v_stale.pk).update(created_at=old_time)

        # 4. possible_duplicate: two non-reversed vouchers within 24h with same type/warehouses/product/qty
        v_dup1 = WarehouseVoucher.objects.create(
            cafe=c1,
            source_warehouse=wh1,
            destination_warehouse=wh2,
            voucher_type='transfer',
            status='finalized',
            voucher_number='V-DUP-001',
            created_by=ceo_user,
        )
        WarehouseVoucherItem.objects.create(
            voucher=v_dup1, product=prod, unit=unit_kg, base_quantity=Decimal('3.0000')
        )
        si = StockItem.objects.create(product=prod, warehouse=wh1, quantity=Decimal('10'), unit=unit_kg)
        StockTransaction.objects.create(
            stock_item=si,
            transaction_type='out',
            quantity=Decimal('3.0000'),
            unit=unit_kg,
            voucher=v_dup1,
            previous_quantity=Decimal('13'),
            new_quantity=Decimal('10'),
        )

        v_dup2 = WarehouseVoucher.objects.create(
            cafe=c1,
            source_warehouse=wh1,
            destination_warehouse=wh2,
            voucher_type='transfer',
            status='finalized',
            voucher_number='V-DUP-002',
            created_by=ceo_user,
        )
        WarehouseVoucherItem.objects.create(
            voucher=v_dup2, product=prod, unit=unit_kg, base_quantity=Decimal('3.0000')
        )
        StockTransaction.objects.create(
            stock_item=si,
            transaction_type='out',
            quantity=Decimal('3.0000'),
            unit=unit_kg,
            voucher=v_dup2,
            previous_quantity=Decimal('10'),
            new_quantity=Decimal('7'),
        )

        res = _call_tool(
            client,
            alpha_token,
            'diagnose_vouchers',
            {'cafe_code': 'alpha', 'stale_days': 7},
        )
        assert res['isError'] is False
        sc = res['structuredContent']
        assert sc['cafe_code'] == 'alpha'
        issue_codes = {f['issue_code'] for f in sc['findings']}

        assert 'tx_mismatch' in issue_codes
        assert 'same_source_destination' in issue_codes
        assert 'non_positive_quantity' in issue_codes
        assert 'incompatible_unit' in issue_codes
        assert 'stale_pending' in issue_codes
        assert 'possible_duplicate' in issue_codes

        # Restricted manager cannot diagnose another cafe
        denied = _call_tool(
            client,
            alpha_token,
            'diagnose_vouchers',
            {'cafe_code': 'beta'},
        )
        assert denied['isError'] is True


class TestStatusAndAuditTools:
    def test_pending_changes_and_audit_logs_are_scoped(
        self, client, ceo_token, alpha_token, cafes, ceo_user, alpha_manager
    ):
        c1, c2 = cafes
        p_alpha = McpPendingChange.objects.create(
            proposal_type='catalog_upsert',
            cafe=c1,
            proposed_by=alpha_manager,
            status='pending_approval',
            reason='Add product',
            human_summary='Create espresso in alpha',
            payload_json={'items': []},
            diff_json=[{'action': 'create', 'name': 'Espresso'}],
            warnings_json=['check unit'],
            record_count=1,
            expected_state_hash='a' * 64,
            expires_at=timezone.now() + timedelta(minutes=30),
        )
        p_beta = McpPendingChange.objects.create(
            proposal_type='catalog_upsert',
            cafe=c2,
            proposed_by=ceo_user,
            status='rejected',
            reason='Other cafe',
            human_summary='Update beta',
            payload_json={'items': []},
            diff_json=[],
            warnings_json=[],
            record_count=1,
            expected_state_hash='b' * 64,
            expires_at=timezone.now() + timedelta(minutes=30),
            rejection_reason='Not needed',
        )

        McpAuditLog.objects.create(
            acting_user=alpha_manager,
            cafe=c1,
            tool_name='list_models',
            status='ok',
            duration_ms=12,
        )
        McpAuditLog.objects.create(
            acting_user=ceo_user,
            cafe=c2,
            tool_name='run_readonly_sql',
            status='ok',
            duration_ms=25,
        )

        # get_pending_change for allowed proposal
        get_res = _call_tool(
            client,
            alpha_token,
            'get_pending_change',
            {'proposal_id': str(p_alpha.id)},
        )
        assert get_res['isError'] is False
        psc = get_res['structuredContent']
        assert psc['proposal_id'] == str(p_alpha.id)
        assert psc['cafe_code'] == 'alpha'
        assert psc['approval_url'].endswith(f'/mcp/approvals/{p_alpha.id}/')
        assert psc['warnings'] == ['check unit']

        # get_pending_change for another cafe's proposal is denied
        denied_get = _call_tool(
            client,
            alpha_token,
            'get_pending_change',
            {'proposal_id': str(p_beta.id)},
        )
        assert denied_get['isError'] is True

        # list_pending_changes scoped for alpha manager
        mgr_list = _call_tool(client, alpha_token, 'list_pending_changes')
        assert mgr_list['isError'] is False
        mgr_ids = {p['proposal_id'] for p in mgr_list['structuredContent']['proposals']}
        assert mgr_ids == {str(p_alpha.id)}

        # list_pending_changes with status filter for CEO
        ceo_rejected = _call_tool(
            client, ceo_token, 'list_pending_changes', {'status': 'rejected'}
        )
        assert ceo_rejected['isError'] is False
        ceo_ids = {p['proposal_id'] for p in ceo_rejected['structuredContent']['proposals']}
        assert ceo_ids == {str(p_beta.id)}

        # list_mcp_audit_logs scoped for alpha manager
        mgr_logs = _call_tool(client, alpha_token, 'list_mcp_audit_logs', {'limit': 20})
        assert mgr_logs['isError'] is False
        logs = mgr_logs['structuredContent']['logs']
        assert len(logs) >= 1
        assert all(log['cafe_code'] == 'alpha' for log in logs)

        # list_mcp_audit_logs for CEO sees both cafes
        ceo_logs = _call_tool(client, ceo_token, 'list_mcp_audit_logs', {'limit': 20})
        assert ceo_logs['isError'] is False
        cafe_codes = {log['cafe_code'] for log in ceo_logs['structuredContent']['logs']}
        assert 'alpha' in cafe_codes
        assert 'beta' in cafe_codes
