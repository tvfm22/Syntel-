# -*- coding: utf-8 -*-
"""Comprehensive 7-scenario test suite for Consumption Control & Inventory Reconciliation."""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import jdatetime
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from purchases.models import (
    Cafe,
    Category,
    CogsReport,
    CogsReportLine,
    Department,
    KukerItem,
    KukerRecipeLine,
    MenuSection,
    OfficerAssignment,
    PeriodInventoryCount,
    PeriodWarehouseAuditMode,
    Product,
    ProductPriceEntry,
    PurchaseItem,
    PurchaseRequest,
    ReconciliationPeriod,
    StockItem,
    StockTransaction,
    Unit,
    User,
    Warehouse,
    WarehouseVoucher,
    WarehouseVoucherItem,
)
from purchases.services.inventory import (
    apply_stock_delta,
    edit_finalized_voucher,
    finalize_voucher,
    next_voucher_number,
    reopen_officer_assignments,
    reverse_voucher,
)
from purchases.services.reconciliation import (
    apply_warehouse_closing_adjustment,
    carry_over_closing_to_opening,
    compute_reconciliation_report,
    get_warehouse_stock_as_of,
)


class ReconciliationBaseTestCase(TestCase):
    def setUp(self):
        self.cafe = Cafe.objects.create(code='rc_cafe', name='کافه تست کنترل مصرف', is_active=True)
        self.other_cafe = Cafe.objects.create(code='rc_other', name='کافه دیگر', is_active=True)

        self.admin = User.objects.create_user(
            username='rc_admin', password='pw', role='admin', cafe=self.cafe, is_superuser=True, is_staff=True
        )
        self.manager = User.objects.create_user(
            username='rc_manager', password='pw', role='manager', cafe=self.cafe
        )
        self.ceo = User.objects.create_user(
            username='rc_ceo', password='pw', role='ceo', cafe=self.cafe
        )
        self.warehouse_user = User.objects.create_user(
            username='rc_wh', password='pw', role='warehouse', cafe=self.cafe
        )
        self.requester = User.objects.create_user(
            username='rc_req', password='pw', role='requester', cafe=self.cafe
        )
        self.purchasing = User.objects.create_user(
            username='rc_purch', password='pw', role='purchasing', cafe=self.cafe
        )
        self.other_admin = User.objects.create_user(
            username='rc_other_admin', password='pw', role='admin', cafe=self.other_cafe
        )

        self.unit_kg = Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=self.cafe)
        self.unit_gram = Unit.objects.create(name='گرم', symbol='g', cafe=self.cafe)
        self.unit_liter = Unit.objects.create(name='لیتر', symbol='L', cafe=self.cafe)
        self.unit_ml = Unit.objects.create(name='میل', symbol='ml', cafe=self.cafe)
        self.unit_pcs = Unit.objects.create(name='عدد', symbol='pcs', cafe=self.cafe)

        self.cat_food = Category.objects.create(
            name='مواد غذایی', cafe=self.cafe, requires_recipe=True, is_active=True
        )
        self.cat_non_recipe = Category.objects.create(
            name='ملزومات و بسته‌بندی', cafe=self.cafe, requires_recipe=False, is_active=True
        )

        self.dept_kitchen = Department.objects.create(
            name='آشپزخانه', cafe=self.cafe, is_active=True, is_recipe_department=True
        )
        self.dept_bar = Department.objects.create(
            name='بار', cafe=self.cafe, is_active=True, is_recipe_department=True
        )
        self.dept_staff = Department.objects.create(
            name='پرسنلی', cafe=self.cafe, is_active=True, is_recipe_department=False
        )

        self.wh_main = Warehouse.objects.create(
            name='انبار مرکزی', code='WH-RC-1', cafe=self.cafe, is_active=True
        )
        self.wh_cold = Warehouse.objects.create(
            name='سردخانه', code='WH-RC-2', cafe=self.cafe, is_active=True
        )

        # Products
        # Coffee: kg / smallest=گرم, 1000 ریال per gram (= 1,000,000 per kg)
        self.prod_coffee = Product.objects.create(
            name='دانه قهوه',
            category=self.cat_food,
            unit=self.unit_kg,
            smallest_unit='گرم',
            base_unit_price=Decimal('1000'),
            cafe=self.cafe,
        )
        ProductPriceEntry.objects.create(
            product=self.prod_coffee,
            cafe=self.cafe,
            entered_amount=Decimal('1000000'),
            entered_unit='کیلوگرم',
            price_per_smallest_unit=Decimal('1000'),
            smallest_unit='گرم',
            recorded_by=self.admin,
        )
        # Milk: liter / smallest=میل, 100 ریال per ml (= 100,000 per liter)
        self.prod_milk = Product.objects.create(
            name='شیر تازه',
            category=self.cat_food,
            unit=self.unit_liter,
            smallest_unit='میل',
            base_unit_price=Decimal('100'),
            cafe=self.cafe,
        )
        # Flour: kg / smallest=گرم, 200 ریال per gram
        self.prod_flour = Product.objects.create(
            name='آرد قنادی',
            category=self.cat_food,
            unit=self.unit_kg,
            smallest_unit='گرم',
            base_unit_price=Decimal('200'),
            cafe=self.cafe,
        )
        # Napkin (non-recipe): عدد, 5000 ریال per piece
        self.prod_napkin = Product.objects.create(
            name='دستمال کاغذی',
            category=self.cat_non_recipe,
            unit=self.unit_pcs,
            smallest_unit='عدد',
            base_unit_price=Decimal('5000'),
            cafe=self.cafe,
        )

        # Kuker items + recipes
        self.raw_coffee = KukerItem.objects.create(
            cafe=self.cafe,
            name='دانه قهوه',
            key='دانهقهوه',
            kind=KukerItem.KIND_RAW,
            out_unit='گرم',
            price=Decimal('1000'),
            product=self.prod_coffee,
            is_custom=True,
        )
        self.raw_milk = KukerItem.objects.create(
            cafe=self.cafe,
            name='شیر تازه',
            key='شیرتازه',
            kind=KukerItem.KIND_RAW,
            out_unit='میل',
            price=Decimal('100'),
            product=self.prod_milk,
            is_custom=True,
        )
        self.raw_flour = KukerItem.objects.create(
            cafe=self.cafe,
            name='آرد قنادی',
            key='آردقنادی',
            kind=KukerItem.KIND_RAW,
            out_unit='گرم',
            price=Decimal('200'),
            product=self.prod_flour,
            is_custom=True,
        )

        self.menu_sec_bar = MenuSection.objects.create(
            cafe=self.cafe, name='منوی بار', kind=MenuSection.KIND_DISH, department=self.dept_bar
        )
        self.menu_sec_kitchen = MenuSection.objects.create(
            cafe=self.cafe, name='منوی آشپزخانه', kind=MenuSection.KIND_DISH, department=self.dept_kitchen
        )
        self.menu_sec_prep = MenuSection.objects.create(
            cafe=self.cafe, name='آماده سازی آشپزخانه', kind=MenuSection.KIND_PREP, department=self.dept_kitchen
        )

        # Prep chain: dough (1000g out -> 800g flour) -> sauce_cake (10 پرس out -> 500g dough + 200ml milk)
        self.prep_dough = KukerItem.objects.create(
            cafe=self.cafe,
            name='خمیر پایه',
            key='خمیرپایه',
            kind=KukerItem.KIND_PREP,
            out_qty=Decimal('1000'),
            out_unit='گرم',
            section=self.menu_sec_prep,
        )
        KukerRecipeLine.objects.create(
            item=self.prep_dough, material=self.raw_flour, quantity=Decimal('800'), unit='گرم'
        )

        self.prep_batter = KukerItem.objects.create(
            cafe=self.cafe,
            name='مایه کیک',
            key='مایهکیک',
            kind=KukerItem.KIND_PREP,
            out_qty=Decimal('10'),
            out_unit='پرس',
            section=self.menu_sec_prep,
        )
        KukerRecipeLine.objects.create(
            item=self.prep_batter, material=self.prep_dough, quantity=Decimal('1'), unit='کیلوگرم'
        )
        KukerRecipeLine.objects.create(
            item=self.prep_batter, material=self.raw_milk, quantity=Decimal('0.5'), unit='لیتر'
        )

        # Dishes:
        # Latte (bar): 20g coffee + 200ml milk
        self.dish_latte = KukerItem.objects.create(
            cafe=self.cafe,
            name='لاته',
            key='لاته',
            kind=KukerItem.KIND_DISH,
            out_qty=Decimal('1'),
            out_unit='پرس',
            section=self.menu_sec_bar,
        )
        KukerRecipeLine.objects.create(
            item=self.dish_latte, material=self.raw_coffee, quantity=Decimal('20'), unit='گرم'
        )
        KukerRecipeLine.objects.create(
            item=self.dish_latte, material=self.raw_milk, quantity=Decimal('200'), unit='میل'
        )

        # Cake (kitchen): 1 پرس مایه کیک (= 80g flour + 50ml milk)
        self.dish_cake = KukerItem.objects.create(
            cafe=self.cafe,
            name='کیک خانگی',
            key='کیکخانگی',
            kind=KukerItem.KIND_DISH,
            out_qty=Decimal('1'),
            out_unit='پرس',
            section=self.menu_sec_kitchen,
        )
        KukerRecipeLine.objects.create(
            item=self.dish_cake, material=self.prep_batter, quantity=Decimal('1'), unit='پرس'
        )

        self.p_start = date(2026, 10, 1)
        self.p_end = date(2026, 10, 10)
        self.client = Client()
        self.client.force_login(self.admin)

    def _aware(self, d: date, hour: int = 12, minute: int = 0) -> datetime:
        return timezone.make_aware(datetime.combine(d, time(hour, minute)))

    def _create_voucher(
        self,
        voucher_type: str,
        items: list[tuple[Product, Unit, Decimal]],
        *,
        on_date: date,
        source_wh: Warehouse | None = None,
        dest_wh: Warehouse | None = None,
        department: Department | None = None,
        cafe: Cafe | None = None,
        user: User | None = None,
        finalize: bool = True,
    ) -> WarehouseVoucher:
        cafe = cafe or self.cafe
        user = user or self.admin
        dt = self._aware(on_date, 12, 0)
        v = WarehouseVoucher.objects.create(
            cafe=cafe,
            voucher_type=voucher_type,
            status='approved' if voucher_type == 'adjustment' else 'submitted',
            requires_approval=(voucher_type == 'adjustment'),
            approver=user if voucher_type == 'adjustment' else None,
            approved_at=dt if voucher_type == 'adjustment' else None,
            voucher_number=next_voucher_number(cafe.id, voucher_type),
            source_warehouse=source_wh,
            destination_warehouse=dest_wh,
            department=department,
            date=dt,
            created_by=user,
        )
        for prod, unit_obj, qty in items:
            wh = dest_wh if voucher_type in ('receipt', 'direct_delivery') else source_wh
            si = None
            if wh is not None:
                si = StockItem.objects.filter(warehouse=wh, product=prod).first()
            WarehouseVoucherItem.objects.create(
                voucher=v,
                product=prod,
                stock_item=si,
                unit=unit_obj,
                base_quantity=qty,
                unit_price=Decimal('0'),
            )
        if finalize:
            finalize_voucher(v, finalized_by=user)
            # Align StockTransaction.created_at with voucher date for historical tests
            StockTransaction.objects.filter(voucher=v).update(created_at=dt)
        return v

    def _url(self, name: str, cafe: Cafe | None = None, **kwargs) -> str:
        c = cafe or self.cafe
        kwargs['cafe_code'] = c.code
        return reverse(name, kwargs=kwargs)


class Scenario1BasicReconciliationTests(ReconciliationBaseTestCase):
    """Scenario 1: Basic reconciliation equation, waste vs unexplained separation, kg/g & L/ml conversions, pricing."""

    def test_basic_equation_unit_conversions_and_waste_separation(self):
        # Pre-period warehouse receipt: 5 kg coffee (5000g) & 10 L milk (10000ml) before period_start
        self._create_voucher(
            'receipt',
            [(self.prod_coffee, self.unit_kg, Decimal('5')), (self.prod_milk, self.unit_liter, Decimal('10'))],
            on_date=self.p_start - timedelta(days=1),
            dest_wh=self.wh_main,
        )
        # During period:
        # Receipt: +2 kg coffee (+2000g)
        self._create_voucher(
            'receipt',
            [(self.prod_coffee, self.unit_kg, Decimal('2'))],
            on_date=self.p_start + timedelta(days=1),
            dest_wh=self.wh_main,
        )
        # Return: +0.5 kg coffee from Bar back to warehouse (in inventory.py 'return' adds +base to source_warehouse).
        # Opening(5kg wh + 0.5kg bar = 5.5kg) + Inflows(2kg receipt + 1kg direct_delivery = 3kg)
        # - Closing(4.1kg wh + 2.0kg bar = 6.1kg) = 2.4kg actual usage (2.0kg menu sales + 0.4kg waste, 0 unexplained).
        # Bar: open(0.5kg) + issue(3kg) + direct(1kg) - return(0.5kg) - close(2.0kg) = 2.0kg section usage!
        self._create_voucher(
            'return',
            [(self.prod_coffee, self.unit_kg, Decimal('0.5'))],
            on_date=self.p_start + timedelta(days=2),
            source_wh=self.wh_main,
            department=self.dept_bar,
        )
        # Issue 3 kg coffee & 5 L milk to Bar
        self._create_voucher(
            'issue',
            [(self.prod_coffee, self.unit_kg, Decimal('3')), (self.prod_milk, self.unit_liter, Decimal('5'))],
            on_date=self.p_start + timedelta(days=3),
            source_wh=self.wh_main,
            department=self.dept_bar,
        )
        # Recorded waste: 0.4 kg coffee (400g) & 500 ml milk (0.5L)
        self._create_voucher(
            'waste',
            [(self.prod_coffee, self.unit_kg, Decimal('0.4')), (self.prod_milk, self.unit_liter, Decimal('0.5'))],
            on_date=self.p_start + timedelta(days=4),
            source_wh=self.wh_main,
            department=self.dept_bar,
        )
        # Direct delivery: 1 kg coffee to Bar (inflows += 1000g, section_inflows += 1000g, net 0 on wh)
        self._create_voucher(
            'direct_delivery',
            [(self.prod_coffee, self.unit_kg, Decimal('1'))],
            on_date=self.p_start + timedelta(days=5),
            dest_wh=self.wh_main,
            department=self.dept_bar,
        )

        # Section counts (Bar):
        # Opening: 500g coffee, 1000ml milk
        PeriodInventoryCount.objects.create(
            period=ReconciliationPeriod.objects.create(
                cafe=self.cafe, title='دوره ۱', period_start=self.p_start, period_end=self.p_end
            ),
            phase='opening', scope='section', department=self.dept_bar,
            product=self.prod_coffee, quantity=Decimal('500'), unit='گرم',
        )
        period = ReconciliationPeriod.objects.get(cafe=self.cafe, title='دوره ۱')
        PeriodInventoryCount.objects.create(
            period=period, phase='opening', scope='section', department=self.dept_bar,
            product=self.prod_milk, quantity=Decimal('1'), unit='لیتر',
        )
        # Closing: 2.0 kg coffee (2000g), 1500 ml milk
        PeriodInventoryCount.objects.create(
            period=period, phase='closing', scope='section', department=self.dept_bar,
            product=self.prod_coffee, quantity=Decimal('2.0'), unit='کیلوگرم',
        )
        PeriodInventoryCount.objects.create(
            period=period, phase='closing', scope='section', department=self.dept_bar,
            product=self.prod_milk, quantity=Decimal('1500'), unit='میل',
        )

        # COGS report: 100 Lattes sold -> 100 * 20g = 2000g coffee, 100 * 200ml = 20000ml milk
        cogs = CogsReport.objects.create(
            cafe=self.cafe, period_start=self.p_start, period_end=self.p_end, created_by=self.admin
        )
        CogsReportLine.objects.create(report=cogs, item=self.dish_latte, qty=Decimal('100'))
        period.cogs_report = cogs
        period.save()

        report = compute_reconciliation_report(period)
        by_pid = {r['product_id']: r for r in report['cafe_items']}

        # Coffee checks (all converted to canonical 'گرم'):
        # wh_open = 5000g, sec_open = 500g => opening = 5500g
        # inflows = 2000g (receipt) + 1000g (direct_delivery) = 3000g
        # supplier_returns = 0g (internal 'return' adds +500g to wh_close & subtracts 500g from Bar inflows)
        # wh_close = 5000 + 2000 + 500 - 3000 - 400 = 4100g, sec_close = 2000g => closing = 6100g
        # actual_usage = 5500 + 3000 - 6100 = 2400g
        # menu_sales = 2000g, recorded_waste = 400g => accounted = 2400g => unexplained = 0g!
        coffee_row = by_pid[self.prod_coffee.id]
        self.assertEqual(coffee_row['unit'], 'گرم')
        self.assertEqual(coffee_row['opening_qty'], Decimal('5500.0000'))
        self.assertEqual(coffee_row['cafe_inflows_qty'], Decimal('3000.0000'))
        self.assertEqual(coffee_row['supplier_returns_qty'], Decimal('0.0000'))
        self.assertEqual(coffee_row['closing_qty'], Decimal('6100.0000'))
        self.assertEqual(coffee_row['actual_usage_qty'], Decimal('2400.0000'))
        self.assertEqual(coffee_row['menu_sales_qty'], Decimal('2000.0000'))
        self.assertEqual(coffee_row['recorded_waste_qty'], Decimal('400.0000'))
        self.assertEqual(coffee_row['unexplained_variance_qty'], Decimal('0.0000'))
        # Costs (@ 1000 per g):
        self.assertEqual(coffee_row['actual_usage_cost'], Decimal('2400000.00'))
        self.assertEqual(coffee_row['menu_sales_cost'], Decimal('2000000.00'))
        self.assertEqual(coffee_row['recorded_waste_cost'], Decimal('400000.00'))
        self.assertEqual(coffee_row['unexplained_variance_cost'], Decimal('0.00'))

        # Verify Bar section inflows & usage consistency with Cafe actual_usage
        bar_sec = next(s for s in report['sections'] if s['department_id'] == self.dept_bar.id)
        bar_coffee = next(it for it in bar_sec['items'] if it['product_id'] == self.prod_coffee.id)
        self.assertEqual(bar_coffee['inflows_qty'], Decimal('3500.0000'))
        self.assertEqual(bar_coffee['actual_section_usage_qty'], Decimal('2000.0000'))
        self.assertEqual(
            bar_coffee['actual_section_usage_qty'] + coffee_row['recorded_waste_qty'],
            coffee_row['actual_usage_qty'],
        )
        ret_details = [d for d in coffee_row['voucher_details'] if d['voucher_type'] == 'return']
        self.assertEqual(len(ret_details), 1)
        self.assertEqual(ret_details[0]['voucher_type_label'], 'برگشت به انبار')
        self.assertTrue(bool(ret_details[0].get('date_jalali')))

        # Milk checks (all converted to canonical 'میل'):
        # wh_open = 10000ml, sec_open = 1000ml => opening = 11000ml
        # inflows = 0, returns = 0
        # wh_close = 10000 - 5000 - 500 = 4500ml, sec_close = 1500ml => closing = 6000ml
        # actual_usage = 11000 - 6000 = 5000ml
        # menu_sales = 20000ml (wait: 100*200 = 20000 -> negative variance -15000ml; let's verify exact math!)
        milk_row = by_pid[self.prod_milk.id]
        self.assertEqual(milk_row['unit'], 'میل')
        self.assertEqual(milk_row['opening_qty'], Decimal('11000.0000'))
        self.assertEqual(milk_row['closing_qty'], Decimal('6000.0000'))
        self.assertEqual(milk_row['actual_usage_qty'], Decimal('5000.0000'))
        self.assertEqual(milk_row['recorded_waste_qty'], Decimal('500.0000'))
        self.assertEqual(milk_row['menu_sales_qty'], Decimal('20000.0000'))
        self.assertEqual(milk_row['unexplained_variance_qty'], Decimal('-15500.0000'))


class Scenario2WarehouseAuditAndHistoricalStockTests(ReconciliationBaseTestCase):
    """Scenario 2: Optional warehouse physical audit (default system) + historical StockTransaction reconstruction."""

    def test_get_warehouse_stock_as_of_boundaries_and_fallback(self):
        # StockItem 1: coffee with transactions at t1 (before), t_exact (at boundary), t3 (after)
        si_coffee = StockItem.objects.create(
            warehouse=self.wh_main, product=self.prod_coffee, unit=self.unit_kg, quantity=Decimal('15')
        )
        t_before = self._aware(self.p_start - timedelta(days=1), 10, 0)
        t_exact = self._aware(self.p_start, 0, 0)
        t_after = self._aware(self.p_start, 14, 0)

        tx1 = StockTransaction.objects.create(
            stock_item=si_coffee, transaction_type='in', quantity=Decimal('10'),
            previous_quantity=Decimal('0'), new_quantity=Decimal('10'), unit=self.unit_kg
        )
        StockTransaction.objects.filter(pk=tx1.pk).update(created_at=t_before)

        tx2 = StockTransaction.objects.create(
            stock_item=si_coffee, transaction_type='in', quantity=Decimal('5'),
            previous_quantity=Decimal('10'), new_quantity=Decimal('15'), unit=self.unit_kg
        )
        StockTransaction.objects.filter(pk=tx2.pk).update(created_at=t_exact)

        tx3 = StockTransaction.objects.create(
            stock_item=si_coffee, transaction_type='out', quantity=Decimal('2'),
            previous_quantity=Decimal('15'), new_quantity=Decimal('13'), unit=self.unit_kg
        )
        StockTransaction.objects.filter(pk=tx3.pk).update(created_at=t_after)

        # StockItem 2: milk with NO transactions, created before p_start
        si_milk = StockItem.objects.create(
            warehouse=self.wh_main, product=self.prod_milk, unit=self.unit_liter, quantity=Decimal('8')
        )
        StockItem.objects.filter(pk=si_milk.pk).update(created_at=t_before)

        # StockItem 3: flour with NO transactions, created AFTER p_start
        si_flour = StockItem.objects.create(
            warehouse=self.wh_main, product=self.prod_flour, unit=self.unit_kg, quantity=Decimal('20')
        )
        StockItem.objects.filter(pk=si_flour.pk).update(created_at=t_after)

        # strict_before=True at t_exact -> coffee=10 (tx2 excluded), milk=8, flour=0
        res_strict = get_warehouse_stock_as_of(self.cafe, t_exact, strict_before=True)
        self.assertEqual(res_strict[(self.wh_main.id, self.prod_coffee.id)], Decimal('10'))
        self.assertEqual(res_strict[(self.wh_main.id, self.prod_milk.id)], Decimal('8'))
        self.assertEqual(res_strict[(self.wh_main.id, self.prod_flour.id)], Decimal('0'))

        # strict_before=False at t_exact -> coffee=15 (tx2 included), milk=8, flour=0
        res_incl = get_warehouse_stock_as_of(self.cafe, t_exact, strict_before=False)
        self.assertEqual(res_incl[(self.wh_main.id, self.prod_coffee.id)], Decimal('15'))
        self.assertEqual(res_incl[(self.wh_main.id, self.prod_milk.id)], Decimal('8'))
        self.assertEqual(res_incl[(self.wh_main.id, self.prod_flour.id)], Decimal('0'))

        # Before any transaction (t_before - 1 day) -> coffee uses earliest_after.previous_quantity = 0
        res_early = get_warehouse_stock_as_of(self.cafe, t_before - timedelta(days=1), strict_before=True)
        self.assertEqual(res_early[(self.wh_main.id, self.prod_coffee.id)], Decimal('0'))

    def test_optional_physical_warehouse_toggle_and_variance_separation(self):
        # Pre-period receipt: 10 kg coffee (10,000g) & 50 L milk (50,000ml)
        self._create_voucher(
            'receipt',
            [(self.prod_coffee, self.unit_kg, Decimal('10')), (self.prod_milk, self.unit_liter, Decimal('50'))],
            on_date=self.p_start - timedelta(days=1),
            dest_wh=self.wh_main,
        )
        # Issue 4 kg coffee & 40 L milk to Bar
        self._create_voucher(
            'issue',
            [(self.prod_coffee, self.unit_kg, Decimal('4')), (self.prod_milk, self.unit_liter, Decimal('40'))],
            on_date=self.p_start + timedelta(days=1),
            source_wh=self.wh_main,
            department=self.dept_bar,
        )
        # Bar sold 200 lattes -> 200 * 20g = 4000g coffee, 200 * 200ml = 40000ml milk (zero section variance)
        cogs = CogsReport.objects.create(
            cafe=self.cafe, period_start=self.p_start, period_end=self.p_end, created_by=self.admin
        )
        CogsReportLine.objects.create(report=cogs, item=self.dish_latte, qty=Decimal('200'))
        period = ReconciliationPeriod.objects.create(
            cafe=self.cafe, title='دوره انبارگردانی', period_start=self.p_start, period_end=self.p_end,
            cogs_report=cogs,
        )

        # Default (system mode): warehouse_variance == 0, unexplained == 0
        rep_sys = compute_reconciliation_report(period)
        self.assertEqual(rep_sys['kpis']['warehouse_audit_mode'], 'system')
        self.assertEqual(rep_sys['kpis']['warehouse_variance_cost'], Decimal('0.00'))
        self.assertEqual(rep_sys['kpis']['unexplained_variance_cost'], Decimal('0.00'))

        # Enable physical closing count: physical closing = 5 kg (5000g) vs system 6 kg (6000g) => shortage -1000g
        PeriodWarehouseAuditMode.objects.create(
            period=period, phase='closing', warehouse=self.wh_main, use_physical_count=True
        )
        PeriodInventoryCount.objects.create(
            period=period, phase='closing', scope='warehouse', warehouse=self.wh_main,
            product=self.prod_coffee, quantity=Decimal('5'), unit='کیلوگرم'
        )

        rep_phys = compute_reconciliation_report(period)
        coffee_row = next(r for r in rep_phys['cafe_items'] if r['product_id'] == self.prod_coffee.id)
        self.assertEqual(rep_phys['kpis']['warehouse_audit_mode'], 'physical')
        self.assertEqual(coffee_row['warehouse_system_closing_qty'], Decimal('6000.0000'))
        self.assertEqual(coffee_row['warehouse_physical_closing_qty'], Decimal('5000.0000'))
        # warehouse_variance = physical - system = -1000g
        self.assertEqual(coffee_row['warehouse_variance_qty'], Decimal('-1000.0000'))
        self.assertEqual(coffee_row['warehouse_variance_cost'], Decimal('-1000000.00'))
        # actual_usage = 10000 - 5000 = 5000g, menu_sales = 4000g, wh_variance = -1000g => unexplained = 0 (not double-counted!)
        self.assertEqual(coffee_row['actual_usage_qty'], Decimal('5000.0000'))
        self.assertEqual(coffee_row['unexplained_variance_qty'], Decimal('0.0000'))
        self.assertEqual(rep_phys['kpis']['warehouse_variance_cost'], Decimal('-1000000.00'))
        self.assertEqual(rep_phys['kpis']['unexplained_variance_cost'], Decimal('0.00'))


class Scenario3PrepItemCountingTests(ReconciliationBaseTestCase):
    """Scenario 3: Prep item counting in sections, unit conversions, nested prep -> raw expansion, prep_sources."""

    def test_prep_item_expansion_and_model_validation(self):
        period = ReconciliationPeriod.objects.create(
            cafe=self.cafe, title='دوره نیمه‌آماده', period_start=self.p_start, period_end=self.p_end
        )

        # Model clean() rejects prep_item in warehouse scope or non-prep KukerItem
        bad_wh_prep = PeriodInventoryCount(
            period=period, phase='opening', scope='warehouse', warehouse=self.wh_main,
            prep_item=self.prep_dough, quantity=Decimal('1'), unit='گرم'
        )
        with self.assertRaises(ValidationError):
            bad_wh_prep.full_clean()

        bad_kind = PeriodInventoryCount(
            period=period, phase='opening', scope='section', department=self.dept_kitchen,
            prep_item=self.dish_cake, quantity=Decimal('1'), unit='پرس'
        )
        with self.assertRaises(ValidationError):
            bad_kind.full_clean()

        # Issue 2 kg flour (2000g) & 1 L milk (1000ml) to Kitchen
        self._create_voucher(
            'receipt',
            [(self.prod_flour, self.unit_kg, Decimal('5')), (self.prod_milk, self.unit_liter, Decimal('5'))],
            on_date=self.p_start - timedelta(days=1),
            dest_wh=self.wh_main,
        )
        self._create_voucher(
            'issue',
            [(self.prod_flour, self.unit_kg, Decimal('2')), (self.prod_milk, self.unit_liter, Decimal('1'))],
            on_date=self.p_start + timedelta(days=1),
            source_wh=self.wh_main,
            department=self.dept_kitchen,
        )

        # Section closing count in Kitchen:
        # 1 kg of prep_dough (= 1000g dough -> 800g flour)
        # 4 پرس of prep_batter (= 4 * (80g flour + 50ml milk) = 320g flour + 200ml milk)
        PeriodInventoryCount.objects.create(
            period=period, phase='closing', scope='section', department=self.dept_kitchen,
            prep_item=self.prep_dough, quantity=Decimal('1'), unit='کیلوگرم'
        )
        PeriodInventoryCount.objects.create(
            period=period, phase='closing', scope='section', department=self.dept_kitchen,
            prep_item=self.prep_batter, quantity=Decimal('4'), unit='پرس'
        )
        # Plus 10 cakes sold in COGS -> 10 * (80g flour + 50ml milk) = 800g flour + 500ml milk
        cogs = CogsReport.objects.create(
            cafe=self.cafe, period_start=self.p_start, period_end=self.p_end, created_by=self.admin
        )
        CogsReportLine.objects.create(report=cogs, item=self.dish_cake, qty=Decimal('10'))
        period.cogs_report = cogs
        period.save()

        report = compute_reconciliation_report(period)
        kitchen_sec = next(s for s in report['sections'] if s['department_id'] == self.dept_kitchen.id)
        k_items = {it['product_id']: it for it in kitchen_sec['items']}

        flour_sec = k_items[self.prod_flour.id]
        # Closing flour from prep = 800g (dough) + 320g (batter) = 1120g
        self.assertEqual(flour_sec['raw_closing_qty'], Decimal('0.0000'))
        self.assertEqual(flour_sec['prep_closing_qty'], Decimal('1120.0000'))
        self.assertEqual(flour_sec['closing_qty'], Decimal('1120.0000'))
        # Actual section usage = 2000 - 1120 = 880g; menu_sales = 800g => variance = 80g
        self.assertEqual(flour_sec['actual_section_usage_qty'], Decimal('880.0000'))
        self.assertEqual(flour_sec['menu_sales_qty'], Decimal('800.0000'))
        self.assertEqual(flour_sec['section_variance_qty'], Decimal('80.0000'))
        self.assertEqual(len(flour_sec['prep_sources']), 2)
        prep_names = {ps['prep_item_name'] for ps in flour_sec['prep_sources']}
        self.assertEqual(prep_names, {'خمیر پایه', 'مایه کیک'})

        milk_sec = k_items[self.prod_milk.id]
        self.assertEqual(milk_sec['prep_closing_qty'], Decimal('200.0000'))
        self.assertEqual(milk_sec['actual_section_usage_qty'], Decimal('800.0000'))
        self.assertEqual(milk_sec['menu_sales_qty'], Decimal('500.0000'))
        self.assertEqual(milk_sec['section_variance_qty'], Decimal('300.0000'))


class Scenario4StaffSectionAndNonRecipeItemsTests(ReconciliationBaseTestCase):
    """Scenario 4: Non-menu / personnel section & non-recipe items excluded from food-waste KPI."""

    def test_staff_section_and_non_recipe_separation(self):
        self._create_voucher(
            'receipt',
            [
                (self.prod_coffee, self.unit_kg, Decimal('3')),
                (self.prod_milk, self.unit_liter, Decimal('15')),
                (self.prod_napkin, self.unit_pcs, Decimal('100')),
            ],
            on_date=self.p_start - timedelta(days=1),
            dest_wh=self.wh_main,
        )
        # Issue 1 kg coffee (1000g -> 1,000,000 ریال) to Staff department (is_recipe_department=False)
        self._create_voucher(
            'issue',
            [(self.prod_coffee, self.unit_kg, Decimal('1'))],
            on_date=self.p_start + timedelta(days=1),
            source_wh=self.wh_main,
            department=self.dept_staff,
        )
        # Issue 30 napkins (non-recipe -> 150,000 ریال) to Bar
        self._create_voucher(
            'issue',
            [(self.prod_napkin, self.unit_pcs, Decimal('30'))],
            on_date=self.p_start + timedelta(days=2),
            source_wh=self.wh_main,
            department=self.dept_bar,
        )
        # Issue 1 kg coffee & 10 L milk to Bar, sell 50 lattes (50*20=1000g coffee, 50*200=10000ml milk -> 0 variance!)
        self._create_voucher(
            'issue',
            [(self.prod_coffee, self.unit_kg, Decimal('1')), (self.prod_milk, self.unit_liter, Decimal('10'))],
            on_date=self.p_start + timedelta(days=2),
            source_wh=self.wh_main,
            department=self.dept_bar,
        )
        cogs = CogsReport.objects.create(
            cafe=self.cafe, period_start=self.p_start, period_end=self.p_end, created_by=self.admin
        )
        CogsReportLine.objects.create(report=cogs, item=self.dish_latte, qty=Decimal('50'))

        period = ReconciliationPeriod.objects.create(
            cafe=self.cafe, title='دوره پرسنلی و غیررسپی', period_start=self.p_start, period_end=self.p_end,
            cogs_report=cogs,
        )
        report = compute_reconciliation_report(period)

        staff_sec = next(s for s in report['sections'] if s['department_id'] == self.dept_staff.id)
        self.assertFalse(staff_sec['is_recipe_department'])
        self.assertEqual(staff_sec['summary']['actual_usage_cost'], Decimal('1000000.00'))
        self.assertEqual(staff_sec['summary']['other_usage_cost'], Decimal('1000000.00'))
        self.assertEqual(staff_sec['summary']['variance_cost'], Decimal('0.00'))

        by_pid = {r['product_id']: r for r in report['cafe_items']}
        napkin_row = by_pid[self.prod_napkin.id]
        self.assertTrue(napkin_row['is_non_recipe'])
        self.assertEqual(napkin_row['actual_usage_qty'], Decimal('30.0000'))
        self.assertEqual(napkin_row['other_usage_qty'], Decimal('30.0000'))
        self.assertEqual(napkin_row['unexplained_variance_qty'], Decimal('0.0000'))

        # Cafe KPIs: coffee unexplained=0, napkin excluded from unexplained_variance
        self.assertEqual(report['kpis']['staff_usage_cost'], Decimal('1000000.00'))
        self.assertEqual(report['kpis']['non_recipe_usage_cost'], Decimal('150000.00'))
        self.assertEqual(report['kpis']['other_usage_cost'], Decimal('1150000.00'))
        self.assertEqual(report['kpis']['unexplained_variance_cost'], Decimal('0.00'))

        # Filter only_recipe_items=True excludes napkin from cafe_items & actual_usage_cost, keeps total_actual_usage_cost
        rep_recipe_only = compute_reconciliation_report(period, only_recipe_items=True)
        recipe_pids = {r['product_id'] for r in rep_recipe_only['cafe_items']}
        self.assertNotIn(self.prod_napkin.id, recipe_pids)
        # 2 kg coffee (2,000,000) + 10 L milk (1,000,000) = 3,000,000
        self.assertEqual(rep_recipe_only['kpis']['actual_usage_cost'], Decimal('3000000.00'))
        self.assertEqual(rep_recipe_only['kpis']['total_actual_usage_cost'], Decimal('3150000.00'))


class Scenario5SectionBreakdownAndUnassignedSalesTests(ReconciliationBaseTestCase):
    """Scenario 5: Section-level breakdown via MenuSection.department + unassigned_menu_sales warning."""

    def test_section_breakdown_and_unassigned_menu_section_warning(self):
        self._create_voucher(
            'receipt',
            [(self.prod_coffee, self.unit_kg, Decimal('5')), (self.prod_milk, self.unit_liter, Decimal('10'))],
            on_date=self.p_start - timedelta(days=1),
            dest_wh=self.wh_main,
        )
        # Issue 1.5 kg coffee to Bar, waste 0.2 kg tagged to Bar, direct sale 0.1 kg tagged to Bar
        self._create_voucher(
            'issue',
            [(self.prod_coffee, self.unit_kg, Decimal('1.5'))],
            on_date=self.p_start + timedelta(days=1),
            source_wh=self.wh_main,
            department=self.dept_bar,
        )
        self._create_voucher(
            'waste',
            [(self.prod_coffee, self.unit_kg, Decimal('0.2'))],
            on_date=self.p_start + timedelta(days=2),
            source_wh=self.wh_main,
            department=self.dept_bar,
        )
        self._create_voucher(
            'sale',
            [(self.prod_coffee, self.unit_kg, Decimal('0.1'))],
            on_date=self.p_start + timedelta(days=3),
            source_wh=self.wh_main,
            department=self.dept_bar,
        )

        # Unmapped MenuSection (department=None)
        unmapped_ms = MenuSection.objects.create(
            cafe=self.cafe, name='منوی ویژه بدون سکشن', kind=MenuSection.KIND_DISH, department=None
        )
        dish_espresso = KukerItem.objects.create(
            cafe=self.cafe, name='اسپرسو دبل', key='اسپرسودبل', kind=KukerItem.KIND_DISH,
            out_qty=Decimal('1'), out_unit='پرس', section=unmapped_ms
        )
        KukerRecipeLine.objects.create(
            item=dish_espresso, material=self.raw_coffee, quantity=Decimal('18'), unit='گرم'
        )

        cogs = CogsReport.objects.create(
            cafe=self.cafe, period_start=self.p_start, period_end=self.p_end, created_by=self.admin
        )
        # 50 lattes (Bar -> 1000g coffee) + 10 double espressos (unmapped -> 180g coffee)
        CogsReportLine.objects.create(report=cogs, item=self.dish_latte, qty=Decimal('50'))
        CogsReportLine.objects.create(report=cogs, item=dish_espresso, qty=Decimal('10'))

        period = ReconciliationPeriod.objects.create(
            cafe=self.cafe, title='دوره تفکیک سکشن', period_start=self.p_start, period_end=self.p_end,
            cogs_report=cogs,
        )
        report = compute_reconciliation_report(period)

        bar_sec = next(s for s in report['sections'] if s['department_id'] == self.dept_bar.id)
        bar_coffee = next(it for it in bar_sec['items'] if it['product_id'] == self.prod_coffee.id)
        self.assertEqual(bar_coffee['actual_section_usage_qty'], Decimal('1500.0000'))
        self.assertEqual(bar_coffee['menu_sales_qty'], Decimal('1000.0000'))
        self.assertEqual(bar_coffee['recorded_waste_qty'], Decimal('200.0000'))
        self.assertEqual(bar_coffee['direct_sales_qty'], Decimal('100.0000'))
        self.assertEqual(bar_coffee['section_variance_qty'], Decimal('500.0000'))
        self.assertEqual(bar_sec['summary']['recorded_waste_cost'], Decimal('200000.00'))
        self.assertEqual(bar_sec['summary']['direct_sales_cost'], Decimal('100000.00'))

        # Unassigned menu sales warning + data
        self.assertEqual(len(report['unassigned_menu_sales']), 1)
        u_row = report['unassigned_menu_sales'][0]
        self.assertEqual(u_row['menu_section_id'], unmapped_ms.id)
        self.assertEqual(u_row['qty'], Decimal('180.0000'))
        self.assertEqual(u_row['cost'], Decimal('180000.00'))
        self.assertTrue(any('منوی ویژه بدون سکشن' in w for w in report['warnings']))

        # Section filter
        rep_bar = compute_reconciliation_report(period, section_id=self.dept_bar.id)
        self.assertEqual(len(rep_bar['sections']), 1)
        self.assertEqual(rep_bar['kpis']['recorded_waste_cost'], Decimal('200000.00'))
        self.assertEqual(rep_bar['kpis']['direct_sales_cost'], Decimal('100000.00'))


class Scenario6CarryOverTests(ReconciliationBaseTestCase):
    """Scenario 6: Period-to-period carry over (raw + prep + warehouse audit modes)."""

    def test_carry_over_closing_to_opening(self):
        p1 = ReconciliationPeriod.objects.create(
            cafe=self.cafe, title='دوره اول', period_start=self.p_start, period_end=self.p_end
        )
        p2 = ReconciliationPeriod.objects.create(
            cafe=self.cafe,
            title='دوره دوم',
            period_start=self.p_end + timedelta(days=1),
            period_end=self.p_end + timedelta(days=10),
            previous_period=p1,
        )

        # Closing counts on p1: section raw, section prep, warehouse raw, warehouse audit mode
        PeriodInventoryCount.objects.create(
            period=p1, phase='closing', scope='section', department=self.dept_bar,
            product=self.prod_coffee, quantity=Decimal('750'), unit='گرم', notes='باقی‌مانده بار'
        )
        PeriodInventoryCount.objects.create(
            period=p1, phase='closing', scope='section', department=self.dept_kitchen,
            prep_item=self.prep_dough, quantity=Decimal('1.5'), unit='کیلوگرم', notes='خمیر یخچال'
        )
        PeriodInventoryCount.objects.create(
            period=p1, phase='closing', scope='warehouse', warehouse=self.wh_main,
            product=self.prod_coffee, quantity=Decimal('4'), unit='کیلوگرم'
        )
        PeriodWarehouseAuditMode.objects.create(
            period=p1, phase='closing', warehouse=self.wh_main, use_physical_count=True
        )

        carried = carry_over_closing_to_opening(p1, p2, user=self.manager)
        self.assertEqual(carried, 3)

        p2_open_counts = list(
            PeriodInventoryCount.objects.filter(period=p2, phase='opening').order_by('scope', 'id')
        )
        self.assertEqual(len(p2_open_counts), 3)
        self.assertTrue(all(c.source == PeriodInventoryCount.SOURCE_CARRIED for c in p2_open_counts))
        self.assertTrue(all(c.counted_by_id == self.manager.id for c in p2_open_counts))

        prep_open = PeriodInventoryCount.objects.get(
            period=p2, phase='opening', scope='section', department=self.dept_kitchen, prep_item=self.prep_dough
        )
        self.assertEqual(prep_open.quantity, Decimal('1.5000'))
        self.assertEqual(prep_open.unit, 'کیلوگرم')

        p2_mode = PeriodWarehouseAuditMode.objects.get(period=p2, phase='opening', warehouse=self.wh_main)
        self.assertTrue(p2_mode.use_physical_count)
        self.assertIsNone(p2_mode.adjustment_voucher)

        # Cannot carry over into finalized target
        p2.status = ReconciliationPeriod.STATUS_FINALIZED
        p2.save()
        with self.assertRaises(ValidationError):
            carry_over_closing_to_opening(p1, p2, user=self.manager)


class Scenario7EdgeCasesSecurityAndHttpApiTests(ReconciliationBaseTestCase):
    """Scenario 7: Unit mismatch, multi-tenancy, roles, finalized lock, adjustment voucher, CSV, voucher & COGS dept APIs."""

    def test_unit_mismatch_warning_without_crash(self):
        # Product unit is 'عدد' (countable) while count recorded in 'کیلوگرم' (mass)
        period = ReconciliationPeriod.objects.create(
            cafe=self.cafe, title='دوره ناسازگاری واحد', period_start=self.p_start, period_end=self.p_end
        )
        PeriodInventoryCount.objects.create(
            period=period, phase='opening', scope='section', department=self.dept_bar,
            product=self.prod_napkin, quantity=Decimal('2'), unit='کیلوگرم'
        )
        report = compute_reconciliation_report(period)
        napkin_row = next(r for r in report['cafe_items'] if r['product_id'] == self.prod_napkin.id)
        self.assertTrue(napkin_row['unit_mismatch'])
        self.assertGreater(len(napkin_row['mismatch_warnings']), 0)
        self.assertEqual(report['kpis']['mismatch_count'], 1)

    def test_apply_warehouse_closing_adjustment_and_zero_delta(self):
        self._create_voucher(
            'receipt',
            [(self.prod_coffee, self.unit_kg, Decimal('10'))],
            on_date=self.p_start,
            dest_wh=self.wh_main,
        )
        period = ReconciliationPeriod.objects.create(
            cafe=self.cafe, title='دوره تعدیل انبار', period_start=self.p_start, period_end=self.p_end
        )
        # Inactive physical mode raises ValidationError
        with self.assertRaises(ValidationError):
            apply_warehouse_closing_adjustment(period, self.wh_main, self.admin)

        PeriodWarehouseAuditMode.objects.create(
            period=period, phase='closing', warehouse=self.wh_main, use_physical_count=True
        )
        # Equal physical vs system (10 kg == 10 kg) -> returns None
        cnt = PeriodInventoryCount.objects.create(
            period=period, phase='closing', scope='warehouse', warehouse=self.wh_main,
            product=self.prod_coffee, quantity=Decimal('10'), unit='کیلوگرم'
        )
        self.assertIsNone(apply_warehouse_closing_adjustment(period, self.wh_main, self.admin))

        # Shortage (8.5 kg vs 10 kg -> -1.5 kg adjustment voucher)
        cnt.quantity = Decimal('8.5')
        cnt.save()
        voucher = apply_warehouse_closing_adjustment(period, self.wh_main, self.admin)
        self.assertIsNotNone(voucher)
        self.assertEqual(voucher.voucher_type, 'adjustment')
        self.assertEqual(voucher.status, 'finalized')
        self.assertTrue(voucher.voucher_number.startswith('ADJ-'))
        si = StockItem.objects.get(warehouse=self.wh_main, product=self.prod_coffee)
        self.assertEqual(si.quantity, Decimal('8.500'))
        mode = PeriodWarehouseAuditMode.objects.get(period=period, phase='closing', warehouse=self.wh_main)
        self.assertEqual(mode.adjustment_voucher_id, voucher.id)

    def test_http_endpoints_roles_multitenancy_finalized_lock_and_csv(self):
        # Role access control
        for user, expected_status in [
            (self.admin, 200),
            (self.manager, 200),
            (self.ceo, 200),
            (self.warehouse_user, 200),
            (self.requester, 403),
            (self.purchasing, 403),
        ]:
            c = Client()
            c.force_login(user)
            resp = c.get(self._url('reconciliation_dashboard'))
            self.assertEqual(resp.status_code, expected_status, f'Failed for role {user.role}')

        # Create period via POST JSON with Jalali dates
        j_start = jdatetime.date.fromgregorian(date=self.p_start).strftime('%Y/%m/%d')
        j_end = jdatetime.date.fromgregorian(date=self.p_end).strftime('%Y/%m/%d')
        resp = self.client.post(
            self._url('reconciliation_period_create'),
            data=json.dumps({
                'title': 'دوره وب',
                'period_start': j_start,
                'period_end': j_end,
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        pid = resp.json()['period']['id']

        # Save raw + prep section counts via API
        resp = self.client.post(
            self._url('reconciliation_section_counts_api', period_id=pid),
            data=json.dumps({
                'phase': 'opening',
                'department_id': self.dept_bar.id,
                'counts': [
                    {'kind': 'raw', 'product_id': self.prod_coffee.id, 'quantity': '500', 'unit': 'گرم'},
                    {'kind': 'prep', 'prep_item_id': self.prep_dough.id, 'quantity': '2', 'unit': 'کیلوگرم'},
                ],
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['saved_count'], 2)

        # GET section counts
        resp = self.client.get(self._url('reconciliation_section_counts_api', period_id=pid))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()['counts']), 2)

        # Reject prep_item in warehouse counts API
        resp = self.client.post(
            self._url('reconciliation_warehouse_counts_api', period_id=pid),
            data=json.dumps({
                'phase': 'closing',
                'warehouse_id': self.wh_main.id,
                'counts': [{'prep_item_id': self.prep_dough.id, 'quantity': '1'}],
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)

        # Multi-tenancy isolation: other cafe admin gets 404 on period
        other_client = Client()
        other_client.force_login(self.other_admin)
        resp_other = other_client.get(
            self._url('reconciliation_section_counts_api', cafe=self.other_cafe, period_id=pid)
        )
        self.assertEqual(resp_other.status_code, 404)

        # UTF-8 BOM CSV export
        csv_resp = self.client.get(self._url('reconciliation_export_csv', period_id=pid))
        self.assertEqual(csv_resp.status_code, 200)
        self.assertTrue(csv_resp.content.startswith(b'\xef\xbb\xbf'))
        decoded_csv = csv_resp.content.decode('utf-8-sig')
        self.assertIn('دانه قهوه', decoded_csv)
        self.assertIn('آرد قنادی', decoded_csv)

        # Finalize period & verify lock (400 on update/counts/adjust/delete)
        fin_resp = self.client.post(
            self._url('reconciliation_period_finalize', period_id=pid),
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(fin_resp.status_code, 200)
        self.assertEqual(fin_resp.json()['period']['status'], 'finalized')

        for endpoint, payload in [
            ('reconciliation_period_update', {'title': 'تغییر غیرمجاز'}),
            ('reconciliation_section_counts_api', {'phase': 'opening', 'department_id': self.dept_bar.id, 'counts': []}),
            ('reconciliation_warehouse_counts_api', {'phase': 'closing', 'warehouse_id': self.wh_main.id, 'use_physical_count': True}),
            ('reconciliation_warehouse_apply_adjustment', {'warehouse_id': self.wh_main.id}),
            ('reconciliation_period_delete', {}),
        ]:
            r_locked = self.client.post(
                self._url(endpoint, period_id=pid),
                data=json.dumps(payload),
                content_type='application/json',
            )
            self.assertEqual(r_locked.status_code, 400, f'Expected 400 locked on {endpoint}')

    def test_voucher_optional_department_and_cogs_section_save_department(self):
        # Seed stock so waste/issue/sale can finalize
        self._create_voucher(
            'receipt',
            [(self.prod_coffee, self.unit_kg, Decimal('10'))],
            on_date=self.p_start,
            dest_wh=self.wh_main,
        )
        j_date = jdatetime.date.fromgregorian(date=self.p_start).strftime('%Y/%m/%d')

        # 1) Create waste voucher WITH optional department
        resp = self.client.post(
            self._url('voucher_create', voucher_type='waste'),
            data={
                'action': 'submit',
                'source_warehouse': str(self.wh_main.id),
                'department': str(self.dept_bar.id),
                'date': j_date,
                'description': 'ضایعات بار',
                'product_id[]': [str(self.prod_coffee.id)],
                'unit_id[]': [str(self.unit_kg.id)],
                'base_quantity[]': ['0.5'],
            },
        )
        self.assertEqual(resp.status_code, 302)
        waste_v = WarehouseVoucher.objects.filter(cafe=self.cafe, voucher_type='waste').latest('id')
        self.assertEqual(waste_v.department_id, self.dept_bar.id)

        # 2) Edit waste voucher to clear optional department
        resp_edit = self.client.post(
            self._url('voucher_edit', voucher_id=waste_v.id),
            data={
                'action': 'save',
                'source_warehouse': str(self.wh_main.id),
                'department': '',
                'date': j_date,
                'description': 'ضایعات عمومی',
                'product_id[]': [str(self.prod_coffee.id)],
                'unit_id[]': [str(self.unit_kg.id)],
                'base_quantity[]': ['0.5'],
            },
        )
        self.assertEqual(resp_edit.status_code, 302)
        waste_v.refresh_from_db()
        self.assertIsNone(waste_v.department_id)

        # 3) Create issue voucher WITHOUT department (allowed!) and sale WITH optional department
        resp_issue = self.client.post(
            self._url('voucher_create', voucher_type='issue'),
            data={
                'action': 'submit',
                'source_warehouse': str(self.wh_main.id),
                'department': '',
                'date': j_date,
                'description': 'خروج عمومی',
                'product_id[]': [str(self.prod_coffee.id)],
                'unit_id[]': [str(self.unit_kg.id)],
                'base_quantity[]': ['0.5'],
            },
        )
        self.assertEqual(resp_issue.status_code, 302)
        issue_v = WarehouseVoucher.objects.filter(cafe=self.cafe, voucher_type='issue').latest('id')
        self.assertIsNone(issue_v.department_id)

        resp_sale = self.client.post(
            self._url('voucher_create', voucher_type='sale'),
            data={
                'action': 'submit',
                'source_warehouse': str(self.wh_main.id),
                'department': str(self.dept_bar.id),
                'date': j_date,
                'description': 'فروش مستقیم بار',
                'product_id[]': [str(self.prod_coffee.id)],
                'unit_id[]': [str(self.unit_kg.id)],
                'base_quantity[]': ['0.2'],
            },
        )
        self.assertEqual(resp_sale.status_code, 302)
        sale_v = WarehouseVoucher.objects.filter(cafe=self.cafe, voucher_type='sale').latest('id')
        self.assertEqual(sale_v.department_id, self.dept_bar.id)

        # 4) cogs_section_save with department_id (set & clear & cross-cafe 400)
        other_dept = Department.objects.create(name='سکشن کافه دیگر', cafe=self.other_cafe)
        resp_sec = self.client.post(
            self._url('cogs_section_save'),
            data=json.dumps({'section_id': self.menu_sec_bar.id, 'department_id': self.dept_kitchen.id}),
            content_type='application/json',
        )
        self.assertEqual(resp_sec.status_code, 200)
        self.assertEqual(resp_sec.json()['section']['department_id'], self.dept_kitchen.id)

        resp_sec_bad = self.client.post(
            self._url('cogs_section_save'),
            data=json.dumps({'section_id': self.menu_sec_bar.id, 'department_id': other_dept.id}),
            content_type='application/json',
        )
        self.assertEqual(resp_sec_bad.status_code, 400)


class Scenario8RegressionAndEdgeHardeningTests(ReconciliationBaseTestCase):
    """Regression tests for duplicate adjustment guard, post-period edits/reversals, cross-period OA reopen, and boundaries."""

    def test_duplicate_warehouse_closing_adjustment_blocked_and_reapply_after_reversal(self):
        self._create_voucher(
            'receipt',
            [(self.prod_coffee, self.unit_kg, Decimal('10'))],
            on_date=self.p_start - timedelta(days=1),
            dest_wh=self.wh_main,
        )
        period = ReconciliationPeriod.objects.create(
            cafe=self.cafe, title='دوره گارد تعدیل', period_start=self.p_start, period_end=self.p_end
        )
        PeriodWarehouseAuditMode.objects.create(
            period=period, phase='closing', warehouse=self.wh_main, use_physical_count=True
        )
        cnt = PeriodInventoryCount.objects.create(
            period=period, phase='closing', scope='warehouse', warehouse=self.wh_main,
            product=self.prod_coffee, quantity=Decimal('8'), unit='کیلوگرم'
        )

        v1 = apply_warehouse_closing_adjustment(period, self.wh_main, self.admin)
        self.assertIsNotNone(v1)
        si = StockItem.objects.get(warehouse=self.wh_main, product=self.prod_coffee)
        self.assertEqual(si.quantity, Decimal('8.0000'))

        # Second call on same period/warehouse must raise ValidationError and NOT mutate stock
        with self.assertRaises(ValidationError):
            apply_warehouse_closing_adjustment(period, self.wh_main, self.admin)

        si.refresh_from_db()
        self.assertEqual(si.quantity, Decimal('8.0000'))
        self.assertEqual(
            WarehouseVoucher.objects.filter(cafe=self.cafe, voucher_type='adjustment').count(),
            1,
        )

        # HTTP endpoint returns 400 JSON
        resp_dup = self.client.post(
            self._url('reconciliation_warehouse_apply_adjustment', period_id=period.id),
            data=json.dumps({'warehouse_id': self.wh_main.id}),
            content_type='application/json',
        )
        self.assertEqual(resp_dup.status_code, 400)
        self.assertFalse(resp_dup.json()['ok'])

        # GET warehouse counts exposes active adjustment voucher
        resp_get = self.client.get(
            self._url('reconciliation_warehouse_counts_api', period_id=period.id),
            {'phase': 'closing', 'warehouse_id': self.wh_main.id},
        )
        self.assertEqual(resp_get.status_code, 200)
        self.assertEqual(resp_get.json()['modes'][0]['adjustment_voucher_id'], v1.id)

        # Reverse first adjustment voucher -> allows re-applying
        reverse_voucher(v1, created_by=self.admin)
        si.refresh_from_db()
        self.assertEqual(si.quantity, Decimal('10.0000'))

        resp_get_after = self.client.get(
            self._url('reconciliation_warehouse_counts_api', period_id=period.id),
            {'phase': 'closing', 'warehouse_id': self.wh_main.id},
        )
        self.assertIsNone(resp_get_after.json()['modes'][0]['adjustment_voucher_id'])

        rep_after = compute_reconciliation_report(period)
        wh_rep = next(w for w in rep_after['warehouses'] if w['warehouse_id'] == self.wh_main.id)
        self.assertIsNone(wh_rep['adjustment_voucher_id'])

        cnt.quantity = Decimal('9')
        cnt.save()
        v2 = apply_warehouse_closing_adjustment(period, self.wh_main, self.admin)
        self.assertIsNotNone(v2)
        self.assertNotEqual(v2.id, v1.id)
        si.refresh_from_db()
        self.assertEqual(si.quantity, Decimal('9.0000'))

    def test_post_period_edit_and_reverse_voucher_consistency(self):
        self._create_voucher(
            'receipt',
            [(self.prod_coffee, self.unit_kg, Decimal('10'))],
            on_date=self.p_start - timedelta(days=1),
            dest_wh=self.wh_main,
        )
        si = StockItem.objects.get(warehouse=self.wh_main, product=self.prod_coffee)

        # Issue 4 kg to Bar on p_start + 2 (initial tx inside period)
        v_issue = self._create_voucher(
            'issue',
            [(self.prod_coffee, self.unit_kg, Decimal('4'))],
            on_date=self.p_start + timedelta(days=2),
            source_wh=self.wh_main,
            department=self.dept_bar,
        )
        # Issue 2 kg to Kitchen on p_start + 3 (initial tx inside period)
        v_issue_k = self._create_voucher(
            'issue',
            [(self.prod_coffee, self.unit_kg, Decimal('2'))],
            on_date=self.p_start + timedelta(days=3),
            source_wh=self.wh_main,
            department=self.dept_kitchen,
        )

        # Simulate post-period edit (4 kg -> 1 kg) and post-period reversal (reversed_at > end_dt)
        edit_finalized_voucher(
            v_issue,
            source_warehouse=self.wh_main,
            destination_warehouse=None,
            department=self.dept_bar,
            date=v_issue.date,
            description='ویرایش پس از دوره',
            lines=[{
                'product': self.prod_coffee,
                'stock_item': si,
                'unit': self.unit_kg,
                'base_quantity': Decimal('1'),
                'unit_price': Decimal('0'),
                'description': '',
            }],
            edited_by=self.admin,
        )
        reverse_voucher(v_issue_k, created_by=self.admin)

        period = ReconciliationPeriod.objects.create(
            cafe=self.cafe, title='دوره ثبات پس از دوره', period_start=self.p_start, period_end=self.p_end
        )
        report = compute_reconciliation_report(period)
        by_pid = {r['product_id']: r for r in report['cafe_items']}
        coffee_row = by_pid[self.prod_coffee.id]

        # As of end_dt: wh_open = 10000g, wh_close = 4000g (10 - 4 - 2), actual_usage = 6000g
        self.assertEqual(coffee_row['warehouse_closing_qty'], Decimal('4000.0000'))
        self.assertEqual(coffee_row['actual_usage_qty'], Decimal('6000.0000'))

        bar_sec = next(s for s in report['sections'] if s['department_id'] == self.dept_bar.id)
        bar_coffee = next(it for it in bar_sec['items'] if it['product_id'] == self.prod_coffee.id)
        self.assertEqual(bar_coffee['inflows_qty'], Decimal('4000.0000'))

        kitchen_sec = next(s for s in report['sections'] if s['department_id'] == self.dept_kitchen.id)
        kitchen_coffee = next(it for it in kitchen_sec['items'] if it['product_id'] == self.prod_coffee.id)
        self.assertEqual(kitchen_coffee['inflows_qty'], Decimal('2000.0000'))

        self.assertTrue(any(v_issue.voucher_number in w and 'ویرایش' in w for w in report['warnings']))
        self.assertTrue(any(v_issue_k.voucher_number in w and 'برگشت' in w for w in report['warnings']))

    def test_cross_period_officer_assignment_reopen_handling(self):
        self._create_voucher(
            'receipt',
            [(self.prod_coffee, self.unit_kg, Decimal('10'))],
            on_date=self.p_start - timedelta(days=5),
            dest_wh=self.wh_main,
        )
        si = StockItem.objects.get(warehouse=self.wh_main, product=self.prod_coffee)
        req_bar = User.objects.create_user(
            username='rc_req_bar', password='pw', role='requester', cafe=self.cafe, department=self.dept_bar
        )
        pr = PurchaseRequest.objects.create(cafe=self.cafe, user=req_bar, status='approved')
        pi_pre = PurchaseItem.objects.create(
            request=pr, product=self.prod_coffee, name=self.prod_coffee.name,
            quantity=Decimal('3'), unit='کیلوگرم',
        )
        oa_pre = OfficerAssignment.objects.create(
            item=pi_pre, assigned_to=self.warehouse_user, target_role='warehouse',
            status='fulfilled', stock_item=si, supplied_quantity=Decimal('3'),
        )
        # Fulfill pre-period: 10 kg -> 7 kg
        tx_out_pre = apply_stock_delta(
            si, Decimal('-3'), cafe=self.cafe, created_by=self.warehouse_user,
            reference_type='officer_assignment', reference_id=pi_pre.id,
        )
        StockTransaction.objects.filter(pk=tx_out_pre.pk).update(
            created_at=self._aware(self.p_start - timedelta(days=2), 12, 0)
        )

        # Reopen inside current period: 7 kg -> 10 kg
        reopen_officer_assignments(pi_pre, cafe=self.cafe, reopened_by=self.warehouse_user, reason='اصلاح')
        StockTransaction.objects.filter(
            reference_type='officer_assignment_reopen', reference_id=pi_pre.id
        ).update(created_at=self._aware(self.p_start + timedelta(days=2), 12, 0))

        # Also test in-period OA reopened AFTER end_dt -> must NOT be neutralized in-period
        pi_in = PurchaseItem.objects.create(
            request=pr, product=self.prod_coffee, name=self.prod_coffee.name,
            quantity=Decimal('2'), unit='کیلوگرم',
        )
        OfficerAssignment.objects.create(
            item=pi_in, assigned_to=self.warehouse_user, target_role='warehouse',
            status='fulfilled', stock_item=si, supplied_quantity=Decimal('2'),
        )
        tx_out_in = apply_stock_delta(
            si, Decimal('-2'), cafe=self.cafe, created_by=self.warehouse_user,
            reference_type='officer_assignment', reference_id=pi_in.id,
        )
        StockTransaction.objects.filter(pk=tx_out_in.pk).update(
            created_at=self._aware(self.p_start + timedelta(days=4), 12, 0)
        )
        # Reopen AFTER end_dt (created_at remains timezone.now() > end_dt)
        reopen_officer_assignments(pi_in, cafe=self.cafe, reopened_by=self.warehouse_user, reason='بعد از دوره')

        period = ReconciliationPeriod.objects.create(
            cafe=self.cafe, title='دوره بازگشایی بین‌دوره‌ای', period_start=self.p_start, period_end=self.p_end
        )
        report = compute_reconciliation_report(period)
        coffee_row = next(r for r in report['cafe_items'] if r['product_id'] == self.prod_coffee.id)

        # wh_open = 7000g, cafe_inflows = +3000g (pre-period reopen), wh_close = 7000 + 3000 - 2000 = 8000g
        # actual_usage = 7000 + 3000 - 8000 = 2000g (NOT negative!)
        self.assertEqual(coffee_row['warehouse_opening_qty'], Decimal('7000.0000'))
        self.assertEqual(coffee_row['cafe_inflows_qty'], Decimal('3000.0000'))
        self.assertEqual(coffee_row['warehouse_closing_qty'], Decimal('8000.0000'))
        self.assertEqual(coffee_row['actual_usage_qty'], Decimal('2000.0000'))
        self.assertTrue(
            any(
                d.get('voucher_type_label') == 'بازگشایی تخصیص انبار (دوره قبل)'
                for d in coffee_row['voucher_details']
            )
        )
        bar_sec = next(s for s in report['sections'] if s['department_id'] == self.dept_bar.id)
        bar_coffee = next(it for it in bar_sec['items'] if it['product_id'] == self.prod_coffee.id)
        self.assertEqual(bar_coffee['inflows_qty'], Decimal('2000.0000'))

    def test_transactionless_stock_item_strict_before_at_start_of_day(self):
        t_exact = self._aware(self.p_start, 0, 0)
        si = StockItem.objects.create(
            warehouse=self.wh_main, product=self.prod_coffee, unit=self.unit_kg, quantity=Decimal('5')
        )
        StockItem.objects.filter(pk=si.pk).update(created_at=t_exact)

        res_strict = get_warehouse_stock_as_of(self.cafe, t_exact, strict_before=True)
        res_incl = get_warehouse_stock_as_of(self.cafe, t_exact, strict_before=False)
        self.assertEqual(res_strict[(self.wh_main.id, self.prod_coffee.id)], Decimal('0'))
        self.assertEqual(res_incl[(self.wh_main.id, self.prod_coffee.id)], Decimal('5'))

    def test_bootstrap_product_pricing_and_cogs_section_save_no_flash_on_json(self):
        period = ReconciliationPeriod.objects.create(
            cafe=self.cafe, title='دوره وب قیمت', period_start=self.p_start, period_end=self.p_end
        )
        resp_dash = self.client.get(self._url('reconciliation_dashboard'), {'period_id': period.id})
        self.assertEqual(resp_dash.status_code, 200)
        bootstrap_prods = {p['id']: p for p in resp_dash.context['bootstrap_data']['products']}
        self.assertEqual(bootstrap_prods[self.prod_coffee.id]['unit_price'], 1000.0)

        # JSON POST to cogs_section_save should not add Django flash messages
        resp_sec = self.client.post(
            self._url('cogs_section_save'),
            data=json.dumps({'section_id': self.menu_sec_bar.id, 'department_id': self.dept_bar.id}),
            content_type='application/json',
        )
        self.assertEqual(resp_sec.status_code, 200)
        from django.contrib.messages import get_messages
        self.assertEqual(list(get_messages(resp_sec.wsgi_request)), [])
