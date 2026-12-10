import base64
import io
import json
from decimal import Decimal

import openpyxl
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
    Product,
    StockItem,
    Supplier,
    Unit,
    Warehouse,
)

User = get_user_model()

LOCMEM_CACHE = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'mcp-tools-imports-catalog-tests',
    }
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
    c1 = Cafe.objects.create(name='کافه آلفا', code='alpha')
    c2 = Cafe.objects.create(name='کافه بتا', code='beta')
    return c1, c2


@pytest.fixture
def ceo_user(db):
    return User.objects.create_user(
        username='ceo_ic_tools',
        password='super-secret-ceo-password',
        role='ceo',
        cafe=None,
    )


@pytest.fixture
def alpha_manager(db, cafes):
    c1, _ = cafes
    return User.objects.create_user(
        username='mgr_alpha_ic',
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


def _rpc(client, token, method, params=None, msg_id=1):
    body = {'jsonrpc': '2.0', 'id': msg_id, 'method': method}
    if params is not None:
        body['params'] = params
    return client.post(
        '/mcp/',
        data=json.dumps(body),
        content_type='application/json',
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )


def _call_tool(client, token, name, arguments):
    resp = _rpc(client, token, 'tools/call', {'name': name, 'arguments': arguments})
    assert resp.status_code == 200
    payload = resp.json()
    assert 'result' in payload, payload
    return payload['result']


def _make_xlsx_base64(headers: list[str], rows: list[list]) -> str:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(headers)
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return base64.b64encode(buf.getvalue()).decode('ascii')


# ---------------------------------------------------------------------------
# Unit tests for Persian normalization & file parsing helpers
# ---------------------------------------------------------------------------


def test_persian_normalization_and_decimal_parsing():
    from mcp_bridge.tools.imports import (
        MAX_IMPORT_FILE_BYTES,
        normalize_persian_text,
        parse_excel_or_csv_base64,
        parse_localized_decimal,
    )

    assert MAX_IMPORT_FILE_BYTES == 5 * 1024 * 1024
    assert normalize_persian_text('  شير   پرچرب  ') == 'شیر پرچرب'
    assert normalize_persian_text('كيلوگرم') == 'کیلوگرم'
    assert normalize_persian_text('لبنيات') == 'لبنیات'
    assert normalize_persian_text('قائمة ١٢٣ ۴۵۶') == 'قائمه 123 456'
    assert normalize_persian_text('\u200c\ufeffتست\u200b ') == 'تست'

    assert parse_localized_decimal('۱۵۰٬۰۰۰') == Decimal('150000')
    assert parse_localized_decimal('۲۰۰,۰۰۰.۵۰') == Decimal('200000.50')
    assert parse_localized_decimal('١٢٣،٤٥٦') == Decimal('123456')
    assert parse_localized_decimal(12500) == Decimal('12500')

    with pytest.raises(ValueError):
        parse_localized_decimal('not-a-number')

    # Oversized (>5 MB) Base64 rejected
    oversized = base64.b64encode(b'a' * (MAX_IMPORT_FILE_BYTES + 1)).decode('ascii')
    with pytest.raises(ValueError):
        parse_excel_or_csv_base64(oversized, 'csv')

    # Invalid format rejected
    small_b64 = base64.b64encode(b'name\nTest\n').decode('ascii')
    with pytest.raises(ValueError):
        parse_excel_or_csv_base64(small_b64, 'pdf')


# ---------------------------------------------------------------------------
# Tool #10: propose_excel_import
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_tools_registered_with_write_annotations(client, ceo_write_token, ceo_read_token):
    resp = _rpc(client, ceo_write_token, 'tools/list')
    assert resp.status_code == 200
    tools = {t['name']: t for t in resp.json()['result']['tools']}
    assert 'propose_excel_import' in tools
    assert 'propose_catalog_mutation' in tools
    for name in ('propose_excel_import', 'propose_catalog_mutation'):
        assert tools[name]['annotations'] == {
            'readOnlyHint': False,
            'destructiveHint': False,
        }

    # Read-only token must be denied
    res = _call_tool(
        client,
        ceo_read_token,
        'propose_catalog_mutation',
        {
            'model_name': 'Category',
            'cafe_code': 'alpha',
            'action': 'create',
            'records': [{'name': 'نوشیدنی'}],
            'reason': 'تست دسترسی',
        },
    )
    assert res['isError'] is True


@pytest.mark.django_db
def test_excel_import_persian_arabic_normalization_matches_existing_product(
    client, ceo_write_token, ceo_user, cafes
):
    """Review Focus #1: Arabic ي/ك and Persian digits + thousands separator."""
    c1, _ = cafes
    dairy = Category.objects.create(cafe=c1, name='لبنیات')
    kg = Unit.objects.create(cafe=c1, name='کیلوگرم', symbol='kg')
    existing = Product.objects.create(
        cafe=c1,
        name='شیر پرچرب',
        category=dairy,
        unit=kg,
        base_unit_price=Decimal('120000'),
    )

    xlsx_b64 = _make_xlsx_base64(
        headers=['name', 'category', 'unit', 'base_unit_price'],
        rows=[
            ['شير پرچرب', 'لبنيات', 'كيلوگرم', '۱۵۰٬۰۰۰'],
            ['خامه صبحانه', 'لبنيات', 'كيلوگرم', '۲۰۰٬۰۰۰'],
            [None, None, None, None],  # empty row should be skipped
        ],
    )

    result = _call_tool(
        client,
        ceo_write_token,
        'propose_excel_import',
        {
            'cafe_code': 'alpha',
            'target_model': 'Product',
            'file_base64': xlsx_b64,
            'file_format': 'xlsx',
            'reason': 'به‌روزرسانی لیست قیمت لبنیات از اکسل',
        },
    )
    assert result['isError'] is False, result
    sc = result['structuredContent']
    assert sc['status'] == 'pending_approval'
    assert sc['approval_url'].endswith(f"/mcp/approvals/{sc['proposal_id']}/")
    assert sc['summary_counts'] == {
        'total_rows': 2,
        'to_create': 1,
        'to_update': 1,
        'unchanged': 0,
        'errors': 0,
    }
    assert sc['row_errors'] == []

    # Dry-run MUST NOT mutate DB
    existing.refresh_from_db()
    assert existing.base_unit_price == Decimal('120000')
    assert Product.objects.filter(cafe=c1).count() == 1

    # Approve and execute
    pending = execute_pending_change(sc['proposal_id'], ceo_user)
    assert pending.status == 'applied'
    assert pending.backup_path != ''  # requires_backup=True

    # No duplicate created for 'شیر پرچرب'; price updated to 150000; new product created at 200000
    assert Product.objects.filter(cafe=c1).count() == 2
    existing.refresh_from_db()
    assert existing.name == 'شیر پرچرب'
    assert existing.base_unit_price == Decimal('150000')

    cream = Product.objects.get(cafe=c1, name='خامه صبحانه')
    assert cream.category_id == dairy.id
    assert cream.unit_id == kg.id
    assert cream.base_unit_price == Decimal('200000')
    # sync_product should have created/updated raw KukerItem mirrors
    assert KukerItem.objects.filter(cafe=c1, product=existing, kind=KukerItem.KIND_RAW).exists()
    assert KukerItem.objects.filter(cafe=c1, product=cream, kind=KukerItem.KIND_RAW).exists()


@pytest.mark.django_db
def test_excel_import_csv_bom_column_mapping_and_rows_modes(
    client, ceo_write_token, ceo_user, cafes
):
    c1, _ = cafes
    cat = Category.objects.create(cafe=c1, name='قهوه')
    unit = Unit.objects.create(cafe=c1, name='بسته')
    prod = Product.objects.create(
        cafe=c1,
        name='اسپرسو بلند',
        category=cat,
        unit=unit,
        base_unit_price=Decimal('500000'),
    )

    # CSV with UTF-8 BOM and Arabic/Persian column headers
    csv_text = 'نام كالا,قيمت پايه\nاسپرسو بلند,۵۵۰٬۰۰۰\nعربیکا برزیل,۶۰۰٬۰۰۰\n'
    csv_b64 = base64.b64encode(csv_text.encode('utf-8-sig')).decode('ascii')

    # Mode: create_only -> skips existing 'اسپرسو بلند', creates 'عربیکا برزیل'
    res_create = _call_tool(
        client,
        ceo_write_token,
        'propose_excel_import',
        {
            'cafe_code': 'alpha',
            'target_model': 'Product',
            'file_base64': csv_b64,
            'file_format': 'csv',
            'column_mapping': {'نام کالا': 'name', 'قیمت پایه': 'base_unit_price'},
            'mode': 'create_only',
            'reason': 'افزودن کالاهای جدید فقط',
        },
    )
    assert res_create['isError'] is False, res_create
    sc_create = res_create['structuredContent']
    assert sc_create['summary_counts']['to_create'] == 1
    assert sc_create['summary_counts']['to_update'] == 0
    assert sc_create['summary_counts']['unchanged'] == 1

    # Mode: update_only via JSON rows -> updates existing, skips new
    res_update = _call_tool(
        client,
        ceo_write_token,
        'propose_excel_import',
        {
            'cafe_code': 'alpha',
            'target_model': 'Product',
            'rows': [
                {'name': 'اسپرسو بلند', 'base_unit_price': '۵۸۰٬۰۰۰'},
                {'name': 'کالای جدید نادیده‌گرفته‌شده', 'base_unit_price': '۱۰۰٬۰۰۰'},
            ],
            'mode': 'update_only',
            'reason': 'به‌روزرسانی فقط کالاهای موجود',
        },
    )
    assert res_update['isError'] is False, res_update
    sc_update = res_update['structuredContent']
    assert sc_update['summary_counts']['to_create'] == 0
    assert sc_update['summary_counts']['to_update'] == 1
    assert sc_update['summary_counts']['unchanged'] == 1

    execute_pending_change(sc_update['proposal_id'], ceo_user)
    prod.refresh_from_db()
    assert prod.base_unit_price == Decimal('580000')
    assert not Product.objects.filter(cafe=c1, name='کالای جدید نادیده‌گرفته‌شده').exists()

    # No-changes case: does not create empty McpPendingChange
    before_count = McpPendingChange.objects.count()
    res_noop = _call_tool(
        client,
        ceo_write_token,
        'propose_excel_import',
        {
            'cafe_code': 'alpha',
            'target_model': 'Product',
            'rows': [{'name': 'اسپرسو بلند', 'base_unit_price': '580000'}],
            'mode': 'upsert',
            'reason': 'بدون تغییر',
        },
    )
    assert res_noop['isError'] is False
    sc_noop = res_noop['structuredContent']
    assert sc_noop['status'] == 'no_changes'
    assert sc_noop['summary_counts']['unchanged'] == 1
    assert McpPendingChange.objects.count() == before_count


@pytest.mark.django_db
def test_excel_import_row_errors_oversized_and_tier1_rejected(client, ceo_write_token, cafes):
    c1, _ = cafes

    # Row-level validation errors reported cleanly without crashing
    res = _call_tool(
        client,
        ceo_write_token,
        'propose_excel_import',
        {
            'cafe_code': 'alpha',
            'target_model': 'Product',
            'rows': [
                {'name': 'محصول سالم', 'base_unit_price': '۵۰٬۰۰۰'},
                {'name': '', 'base_unit_price': '۱۰٬۰۰۰'},
                {'name': 'محصول قیمت خراب', 'base_unit_price': 'قیمت نامعتبر'},
                {'name': 'محصول دسته ناموجود', 'category': 'دسته وجود ندارد'},
            ],
            'reason': 'تست خطاهای سطح ردیف',
        },
    )
    assert res['isError'] is False, res
    sc = res['structuredContent']
    assert sc['status'] == 'pending_approval'
    assert sc['summary_counts'] == {
        'total_rows': 4,
        'to_create': 1,
        'to_update': 0,
        'unchanged': 0,
        'errors': 3,
    }
    assert len(sc['row_errors']) == 3
    assert [err['row_index'] for err in sc['row_errors']] == [2, 3, 4]

    # Oversized Base64 (>5 MB) rejected
    oversized = base64.b64encode(b'x' * (5 * 1024 * 1024 + 10)).decode('ascii')
    res_big = _call_tool(
        client,
        ceo_write_token,
        'propose_excel_import',
        {
            'cafe_code': 'alpha',
            'target_model': 'Product',
            'file_base64': oversized,
            'file_format': 'csv',
            'reason': 'فایل حجیم',
        },
    )
    assert res_big['isError'] is True

    # Tier-1 (Invoice) and Tier-2 (WarehouseVoucher) rejected
    for forbidden_model in ('Invoice', 'WarehouseVoucher', 'User'):
        res_bad = _call_tool(
            client,
            ceo_write_token,
            'propose_excel_import',
            {
                'cafe_code': 'alpha',
                'target_model': forbidden_model,
                'rows': [{'name': 'hack'}],
                'reason': 'تست مدل غیرمجاز',
            },
        )
        assert res_bad['isError'] is True, f'{forbidden_model} should be rejected'


@pytest.mark.django_db
def test_excel_import_stale_state_hash_raises_conflict(client, ceo_write_token, ceo_user, cafes):
    c1, _ = cafes
    prod = Product.objects.create(cafe=c1, name='شکر سفید', base_unit_price=Decimal('40000'))

    res = _call_tool(
        client,
        ceo_write_token,
        'propose_excel_import',
        {
            'cafe_code': 'alpha',
            'target_model': 'Product',
            'rows': [{'name': 'شکر سفید', 'base_unit_price': '50000'}],
            'reason': 'تغییر قیمت شکر',
        },
    )
    assert res['isError'] is False
    proposal_id = res['structuredContent']['proposal_id']

    # Mutate underlying product out-of-band before approval
    prod.base_unit_price = Decimal('45000')
    prod.save(update_fields=['base_unit_price'])

    with pytest.raises(ProposalConflictError):
        execute_pending_change(proposal_id, ceo_user)


@pytest.mark.django_db
def test_excel_import_kuker_raw_material_and_product_unit_sync(
    client, ceo_write_token, ceo_user, cafes
):
    c1, _ = cafes
    # 1. KukerItem raw material creation via import sets key and syncs Product
    res_raw = _call_tool(
        client,
        ceo_write_token,
        'propose_excel_import',
        {
            'cafe_code': 'alpha',
            'target_model': 'KukerItem',
            'rows': [
                {
                    'name': 'پودر کاکائو هلندی',
                    'kind': 'raw',
                    'out_unit': 'گرم',
                    'price': '۱٬۲۰۰',
                }
            ],
            'reason': 'ورود ماده اولیه کوکر',
        },
    )
    assert res_raw['isError'] is False, res_raw
    execute_pending_change(res_raw['structuredContent']['proposal_id'], ceo_user)
    raw_item = KukerItem.objects.get(cafe=c1, name='پودر کاکائو هلندی')
    assert raw_item.key
    assert raw_item.product is not None
    assert raw_item.product.base_unit_price == Decimal('1200')

    # 2. Product unit change via import triggers sync_product_unit_on_inventory
    kg = Unit.objects.create(cafe=c1, name='کیلوگرم')
    gram = Unit.objects.create(cafe=c1, name='گرم')
    wh = Warehouse.objects.create(cafe=c1, name='انبار مرکزی', code='main-wh')
    prod = Product.objects.create(cafe=c1, name='آرد گندم', unit=kg)
    stock = StockItem.objects.create(
        product=prod,
        warehouse=wh,
        quantity=Decimal('2'),
        unit=kg,
    )

    res_unit = _call_tool(
        client,
        ceo_write_token,
        'propose_excel_import',
        {
            'cafe_code': 'alpha',
            'target_model': 'Product',
            'rows': [{'name': 'آرد گندم', 'unit': 'گرم'}],
            'reason': 'تغییر واحد آرد به گرم',
        },
    )
    assert res_unit['isError'] is False, res_unit
    execute_pending_change(res_unit['structuredContent']['proposal_id'], ceo_user)
    stock.refresh_from_db()
    assert stock.unit_id == gram.id
    assert stock.quantity == Decimal('2000')


# ---------------------------------------------------------------------------
# Tool #11: propose_catalog_mutation
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_catalog_mutation_supplier_create_update_and_deactivate_rules(
    client, ceo_write_token, ceo_user, cafes
):
    c1, _ = cafes

    # 1. Create Supplier
    res_create = _call_tool(
        client,
        ceo_write_token,
        'propose_catalog_mutation',
        {
            'model_name': 'Supplier',
            'cafe_code': 'alpha',
            'action': 'create',
            'records': [
                {
                    'name': 'تامین‌کننده لبنیات پارس',
                    'phone': '02188776655',
                    'supplier_type': 'company',
                }
            ],
            'reason': 'ثبت تامین‌کننده جدید',
        },
    )
    assert res_create['isError'] is False, res_create
    sc_create = res_create['structuredContent']
    assert sc_create['status'] == 'pending_approval'
    assert Supplier.objects.filter(cafe=c1).count() == 0  # dry-run never mutates

    execute_pending_change(sc_create['proposal_id'], ceo_user)
    sup = Supplier.objects.get(cafe=c1, name='تامین‌کننده لبنیات پارس')
    assert sup.phone == '02188776655'

    # 2. Update Supplier
    res_update = _call_tool(
        client,
        ceo_write_token,
        'propose_catalog_mutation',
        {
            'model_name': 'Supplier',
            'cafe_code': 'alpha',
            'action': 'update',
            'records': [{'id': sup.id, 'phone': '02199887766', 'status': 'inactive'}],
            'reason': 'به‌روزرسانی تلفن و وضعیت تامین‌کننده',
        },
    )
    assert res_update['isError'] is False, res_update
    execute_pending_change(res_update['structuredContent']['proposal_id'], ceo_user)
    sup.refresh_from_db()
    assert sup.phone == '02199887766'
    assert sup.status == 'inactive'

    # 3. Deactivate on Supplier MUST be rejected because Supplier has no is_active field
    res_deact_sup = _call_tool(
        client,
        ceo_write_token,
        'propose_catalog_mutation',
        {
            'model_name': 'Supplier',
            'cafe_code': 'alpha',
            'action': 'deactivate',
            'records': [{'id': sup.id}],
            'reason': 'غیرفعال‌سازی تامین‌کننده',
        },
    )
    assert res_deact_sup['isError'] is True


@pytest.mark.django_db
def test_catalog_mutation_category_create_update_deactivate_and_conflict(
    client, ceo_write_token, ceo_user, cafes
):
    c1, _ = cafes

    # Create Category
    res_create = _call_tool(
        client,
        ceo_write_token,
        'propose_catalog_mutation',
        {
            'model_name': 'Category',
            'cafe_code': 'alpha',
            'action': 'create',
            'records': [{'name': 'نوشیدنی سرد', 'description': 'نوشیدنی‌های تابستانی'}],
            'reason': 'افزودن دسته‌بندی نوشیدنی سرد',
        },
    )
    assert res_create['isError'] is False, res_create
    assert Category.objects.filter(cafe=c1, name='نوشیدنی سرد').count() == 0
    execute_pending_change(res_create['structuredContent']['proposal_id'], ceo_user)
    cat = Category.objects.get(cafe=c1, name='نوشیدنی سرد')
    assert cat.is_active is True

    # Update Category + test stale state hash conflict
    res_stale = _call_tool(
        client,
        ceo_write_token,
        'propose_catalog_mutation',
        {
            'model_name': 'Category',
            'cafe_code': 'alpha',
            'action': 'update',
            'records': [{'id': cat.id, 'description': 'توضیح جدید'}],
            'reason': 'ویرایش توضیح دسته',
        },
    )
    assert res_stale['isError'] is False
    stale_id = res_stale['structuredContent']['proposal_id']

    # Out-of-band edit invalidates state hash
    cat.description = 'تغییر همزمان'
    cat.save(update_fields=['description'])
    with pytest.raises(ProposalConflictError):
        execute_pending_change(stale_id, ceo_user)

    # Deactivate Category (supports is_active)
    res_deact = _call_tool(
        client,
        ceo_write_token,
        'propose_catalog_mutation',
        {
            'model_name': 'Category',
            'cafe_code': 'alpha',
            'action': 'deactivate',
            'records': [{'id': cat.id}],
            'reason': 'غیرفعال‌سازی دسته فصلی',
        },
    )
    assert res_deact['isError'] is False, res_deact
    execute_pending_change(res_deact['structuredContent']['proposal_id'], ceo_user)
    cat.refresh_from_db()
    assert cat.is_active is False


@pytest.mark.django_db
def test_catalog_mutation_rejects_forbidden_models_and_cross_cafe(
    client, ceo_write_token, alpha_write_token, cafes
):
    c1, c2 = cafes
    wh_beta = Warehouse.objects.create(cafe=c2, name='انبار بتا', code='beta-wh')

    # Tier-1, Tier-2, User, and Product (not in TIER_3_CATALOG_MODELS) rejected
    for forbidden in ('Invoice', 'WarehouseVoucher', 'User', 'Payment', 'Product'):
        res = _call_tool(
            client,
            ceo_write_token,
            'propose_catalog_mutation',
            {
                'model_name': forbidden,
                'cafe_code': 'alpha',
                'action': 'create',
                'records': [{'name': 'test'}],
                'reason': 'تست مدل غیرمجاز',
            },
        )
        assert res['isError'] is True, f'{forbidden} must be rejected'

    # Cross-cafe access by alpha_manager targeting beta rejected
    res_cross = _call_tool(
        client,
        alpha_write_token,
        'propose_catalog_mutation',
        {
            'model_name': 'Department',
            'cafe_code': 'beta',
            'action': 'create',
            'records': [{'name': 'بار بتا'}],
            'reason': 'تست دسترسی کافه دیگر',
        },
    )
    assert res_cross['isError'] is True

    # Cross-cafe FK reference (alpha Department referencing beta Warehouse) rejected
    res_fk = _call_tool(
        client,
        ceo_write_token,
        'propose_catalog_mutation',
        {
            'model_name': 'Department',
            'cafe_code': 'alpha',
            'action': 'create',
            'records': [{'name': 'بار آلفا', 'warehouse_id': wh_beta.id}],
            'reason': 'تست ارجاع به انبار کافه دیگر',
        },
    )
    assert res_fk['isError'] is True
    assert Department.objects.filter(cafe=c1).count() == 0
