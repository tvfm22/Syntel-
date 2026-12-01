from django.test import Client, TestCase
from django.urls import reverse

from purchases.models import Cafe, PurchaseItem, PurchaseRequest, User


class MobileDailyFlowsTests(TestCase):
    """Tests for Wave 2 Agent 4: Login, Select Cafe, Requester & Purchasing Officer mobile flows."""

    def setUp(self):
        self.cafe = Cafe.objects.create(name='کافه تست', code='main', is_active=True)
        self.password = 'TestPass!123'
        self.requester = User.objects.create_user(
            username='req_mobile',
            password=self.password,
            role='kitchen',
            cafe=self.cafe,
        )
        self.purchasing = User.objects.create_user(
            username='po_mobile',
            password=self.password,
            role='purchasing',
            cafe=self.cafe,
        )
        self.admin = User.objects.create_superuser(
            username='admin_mobile',
            email='admin_mobile@example.com',
            password=self.password,
            role='admin',
            cafe=self.cafe,
        )
        self.client = Client()

    def test_login_page_mobile_and_pwa_markup(self):
        resp = self.client.get(reverse('login'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('manifest.webmanifest', html)
        self.assertIn('id="togglePasswordBtn"', html)
        self.assertIn('autocomplete="current-password"', html)
        self.assertIn('name="cafe_code"', html)
        self.assertIn('name="username"', html)
        self.assertIn('name="password"', html)

    def test_select_cafe_page_mobile_markup(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse('select_cafe'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('manifest.webmanifest', html)
        self.assertIn('data-pwa-clear-cache', html)
        self.assertIn('کافه تست', html)

    def test_requester_mobile_views_render_cleanly(self):
        self.client.force_login(self.requester)
        req = PurchaseRequest.objects.create(user=self.requester, cafe=self.cafe, status='pending')
        PurchaseItem.objects.create(request=req, name='قهوه', quantity=2, unit='کیلوگرم')

        for url_name in ['mobile_dashboard', 'purchase_requests_list', 'my_received_items', 'purchase_request', 'warehouse_request_form']:
            resp = self.client.get(reverse(url_name, kwargs={'cafe_code': self.cafe.code}))
            self.assertEqual(resp.status_code, 200, f'{url_name} returned {resp.status_code}')
            html = resp.content.decode('utf-8')
            self.assertIn('mobileAppBarTitle', html)
            self.assertIn('mobileBottomNav', html)

        pr_html = self.client.get(reverse('purchase_request', kwargs={'cafe_code': self.cafe.code})).content.decode('utf-8')
        self.assertIn('data-stepper', pr_html)
        self.assertIn('itemsMobileList', pr_html)
        self.assertIn('ui-sticky-bar', pr_html)

        wr_html = self.client.get(reverse('warehouse_request_form', kwargs={'cafe_code': self.cafe.code})).content.decode('utf-8')
        self.assertIn('data-stepper', wr_html)
        self.assertIn('itemsMobileList', wr_html)
        self.assertIn('ui-sticky-bar', wr_html)

    def test_purchasing_officer_mobile_views_render_cleanly(self):
        self.client.force_login(self.purchasing)
        for url_name in ['purchase_officer_dashboard', 'purchase_officer_history']:
            resp = self.client.get(reverse(url_name, kwargs={'cafe_code': self.cafe.code}))
            self.assertEqual(resp.status_code, 200, f'{url_name} returned {resp.status_code}')
            html = resp.content.decode('utf-8')
            self.assertIn('mobileAppBarTitle', html)
            self.assertIn('mobileBottomNav', html)
