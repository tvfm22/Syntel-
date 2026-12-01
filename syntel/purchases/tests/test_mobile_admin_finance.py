from django.test import Client, TestCase
from django.urls import reverse

from purchases.models import Cafe, Category, Product, Unit, User


class MobileAdminFinanceTests(TestCase):
    """Tests for Wave 2 Agent 6: Paginated product_list, Finance, Debt, Invoices & Management mobile views."""

    def setUp(self):
        self.cafe = Cafe.objects.create(name='کافه مالی', code='main', is_active=True)
        self.password = 'TestPass!123'
        self.admin = User.objects.create_superuser(
            username='admin_fin',
            email='admin_fin@example.com',
            password=self.password,
            role='admin',
            cafe=self.cafe,
        )
        self.unit = Unit.objects.create(name='کیلوگرم')
        self.cat = Category.objects.create(name='نوشیدنی', cafe=self.cafe)
        for i in range(45):
            Product.objects.create(
                name=f'محصول شماره {i + 1:02d}',
                category=self.cat,
                unit=self.unit,
                cafe=self.cafe,
                is_complete=True,
                is_active=True,
            )
        self.client = Client()
        self.client.force_login(self.admin)

    def test_product_list_pagination_preserves_total_stats_and_mobile_markup(self):
        url = reverse('product_list', kwargs={'cafe_code': self.cafe.code})
        resp1 = self.client.get(url)
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(resp1.context['product_stats']['total'], 45)
        self.assertEqual(len(resp1.context['products']), 40)
        self.assertTrue(resp1.context['page_obj'].has_next())

        html = resp1.content.decode('utf-8')
        self.assertIn('ui-filter-sheet', html)
        self.assertIn('ui-mobile-list', html)
        self.assertIn('ui-desktop-table', html)
        self.assertIn('ui-pagination', html)

        resp2 = self.client.get(f'{url}?page=2&per_page=40')
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.context['product_stats']['total'], 45)
        self.assertEqual(len(resp2.context['products']), 5)

    def test_admin_finance_management_views_render_mobile_shell(self):
        url_names = [
            'invoices_list',
            'invoice_register',
            'payment_list',
            'debt_list',
            'ceo_debt_payments',
            'finance_dashboard',
            'management_dashboard',
            'request_management_dashboard',
            'all_departments_requests',
        ]
        for url_name in url_names:
            resp = self.client.get(reverse(url_name, kwargs={'cafe_code': self.cafe.code}), follow=True)
            self.assertEqual(resp.status_code, 200, f'{url_name} returned {resp.status_code}')
            html = resp.content.decode('utf-8')
            self.assertIn('mobileAppBarTitle', html, f'{url_name} missing mobileAppBarTitle')
            self.assertIn('mobileBottomNav', html, f'{url_name} missing mobileBottomNav')
