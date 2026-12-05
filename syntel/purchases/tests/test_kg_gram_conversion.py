# -*- coding: utf-8 -*-
"""Tests for kg <-> gram convertibility in ordering & inventory, and automatic per-gram COGS."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from purchases.models import (
    Cafe,
    Category,
    KukerItem,
    KukerRecipeLine,
    MenuSection,
    OfficerAssignment,
    Product,
    PurchaseItem,
    PurchaseRequest,
    StockItem,
    StockTransaction,
    Unit,
    Warehouse,
    WarehouseRequest,
    WarehouseRequestItem,
    WarehouseVoucher,
    WarehouseVoucherItem,
)
from purchases.services.inventory import VoucherValidationError, finalize_voucher
from purchases.services.menu_cogs import compute_cogs

User = get_user_model()


def _set_cafe_session(client, cafe):
    session = client.session
    session['selected_cafe_id'] = cafe.id
    session['selected_cafe_code'] = cafe.code
    session.save()


class KgGramConversionTests(TestCase):

    def setUp(self):
        self.cafe = Cafe.objects.create(name='TestCafe', code='tcafe', is_active=True)
        self.manager = User.objects.create_user(
            username='mgr_kg', password='testpass123', role='manager', cafe=self.cafe
        )
        self.warehouse_user = User.objects.create_user(
            username='wh_kg', password='testpass123', role='warehouse', cafe=self.cafe
        )
        self.requester = User.objects.create_user(
            username='req_kg', password='testpass123', role='kitchen', cafe=self.cafe
        )

        self.unit_kg = Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=self.cafe)
        self.unit_gram = Unit.objects.create(name='گرم', symbol='g', cafe=self.cafe)
        self.unit_piece = Unit.objects.create(name='عدد', symbol='pcs', cafe=self.cafe)

        self.cat = Category.objects.create(name='مواد اولیه', cafe=self.cafe)
        self.wh = Warehouse.objects.create(
            cafe=self.cafe, code='WH1', name='انبار مرکزی', is_active=True
        )
        self.product = Product.objects.create(
            name='پودر کاکائو',
            category=self.cat,
            unit=self.unit_kg,
            destination_warehouse=self.wh,
            cafe=self.cafe,
        )
        self.stock = StockItem.objects.create(
            product=self.product,
            warehouse=self.wh,
            quantity=Decimal('2.0000'),
            min_quantity=Decimal('0.50'),
            unit=self.unit_kg,
        )

        self.client = Client()
        _set_cafe_session(self.client, self.cafe)
        self.client.force_login(self.manager)

    def _url(self, name, **kwargs):
        return reverse(name, kwargs={'cafe_code': 'tcafe', **kwargs})

    # ── 1) Inventory vouchers: kg <-> gram conversion ─────────────────────

    def test_voucher_issue_in_grams_deducts_kilograms_from_stock(self):
        v = WarehouseVoucher.objects.create(
            cafe=self.cafe,
            voucher_type='issue',
            status='submitted',
            voucher_number='ISS-KG-1',
            source_warehouse=self.wh,
            created_by=self.manager,
        )
        WarehouseVoucherItem.objects.create(
            voucher=v,
            product=self.product,
            stock_item=self.stock,
            unit=self.unit_gram,
            base_quantity=Decimal('500'),
        )
        finalize_voucher(v, finalized_by=self.manager)

        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, Decimal('1.5000'))
        self.assertEqual(self.stock.unit_id, self.unit_kg.id)

        tx = StockTransaction.objects.get(voucher=v)
        self.assertEqual(tx.quantity, Decimal('0.5000'))
        self.assertEqual(tx.unit_id, self.unit_kg.id)
        self.assertEqual(tx.previous_quantity, Decimal('2.0000'))
        self.assertEqual(tx.new_quantity, Decimal('1.5000'))

    def test_voucher_receipt_in_kg_adds_grams_to_gram_stock(self):
        gram_product = Product.objects.create(
            name='هل سبز',
            category=self.cat,
            unit=self.unit_gram,
            destination_warehouse=self.wh,
            cafe=self.cafe,
        )
        gram_stock = StockItem.objects.create(
            product=gram_product,
            warehouse=self.wh,
            quantity=Decimal('500.0000'),
            unit=self.unit_gram,
        )
        v = WarehouseVoucher.objects.create(
            cafe=self.cafe,
            voucher_type='receipt',
            status='submitted',
            voucher_number='REC-G-1',
            destination_warehouse=self.wh,
            created_by=self.manager,
        )
        WarehouseVoucherItem.objects.create(
            voucher=v,
            product=gram_product,
            stock_item=gram_stock,
            unit=self.unit_kg,
            base_quantity=Decimal('1.5'),
        )
        finalize_voucher(v, finalized_by=self.manager)

        gram_stock.refresh_from_db()
        self.assertEqual(gram_stock.quantity, Decimal('2000.0000'))
        tx = StockTransaction.objects.get(voucher=v)
        self.assertEqual(tx.quantity, Decimal('1500.0000'))
        self.assertEqual(tx.unit_id, self.unit_gram.id)

    def test_voucher_incompatible_unit_still_rejected(self):
        v = WarehouseVoucher.objects.create(
            cafe=self.cafe,
            voucher_type='issue',
            status='submitted',
            voucher_number='ISS-BAD-1',
            source_warehouse=self.wh,
            created_by=self.manager,
        )
        WarehouseVoucherItem.objects.create(
            voucher=v,
            product=self.product,
            stock_item=self.stock,
            unit=self.unit_piece,
            base_quantity=Decimal('1'),
        )
        with self.assertRaises(VoucherValidationError):
            finalize_voucher(v, finalized_by=self.manager)

    # ── 2) Ordering & Warehouse Fulfillment: gram request from kg stock ───

    def test_warehouse_officer_dashboard_fulfills_gram_request_from_kg_stock(self):
        pr = PurchaseRequest.objects.create(
            cafe=self.cafe, user=self.requester, status='pending', manager_confirmed=True
        )
        pi = PurchaseItem.objects.create(
            request=pr,
            product=self.product,
            name=self.product.name,
            quantity=Decimal('500'),
            unit='گرم',
        )
        assignment = OfficerAssignment.objects.create(
            item=pi, target_role='warehouse', status='pending'
        )

        self.client.force_login(self.warehouse_user)
        resp = self.client.post(
            self._url('warehouse_officer_dashboard'),
            data={
                'action': 'fulfill',
                'item_id': str(pi.id),
                'stock_item_id': [str(self.stock.id)],
                'qty': ['500'],
            },
        )
        self.assertEqual(resp.status_code, 302)

        self.stock.refresh_from_db()
        pi.refresh_from_db()
        assignment.refresh_from_db()
        self.assertEqual(self.stock.quantity, Decimal('1.5000'))
        self.assertEqual(pi.supply_status, 'from_stock')
        self.assertEqual(pi.purchased_quantity, Decimal('500.0000'))
        self.assertEqual(assignment.supplied_quantity, Decimal('0.5000'))

    def test_process_warehouse_request_fulfills_gram_request_from_kg_stock(self):
        wr = WarehouseRequest.objects.create(cafe=self.cafe, user=self.requester, status='pending')
        wri = WarehouseRequestItem.objects.create(
            warehouse_request=wr,
            product=self.product,
            name=self.product.name,
            quantity=Decimal('250'),
            unit='گرم',
        )
        self.client.force_login(self.warehouse_user)
        resp = self.client.post(
            self._url('process_warehouse_request', request_id=wr.id),
            data={
                f'supply_status_{wri.id}': 'from_stock',
                f'stock_item_{wri.id}': str(self.stock.id),
                f'supplied_qty_{wri.id}': '250',
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, Decimal('1.7500'))

    def test_mobile_fulfill_converts_grams_to_kg_stock(self):
        pr = PurchaseRequest.objects.create(
            cafe=self.cafe, user=self.requester, status='pending', manager_confirmed=True
        )
        pi = PurchaseItem.objects.create(
            request=pr,
            product=self.product,
            name=self.product.name,
            quantity=Decimal('750'),
            unit='گرم',
        )
        OfficerAssignment.objects.create(
            item=pi, target_role='warehouse', status='pending'
        )
        api = APIClient()
        api.force_authenticate(user=self.warehouse_user)
        resp = api.post(
            reverse('mobile_api_warehouse_item_action', kwargs={'cafe_code': self.cafe.code, 'item_id': pi.id}),
            data={'action': 'fulfill', 'allocations': [{'stock_item_id': self.stock.id, 'quantity': '750'}]},
            format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, Decimal('1.2500'))

    # ── 3) COGS: automatic price per gram when product/price is in kg ─────

    def test_product_create_with_kg_price_auto_calculates_per_gram_for_cogs(self):
        resp = self.client.post(
            self._url('product_create'),
            data={
                'name': 'کره حیوانی',
                'category': str(self.cat.id),
                'unit': str(self.unit_kg.id),
                'min_stock': '1',
                'base_unit_price': '400000',
                'price_unit': 'کیلوگرم',
                'usage_location': 'general',
                'is_active': 'on',
            },
        )
        self.assertEqual(resp.status_code, 302)
        prod = Product.objects.get(cafe=self.cafe, name='کره حیوانی')
        self.assertEqual(prod.base_unit_price, Decimal('400.0000'))
        self.assertEqual(prod.smallest_unit, 'گرم')

        raw = KukerItem.objects.get(cafe=self.cafe, product=prod)
        self.assertEqual(raw.price, Decimal('400.0000'))
        self.assertEqual(raw.out_unit, 'گرم')

        sec = MenuSection.objects.create(cafe=self.cafe, name='منو')
        dish = KukerItem.objects.create(
            cafe=self.cafe, key='cake', name='کیک', kind=KukerItem.KIND_DISH,
            section=sec, out_qty=Decimal('1'), out_unit='پرس',
        )
        KukerRecipeLine.objects.create(
            item=dish, material=raw, quantity=Decimal('50'), unit='گرم',
        )
        res = compute_cogs({str(dish.id): 1}, cafe=self.cafe)
        self.assertEqual(res['total_cost'], Decimal('20000'))
