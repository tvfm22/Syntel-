"""End-to-end tests for MCP out-of-band web approval UI, safety guards, and tool surface."""
from __future__ import annotations

import json
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.test import Client

from mcp_bridge.models import McpApiKey, McpAuditLog, McpPendingChange, McpSettings
from purchases.models import Cafe, Category, Product, Unit

User = get_user_model()

LOCMEM_CACHE = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'mcp-approval-ui-e2e-tests',
    }
}

EXPECTED_TOOLS = {
    'list_models',
    'describe_model',
    'list_cafes_and_reference_data',
    'query_records',
    'run_readonly_sql',
    'diagnose_vouchers',
    'get_pending_change',
    'list_pending_changes',
    'list_mcp_audit_logs',
    'propose_voucher_fix',
    'propose_product_changes',
    'propose_recipe_changes',
    'propose_excel_import',
    'propose_catalog_mutation',
}


def _mcp_rpc(client: Client, token: str, method: str, params: dict | None = None, req_id: int = 1):
    body: dict = {'jsonrpc': '2.0', 'id': req_id, 'method': method}
    if params is not None:
        body['params'] = params
    return client.post(
        '/mcp/',
        data=json.dumps(body),
        content_type='application/json',
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )


def _extract_tool_payload(response) -> dict:
    assert response.status_code == 200
    data = response.json()
    assert 'error' not in data, f'Unexpected JSON-RPC error: {data}'
    result = data['result']
    assert result.get('isError') is not True, f'Unexpected tool error: {result}'
    text = result['content'][0]['text']
    return json.loads(text)


@pytest.fixture(autouse=True)
def _clear_cache_and_enable_mcp(db, settings):
    settings.MCP_ENABLED = True
    settings.MCP_OAUTH_ENABLED = True
    settings.CACHES = LOCMEM_CACHE
    settings.DEBUG = True
    cache.clear()
    settings_obj = McpSettings.get_solo()
    settings_obj.is_enabled = True
    settings_obj.read_only_mode = False
    settings_obj.save()
    yield
    cache.clear()


@pytest.fixture
def cafe_a(db):
    return Cafe.objects.create(name='کافه آلفا', code='alpha')


@pytest.fixture
def cafe_b(db):
    return Cafe.objects.create(name='کافه بتا', code='beta')


@pytest.fixture
def senior_ceo(db):
    return User.objects.create_user(
        username='ceo_e2e',
        password='StrongPassword123!',
        role='ceo',
        cafe=None,
    )


@pytest.fixture
def manager_b(db, cafe_b):
    return User.objects.create_user(
        username='mgr_beta_e2e',
        password='StrongPassword123!',
        role='manager',
        cafe=cafe_b,
    )


@pytest.fixture
def requester_a(db, cafe_a):
    return User.objects.create_user(
        username='req_alpha_e2e',
        password='StrongPassword123!',
        role='requester',
        cafe=cafe_a,
    )


@pytest.fixture
def product_a(db, cafe_a):
    category = Category.objects.create(name='نوشیدنی', cafe=cafe_a)
    unit = Unit.objects.create(name='کیلوگرم', cafe=cafe_a)
    return Product.objects.create(
        name='دانه قهوه عربیکا',
        category=category,
        unit=unit,
        cafe=cafe_a,
        base_unit_price=Decimal('500000'),
        smallest_unit='گرم',
    )


@pytest.fixture
def rw_api_key(db, senior_ceo):
    raw, prefix, digest = McpApiKey.generate_key()
    key = McpApiKey.objects.create(
        name='Gemini E2E Key',
        key_prefix=prefix,
        key_hash=digest,
        user=senior_ceo,
        scope='read_write',
    )
    return raw, key


def _propose_price_update(client: Client, token: str, product: Product, new_price: str, reason: str) -> dict:
    assert product.cafe is not None
    resp = _mcp_rpc(
        client,
        token,
        'tools/call',
        {
            'name': 'propose_product_changes',
            'arguments': {
                'cafe_code': product.cafe.code,
                'reason': reason,
                'operations': [
                    {
                        'op': 'update',
                        'id': product.id,
                        'data': {'base_unit_price': new_price},
                    }
                ],
            },
        },
    )
    return _extract_tool_payload(resp)


class TestApprovalUiE2E:
    def test_full_e2e_proposal_approval_double_click_and_poll(
        self,
        cafe_a,
        cafe_b,
        senior_ceo,
        manager_b,
        requester_a,
        product_a,
        rw_api_key,
    ):
        raw_token, _ = rw_api_key
        api_client = Client()

        # 1. tools/list returns all 14 registered tools and NEVER exposes apply_change
        list_resp = _mcp_rpc(api_client, raw_token, 'tools/list')
        assert list_resp.status_code == 200
        tools = list_resp.json()['result']['tools']
        tool_names = {t['name'] for t in tools}
        assert len(tool_names) == 14
        assert tool_names == EXPECTED_TOOLS
        assert 'apply_change' not in tool_names

        # 2. Gemini proposes a product price update via POST /mcp/ -> DB unchanged
        reason = 'به‌روزرسانی قیمت خرید جدید دانه قهوه'
        staged = _propose_price_update(api_client, raw_token, product_a, '650000', reason)
        pid = staged['proposal_id']
        assert staged['status'] == 'pending_approval'
        assert f'/mcp/approvals/{pid}/' in staged['approval_url']

        product_a.refresh_from_db()
        assert product_a.base_unit_price == Decimal('500000')

        # 3a. Unauthenticated user visiting list & detail redirects to /login/
        anon_client = Client()
        r_anon_list = anon_client.get('/mcp/approvals/')
        assert r_anon_list.status_code == 302
        assert '/login/' in r_anon_list['Location']

        r_anon_detail = anon_client.get(f'/mcp/approvals/{pid}/')
        assert r_anon_detail.status_code == 302
        assert '/login/' in r_anon_detail['Location']

        # 3b. Non-senior staff (requester) gets 403 on list, detail, and decide
        req_client = Client()
        req_client.force_login(requester_a)
        assert req_client.get('/mcp/approvals/').status_code == 403
        assert req_client.get(f'/mcp/approvals/{pid}/').status_code == 403
        assert (
            req_client.post(f'/mcp/approvals/{pid}/decide/', {'decision': 'approve'}).status_code
            == 403
        )

        # 4. Restricted manager of another cafe (cafe_b) cannot view or approve cafe_a proposal
        mgr_b_client = Client()
        mgr_b_client.force_login(manager_b)
        r_mgr_list = mgr_b_client.get('/mcp/approvals/')
        assert r_mgr_list.status_code == 200
        assert pid not in r_mgr_list.content.decode('utf-8')

        r_mgr_detail = mgr_b_client.get(f'/mcp/approvals/{pid}/')
        assert r_mgr_detail.status_code in (403, 404)

        r_mgr_decide = mgr_b_client.post(f'/mcp/approvals/{pid}/decide/', {'decision': 'approve'})
        assert r_mgr_decide.status_code in (403, 404)

        product_a.refresh_from_db()
        assert product_a.base_unit_price == Decimal('500000')

        # 5. Senior CEO visits list & detail, sees Persian reason & Diff, approves
        ceo_client = Client()
        ceo_client.force_login(senior_ceo)

        r_list = ceo_client.get('/mcp/approvals/')
        assert r_list.status_code == 200
        list_html = r_list.content.decode('utf-8')
        assert 'dir="rtl"' in list_html
        assert f'/mcp/approvals/{pid}/' in list_html

        r_detail = ceo_client.get(f'/mcp/approvals/{pid}/')
        assert r_detail.status_code == 200
        detail_html = r_detail.content.decode('utf-8')
        assert reason in detail_html
        assert '500000' in detail_html
        assert '650000' in detail_html
        assert 'تایید و اجرا' in detail_html
        assert 'رد پیشنهاد' in detail_html

        r_approve = ceo_client.post(f'/mcp/approvals/{pid}/decide/', {'decision': 'approve'})
        assert r_approve.status_code == 302
        assert r_approve['Location'].endswith(f'/mcp/approvals/{pid}/')

        product_a.refresh_from_db()
        assert product_a.base_unit_price == Decimal('650000')

        applied_logs = McpAuditLog.objects.filter(pending_change_id=pid, status='applied')
        assert applied_logs.count() == 1
        assert applied_logs.first().approved_by_id == senior_ceo.id

        # 6. Review Focus #2: Double-click second POST redirects cleanly (no 500) & does not re-execute
        r_double = ceo_client.post(f'/mcp/approvals/{pid}/decide/', {'decision': 'approve'})
        assert r_double.status_code == 302
        assert r_double['Location'].endswith(f'/mcp/approvals/{pid}/')
        msgs = [m.message for m in get_messages(r_double.wsgi_request)]
        assert msgs, 'Expected a Persian flash message on double-click conflict'
        assert McpAuditLog.objects.filter(pending_change_id=pid, status='applied').count() == 1

        # 7. Gemini polls get_pending_change over /mcp/ and sees status == 'applied'
        poll_resp = _mcp_rpc(
            api_client,
            raw_token,
            'tools/call',
            {'name': 'get_pending_change', 'arguments': {'proposal_id': pid}},
            req_id=2,
        )
        poll_data = _extract_tool_payload(poll_resp)
        assert poll_data['status'] == 'applied'
        assert poll_data['proposal_id'] == pid

    def test_reject_flow_updates_status_and_leaves_db_unchanged(
        self,
        senior_ceo,
        product_a,
        rw_api_key,
    ):
        raw_token, _ = rw_api_key
        api_client = Client()
        staged = _propose_price_update(api_client, raw_token, product_a, '700000', 'پیشنهاد تستی رد')
        pid = staged['proposal_id']

        ceo_client = Client()
        ceo_client.force_login(senior_ceo)
        r_reject = ceo_client.post(
            f'/mcp/approvals/{pid}/decide/',
            {'decision': 'reject', 'rejection_reason': 'نیاز نیست'},
        )
        assert r_reject.status_code == 302
        assert r_reject['Location'].endswith(f'/mcp/approvals/{pid}/')

        pending = McpPendingChange.objects.get(pk=pid)
        assert pending.status == 'rejected'
        assert pending.rejection_reason == 'نیاز نیست'

        product_a.refresh_from_db()
        assert product_a.base_unit_price == Decimal('500000')

        rejected_logs = McpAuditLog.objects.filter(pending_change_id=pid, status='rejected')
        assert rejected_logs.count() == 1

    def test_stale_hash_ux_redirects_cleanly_and_preserves_concurrent_edit(
        self,
        senior_ceo,
        product_a,
        rw_api_key,
    ):
        raw_token, _ = rw_api_key
        api_client = Client()
        staged = _propose_price_update(api_client, raw_token, product_a, '600000', 'تغییر قیمت همزمان')
        pid = staged['proposal_id']

        # Concurrent edit to product_a invalidates expected_state_hash
        product_a.base_unit_price = Decimal('555000')
        product_a.save(update_fields=['base_unit_price'])

        ceo_client = Client()
        ceo_client.force_login(senior_ceo)
        r_approve = ceo_client.post(f'/mcp/approvals/{pid}/decide/', {'decision': 'approve'})
        assert r_approve.status_code == 302
        assert r_approve['Location'].endswith(f'/mcp/approvals/{pid}/')

        msgs = [m.message for m in get_messages(r_approve.wsgi_request)]
        assert msgs, 'Expected Persian error flash message for stale state hash'

        product_a.refresh_from_db()
        assert product_a.base_unit_price == Decimal('555000')

        pending = McpPendingChange.objects.get(pk=pid)
        assert pending.status == 'pending_approval'

    def test_csrf_enforced_on_decide_post(self, senior_ceo, product_a, rw_api_key):
        raw_token, _ = rw_api_key
        api_client = Client()
        staged = _propose_price_update(api_client, raw_token, product_a, '610000', 'تست CSRF')
        pid = staged['proposal_id']

        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(senior_ceo)
        r_no_csrf = csrf_client.post(f'/mcp/approvals/{pid}/decide/', {'decision': 'approve'})
        assert r_no_csrf.status_code == 403

        product_a.refresh_from_db()
        assert product_a.base_unit_price == Decimal('500000')

    def test_xss_payload_is_escaped_and_read_only_banner_shown(self, senior_ceo, product_a, rw_api_key):
        raw_token, _ = rw_api_key
        api_client = Client()
        xss = '<script>alert("xss")</script>'
        staged = _propose_price_update(api_client, raw_token, product_a, '620000', xss)
        pid = staged['proposal_id']

        settings_obj = McpSettings.get_solo()
        settings_obj.read_only_mode = True
        settings_obj.save()

        ceo_client = Client()
        ceo_client.force_login(senior_ceo)

        r_list = ceo_client.get('/mcp/approvals/?status=pending_approval')
        assert r_list.status_code == 200
        list_html = r_list.content.decode('utf-8')
        assert 'فقط خواندنی' in list_html or 'فقط-خواندنی' in list_html
        assert '<script>alert("xss")</script>' not in list_html

        r_detail = ceo_client.get(f'/mcp/approvals/{pid}/')
        assert r_detail.status_code == 200
        detail_html = r_detail.content.decode('utf-8')
        assert '<script>alert("xss")</script>' not in detail_html
        assert '&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;' in detail_html
