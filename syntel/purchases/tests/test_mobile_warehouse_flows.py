from django.test import Client, TestCase
from django.urls import reverse

from purchases.models import Cafe, Category, Product, StockItem, Unit, User, Warehouse


class MobileWarehouseFlowsTests(TestCase):
    """Tests for Wave 2 Agent 5: Warehouse Officer, Stock, Vouchers & Assets mobile flows."""

    def setUp(self):
        self.cafe = Cafe.objects.create(name='کافه انبار', code='main', is_active=True)
        self.password = 'TestPass!123'
        self.warehouse_user = User.objects.create_user(
            username='wh_mobile',
            password=self.password,
            role='warehouse',
            cafe=self.cafe,
        )
        self.admin = User.objects.create_superuser(
            username='admin_wh',
            email='admin_wh@example.com',
            password=self.password,
            role='admin',
            cafe=self.cafe,
        )
        self.unit = Unit.objects.create(name='کیلوگرم')
        self.cat = Category.objects.create(name='مواد اولیه', cafe=self.cafe)
        self.product = Product.objects.create(
            name='شکر سفید',
            category=self.cat,
            unit=self.unit,
            cafe=self.cafe,
            is_complete=True,
        )
        self.warehouse = Warehouse.objects.create(name='انبار مرکزی', cafe=self.cafe)
        StockItem.objects.create(
            product=self.product,
            warehouse=self.warehouse,
            quantity=10,
            min_quantity=5,
        )
        self.client = Client()

    def test_warehouse_officer_and_draft_render_mobile_shell(self):
        self.client.force_login(self.warehouse_user)
        for url_name in ['warehouse_officer_dashboard', 'warehouse_purchase_draft']:
            resp = self.client.get(reverse(url_name, kwargs={'cafe_code': self.cafe.code}), follow=True)
            self.assertEqual(resp.status_code, 200, f'{url_name} returned {resp.status_code}')
            html = resp.content.decode('utf-8')
            self.assertIn('mobileAppBarTitle', html)
            self.assertIn('mobileBottomNav', html)

    def test_stock_and_vouchers_render_mobile_cards(self):
        self.client.force_login(self.warehouse_user)
        stock_html = self.client.get(reverse('stock_list', kwargs={'cafe_code': self.cafe.code})).content.decode('utf-8')
        self.assertIn('ui-mobile-list', stock_html)
        self.assertIn('ui-desktop-table', stock_html)
        self.assertIn('شکر سفید', stock_html)

        for url_name in ['voucher_list', 'stock_movements']:
            resp = self.client.get(reverse(url_name, kwargs={'cafe_code': self.cafe.code}))
            self.assertEqual(resp.status_code, 200, f'{url_name} returned {resp.status_code}')
            html = resp.content.decode('utf-8')
            self.assertIn('ui-mobile-list', html)
            self.assertIn('ui-desktop-table', html)

    def test_assets_views_render_mobile_shell(self):
        self.client.force_login(self.admin)
        for url_name in ['assets_dashboard', 'asset_audit_list']:
            resp = self.client.get(reverse(url_name, kwargs={'cafe_code': self.cafe.code}))
            self.assertEqual(resp.status_code, 200, f'{url_name} returned {resp.status_code}')
            html = resp.content.decode('utf-8')
            self.assertIn('mobileAppBarTitle', html)
