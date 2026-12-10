import json
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings

from mcp_bridge.models import McpApiKey, McpPendingChange
from mcp_bridge.safety import ProposalConflictError, execute_pending_change
from purchases.models import (
    Cafe,
    Category,
    Department,
    KukerItem,
    KukerRecipeLine,
    Product,
    StockItem,
    StockTransaction,
    Unit,
    Warehouse,
    WarehouseVoucher,
    WarehouseVoucherItem,
)
from purchases.services.inventory import finalize_voucher

User = get_user_model()

LOCMEM_CACHE = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'mcp-tools-vouchers-products-tests',
    }
}

EXPECTED_PROPOSAL_TOOLS = {
    'propose_voucher_fix',
    'propose_product_changes',
    'propose_recipe_changes',
}


@pytest.fixture(autouse=True)
def _mcp_settings(tmp_path):
    with override_settings(
        MCP_ENABLED=True,
        DEBUG=True,
        CACHES=LOCMEM_CACHE,
        BACKUPS_DIR=str(tmp_path / 'backups'),
        MCP_RATE_LIMIT_READ_PER_MIN=200,
        MCP_RATE_LIMIT_WRITE_PER_MIN=200,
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
        username='ceo_vp_tools',
        password='super-secret-ceo-password',
        role='ceo',
        cafe=None,
    )


@pytest.fixture
def alpha_manager(db, cafes):
    c1, _ = cafes
    return User.objects.create_user(
        username='mgr_alpha_vp',
        password='super-secret-mgr-password',
        role='manager',
        cafe=c1,
    )


@pytest.fixture
def ceo_write_token(db, ceo_user):
    raw, prefix, digest = McpApiKey.generate_key()
    McpApiKey.objects.create(
        name='CEO Write Key',
        key_prefix=prefix,
        key_hash=digest,
        user=ceo_user,
        scope='read_write',
    )
    return raw


@pytest.fixture
def ceo_read_token(db, ceo_user):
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
def alpha_write_token(db, alpha_manager):
    raw, prefix, digest = McpApiKey.generate_key()
    McpApiKey.objects.create(
        name='Alpha Write Key',
        key_prefix=prefix,
        key_hash=digest,
        user=alpha_manager,
        scope='read_write',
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


def _create_finalized_receipt(cafe, user, warehouse, product, unit, quantity=Decimal('10')):
    voucher = WarehouseVoucher.objects.create(
        cafe=cafe,
        voucher_type='receipt',
        status='submitted',
        voucher_number=f'RCV-{WarehouseVoucher.objects.count() + 1:05d}',
        destination_warehouse=warehouse,
        description='Initial receipt',
        created_by=user,
    )
    WarehouseVoucherItem.objects.create(
        voucher=voucher,
        product=product,
        unit=unit,
        base_quantity=quantity,
        unit_price=Decimal('10000'),
        description='Initial line',
    )
    finalize_voucher(voucher, finalized_by=user)
    voucher.refresh_from_db()
    return voucher


class TestProposalToolRegistration:
    def test_tools_list_includes_proposal_tools_with_expected_annotations(self, client, ceo_write_token):
        data = _rpc_post(client, ceo_write_token, 'tools/list')
        tools = {t['name']: t for t in data['result']['tools']}
        assert EXPECTED_PROPOSAL_TOOLS.issubset(tools.keys())
        for name in EXPECTED_PROPOSAL_TOOLS:
            annotations = tools[name]['annotations']
            assert annotations.get('readOnlyHint') is False
            assert annotations.get('destructiveHint') is False

    def test_read_only_key_cannot_call_proposal_tools(self, client, ceo_read_token, cafes):
        for tool_name in EXPECTED_PROPOSAL_TOOLS:
            result = _call_tool(client, ceo_read_token, tool_name, {'cafe_code': 'alpha'})
            assert result['isError'] is True


class TestProposeVoucherFix:
    def test_edit_finalized_dry_run_then_execute_creates_edit_tx(
        self, client, ceo_write_token, ceo_user, cafes
    ):
        c1, _ = cafes
        wh = Warehouse.objects.create(name='Main WH', code='WH1', cafe=c1)
        kg = Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=c1)
        prod = Product.objects.create(name='Coffee Beans', unit=kg, cafe=c1)

        voucher = _create_finalized_receipt(c1, ceo_user, wh, prod, kg, Decimal('10'))
        stock_item = StockItem.objects.get(product=prod, warehouse=wh)
        assert stock_item.quantity == Decimal('10')
        initial_tx_count = StockTransaction.objects.count()

        result = _call_tool(
            client,
            ceo_write_token,
            'propose_voucher_fix',
            {
                'cafe_code': 'alpha',
                'voucher_id': voucher.id,
                'action': 'edit_finalized',
                'reason': 'Corrected delivered weight from 10 to 12 kg',
                'edits': {
                    'description': 'Corrected receipt',
                    'lines': [
                        {
                            'product_id': prod.id,
                            'unit_id': kg.id,
                            'quantity': '12',
                            'unit_price': '10000',
                            'description': 'Corrected line',
                        }
                    ],
                },
            },
        )
        assert result['isError'] is False, result
        content = result['structuredContent']
        assert content['status'] == 'pending_approval'
        assert '/mcp/approvals/' in content['approval_url']

        # Dry-run MUST NOT mutate DB
        stock_item.refresh_from_db()
        voucher.refresh_from_db()
        assert stock_item.quantity == Decimal('10')
        assert voucher.description == 'Initial receipt'
        assert StockTransaction.objects.count() == initial_tx_count

        # Execute out-of-band approval
        pending = execute_pending_change(content['proposal_id'], ceo_user, ip_address='127.0.0.1')
        assert pending.status == 'applied'
        assert pending.backup_path  # requires_backup=True

        stock_item.refresh_from_db()
        voucher.refresh_from_db()
        assert stock_item.quantity == Decimal('12')
        assert voucher.description == 'Corrected receipt'
        edit_txs = StockTransaction.objects.filter(
            voucher=voucher,
            reference_type='warehouse_voucher_edit',
        )
        assert edit_txs.count() == 1
        assert edit_txs.first().quantity == Decimal('2')

    def test_reverse_finalized_voucher_restores_stock_to_zero(
        self, client, ceo_write_token, ceo_user, cafes
    ):
        c1, _ = cafes
        wh = Warehouse.objects.create(name='Main WH', code='WH1', cafe=c1)
        kg = Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=c1)
        prod = Product.objects.create(name='Sugar', unit=kg, cafe=c1)

        voucher = _create_finalized_receipt(c1, ceo_user, wh, prod, kg, Decimal('8'))
        stock_item = StockItem.objects.get(product=prod, warehouse=wh)
        assert stock_item.quantity == Decimal('8')

        result = _call_tool(
            client,
            ceo_write_token,
            'propose_voucher_fix',
            {
                'cafe_code': 'alpha',
                'voucher_id': voucher.id,
                'action': 'reverse',
                'reason': 'Duplicate receipt entry',
            },
        )
        assert result['isError'] is False, result
        content = result['structuredContent']

        # Dry-run MUST NOT mutate DB
        voucher.refresh_from_db()
        stock_item.refresh_from_db()
        assert voucher.status == 'finalized'
        assert stock_item.quantity == Decimal('8')

        pending = execute_pending_change(content['proposal_id'], ceo_user)
        assert pending.status == 'applied'

        voucher.refresh_from_db()
        stock_item.refresh_from_db()
        assert voucher.status == 'reversed'
        assert voucher.reversed_at is not None
        assert stock_item.quantity == Decimal('0')

    def test_edit_draft_voucher_updates_header_and_lines(
        self, client, ceo_write_token, ceo_user, cafes
    ):
        c1, _ = cafes
        wh1 = Warehouse.objects.create(name='WH 1', code='WH1', cafe=c1)
        wh2 = Warehouse.objects.create(name='WH 2', code='WH2', cafe=c1)
        kg = Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=c1)
        prod = Product.objects.create(name='Milk', unit=kg, cafe=c1)

        draft = WarehouseVoucher.objects.create(
            cafe=c1,
            voucher_type='receipt',
            status='draft',
            voucher_number='RCV-DRAFT-1',
            destination_warehouse=wh1,
            description='Old draft desc',
            created_by=ceo_user,
        )
        WarehouseVoucherItem.objects.create(
            voucher=draft,
            product=prod,
            unit=kg,
            base_quantity=Decimal('5'),
            unit_price=Decimal('2000'),
        )

        result = _call_tool(
            client,
            ceo_write_token,
            'propose_voucher_fix',
            {
                'cafe_code': 'alpha',
                'voucher_id': draft.id,
                'action': 'edit_draft',
                'reason': 'Fix destination warehouse and quantity before submit',
                'edits': {
                    'destination_warehouse_id': wh2.id,
                    'description': 'Updated draft desc',
                    'lines': [
                        {
                            'product_id': prod.id,
                            'unit_id': kg.id,
                            'quantity': '9.5',
                            'unit_price': '2500',
                            'description': 'Updated line',
                        }
                    ],
                },
            },
        )
        assert result['isError'] is False, result
        proposal_id = result['structuredContent']['proposal_id']

        # Dry-run MUST NOT mutate DB
        draft.refresh_from_db()
        assert draft.destination_warehouse_id == wh1.id
        assert draft.items.first().base_quantity == Decimal('5')

        pending = execute_pending_change(proposal_id, ceo_user)
        assert pending.status == 'applied'

        draft.refresh_from_db()
        assert draft.destination_warehouse_id == wh2.id
        assert draft.description == 'Updated draft desc'
        items = list(draft.items.all())
        assert len(items) == 1
        assert items[0].base_quantity == Decimal('9.5')
        assert items[0].unit_price == Decimal('2500')

    def test_concurrent_voucher_edit_triggers_proposal_conflict_with_zero_mutation(
        self, client, ceo_write_token, ceo_user, cafes
    ):
        c1, _ = cafes
        wh = Warehouse.objects.create(name='Main WH', code='WH1', cafe=c1)
        kg = Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=c1)
        prod = Product.objects.create(name='Tea', unit=kg, cafe=c1)

        voucher = _create_finalized_receipt(c1, ceo_user, wh, prod, kg, Decimal('10'))
        stock_item = StockItem.objects.get(product=prod, warehouse=wh)

        result = _call_tool(
            client,
            ceo_write_token,
            'propose_voucher_fix',
            {
                'cafe_code': 'alpha',
                'voucher_id': voucher.id,
                'action': 'edit_finalized',
                'reason': 'Adjust to 15 kg',
                'edits': {
                    'lines': [
                        {
                            'product_id': prod.id,
                            'unit_id': kg.id,
                            'quantity': '15',
                            'unit_price': '10000',
                        }
                    ],
                },
            },
        )
        assert result['isError'] is False
        proposal_id = result['structuredContent']['proposal_id']

        # Concurrent modification between propose and execute
        voucher.description = 'Edited concurrently by another user'
        voucher.save(update_fields=['description'])
        tx_count_before = StockTransaction.objects.count()

        with pytest.raises(ProposalConflictError):
            execute_pending_change(proposal_id, ceo_user)

        stock_item.refresh_from_db()
        assert stock_item.quantity == Decimal('10')
        assert StockTransaction.objects.count() == tx_count_before
        assert McpPendingChange.objects.get(pk=proposal_id).status == 'pending_approval'

    def test_edit_finalized_rejects_missing_or_incompatible_unit_at_proposal_time(
        self, client, ceo_write_token, ceo_user, cafes
    ):
        c1, _ = cafes
        wh = Warehouse.objects.create(name='Main WH', code='WH1', cafe=c1)
        kg = Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=c1)
        piece = Unit.objects.create(name='عدد', symbol='pcs', cafe=c1)
        prod_kg = Product.objects.create(name='Coffee Beans', unit=kg, cafe=c1)
        prod_no_unit = Product.objects.create(name='Unassigned Item', unit=None, cafe=c1)

        voucher = _create_finalized_receipt(c1, ceo_user, wh, prod_kg, kg, Decimal('10'))

        # 1. Missing unit (neither line.unit_id nor prod.unit)
        res_missing = _call_tool(
            client,
            ceo_write_token,
            'propose_voucher_fix',
            {
                'cafe_code': 'alpha',
                'voucher_id': voucher.id,
                'action': 'edit_finalized',
                'reason': 'Switch to product without unit',
                'edits': {
                    'lines': [
                        {
                            'product_id': prod_no_unit.id,
                            'quantity': '5',
                        }
                    ],
                },
            },
        )
        assert res_missing['isError'] is True

        # 2. Incompatible unit (kg product with عدد line unit)
        res_incompat = _call_tool(
            client,
            ceo_write_token,
            'propose_voucher_fix',
            {
                'cafe_code': 'alpha',
                'voucher_id': voucher.id,
                'action': 'edit_finalized',
                'reason': 'Use incompatible unit on kg product',
                'edits': {
                    'lines': [
                        {
                            'product_id': prod_kg.id,
                            'unit_id': piece.id,
                            'quantity': '5',
                        }
                    ],
                },
            },
        )
        assert res_incompat['isError'] is True
        assert McpPendingChange.objects.count() == 0


class TestProposeProductChanges:
    def test_create_update_deactivate_unit_rescale_and_cogs_sync(
        self, client, ceo_write_token, ceo_user, cafes
    ):
        c1, _ = cafes
        wh = Warehouse.objects.create(name='Main WH', code='WH1', cafe=c1)
        cat = Category.objects.create(name='Raw', cafe=c1)
        kg = Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=c1)
        gram = Unit.objects.create(name='گرم', symbol='g', cafe=c1)

        prod_unit = Product.objects.create(
            name='Espresso Bean',
            category=cat,
            unit=kg,
            base_unit_price=Decimal('500'),
            smallest_unit='گرم',
            cafe=c1,
        )
        raw_item = KukerItem.objects.create(
            cafe=c1,
            name='Espresso Bean',
            key='espressobean',
            kind=KukerItem.KIND_RAW,
            product=prod_unit,
            price=Decimal('500'),
            out_unit='گرم',
        )
        stock_item = StockItem.objects.create(
            product=prod_unit,
            warehouse=wh,
            unit=kg,
            quantity=Decimal('12'),
        )
        prod_deact = Product.objects.create(name='Old Syrup', unit=gram, cafe=c1, is_active=True)

        result = _call_tool(
            client,
            ceo_write_token,
            'propose_product_changes',
            {
                'cafe_code': 'alpha',
                'reason': 'Add matcha, switch espresso bean unit kg->g and update price, deactivate old syrup',
                'operations': [
                    {
                        'op': 'create',
                        'data': {
                            'name': 'Matcha Powder',
                            'category_id': cat.id,
                            'unit_id': gram.id,
                            'min_stock': 100,
                            'destination_warehouse_id': wh.id,
                        },
                    },
                    {
                        'op': 'update',
                        'id': prod_unit.id,
                        'data': {
                            'unit_id': gram.id,
                            'base_unit_price': '650',
                        },
                    },
                    {
                        'op': 'deactivate',
                        'id': prod_deact.id,
                    },
                ],
            },
        )
        assert result['isError'] is False, result
        content = result['structuredContent']
        assert content['status'] == 'pending_approval'
        assert content['record_count'] == 3
        assert any('sync_product_unit_on_inventory' in w for w in content['warnings'])
        assert any('sync_product' in w for w in content['warnings'])

        # Dry-run MUST NOT mutate DB
        assert not Product.objects.filter(cafe=c1, name='Matcha Powder').exists()
        stock_item.refresh_from_db()
        assert stock_item.quantity == Decimal('12')
        assert stock_item.unit_id == kg.id
        raw_item.refresh_from_db()
        assert raw_item.price == Decimal('500')
        prod_deact.refresh_from_db()
        assert prod_deact.is_active is True

        # Execute out-of-band approval
        pending = execute_pending_change(content['proposal_id'], ceo_user)
        assert pending.status == 'applied'

        assert Product.objects.filter(cafe=c1, name='Matcha Powder').exists()
        prod_unit.refresh_from_db()
        assert prod_unit.unit_id == gram.id
        assert prod_unit.base_unit_price == Decimal('650')

        # Unit rescale 12 kg -> 12000 g via sync_product_unit_on_inventory
        stock_item.refresh_from_db()
        assert stock_item.unit_id == gram.id
        assert stock_item.quantity == Decimal('12000')

        # COGS sync via sync_product
        raw_item.refresh_from_db()
        assert raw_item.price == Decimal('650')

        prod_deact.refresh_from_db()
        assert prod_deact.is_active is False


class TestProposeRecipeChanges:
    def test_add_update_delete_lines_and_update_raw_item_syncs_product(
        self, client, ceo_write_token, ceo_user, cafes
    ):
        c1, _ = cafes
        gram = Unit.objects.create(name='گرم', symbol='g', cafe=c1)
        milk_prod = Product.objects.create(
            name='Fresh Milk',
            unit=gram,
            base_unit_price=Decimal('50'),
            smallest_unit='میل',
            cafe=c1,
        )
        milk_raw = KukerItem.objects.create(
            cafe=c1,
            name='Fresh Milk',
            key='freshmilk',
            kind=KukerItem.KIND_RAW,
            product=milk_prod,
            price=Decimal('50'),
            out_unit='میل',
        )
        coffee_raw = KukerItem.objects.create(
            cafe=c1,
            name='Espresso Shot',
            key='espressoshot',
            kind=KukerItem.KIND_RAW,
            price=Decimal('400'),
            out_unit='گرم',
        )
        sugar_raw = KukerItem.objects.create(
            cafe=c1,
            name='White Sugar',
            key='whitesugar',
            kind=KukerItem.KIND_RAW,
            price=Decimal('80'),
            out_unit='گرم',
        )
        latte = KukerItem.objects.create(
            cafe=c1,
            name='Latte',
            key='latte',
            kind=KukerItem.KIND_DISH,
            out_qty=Decimal('1'),
            out_unit='عدد',
        )
        line_to_update = KukerRecipeLine.objects.create(
            item=latte,
            material=milk_raw,
            quantity=Decimal('180'),
            unit='میل',
        )
        line_to_delete = KukerRecipeLine.objects.create(
            item=latte,
            material=sugar_raw,
            quantity=Decimal('10'),
            unit='گرم',
        )

        result = _call_tool(
            client,
            ceo_write_token,
            'propose_recipe_changes',
            {
                'cafe_code': 'alpha',
                'reason': 'Update latte recipe and milk raw price',
                'operations': [
                    {
                        'op': 'add_line',
                        'parent_id': latte.id,  # friendly alias for item_id
                        'material_id': coffee_raw.id,
                        'qty': '18',  # friendly alias for quantity
                        'unit': 'گرم',
                    },
                    {
                        'op': 'update_line',
                        'line_id': line_to_update.id,
                        'quantity': '200',
                    },
                    {
                        'op': 'delete_line',
                        'line_id': line_to_delete.id,
                    },
                    {
                        'op': 'update_item',
                        'item_id': milk_raw.id,
                        'data': {'price': '62.5'},
                    },
                ],
            },
        )
        assert result['isError'] is False, result
        content = result['structuredContent']
        assert content['status'] == 'pending_approval'
        assert content['record_count'] == 4

        # Dry-run MUST NOT mutate DB
        assert KukerRecipeLine.objects.filter(item=latte).count() == 2
        line_to_update.refresh_from_db()
        assert line_to_update.quantity == Decimal('180')
        milk_prod.refresh_from_db()
        assert milk_prod.base_unit_price == Decimal('50')

        # Execute out-of-band approval
        pending = execute_pending_change(content['proposal_id'], ceo_user)
        assert pending.status == 'applied'

        assert not KukerRecipeLine.objects.filter(pk=line_to_delete.id).exists()
        line_to_update.refresh_from_db()
        assert line_to_update.quantity == Decimal('200')
        added = KukerRecipeLine.objects.get(item=latte, material=coffee_raw)
        assert added.quantity == Decimal('18')

        milk_raw.refresh_from_db()
        milk_prod.refresh_from_db()
        assert milk_raw.price == Decimal('62.5')
        assert milk_prod.base_unit_price == Decimal('62.5')

    def test_self_reference_recipe_line_rejected(self, client, ceo_write_token, cafes):
        c1, _ = cafes
        dish = KukerItem.objects.create(
            cafe=c1,
            name='Mocha',
            key='mocha',
            kind=KukerItem.KIND_DISH,
        )
        result = _call_tool(
            client,
            ceo_write_token,
            'propose_recipe_changes',
            {
                'cafe_code': 'alpha',
                'reason': 'Invalid self reference',
                'operations': [
                    {
                        'op': 'add_line',
                        'item_id': dish.id,
                        'material_id': dish.id,
                        'quantity': '1',
                    }
                ],
            },
        )
        assert result['isError'] is True
        assert McpPendingChange.objects.count() == 0


class TestCafeIsolation:
    def test_restricted_manager_cannot_propose_changes_for_other_cafe(
        self, client, alpha_write_token, ceo_user, cafes
    ):
        _, c2 = cafes
        wh_beta = Warehouse.objects.create(name='Beta WH', code='BWH', cafe=c2)
        kg_beta = Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=c2)
        prod_beta = Product.objects.create(name='Beta Coffee', unit=kg_beta, cafe=c2)
        voucher_beta = _create_finalized_receipt(c2, ceo_user, wh_beta, prod_beta, kg_beta, Decimal('5'))
        item_beta = KukerItem.objects.create(cafe=c2, name='Beta Dish', key='betadish', kind=KukerItem.KIND_DISH)

        res_voucher = _call_tool(
            client,
            alpha_write_token,
            'propose_voucher_fix',
            {
                'cafe_code': 'beta',
                'voucher_id': voucher_beta.id,
                'action': 'reverse',
                'reason': 'Cross-cafe attempt',
            },
        )
        assert res_voucher['isError'] is True

        res_product = _call_tool(
            client,
            alpha_write_token,
            'propose_product_changes',
            {
                'cafe_code': 'beta',
                'reason': 'Cross-cafe attempt',
                'operations': [{'op': 'deactivate', 'id': prod_beta.id}],
            },
        )
        assert res_product['isError'] is True

        res_recipe = _call_tool(
            client,
            alpha_write_token,
            'propose_recipe_changes',
            {
                'cafe_code': 'beta',
                'reason': 'Cross-cafe attempt',
                'operations': [
                    {'op': 'update_item', 'item_id': item_beta.id, 'data': {'name': 'Hacked'}}
                ],
            },
        )
        assert res_recipe['isError'] is True
        assert McpPendingChange.objects.count() == 0
