import re
from types import SimpleNamespace

from django.contrib.auth.models import AnonymousUser
from django.contrib.messages import constants as message_constants
from django.contrib.messages.storage.fallback import FallbackStorage
from django.template import Context, Template
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from purchases.context_processors import cafe_context
from purchases.models import Cafe, OfficerAssignment, PurchaseItem, PurchaseRequest, User


class MobileAppShellTests(TestCase):
    """Tests for Wave 1 Agent 2: Mobile App Shell, Header, Role-Based Bottom Nav, and Context Processor."""

    def setUp(self):
        self.factory = RequestFactory()
        self.cafe = Cafe.objects.create(name='شعبه مرکزی', code='main', is_active=True)
        self.other_cafe = Cafe.objects.create(name='شعبه دوم', code='second', is_active=True)
        self.password = 'StrongPass!123'

    def _create_user(self, username, role='requester', cafe=None, is_superuser=False):
        if is_superuser:
            return User.objects.create_superuser(
                username=username,
                email=f'{username}@example.com',
                password=self.password,
                role=role,
                cafe=cafe,
            )
        return User.objects.create_user(
            username=username,
            password=self.password,
            role=role,
            cafe=cafe,
        )

    def _make_request(self, path, user, url_name='', cafe=None):
        request = self.factory.get(path)
        request.user = user
        request.session = {}
        if cafe is not None:
            request.cafe = cafe
        if url_name:
            request.resolver_match = SimpleNamespace(url_name=url_name)
        return request

    def _attach_messages(self, request, level_text_pairs):
        request.session = self.client.session
        storage = FallbackStorage(request)
        for level, text in level_text_pairs:
            storage.add(level, text)
        request._messages = storage
        return storage

    # ── 1. Context processor tests ─────────────────────────────────────

    def test_context_processor_unauthenticated_defaults(self):
        request = self._make_request('/login/', AnonymousUser())
        ctx = cafe_context(request)
        self.assertIsNone(ctx['current_cafe'])
        self.assertIsNone(ctx['cafe_code'])
        self.assertFalse(ctx['can_switch_cafe'])
        self.assertEqual(ctx['mobile_pending_received_count'], 0)

    def test_context_processor_pending_received_count_tenant_scoped(self):
        requester = self._create_user('req_badge', role='requester', cafe=self.cafe)

        # 2 fulfilled unconfirmed items in self.cafe
        pr_main = PurchaseRequest.objects.create(cafe=self.cafe, user=requester, status='purchased')
        item_1 = PurchaseItem.objects.create(request=pr_main, name='شیر', quantity=2, unit='لیتر')
        item_2 = PurchaseItem.objects.create(request=pr_main, name='قهوه', quantity=1, unit='کیلو')
        item_confirmed = PurchaseItem.objects.create(
            request=pr_main,
            name='شکر',
            quantity=1,
            unit='کیلو',
            received_confirmed_at=timezone.now(),
            received_confirmed_by=requester,
        )
        OfficerAssignment.objects.create(item=item_1, target_role='warehouse', status='fulfilled')
        OfficerAssignment.objects.create(item=item_2, target_role='warehouse', status='fulfilled')
        OfficerAssignment.objects.create(item=item_confirmed, target_role='warehouse', status='fulfilled')

        # 1 unconfirmed item belonging to another cafe (must NOT leak into main cafe count)
        pr_other = PurchaseRequest.objects.create(cafe=self.other_cafe, user=requester, status='purchased')
        item_other = PurchaseItem.objects.create(request=pr_other, name='چای', quantity=1, unit='بسته')
        OfficerAssignment.objects.create(item=item_other, target_role='warehouse', status='fulfilled')

        request = self._make_request(f'/{self.cafe.code}/mobile-dashboard/', requester, cafe=self.cafe)
        ctx = cafe_context(request)
        self.assertEqual(ctx['cafe_code'], 'main')
        self.assertEqual(ctx['mobile_pending_received_count'], 2)

        # Confirm item_1 & item_2 -> count drops to 0
        now = timezone.now()
        PurchaseItem.objects.filter(id__in=[item_1.id, item_2.id]).update(
            received_confirmed_at=now, received_confirmed_by=requester
        )
        ctx_after = cafe_context(request)
        self.assertEqual(ctx_after['mobile_pending_received_count'], 0)

    def test_context_processor_non_requester_has_zero_pending_received(self):
        manager = self._create_user('mgr_ctx', role='manager', cafe=self.cafe)
        request = self._make_request(f'/{self.cafe.code}/management-dashboard/', manager, cafe=self.cafe)
        ctx = cafe_context(request)
        self.assertEqual(ctx['mobile_pending_received_count'], 0)

    # ── 2. Role-based Bottom Nav matrix & URL resolution ──────────────

    def test_bottom_nav_renders_all_roles_without_no_reverse_match(self):
        role_expectations = [
            ('kitchen', False, ['mobile_dashboard', 'purchase_requests_list', 'purchase_request', 'my_received_items'], ['خانه', 'درخواست‌ها', 'ثبت درخواست', 'دریافتی‌ها', 'بیشتر']),
            ('bar', False, ['mobile_dashboard', 'purchase_requests_list', 'purchase_request', 'my_received_items'], ['خانه', 'درخواست‌ها', 'ثبت درخواست', 'دریافتی‌ها', 'بیشتر']),
            ('counter', False, ['mobile_dashboard', 'purchase_requests_list', 'purchase_request', 'my_received_items'], ['خانه', 'درخواست‌ها', 'ثبت درخواست', 'دریافتی‌ها', 'بیشتر']),
            ('cashier', False, ['mobile_dashboard', 'purchase_requests_list', 'purchase_request', 'my_received_items'], ['خانه', 'درخواست‌ها', 'ثبت درخواست', 'دریافتی‌ها', 'بیشتر']),
            ('facilities', False, ['mobile_dashboard', 'purchase_requests_list', 'purchase_request', 'my_received_items'], ['خانه', 'درخواست‌ها', 'ثبت درخواست', 'دریافتی‌ها', 'بیشتر']),
            ('requester', False, ['mobile_dashboard', 'purchase_requests_list', 'purchase_request', 'my_received_items'], ['خانه', 'درخواست‌ها', 'ثبت درخواست', 'دریافتی‌ها', 'بیشتر']),
            ('purchasing', False, ['purchase_officer_dashboard', 'purchase_officer_history'], ['لیست خرید من', 'سوابق خرید', 'بیشتر']),
            ('warehouse', False, ['warehouse_officer_dashboard', 'warehouse_my_purchases', 'stock_list', 'voucher_list'], ['تامین انبار', 'خریدها', 'موجودی', 'حواله‌ها', 'بیشتر']),
            ('manager', False, ['management_dashboard', 'all_departments_requests', 'ceo_debt_payments', 'analytics_dashboard'], ['داشبورد', 'درخواست کالا', 'بدهی‌ها', 'تحلیل‌ها', 'بیشتر']),
            ('ceo', False, ['management_dashboard', 'all_departments_requests', 'ceo_debt_payments', 'analytics_dashboard'], ['داشبورد', 'درخواست کالا', 'بدهی‌ها', 'تحلیل‌ها', 'بیشتر']),
            ('admin', False, ['finance_dashboard', 'invoices_list', 'debt_list', 'stock_list'], ['داشبورد', 'فاکتورها', 'پرداخت/بدهی', 'انبار و کالا', 'بیشتر']),
            ('finance_manager', False, ['finance_manager_dashboard', 'invoices_list', 'payment_list', 'stock_movements'], ['داشبورد', 'فاکتورها', 'پرداخت/بدهی', 'انبار و کالا', 'بیشتر']),
            ('accounting', False, ['finance_dashboard', 'purchase_orders_list', 'voucher_list', 'stock_movements'], ['داشبورد', 'سفارش‌ها', 'حواله‌ها', 'انبار و کالا', 'بیشتر']),
            ('requester', True, ['finance_dashboard', 'invoices_list', 'debt_list', 'stock_list'], ['داشبورد', 'فاکتورها', 'پرداخت/بدهی', 'انبار و کالا', 'بیشتر']),
        ]

        for idx, (role, is_super, url_names, expected_labels) in enumerate(role_expectations):
            uname = f'bnav_{role}_{idx}'
            user = self._create_user(uname, role=role, cafe=self.cafe, is_superuser=is_super)
            active_url_name = url_names[0]
            request = self._make_request(f'/{self.cafe.code}/', user, url_name=active_url_name, cafe=self.cafe)

            html = render_to_string(
                'dashboard_layout.html',
                {'cafe_code': self.cafe.code, 'current_cafe': self.cafe},
                request=request,
            )

            self.assertIn('id="mobileBottomNav"', html, f'Bottom nav missing for role={role}, superuser={is_super}')
            for name in url_names:
                resolved = reverse(name, kwargs={'cafe_code': self.cafe.code})
                self.assertIn(resolved, html, f'URL {name} ({resolved}) missing for role={role}')
            for label in expected_labels:
                self.assertIn(label, html, f'Label {label} missing for role={role}')

            # Active tab pill & aria-current="page"
            self.assertIn('is-active', html)
            self.assertIn('aria-current="page"', html)

    def test_bottom_nav_badge_and_primary_fab_for_requester(self):
        user = self._create_user('req_fab', role='requester', cafe=self.cafe)
        request = self._make_request(f'/{self.cafe.code}/mobile-dashboard/', user, url_name='mobile_dashboard', cafe=self.cafe)

        html_no_badge = render_to_string(
            'includes/mobile_bottom_nav.html',
            {'cafe_code': self.cafe.code, 'user': user, 'mobile_pending_received_count': 0},
            request=request,
        )
        self.assertIn('is-primary-fab', html_no_badge)
        self.assertNotIn('mobile-bnav-badge', html_no_badge)

        html_with_badge = render_to_string(
            'includes/mobile_bottom_nav.html',
            {'cafe_code': self.cafe.code, 'user': user, 'mobile_pending_received_count': 4},
            request=request,
        )
        self.assertIn('mobile-bnav-badge', html_with_badge)
        self.assertIn('>4<', html_with_badge)

    def test_bottom_nav_safe_when_cafe_code_missing_or_anonymous(self):
        user = self._create_user('no_cafe_u', role='manager', cafe=None)
        req_no_cafe = self._make_request('/select-cafe/', user)
        html_no_cafe = render_to_string(
            'includes/mobile_bottom_nav.html',
            {'cafe_code': None, 'user': user},
            request=req_no_cafe,
        )
        self.assertEqual(html_no_cafe.strip(), '')

        req_anon = self._make_request('/login/', AnonymousUser())
        html_anon = render_to_string(
            'includes/mobile_bottom_nav.html',
            {'cafe_code': self.cafe.code, 'user': AnonymousUser()},
            request=req_anon,
        )
        self.assertEqual(html_anon.strip(), '')

    # ── 3. Shared layout blocks, PWA hooks & header behavior ──────────

    def test_dashboard_layout_pwa_contract_and_blocks(self):
        user = self._create_user('shell_mgr', role='manager', cafe=None)
        request = self._make_request(f'/{self.cafe.code}/invoices/', user, url_name='invoices_list', cafe=self.cafe)

        child_tpl = Template(
            "{% extends 'dashboard_layout.html' %}"
            "{% block mobile_title %}لیست فاکتورها{% endblock %}"
            "{% block mobile_back_url %}/main/management-dashboard/{% endblock %}"
            "{% block mobile_header_actions %}<button type='button' class='test-hdr-act'>فیلتر</button>{% endblock %}"
            "{% block mobile_fab %}<button type='button' class='test-fab-btn'>ثبت سریع</button>{% endblock %}"
            "{% block content %}<div class='page-body'>محتوا</div>{% endblock %}"
        )
        html = child_tpl.render(
            Context({'cafe_code': self.cafe.code, 'current_cafe': self.cafe, 'request': request, 'user': user})
        )

        # Single viewport meta with viewport-fit=cover from pwa_head.html
        viewport_matches = re.findall(r'<meta[^>]+name=["\']viewport["\'][^>]*>', html, flags=re.I)
        self.assertEqual(len(viewport_matches), 1)
        self.assertIn('viewport-fit=cover', viewport_matches[0])

        # Required CSS & JS assets
        self.assertIn('css/dashboard_layout.css', html)
        self.assertIn('css/ui_system.css', html)
        self.assertIn('css/mobile_app.css', html)
        self.assertIn('js/pwa.js', html)
        self.assertIn('js/mobile_ui.js', html)

        # All 4 shared blocks rendered in the right slots; mobile top bar always displays Kuker brand logo
        self.assertIn('id="mobileAppBarTitle" hidden>لیست فاکتورها</span>', html)
        self.assertIn('id="mobileAppBarBrand"', html)
        self.assertIn('<span class="mobile-brand-wordmark">Kuker</span>', html)
        self.assertIn('href="/main/management-dashboard/" class="mobile-back-btn"', html)
        self.assertIn('test-hdr-act', html)
        self.assertIn('test-fab-btn', html)

        # PWA hooks in drawer & logout & cafe switch
        self.assertIn('data-pwa-install-btn hidden', html)
        logout_url = reverse('logout')
        self.assertIn(f'action="{logout_url}" data-pwa-clear-cache', html)
        self.assertIn('class="switch-cafe-link"', html)
        self.assertIn('data-pwa-clear-cache', html)

    def test_dashboard_layout_main_tab_page_shows_kuker_logo_and_menu_btn(self):
        user = self._create_user('shell_main', role='admin', cafe=self.cafe)
        request = self._make_request(f'/{self.cafe.code}/finance-dashboard/', user, url_name='finance_dashboard', cafe=self.cafe)
        html = render_to_string(
            'dashboard_layout.html',
            {'cafe_code': self.cafe.code, 'current_cafe': self.cafe},
            request=request,
        )
        self.assertIn('href="" class="mobile-back-btn"', html)
        self.assertIn('id="menuToggle"', html)
        self.assertIn('id="mobileAppBarBrand"', html)
        self.assertIn('<span class="mobile-brand-wordmark">Kuker</span>', html)
        self.assertIn(self.cafe.name, html)

    def test_messages_render_inside_mobile_toast_container(self):
        user = self._create_user('toast_u', role='requester', cafe=self.cafe)
        request = self._make_request(f'/{self.cafe.code}/mobile-dashboard/', user, url_name='mobile_dashboard', cafe=self.cafe)
        storage = self._attach_messages(request, [(message_constants.SUCCESS, 'درخواست با موفقیت ثبت شد')])

        html = render_to_string(
            'dashboard_layout.html',
            {'cafe_code': self.cafe.code, 'current_cafe': self.cafe, 'messages': storage},
            request=request,
        )
        self.assertIn('id="mobileToastContainer"', html)
        self.assertIn('data-alert', html)
        self.assertIn('درخواست با موفقیت ثبت شد', html)
        self.assertIn('dismissAlert', html)

    # ── 4. Tenant & Role UI isolation and real view integration ───────

    def test_real_role_dashboards_render_app_shell_and_enforce_auth(self):
        # Unauthenticated access redirects to login
        unauth_resp = self.client.get(reverse('mobile_dashboard', kwargs={'cafe_code': self.cafe.code}))
        self.assertEqual(unauth_resp.status_code, 302)

        role_views = [
            ('requester', 'mobile_dashboard', False),
            ('purchasing', 'purchase_officer_dashboard', False),
            ('warehouse', 'warehouse_officer_dashboard', False),
            ('manager', 'management_dashboard', False),
            ('admin', 'finance_dashboard', False),
            ('finance_manager', 'finance_manager_dashboard', False),
        ]
        for role, view_name, is_super in role_views:
            username = f'live_{role}'
            self._create_user(username, role=role, cafe=self.cafe, is_superuser=is_super)
            self.client.force_login(User.objects.get(username=username))
            resp = self.client.get(reverse(view_name, kwargs={'cafe_code': self.cafe.code}), follow=True)
            self.assertEqual(resp.status_code, 200, f'Expected 200 for {view_name} as {role}')
            content = resp.content.decode('utf-8')
            self.assertIn('id="mobileTopBar"', content)
            self.assertIn('id="mobileBottomNav"', content)
            self.assertIn('data-pwa-install-btn', content)

            # Cross-cafe isolation: user bound to self.cafe cannot access other_cafe
            cross_resp = self.client.get(reverse(view_name, kwargs={'cafe_code': self.other_cafe.code}))
            self.assertIn(cross_resp.status_code, (302, 403, 404))
