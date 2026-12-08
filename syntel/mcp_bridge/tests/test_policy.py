from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.contrib.sessions.models import Session
from django.db import models
from django.utils import timezone
from rest_framework.authtoken.models import Token, TokenProxy

from mcp_bridge.models import (
    McpApiKey,
    McpAuditLog,
    McpOAuthClient,
    McpOAuthCode,
    McpOAuthToken,
    McpPendingChange,
    McpSettings,
)
from mcp_bridge.policy import (
    SENIOR_ROLES,
    SENSITIVE_FIELD_NAMES,
    TIER_2_DOMAIN_MODELS,
    TIER_3_CATALOG_MODELS,
    TIER_3_PRODUCT_RECIPE_MODELS,
    TIER_BLOCKED,
    TIER_CONTROLLED_WRITE,
    TIER_DOMAIN_ONLY,
    TIER_READ_ONLY,
    get_model_by_name,
    get_model_tier,
    is_senior_mcp_user,
    is_sensitive_field,
    is_table_blocked,
    list_accessible_models,
    model_supports_deactivate,
    redact_record_dict,
    resolve_allowed_cafes,
    resolve_cafe_for_operation,
    scope_queryset_to_cafes,
)
from purchases.models import (
    ActivityLog,
    AssetAudit,
    AssetAuditItem,
    AssetCatalog,
    AssetCategory,
    Cafe,
    Category,
    CogsReport,
    CogsReportLine,
    Debt,
    DebtPayment,
    Department,
    DepartmentAssetStock,
    Invoice,
    InvoiceIssue,
    InvoiceItem,
    KukerItem,
    KukerRecipeLine,
    MenuSection,
    Payment,
    PaymentAccount,
    PaymentAllocation,
    PaymentLocation,
    PaymentType,
    PeriodInventoryCount,
    PeriodWarehouseAuditMode,
    PriceHistory,
    Product,
    PurchaseDraft,
    PurchaseDraftItem,
    PurchaseItem,
    PurchaseOrder,
    PurchaseOrderItem,
    PurchaseRequest,
    ReconciliationPeriod,
    StockItem,
    StockRequest,
    StockRequestItem,
    StockTransaction,
    Supplier,
    SupplierEvaluation,
    Unit,
    Warehouse,
    WarehouseRequest,
    WarehouseRequestItem,
    WarehouseVoucher,
    WarehouseVoucherItem,
    OfficerAssignment,
)

User = get_user_model()


class TestConstants:
    def test_tier_and_role_constants(self):
        assert TIER_BLOCKED == 'blocked'
        assert TIER_READ_ONLY == 'read_only'
        assert TIER_DOMAIN_ONLY == 'domain_only'
        assert TIER_CONTROLLED_WRITE == 'controlled_write'
        assert SENIOR_ROLES == frozenset({'ceo', 'manager', 'admin'})
        assert SENSITIVE_FIELD_NAMES == frozenset({
            'password',
            'key_hash',
            'token_hash',
            'secret',
            'client_secret_hash',
            'session_data',
            'access_token_hash',
            'refresh_token_hash',
            'code_hash',
        })
        assert TIER_2_DOMAIN_MODELS == frozenset({
            'WarehouseVoucher',
            'WarehouseVoucherItem',
            'StockItem',
        })
        assert TIER_3_CATALOG_MODELS == frozenset({
            'Category',
            'Unit',
            'Supplier',
            'Department',
            'Warehouse',
            'PaymentLocation',
            'PaymentType',
            'PaymentAccount',
            'MenuSection',
            'AssetCategory',
            'AssetCatalog',
        })
        assert TIER_3_PRODUCT_RECIPE_MODELS == frozenset({
            'Product',
            'KukerItem',
            'KukerRecipeLine',
        })


class TestModelTiersAndLookup:
    @pytest.mark.parametrize('model', [
        Session,
        Permission,
        Group,
        ContentType,
        LogEntry,
        Token,
        TokenProxy,
        McpApiKey,
        McpOAuthCode,
        McpOAuthToken,
        McpOAuthClient,
        McpSettings,
    ])
    def test_tier_0_blocked_models(self, model):
        assert get_model_tier(model) == TIER_BLOCKED

    @pytest.mark.parametrize('model', [
        WarehouseVoucher,
        WarehouseVoucherItem,
        StockItem,
    ])
    def test_tier_2_domain_only_models(self, model):
        assert get_model_tier(model) == TIER_DOMAIN_ONLY

    @pytest.mark.parametrize('model', [
        Product,
        KukerItem,
        KukerRecipeLine,
        Category,
        Unit,
        Supplier,
        Department,
        Warehouse,
        PaymentLocation,
        PaymentType,
        PaymentAccount,
        MenuSection,
        AssetCategory,
        AssetCatalog,
    ])
    def test_tier_3_controlled_write_models(self, model):
        assert get_model_tier(model) == TIER_CONTROLLED_WRITE

    @pytest.mark.parametrize('model', [
        StockTransaction,
        Invoice,
        Payment,
        Debt,
        PurchaseRequest,
        User,
        Cafe,
        McpAuditLog,
        McpPendingChange,
    ])
    def test_tier_1_read_only_models(self, model):
        assert get_model_tier(model) == TIER_READ_ONLY

    def test_unknown_future_model_defaults_to_read_only(self):
        class FutureLedgerEntry(models.Model):
            class Meta:
                app_label = 'purchases'
                managed = False

        assert get_model_tier(FutureLedgerEntry) == TIER_READ_ONLY

    def test_django_migrations_table_model_is_blocked(self):
        class MigrationRecorderModel(models.Model):
            class Meta:
                app_label = 'migrations'
                db_table = 'django_migrations'
                managed = False

        assert get_model_tier(MigrationRecorderModel) == TIER_BLOCKED

    def test_get_model_by_name_case_insensitive_and_app_qualified(self):
        assert get_model_by_name('product') is Product
        assert get_model_by_name('Product') is Product
        assert get_model_by_name('purchases.product') is Product
        assert get_model_by_name('mcp_bridge.mcpauditlog') is McpAuditLog
        assert get_model_by_name('McpPendingChange') is McpPendingChange

    @pytest.mark.parametrize('bad_name', [
        '',
        '   ',
        'NonExistentModel',
        'McpApiKey',
        'mcp_bridge.McpApiKey',
        'McpOAuthToken',
        'McpOAuthCode',
        'McpOAuthClient',
        'McpSettings',
        'Session',
        'auth.Permission',
    ])
    def test_get_model_by_name_rejects_unknown_and_blocked(self, bad_name):
        with pytest.raises(ValueError):
            get_model_by_name(bad_name)

    def test_list_accessible_models_excludes_blocked_and_is_sorted(self):
        accessible = list_accessible_models()
        names = [m.__name__ for m in accessible]
        assert names == sorted(names)
        assert 'Product' in names
        assert 'McpAuditLog' in names
        assert 'McpPendingChange' in names
        for blocked in ('McpApiKey', 'McpOAuthCode', 'McpOAuthToken', 'McpOAuthClient', 'McpSettings'):
            assert blocked not in names
        for m in accessible:
            assert m._meta.app_label in ('purchases', 'mcp_bridge')
            assert get_model_tier(m) != TIER_BLOCKED


class TestTableBlockingAndRedaction:
    @pytest.mark.parametrize('table_name', [
        'django_migrations',
        'DJANGO_MIGRATIONS',
        'django_session',
        'authtoken_token',
        'auth_permission',
        'auth_group',
        'django_content_type',
        'django_admin_log',
        'mcp_bridge_mcpapikey',
        'mcp_bridge_mcpoauthcode',
        'mcp_bridge_mcpoauthtoken',
        'mcp_bridge_mcpoauthclient',
        'mcp_bridge_mcpsettings',
    ])
    def test_is_table_blocked_true(self, table_name):
        assert is_table_blocked(table_name) is True

    @pytest.mark.parametrize('table_name', [
        'purchases_product',
        'purchases_invoice',
        'mcp_bridge_mcpauditlog',
        'mcp_bridge_mcppendingchange',
    ])
    def test_is_table_blocked_false(self, table_name):
        assert is_table_blocked(table_name) is False

    @pytest.mark.parametrize('field_name', [
        'password',
        'PASSWORD',
        'key_hash',
        'token_hash',
        'secret',
        'client_secret_hash',
        'session_data',
        'access_token_hash',
        'refresh_token_hash',
        'code_hash',
        'db_password',
        'api_secret',
        'oauth_token_hash',
        'backup_key_hash',
        'webhook_secret_hash',
    ])
    def test_is_sensitive_field_true(self, field_name):
        assert is_sensitive_field(field_name) is True

    @pytest.mark.parametrize('field_name', ['username', 'name', 'email', 'expected_state_hash', 'price'])
    def test_is_sensitive_field_false(self, field_name):
        assert is_sensitive_field(field_name) is False

    def test_redact_record_dict_removes_sensitive_keys_non_mutating(self):
        original = {
            'id': 1,
            'username': 'ali',
            'password': 'hashed-value',
            'api_secret': 'top-secret',
            'expected_state_hash': 'ok',
            'nested': {'token_hash': 'abc', 'note': 'keep'},
        }
        redacted = redact_record_dict(original)
        assert redacted == {
            'id': 1,
            'username': 'ali',
            'expected_state_hash': 'ok',
            'nested': {'note': 'keep'},
        }
        assert 'password' in original

    def test_model_supports_deactivate(self):
        assert model_supports_deactivate(Product) is True
        assert model_supports_deactivate(Category) is True
        assert model_supports_deactivate(Warehouse) is True
        assert model_supports_deactivate(Cafe) is True
        assert model_supports_deactivate(User) is True
        assert model_supports_deactivate(KukerItem) is False
        assert model_supports_deactivate(KukerRecipeLine) is False
        assert model_supports_deactivate(StockItem) is False
        assert model_supports_deactivate(WarehouseVoucher) is False
        assert model_supports_deactivate(McpAuditLog) is False


@pytest.mark.django_db
class TestUserAccessAndCafeResolution:
    def test_is_senior_mcp_user(self):
        cafe = Cafe.objects.create(name='C1', code='c1')
        assert is_senior_mcp_user(None) is False
        assert is_senior_mcp_user(AnonymousUser()) is False

        su = User.objects.create_superuser(username='su', email='su@x.com', password='p')
        assert is_senior_mcp_user(su) is True

        su_inactive = User.objects.create_superuser(username='su2', email='su2@x.com', password='p', is_active=False)
        assert is_senior_mcp_user(su_inactive) is False

        for role in ('ceo', 'manager', 'admin'):
            u = User.objects.create_user(username=f'u_{role}', password='p', role=role, cafe=cafe)
            assert is_senior_mcp_user(u) is True

        inactive_mgr = User.objects.create_user(username='mgr_off', password='p', role='manager', is_active=False)
        assert is_senior_mcp_user(inactive_mgr) is False

        for role in ('requester', 'purchasing', 'warehouse', 'accounting', 'finance_manager'):
            u = User.objects.create_user(username=f'u_{role}', password='p', role=role, cafe=cafe)
            assert is_senior_mcp_user(u) is False

    def test_resolve_allowed_cafes_global_and_restricted(self):
        c1 = Cafe.objects.create(name='C1', code='c1')
        c2 = Cafe.objects.create(name='C2', code='c2')

        # Global-capable: superuser (even if cafe is set)
        su = User.objects.create_superuser(username='su_g', email='s@x.com', password='p', cafe=c1)
        assert resolve_allowed_cafes(su, None) == (True, [])
        assert resolve_allowed_cafes(su, []) == (True, [])
        assert resolve_allowed_cafes(su, [c2.id, c1.id, c2.id]) == (False, sorted([c1.id, c2.id]))

        # Global-capable: cafe=None and role in CAFE_SELECTION_ROLES
        ceo_global = User.objects.create_user(username='ceo_g', password='p', role='ceo', cafe=None)
        assert resolve_allowed_cafes(ceo_global, None) == (True, [])
        assert resolve_allowed_cafes(ceo_global, [c2.id]) == (False, [c2.id])

        # Restricted: manager pinned to c1 cannot expand to c2
        mgr_c1 = User.objects.create_user(username='mgr_c1', password='p', role='manager', cafe=c1)
        assert resolve_allowed_cafes(mgr_c1, None) == (False, [c1.id])
        assert resolve_allowed_cafes(mgr_c1, [c2.id]) == (False, [])
        assert resolve_allowed_cafes(mgr_c1, [c1.id, c2.id]) == (False, [c1.id])

        # Restricted: user with cafe=None and non-selection role has no cafes
        req_no_cafe = User.objects.create_user(username='req0', password='p', role='requester', cafe=None)
        assert resolve_allowed_cafes(req_no_cafe, None) == (False, [])
        assert resolve_allowed_cafes(req_no_cafe, [c1.id]) == (False, [])

    def test_resolve_allowed_cafes_restricted_user_string_explicit_ids(self):
        c1 = Cafe.objects.create(name='S1', code='s1')
        c2 = Cafe.objects.create(name='S2', code='s2')
        mgr_c1 = User.objects.create_user(username='mgr_str', password='p', role='manager', cafe=c1)

        assert resolve_allowed_cafes(mgr_c1, [str(c1.id)]) == (False, [c1.id])
        assert resolve_allowed_cafes(mgr_c1, [str(c2.id)]) == (False, [])
        assert resolve_allowed_cafes(mgr_c1, [str(c1.id), str(c2.id)]) == (False, [c1.id])

    def test_resolve_cafe_for_operation(self):
        c1 = Cafe.objects.create(name='Active', code='active_cafe', is_active=True)
        Cafe.objects.create(name='Inactive', code='inactive_cafe', is_active=False)

        assert resolve_cafe_for_operation('active_cafe', is_global=True, allowed_cafe_ids=[]) == c1
        assert resolve_cafe_for_operation('active_cafe', is_global=False, allowed_cafe_ids=[c1.id]) == c1

        with pytest.raises(ValueError):
            resolve_cafe_for_operation('missing_cafe', is_global=True, allowed_cafe_ids=[])

        with pytest.raises(ValueError):
            resolve_cafe_for_operation('inactive_cafe', is_global=True, allowed_cafe_ids=[])

        with pytest.raises(PermissionError):
            resolve_cafe_for_operation('active_cafe', is_global=False, allowed_cafe_ids=[99999])


@pytest.mark.django_db
class TestScopeQuerysetToCafes:
    def _seed_two_cafes(self):
        c1 = Cafe.objects.create(name='Cafe One', code='c1')
        c2 = Cafe.objects.create(name='Cafe Two', code='c2')
        u1 = User.objects.create_user(username='u1', password='p', role='manager', cafe=c1)
        u2 = User.objects.create_user(username='u2', password='p', role='manager', cafe=c2)
        dept1 = Department.objects.create(name='Kitchen', cafe=c1)
        dept2 = Department.objects.create(name='Kitchen', cafe=c2)
        wh1 = Warehouse.objects.create(name='WH1', code='WH1', cafe=c1)
        wh2 = Warehouse.objects.create(name='WH2', code='WH2', cafe=c2)
        unit1 = Unit.objects.create(name='kg', symbol='kg', cafe=c1)
        unit2 = Unit.objects.create(name='kg', symbol='kg', cafe=c2)
        prod1 = Product.objects.create(name='Beans', unit=unit1, cafe=c1)
        prod2 = Product.objects.create(name='Beans', unit=unit2, cafe=c2)
        prod1_no_wh = Product.objects.create(name='Milk', unit=unit1, cafe=c1)
        prod2_no_wh = Product.objects.create(name='Milk', unit=unit2, cafe=c2)
        sup1 = Supplier.objects.create(name='Sup1', cafe=c1)
        sup2 = Supplier.objects.create(name='Sup2', cafe=c2)
        return {
            'c1': c1, 'c2': c2,
            'u1': u1, 'u2': u2,
            'dept1': dept1, 'dept2': dept2,
            'wh1': wh1, 'wh2': wh2,
            'unit1': unit1, 'unit2': unit2,
            'prod1': prod1, 'prod2': prod2,
            'prod1_no_wh': prod1_no_wh, 'prod2_no_wh': prod2_no_wh,
            'sup1': sup1, 'sup2': sup2,
        }

    def test_direct_and_special_models_scoping(self):
        d = self._seed_two_cafes()
        c1, c2 = d['c1'], d['c2']

        # Cafe & User
        assert list(scope_queryset_to_cafes(Cafe.objects.all(), False, [c1.id])) == [c1]
        assert list(scope_queryset_to_cafes(User.objects.all(), False, [c1.id])) == [d['u1']]

        # Direct cafe FK: Product, InvoiceIssue
        assert set(scope_queryset_to_cafes(Product.objects.all(), False, [c1.id])) == {d['prod1'], d['prod1_no_wh']}
        ii1 = InvoiceIssue.objects.create(name='Issue1', cafe=c1)
        InvoiceIssue.objects.create(name='Issue2', cafe=c2)
        assert list(scope_queryset_to_cafes(InvoiceIssue.objects.all(), False, [c1.id])) == [ii1]

        # Global sees all, unless cafe_code is passed
        assert Product.objects.count() == 4
        assert scope_queryset_to_cafes(Product.objects.all(), True, []).count() == 4
        assert set(scope_queryset_to_cafes(Product.objects.all(), True, [], cafe_code='c2')) == {d['prod2'], d['prod2_no_wh']}

        # Empty allowed_cafe_ids -> qs.none()
        assert scope_queryset_to_cafes(Product.objects.all(), False, []).count() == 0

        # Unauthorized cafe_code -> PermissionError
        with pytest.raises(PermissionError):
            scope_queryset_to_cafes(Product.objects.all(), False, [c1.id], cafe_code='c2')

    def test_inventory_and_voucher_indirect_paths(self):
        d = self._seed_two_cafes()
        c1 = d['c1']

        si1_wh = StockItem.objects.create(product=d['prod1'], warehouse=d['wh1'], quantity=Decimal('5'))
        si1_nowh = StockItem.objects.create(product=d['prod1_no_wh'], warehouse=None, quantity=Decimal('2'))
        si2_wh = StockItem.objects.create(product=d['prod2'], warehouse=d['wh2'], quantity=Decimal('9'))
        si2_nowh = StockItem.objects.create(product=d['prod2_no_wh'], warehouse=None, quantity=Decimal('3'))

        scoped_si = set(scope_queryset_to_cafes(StockItem.objects.all(), False, [c1.id]))
        assert scoped_si == {si1_wh, si1_nowh}
        assert si2_wh not in scoped_si and si2_nowh not in scoped_si

        tx1 = StockTransaction.objects.create(
            stock_item=si1_nowh, transaction_type='in', quantity=Decimal('2'),
            previous_quantity=Decimal('0'), new_quantity=Decimal('2'),
        )
        StockTransaction.objects.create(
            stock_item=si2_wh, transaction_type='in', quantity=Decimal('9'),
            previous_quantity=Decimal('0'), new_quantity=Decimal('9'),
        )
        assert list(scope_queryset_to_cafes(StockTransaction.objects.all(), False, [c1.id])) == [tx1]

        v1 = WarehouseVoucher.objects.create(
            voucher_number='V-1', voucher_type='receipt', cafe=c1, destination_warehouse=d['wh1'],
        )
        v2 = WarehouseVoucher.objects.create(
            voucher_number='V-2', voucher_type='receipt', cafe=d['c2'], destination_warehouse=d['wh2'],
        )
        vi1 = WarehouseVoucherItem.objects.create(voucher=v1, product=d['prod1'], base_quantity=Decimal('1'))
        WarehouseVoucherItem.objects.create(voucher=v2, product=d['prod2'], base_quantity=Decimal('1'))
        assert list(scope_queryset_to_cafes(WarehouseVoucherItem.objects.all(), False, [c1.id])) == [vi1]

    def test_kuker_recipe_line_and_cogs_report_line(self):
        d = self._seed_two_cafes()
        c1, c2 = d['c1'], d['c2']

        raw1 = KukerItem.objects.create(cafe=c1, name='Raw1', key='raw1', kind='raw')
        dish1 = KukerItem.objects.create(cafe=c1, name='Dish1', key='dish1', kind='dish')
        raw2 = KukerItem.objects.create(cafe=c2, name='Raw2', key='raw2', kind='raw')
        dish2 = KukerItem.objects.create(cafe=c2, name='Dish2', key='dish2', kind='dish')

        rl1 = KukerRecipeLine.objects.create(item=dish1, material=raw1, quantity=Decimal('1'))
        KukerRecipeLine.objects.create(item=dish2, material=raw2, quantity=Decimal('1'))
        assert list(scope_queryset_to_cafes(KukerRecipeLine.objects.all(), False, [c1.id])) == [rl1]

        rep1 = CogsReport.objects.create(cafe=c1, period_start=date(2026, 1, 1), period_end=date(2026, 1, 31))
        rep2 = CogsReport.objects.create(cafe=c2, period_start=date(2026, 1, 1), period_end=date(2026, 1, 31))
        crl1 = CogsReportLine.objects.create(report=rep1, item=dish1, qty=Decimal('10'))
        CogsReportLine.objects.create(report=rep2, item=dish2, qty=Decimal('5'))
        assert list(scope_queryset_to_cafes(CogsReportLine.objects.all(), False, [c1.id])) == [crl1]

    def test_invoicing_payments_debts_and_workflow_indirect_paths(self):
        d = self._seed_two_cafes()
        c1, c2 = d['c1'], d['c2']

        inv1 = Invoice.objects.create(
            cafe=c1, invoice_number='INV-1', supplier=d['sup1'],
            due_date=date(2026, 2, 1), total_amount=Decimal('100'),
        )
        inv2 = Invoice.objects.create(
            cafe=c2, invoice_number='INV-2', supplier=d['sup2'],
            due_date=date(2026, 2, 1), total_amount=Decimal('200'),
        )
        ii1 = InvoiceItem.objects.create(
            invoice=inv1, product=d['prod1'], description='Beans', quantity=Decimal('1'), unit_price=Decimal('100'),
        )
        InvoiceItem.objects.create(
            invoice=inv2, product=d['prod2'], description='Beans', quantity=Decimal('1'), unit_price=Decimal('200'),
        )
        assert list(scope_queryset_to_cafes(InvoiceItem.objects.all(), False, [c1.id])) == [ii1]

        pay_single = Payment.objects.create(invoice=inv1, amount=Decimal('50'))
        pay_alloc = Payment.objects.create(amount=Decimal('50'))
        alloc1 = PaymentAllocation.objects.create(payment=pay_alloc, invoice=inv1, amount=Decimal('50'))
        pay_other = Payment.objects.create(invoice=inv2, amount=Decimal('200'))
        PaymentAllocation.objects.create(payment=pay_other, invoice=inv2, amount=Decimal('200'))

        assert set(scope_queryset_to_cafes(Payment.objects.all(), False, [c1.id])) == {pay_single, pay_alloc}
        assert list(scope_queryset_to_cafes(PaymentAllocation.objects.all(), False, [c1.id])) == [alloc1]

        debt1 = Debt.objects.create(company='S1', amount=Decimal('100'), cafe=c1)
        debt2 = Debt.objects.create(company='S2', amount=Decimal('100'), cafe=c2)
        dp1 = DebtPayment.objects.create(debt=debt1, company='S1', amount=Decimal('50'), cafe=None)
        DebtPayment.objects.create(debt=debt2, company='S2', amount=Decimal('50'), cafe=c2)
        assert list(scope_queryset_to_cafes(DebtPayment.objects.all(), False, [c1.id])) == [dp1]

        pr1 = PurchaseRequest.objects.create(cafe=c1, user=d['u1'])
        pr2 = PurchaseRequest.objects.create(cafe=c2, user=d['u2'])
        pi1 = PurchaseItem.objects.create(request=pr1, product=d['prod1'], name='Beans', quantity=Decimal('1'), unit='kg')
        pi2 = PurchaseItem.objects.create(request=pr2, product=d['prod2'], name='Beans', quantity=Decimal('1'), unit='kg')
        assert list(scope_queryset_to_cafes(PurchaseItem.objects.all(), False, [c1.id])) == [pi1]

        al1 = ActivityLog.objects.create(user=d['u1'], request=pr1, action='created')
        ActivityLog.objects.create(user=d['u2'], request=pr2, action='created')
        assert list(scope_queryset_to_cafes(ActivityLog.objects.all(), False, [c1.id])) == [al1]

        oa1 = OfficerAssignment.objects.create(item=pi1, target_role='purchasing')
        OfficerAssignment.objects.create(item=pi2, target_role='purchasing')
        assert list(scope_queryset_to_cafes(OfficerAssignment.objects.all(), False, [c1.id])) == [oa1]

        po1 = PurchaseOrder.objects.create(order_number='PO-1', request=pr1, supplier=d['sup1'])
        po2 = PurchaseOrder.objects.create(order_number='PO-2', request=pr2, supplier=d['sup2'])
        poi1 = PurchaseOrderItem.objects.create(order=po1, request_item=pi1, product=d['prod1'], quantity=Decimal('1'))
        PurchaseOrderItem.objects.create(order=po2, request_item=pi2, product=d['prod2'], quantity=Decimal('1'))
        assert list(scope_queryset_to_cafes(PurchaseOrderItem.objects.all(), False, [c1.id])) == [poi1]

        sr1 = StockRequest.objects.create(purchase_item=pi1, warehouse=d['wh1'])
        sr2 = StockRequest.objects.create(purchase_item=pi2, warehouse=d['wh2'])
        si_sr1 = StockItem.objects.create(product=d['prod1'], warehouse=d['wh1'], quantity=Decimal('5'))
        si_sr2 = StockItem.objects.create(product=d['prod2'], warehouse=d['wh2'], quantity=Decimal('5'))
        sri1 = StockRequestItem.objects.create(stock_request=sr1, stock_item=si_sr1, quantity=Decimal('1'))
        StockRequestItem.objects.create(stock_request=sr2, stock_item=si_sr2, quantity=Decimal('1'))
        assert list(scope_queryset_to_cafes(StockRequestItem.objects.all(), False, [c1.id])) == [sri1]

        wr1 = WarehouseRequest.objects.create(cafe=c1, user=d['u1'])
        wr2 = WarehouseRequest.objects.create(cafe=c2, user=d['u2'])
        wri1 = WarehouseRequestItem.objects.create(warehouse_request=wr1, name='Beans', quantity=Decimal('1'), unit='kg')
        WarehouseRequestItem.objects.create(warehouse_request=wr2, name='Beans', quantity=Decimal('1'), unit='kg')
        assert list(scope_queryset_to_cafes(WarehouseRequestItem.objects.all(), False, [c1.id])) == [wri1]

        pd1 = PurchaseDraft.objects.create(cafe=c1, created_by=d['u1'])
        pd2 = PurchaseDraft.objects.create(cafe=c2, created_by=d['u2'])
        pdi1 = PurchaseDraftItem.objects.create(draft=pd1, name='Beans', quantity=Decimal('1'))
        PurchaseDraftItem.objects.create(draft=pd2, name='Beans', quantity=Decimal('1'))
        assert list(scope_queryset_to_cafes(PurchaseDraftItem.objects.all(), False, [c1.id])) == [pdi1]

        ph1 = PriceHistory.objects.create(product=d['prod1'], price=Decimal('10'))
        PriceHistory.objects.create(product=d['prod2'], price=Decimal('20'))
        assert list(scope_queryset_to_cafes(PriceHistory.objects.all(), False, [c1.id])) == [ph1]

        se1 = SupplierEvaluation.objects.create(supplier=d['sup1'])
        SupplierEvaluation.objects.create(supplier=d['sup2'])
        assert list(scope_queryset_to_cafes(SupplierEvaluation.objects.all(), False, [c1.id])) == [se1]

    def test_assets_and_reconciliation_indirect_paths(self):
        d = self._seed_two_cafes()
        c1, c2 = d['c1'], d['c2']

        ac1 = AssetCategory.objects.create(cafe=c1, name='Eq')
        ac2 = AssetCategory.objects.create(cafe=c2, name='Eq')
        a1 = AssetCatalog.objects.create(cafe=c1, category=ac1, name='Grinder', code='G1')
        a2 = AssetCatalog.objects.create(cafe=c2, category=ac2, name='Grinder', code='G2')

        das1 = DepartmentAssetStock.objects.create(cafe=c1, department=d['dept1'], asset=a1, quantity_healthy=1)
        DepartmentAssetStock.objects.create(cafe=c2, department=d['dept2'], asset=a2, quantity_healthy=1)
        assert list(scope_queryset_to_cafes(DepartmentAssetStock.objects.all(), False, [c1.id])) == [das1]

        au1 = AssetAudit.objects.create(cafe=c1, department=d['dept1'], title='A1')
        au2 = AssetAudit.objects.create(cafe=c2, department=d['dept2'], title='A2')
        aui1 = AssetAuditItem.objects.create(audit=au1, asset=a1)
        AssetAuditItem.objects.create(audit=au2, asset=a2)
        assert list(scope_queryset_to_cafes(AssetAuditItem.objects.all(), False, [c1.id])) == [aui1]

        rp1 = ReconciliationPeriod.objects.create(
            cafe=c1, title='P1', period_start=date(2026, 1, 1), period_end=date(2026, 1, 31),
        )
        rp2 = ReconciliationPeriod.objects.create(
            cafe=c2, title='P2', period_start=date(2026, 1, 1), period_end=date(2026, 1, 31),
        )
        pic1 = PeriodInventoryCount.objects.create(
            period=rp1, phase='opening', scope='warehouse', warehouse=d['wh1'], product=d['prod1'],
            quantity=Decimal('5'), unit='kg',
        )
        PeriodInventoryCount.objects.create(
            period=rp2, phase='opening', scope='warehouse', warehouse=d['wh2'], product=d['prod2'],
            quantity=Decimal('5'), unit='kg',
        )
        assert list(scope_queryset_to_cafes(PeriodInventoryCount.objects.all(), False, [c1.id])) == [pic1]

        pwam1 = PeriodWarehouseAuditMode.objects.create(period=rp1, phase='opening', warehouse=d['wh1'])
        PeriodWarehouseAuditMode.objects.create(period=rp2, phase='opening', warehouse=d['wh2'])
        assert list(scope_queryset_to_cafes(PeriodWarehouseAuditMode.objects.all(), False, [c1.id])) == [pwam1]

    def test_unmapped_model_without_cafe_path_raises_permission_error_when_restricted(self):
        with pytest.raises(PermissionError):
            scope_queryset_to_cafes(ContentType.objects.all(), False, [1])
        with pytest.raises(PermissionError):
            scope_queryset_to_cafes(ContentType.objects.all(), False, [])

    def test_every_accessible_model_has_valid_cafe_scoping_path(self):
        c1 = Cafe.objects.create(name='ScopeCheck', code='scope_check')
        for model in list_accessible_models():
            scoped = scope_queryset_to_cafes(model.objects.all(), False, [c1.id])
            assert list(scoped) == ([] if model is not Cafe else [c1])
