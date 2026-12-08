# Syntel MCP Bridge Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a native Django app (`mcp_bridge`) inside Syntel providing a Stateless Streamable HTTP MCP server (`/mcp/`) with OAuth 2.1 + PKCE + Dynamic Client Registration, static Bearer API keys, full read-only database inspection, domain-safe write proposals (vouchers, products/recipes, Excel/CSV import, master catalog), and mandatory out-of-band human approval in the Syntel web UI.

**Architecture:** A standalone `syntel/mcp_bridge/` Django app wired into the existing WSGI/Gunicorn (`workers = 2`, `sync`) ParsPack deployment without adding ASGI or a second process. Gemini connects over HTTPS using OAuth 2.1 or Bearer tokens scoped to senior Syntel users (`is_superuser`, `ceo`, `manager`, `admin`), reads across all ~50 non-secret models, and submits validated change proposals (`McpPendingChange`) that contain zero MCP-side execution tools; only an authenticated admin clicking "تایید و اجرا" in `/mcp/approvals/<uuid>/` triggers automatic pre-change backup, `expected_state_hash` verification, atomic execution via Syntel's real domain services, and immutable `McpAuditLog` recording.

**Tech Stack:** Python 3.11/3.12, Django 5.2, Django REST Framework, SQLite (WAL) / PostgreSQL, `sqlparse`, `openpyxl`, `jdatetime`, `pytest` + `pytest-django`, Nginx (ParsPack).

**Spec:** `docs/superpowers/specs/2026-12-08-mcp-server-design.md`

## Global Constraints

- Runs on ParsPack under Nginx + Gunicorn (`workers = 2`, `worker_class = 'sync'`, `timeout = 120`); all MCP requests MUST be stateless (`application/json`, no persistent SSE streams) and finish well within Nginx's `60s` timeout.
- Must support both SQLite (WAL mode) and PostgreSQL (`DB_HOST` env var) for read-only SQL guards and pre-change backups.
- No new external Python dependencies required in `requirements.txt` (uses stdlib + existing `django`, `sqlparse`, `openpyxl`, `jdatetime`).
- `MCP_ENABLED` defaults to `False` (returns `404` on `/mcp/` and OAuth routes until explicitly enabled); `MCP_OAUTH_ENABLED` defaults to `False`; HTTPS is enforced when `not settings.DEBUG`.
- MCP access is strictly restricted to active senior users (`user.is_superuser` or `user.role in ('ceo', 'manager', 'admin')`).
- No MCP tool may execute a database mutation directly — every write tool only creates a `McpPendingChange` (`status='pending_approval'`, default TTL `1800s`, max `500` records per proposal, max `5 MB` Base64 Excel payload) and returns `approval_url`.
- Hard limits: `run_readonly_sql` and `query_records` cap at `200` rows; SQL query timeout is `10s`; rate limits default to `60/min` read, `15/min` write-proposal, `10/hour` per IP on `/mcp/oauth/register`.
- Secret fields (`password`, `key_hash`, `token_hash`, `secret`, `client_secret_hash`, `session_data`) are never returned in any tool output.
- Default access policy for unknown/future models is `read_only`; Tier-1 transactional/signal-driven/ledger models (`Invoice`, `Payment`, `Debt`, `PurchaseRequest`, `StockTransaction`, `User`, etc.) are strictly read-only in v1.
- User-facing summaries, approval UI labels, and OAuth consent copy are in Persian (RTL), matching Kuker's light/dark theme tokens.

## Review Focus

1. **Persian/Arabic text & digit normalization in Excel imports and searches** (e.g. `شير` vs `شیر`, `كافيين`, `۲۵۰٬۰۰۰` with Persian digits/commas) — must normalize consistently so existing products/units match cleanly instead of creating duplicates or throwing parse errors. *(Pinned in Task 10)*
2. **Concurrent / double-click POST on `/mcp/approvals/<uuid>/`** — `select_for_update()` on `McpPendingChange` must ensure the executor runs strictly once and the second request receives a clean already-processed response with zero duplicate stock/DB mutations. *(Pinned in Task 6 & Task 11)*
3. **Stale proposal when a staff user modifies the target voucher or product before admin approval** — `expected_state_hash` mismatch must abort execution cleanly with a clear Persian conflict error and zero DB changes. *(Pinned in Task 6 & Task 9)*
4. **SQL injection / secret-exfiltration attempts in `run_readonly_sql`** (comments hiding DML, multi-statement `;`, `ATTACH`/`PRAGMA`, `SELECT * FROM purchases_user` leaking `password`, or querying `mcp_bridge_mcpapikey`) — must be blocked or have secret columns stripped before returning. *(Pinned in Task 5)*
5. **OAuth 2.1 security edge cases** — non-admin user (`requester`/`warehouse`/`purchasing`) rejected with `403` at `/mcp/oauth/authorize`, non-HTTPS redirect URIs (other than `localhost`/`127.0.0.1`) rejected at `/mcp/oauth/register`, and replaying an already-rotated refresh token revokes the entire token family. *(Pinned in Task 4)*

---

## File Structure

### New Files (`syntel/mcp_bridge/`)
- `syntel/mcp_bridge/__init__.py` — package marker.
- `syntel/mcp_bridge/apps.py` — `McpBridgeConfig` (`name = 'mcp_bridge'`, Persian `verbose_name`).
- `syntel/mcp_bridge/models.py` — `McpSettings`, `McpApiKey`, `McpOAuthClient`, `McpOAuthCode`, `McpOAuthToken`, `McpPendingChange`, `McpAuditLog`.
- `syntel/mcp_bridge/migrations/0001_initial.py` — initial Django schema migration.
- `syntel/mcp_bridge/admin.py` — Django Admin registrations (singleton `McpSettings`, one-time token display on `McpApiKey`, read-only `McpAuditLog`).
- `syntel/mcp_bridge/policy.py` — 4-tier model policy map, secret-field redactor, senior-role & cafe-scope enforcement helpers.
- `syntel/mcp_bridge/auth.py` — unified Bearer + OAuth access-token authentication, Kill Switch, read-only toggle, HTTPS enforcement, cache rate limiter.
- `syntel/mcp_bridge/oauth.py` — OAuth 2.1 + PKCE (`S256`) + RFC 7591 DCR + refresh-token rotation/replay-detection logic + RFC 9728/8414 metadata builders.
- `syntel/mcp_bridge/sql_guard.py` — `sqlparse`-based `SELECT`-only AST validator, read-only DB transaction + 10s timeout runner (SQLite & PostgreSQL), column redactor.
- `syntel/mcp_bridge/safety.py` — `McpPendingChange` lifecycle (`create_pending_change`, `execute_pending_change`, `reject_pending_change`), `expected_state_hash`, pre-change backup (`_sqlite_online_backup` / PG JSON snapshot), immutable `McpAuditLog` writer, executor registry.
- `syntel/mcp_bridge/protocol.py` — Stateless Streamable HTTP JSON-RPC 2.0 MCP handler (`initialize`, `notifications/initialized`, `ping`, `tools/list`, `tools/call`) + tool registry.
- `syntel/mcp_bridge/tools/__init__.py` — registers all 13 tools and all proposal executors.
- `syntel/mcp_bridge/tools/discovery.py` — `list_models`, `describe_model`, `list_cafes_and_reference_data`, `query_records`.
- `syntel/mcp_bridge/tools/sql_tools.py` — `run_readonly_sql`.
- `syntel/mcp_bridge/tools/vouchers.py` — `diagnose_vouchers` + `propose_voucher_fix` + voucher executor (wrapping `edit_finalized_voucher`, `reverse_voucher`, draft edit).
- `syntel/mcp_bridge/tools/products.py` — `propose_product_changes` + `propose_recipe_changes` + executors (wrapping `sync_product_unit_on_inventory` & `product_sync.sync_product`).
- `syntel/mcp_bridge/tools/imports.py` — `propose_excel_import` + Persian normalizer + Base64 `.xlsx`/`.csv` parser + import executor.
- `syntel/mcp_bridge/tools/catalog_crud.py` — `propose_catalog_mutation` + catalog executor.
- `syntel/mcp_bridge/tools/status.py` — `get_pending_change`, `list_pending_changes`, `list_mcp_audit_logs`.
- `syntel/mcp_bridge/views.py` — `/mcp/` JSON-RPC endpoint, OAuth 2.1 endpoints, `/.well-known/*` views, and authenticated web approval views (`/mcp/approvals/`, `/mcp/approvals/<uuid>/`).
- `syntel/mcp_bridge/urls.py` — URL routing for `/mcp/*`.
- `syntel/mcp_bridge/templates/mcp_bridge/oauth_consent.html` — Persian OAuth consent screen.
- `syntel/mcp_bridge/templates/mcp_bridge/approval_list.html` — pending & recent MCP proposals list.
- `syntel/mcp_bridge/templates/mcp_bridge/approval_detail.html` — Persian before/after Diff review & CSRF approve/reject form.
- `syntel/mcp_bridge/management/commands/run_mcp_stdio.py` — optional local `stdio` runner reusing `protocol.py`.
- `syntel/mcp_bridge/tests/` — unit, security, and end-to-end integration tests (`test_models_admin.py`, `test_policy.py`, `test_auth.py`, `test_oauth.py`, `test_sql_guard.py`, `test_safety.py`, `test_protocol.py`, `test_tools_read.py`, `test_tools_vouchers_products.py`, `test_tools_imports_catalog.py`, `test_approval_ui_e2e.py`).
- `syntel/deploy/baremetal/nginx_mcp_snippet.conf` — ParsPack Nginx config block for `/.well-known/` and `/mcp/`.

### Modified Existing Files
- `syntel/syntel/settings.py` — add `'mcp_bridge'` to `INSTALLED_APPS`, MCP env settings, and `mcp_bridge` logger.
- `syntel/syntel/urls.py` — mount `/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`, and `path('mcp/', include('mcp_bridge.urls'))`.
- `syntel/purchases/middleware.py` — add `"/mcp/"` and `"/.well-known/"` to `CafeMiddleware.EXEMPT_PATHS`.
- `pytest.ini` — add `syntel/mcp_bridge/tests` to `testpaths`.
- `.env.example` — document `MCP_ENABLED`, `MCP_OAUTH_ENABLED`, `MCP_PUBLIC_BASE_URL`, `MCP_MAX_BATCH_ROWS`, `MCP_PENDING_TTL_SECONDS`, `MCP_OAUTH_ALLOWED_REDIRECT_HOSTS`.

---

### Task 1: App Scaffolding, Configuration, Models & Admin

**Files:**
- Create: `syntel/mcp_bridge/__init__.py`
- Create: `syntel/mcp_bridge/apps.py`
- Create: `syntel/mcp_bridge/models.py`
- Create: `syntel/mcp_bridge/admin.py`
- Create: `syntel/mcp_bridge/migrations/0001_initial.py`
- Create: `syntel/mcp_bridge/tests/__init__.py`
- Create: `syntel/mcp_bridge/tests/test_models_admin.py`
- Modify: `syntel/syntel/settings.py` (around `INSTALLED_APPS` lines 208-221 and end of file)
- Modify: `syntel/purchases/middleware.py:34-48` (`EXEMPT_PATHS`)
- Modify: `pytest.ini:1-6`

**Interfaces:**
- Produces:
  - `McpSettings.get_solo() -> McpSettings` (fields: `is_enabled: bool = True`, `read_only_mode: bool = False`, `updated_at: datetime`)
  - `McpApiKey` (fields: `name`, `key_prefix`, `key_hash` unique SHA-256, `user` FK, `allowed_cafes` M2M `Cafe`, `scope` in `('read_only', 'read_write')` default `'read_only'`, `is_active`, `expires_at`, `last_used_at`, `last_ip`, `created_at`) + `McpApiKey.generate_key() -> tuple[str, str, str]` returning `(raw_token, key_prefix, key_hash)` where `raw_token` starts with `'syntel_mcp_'`
  - `McpOAuthClient` (fields: `client_id` unique, `client_name`, `redirect_uris` JSONField, `grant_types` JSONField, `token_endpoint_auth_method`, `is_active`, `created_at`)
  - `McpOAuthCode` (fields: `code_hash` unique, `client` FK, `user` FK, `redirect_uri`, `scope`, `allowed_cafe_ids` JSONField, `code_challenge`, `code_challenge_method`, `expires_at`, `used_at`)
  - `McpOAuthToken` (fields: `family_id` UUIDField, `access_token_hash` unique, `refresh_token_hash` unique nullable, `client` FK, `user` FK, `scope`, `allowed_cafe_ids` JSONField, `access_expires_at`, `refresh_expires_at`, `rotated_at`, `revoked_at`, `created_at`)
  - `McpPendingChange` (fields: `id` UUIDField PK, `proposal_type`, `cafe` FK nullable, `proposed_by` FK `User`, `approved_by` FK `User` nullable, `api_key` FK nullable, `status` in `('pending_approval', 'applied', 'rejected', 'expired', 'failed')`, `reason`, `human_summary`, `payload_json`, `diff_json`, `warnings_json`, `record_count`, `expected_state_hash`, `expires_at`, `resolved_at`, `rejection_reason`, `execution_result_json`, `backup_path`, `created_at`)
  - `McpAuditLog` (fields: `created_at`, `acting_user` FK nullable, `approved_by` FK nullable, `api_key` FK nullable, `cafe` FK nullable, `pending_change` FK nullable, `tool_name`, `arguments_redacted`, `diff_json`, `backup_path`, `status` in `('ok', 'error', 'denied', 'applied', 'rejected')`, `duration_ms`, `ip_address`, `error_message`)

- [ ] **Step 1: Write the failing test**

Create `syntel/mcp_bridge/tests/test_models_admin.py`:

```python
import hashlib
import pytest
from django.conf import settings
from django.contrib.admin.sites import site
from purchases.middleware import CafeMiddleware


@pytest.mark.django_db
def test_mcp_app_settings_and_middleware_exemptions():
    assert 'mcp_bridge' in settings.INSTALLED_APPS
    assert settings.MCP_ENABLED is False
    assert settings.MCP_OAUTH_ENABLED is False
    assert settings.MCP_MAX_BATCH_ROWS == 500
    assert settings.MCP_PENDING_TTL_SECONDS == 1800
    assert '/mcp/' in CafeMiddleware.EXEMPT_PATHS
    assert '/.well-known/' in CafeMiddleware.EXEMPT_PATHS


@pytest.mark.django_db
def test_mcp_api_key_hashes_token_and_singleton_settings():
    from mcp_bridge.models import McpApiKey, McpAuditLog, McpSettings

    solo1 = McpSettings.get_solo()
    solo2 = McpSettings.get_solo()
    assert solo1.pk == solo2.pk == 1
    assert solo1.is_enabled is True
    assert solo1.read_only_mode is False

    raw, prefix, digest = McpApiKey.generate_key()
    assert raw.startswith('syntel_mcp_')
    assert prefix == raw[:16]
    assert digest == hashlib.sha256(raw.encode()).hexdigest()

    audit_admin = site._registry[McpAuditLog]
    assert audit_admin.has_add_permission(None) is False
    assert audit_admin.has_change_permission(None) is False
    assert audit_admin.has_delete_permission(None) is False
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_models_admin.py -v`
Expected: FAIL (`ModuleNotFoundError` / assertion failure on `INSTALLED_APPS`).

- [ ] **Step 3: Implement settings, middleware exemption, `mcp_bridge` app, models, admin, and initial migration**

1. Update `pytest.ini` `testpaths` to include both `syntel/purchases/tests` and `syntel/mcp_bridge/tests`.
2. Update `syntel/syntel/settings.py`:
   - Add `'mcp_bridge'` to `INSTALLED_APPS`.
   - Add env-driven settings:
     - `MCP_ENABLED = os.environ.get('MCP_ENABLED', 'False').strip().lower() in ('true', '1', 'yes')`
     - `MCP_OAUTH_ENABLED = os.environ.get('MCP_OAUTH_ENABLED', 'False').strip().lower() in ('true', '1', 'yes')`
     - `MCP_PUBLIC_BASE_URL = os.environ.get('MCP_PUBLIC_BASE_URL', '').strip().rstrip('/')`
     - `MCP_MAX_BATCH_ROWS = int(os.environ.get('MCP_MAX_BATCH_ROWS', 500))`
     - `MCP_PENDING_TTL_SECONDS = int(os.environ.get('MCP_PENDING_TTL_SECONDS', 1800))`
     - `MCP_SQL_MAX_ROWS = int(os.environ.get('MCP_SQL_MAX_ROWS', 200))`
     - `MCP_SQL_TIMEOUT_SECONDS = int(os.environ.get('MCP_SQL_TIMEOUT_SECONDS', 10))`
     - `MCP_RATE_LIMIT_READ_PER_MIN = int(os.environ.get('MCP_RATE_LIMIT_READ_PER_MIN', 60))`
     - `MCP_RATE_LIMIT_WRITE_PER_MIN = int(os.environ.get('MCP_RATE_LIMIT_WRITE_PER_MIN', 15))`
     - `MCP_OAUTH_ALLOWED_REDIRECT_HOSTS = [h.strip().lower() for h in os.environ.get('MCP_OAUTH_ALLOWED_REDIRECT_HOSTS', '').split(',') if h.strip()]`
   - Add `'mcp_bridge'` logger to `LOGGING['loggers']`.
3. Update `syntel/purchases/middleware.py`: append `"/mcp/"` and `"/.well-known/"` to `CafeMiddleware.EXEMPT_PATHS`.
4. Implement `syntel/mcp_bridge/__init__.py`, `apps.py`, `models.py`, and `admin.py` (in `McpApiKeyAdmin.save_model`, generate raw key on create, store only `key_prefix` + `key_hash`, and display the raw token once via `messages.warning`; lock `McpAuditLogAdmin` to read-only).
5. Generate migration: `.venv\Scripts\python.exe manage.py makemigrations mcp_bridge`.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_models_admin.py -v`
Expected: PASS (2 passed).

- [ ] **Step 5: Commit**

```bash
git add pytest.ini syntel/syntel/settings.py syntel/purchases/middleware.py syntel/mcp_bridge/
git commit -m "feat(mcp): scaffold mcp_bridge app, models, admin, and settings"
```

---

### Task 2: Model Access Policy & Field Redaction (`policy.py`)

**Files:**
- Create: `syntel/mcp_bridge/policy.py`
- Create: `syntel/mcp_bridge/tests/test_policy.py`

**Interfaces:**
- Consumes: Django `apps.get_models()`, `purchases.models.User`, `purchases.models.Cafe`.
- Produces:
  - `TIER_BLOCKED = 'blocked'`, `TIER_READ_ONLY = 'read_only'`, `TIER_DOMAIN_ONLY = 'domain_only'`, `TIER_CONTROLLED_WRITE = 'controlled_write'`
  - `SENIOR_ROLES = frozenset({'ceo', 'manager', 'admin'})`
  - `SENSITIVE_FIELD_NAMES = frozenset({'password', 'key_hash', 'token_hash', 'secret', 'client_secret_hash', 'session_data', 'access_token_hash', 'refresh_token_hash', 'code_hash'})`
  - `is_senior_mcp_user(user: User) -> bool`
  - `get_model_tier(model: type[models.Model]) -> str`
  - `get_model_by_name(model_name: str) -> type[models.Model]` (raises `ValueError` for unknown or Tier-0 blocked models)
  - `is_table_blocked(table_name: str) -> bool`
  - `redact_record_dict(data: dict) -> dict` (strips any key in `SENSITIVE_FIELD_NAMES` or ending in `_password` / `_secret` / `_token_hash`)
  - `model_supports_deactivate(model: type[models.Model]) -> bool`
  - `resolve_allowed_cafes(user: User, explicit_cafe_ids: list[int] | None) -> tuple[bool, list[int]]` returning `(is_global_unrestricted, allowed_cafe_ids)`
  - `scope_queryset_to_cafes(qs: QuerySet, is_global: bool, allowed_cafe_ids: list[int], cafe_code: str | None = None) -> QuerySet` (enforces cafe isolation across direct `cafe` FK and known 1–2 hop relations like `StockItem -> warehouse__cafe`, `StockTransaction -> stock_item__warehouse__cafe`, `WarehouseVoucherItem -> voucher__cafe`, `InvoiceItem -> invoice__cafe`, `Payment -> invoice__cafe`, `KukerRecipeLine -> parent__cafe`, etc.; raises `PermissionError` if non-global user requests a model with no verifiable cafe path or an unauthorized `cafe_code`)

- [ ] **Step 1: Write the failing test**

Create `syntel/mcp_bridge/tests/test_policy.py`:

```python
import pytest
from django.apps import apps
from purchases.models import (
    Cafe, Invoice, KukerRecipeLine, Product, StockTransaction, User, WarehouseVoucher,
)


@pytest.mark.django_db
def test_tier_classification_matches_spec():
    from mcp_bridge.models import McpApiKey, McpAuditLog
    from mcp_bridge.policy import (
        TIER_BLOCKED, TIER_CONTROLLED_WRITE, TIER_DOMAIN_ONLY, TIER_READ_ONLY,
        get_model_tier, model_supports_deactivate,
    )

    assert get_model_tier(McpApiKey) == TIER_BLOCKED
    assert get_model_tier(apps.get_model('sessions', 'Session')) == TIER_BLOCKED
    assert get_model_tier(StockTransaction) == TIER_READ_ONLY
    assert get_model_tier(Invoice) == TIER_READ_ONLY
    assert get_model_tier(User) == TIER_READ_ONLY
    assert get_model_tier(McpAuditLog) == TIER_READ_ONLY
    assert get_model_tier(WarehouseVoucher) == TIER_DOMAIN_ONLY
    assert get_model_tier(Product) == TIER_CONTROLLED_WRITE
    assert get_model_tier(KukerRecipeLine) == TIER_CONTROLLED_WRITE
    assert model_supports_deactivate(Product) is True
    assert model_supports_deactivate(KukerRecipeLine) is False


def test_redact_strips_secret_fields():
    from mcp_bridge.policy import redact_record_dict

    cleaned = redact_record_dict({
        'id': 1, 'username': 'ali', 'password': 'pbkdf2_sha256$...',
        'key_hash': 'abc', 'client_secret_hash': 'xyz', 'token_hash': 't',
    })
    assert cleaned == {'id': 1, 'username': 'ali'}


@pytest.mark.django_db
def test_cafe_scoping_and_senior_role_gate():
    from mcp_bridge.policy import is_senior_mcp_user, resolve_allowed_cafes

    cafe1 = Cafe.objects.create(name='C1', code='c1')
    cafe2 = Cafe.objects.create(name='C2', code='c2')
    ceo_global = User.objects.create_user(username='ceo1', password='x', role='ceo', cafe=None)
    mgr_c1 = User.objects.create_user(username='mgr1', password='x', role='manager', cafe=cafe1)
    req_c1 = User.objects.create_user(username='req1', password='x', role='requester', cafe=cafe1)

    assert is_senior_mcp_user(ceo_global) is True
    assert is_senior_mcp_user(mgr_c1) is True
    assert is_senior_mcp_user(req_c1) is False

    is_glob, ids = resolve_allowed_cafes(ceo_global, None)
    assert is_glob is True and ids == []

    is_glob2, ids2 = resolve_allowed_cafes(ceo_global, [cafe1.id])
    assert is_glob2 is False and ids2 == [cafe1.id]

    is_glob3, ids3 = resolve_allowed_cafes(mgr_c1, [cafe2.id])
    assert is_glob3 is False and ids3 == []  # cannot expand beyond user's own cafe
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_policy.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'mcp_bridge.policy'`).

- [ ] **Step 3: Implement `syntel/mcp_bridge/policy.py`**

Implement all constants and functions listed in the Interfaces block, explicitly listing Tier-0 (`blocked`), Tier-2 (`WarehouseVoucher`, `WarehouseVoucherItem`, `StockItem`), and Tier-3 (`Product`, `KukerItem`, `KukerRecipeLine`, `Category`, `Unit`, `Supplier`, `Department`, `Warehouse`, `PaymentLocation`, `PaymentType`, `PaymentAccount`, `MenuSection`, `AssetCategory`, `AssetCatalog`) models while defaulting everything else to `TIER_READ_ONLY`. Include explicit cafe-FK traversal mapping for indirect models so `scope_queryset_to_cafes` never silently drops tenant scoping.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_policy.py -v`
Expected: PASS (3 passed).

- [ ] **Step 5: Commit**

```bash
git add syntel/mcp_bridge/policy.py syntel/mcp_bridge/tests/test_policy.py
git commit -m "feat(mcp): add 4-tier model access policy, redaction, and cafe scoping"
```

---

### Task 3: Unified Auth, Role Gate, Kill Switch & Rate Limiting (`auth.py`)

**Files:**
- Create: `syntel/mcp_bridge/auth.py`
- Create: `syntel/mcp_bridge/tests/test_auth.py`

**Interfaces:**
- Consumes: `McpApiKey`, `McpOAuthToken`, `McpSettings` (Task 1), `is_senior_mcp_user`, `resolve_allowed_cafes` (Task 2).
- Produces:
  - `@dataclass class McpAuthContext`: `user: User`, `scope: str` (`'read_only'` | `'read_write'`), `is_global: bool`, `allowed_cafe_ids: list[int]`, `api_key: McpApiKey | None`, `oauth_token: McpOAuthToken | None`, `ip_address: str`
  - `class McpAuthError(Exception)` with `status_code: int`, `code: str`, `message: str`, `include_www_authenticate: bool = False`
  - `authenticate_mcp_request(request: HttpRequest) -> McpAuthContext` (checks `MCP_ENABLED` → 404, HTTPS when `not DEBUG` → 403, `McpSettings.get_solo().is_enabled` → 503, Bearer token lookup across `McpApiKey` and `McpOAuthToken` → 401 with `include_www_authenticate=True`, active + non-expired + senior role → 403)
  - `require_write_scope(ctx: McpAuthContext) -> None` (raises `McpAuthError(403)` if `ctx.scope != 'read_write'` or `McpSettings.get_solo().read_only_mode` is True)
  - `check_rate_limit(ctx: McpAuthContext, bucket: Literal['read', 'write']) -> None` (uses `django.core.cache`, raises `McpAuthError(429)` on breach)
  - `build_public_base_url(request: HttpRequest) -> str` (uses `settings.MCP_PUBLIC_BASE_URL` or derives from `request`)

- [ ] **Step 1: Write the failing test**

Create `syntel/mcp_bridge/tests/test_auth.py`:

```python
import pytest
from django.core.cache import cache
from django.test import RequestFactory
from purchases.models import Cafe, User


@pytest.mark.django_db
def test_auth_respects_kill_switch_role_and_bearer_key(settings):
    from mcp_bridge.auth import McpAuthError, authenticate_mcp_request, require_write_scope
    from mcp_bridge.models import McpApiKey, McpSettings

    rf = RequestFactory()
    ceo = User.objects.create_user(username='ceo_a', password='x', role='ceo')
    raw, prefix, digest = McpApiKey.generate_key()
    key = McpApiKey.objects.create(
        name='k1', key_prefix=prefix, key_hash=digest, user=ceo, scope='read_write',
    )

    settings.MCP_ENABLED = False
    with pytest.raises(McpAuthError) as exc:
        authenticate_mcp_request(rf.post('/mcp/', HTTP_AUTHORIZATION=f'Bearer {raw}'))
    assert exc.value.status_code == 404

    settings.MCP_ENABLED = True
    settings.DEBUG = True
    ctx = authenticate_mcp_request(rf.post('/mcp/', HTTP_AUTHORIZATION=f'Bearer {raw}'))
    assert ctx.user == ceo and ctx.scope == 'read_write' and ctx.is_global is True

    # Global read-only kill switch blocks write proposals
    solo = McpSettings.get_solo()
    solo.read_only_mode = True
    solo.save()
    with pytest.raises(McpAuthError) as exc2:
        require_write_scope(ctx)
    assert exc2.value.status_code == 403

    # Non-senior user blocked even with a valid key
    req_user = User.objects.create_user(username='req_a', password='x', role='requester')
    key.user = req_user
    key.save()
    with pytest.raises(McpAuthError) as exc3:
        authenticate_mcp_request(rf.post('/mcp/', HTTP_AUTHORIZATION=f'Bearer {raw}'))
    assert exc3.value.status_code == 403


@pytest.mark.django_db
def test_rate_limit_blocks_after_threshold(settings):
    from mcp_bridge.auth import McpAuthError, authenticate_mcp_request, check_rate_limit
    from mcp_bridge.models import McpApiKey

    cache.clear()
    settings.MCP_ENABLED = True
    settings.DEBUG = True
    settings.MCP_RATE_LIMIT_WRITE_PER_MIN = 2
    ceo = User.objects.create_user(username='ceo_rl', password='x', role='ceo')
    raw, prefix, digest = McpApiKey.generate_key()
    McpApiKey.objects.create(name='rl', key_prefix=prefix, key_hash=digest, user=ceo, scope='read_write')
    ctx = authenticate_mcp_request(RequestFactory().post('/mcp/', HTTP_AUTHORIZATION=f'Bearer {raw}'))

    check_rate_limit(ctx, 'write')
    check_rate_limit(ctx, 'write')
    with pytest.raises(McpAuthError) as exc:
        check_rate_limit(ctx, 'write')
    assert exc.value.status_code == 429
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_auth.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'mcp_bridge.auth'`).

- [ ] **Step 3: Implement `syntel/mcp_bridge/auth.py`**

Implement `McpAuthContext`, `McpAuthError`, `authenticate_mcp_request`, `require_write_scope`, `check_rate_limit`, and `build_public_base_url`. Support both `McpApiKey` (`syntel_mcp_...`) and `McpOAuthToken` (`syntel_oauth_...`) hashed with SHA-256; update `McpApiKey.last_used_at`/`last_ip` on successful auth; reject plain HTTP when `not settings.DEBUG`.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_auth.py -v`
Expected: PASS (2 passed).

- [ ] **Step 5: Commit**

```bash
git add syntel/mcp_bridge/auth.py syntel/mcp_bridge/tests/test_auth.py
git commit -m "feat(mcp): add unified token auth, senior role gate, kill switch, and rate limiting"
```

---

### Task 4: OAuth 2.1 + PKCE + Dynamic Client Registration (`oauth.py` & OAuth Views)

**Files:**
- Create: `syntel/mcp_bridge/oauth.py`
- Create: `syntel/mcp_bridge/templates/mcp_bridge/oauth_consent.html`
- Create: `syntel/mcp_bridge/urls.py`
- Create: `syntel/mcp_bridge/views.py` (OAuth & `.well-known` views; `/mcp/` and approval views added in Tasks 7 & 11)
- Modify: `syntel/syntel/urls.py:146-180` (mount `/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`, and `mcp/`)
- Create: `syntel/mcp_bridge/tests/test_oauth.py`

**Interfaces:**
- Consumes: `McpOAuthClient`, `McpOAuthCode`, `McpOAuthToken` (Task 1), `is_senior_mcp_user` (Task 2), `build_public_base_url` (Task 3).
- Produces:
  - `build_protected_resource_metadata(base_url: str) -> dict` (RFC 9728)
  - `build_authorization_server_metadata(base_url: str) -> dict` (RFC 8414)
  - `register_dynamic_client(payload: dict, client_ip: str) -> dict` (RFC 7591; validates HTTPS-or-localhost `redirect_uris`, enforces `MCP_OAUTH_ALLOWED_REDIRECT_HOSTS` if non-empty, rate limits `10/hour/IP`)
  - `verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool`
  - `create_authorization_code(client: McpOAuthClient, user: User, redirect_uri: str, scope: str, allowed_cafe_ids: list[int], code_challenge: str) -> str` (TTL 60s)
  - `exchange_authorization_code(client_id: str, code: str, redirect_uri: str, code_verifier: str) -> dict` (issues `syntel_oauth_...` access token 3600s + refresh token 30d)
  - `rotate_refresh_token(client_id: str, refresh_token: str) -> dict` (rotates token; on replay of already-rotated token, revokes entire `family_id` and raises `OAuthError('invalid_grant')`)
  - `revoke_token(token: str) -> None`
  - URL routes: `/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`, `/mcp/oauth/register`, `/mcp/oauth/authorize`, `/mcp/oauth/token`, `/mcp/oauth/revoke`

- [ ] **Step 1: Write the failing test**

Create `syntel/mcp_bridge/tests/test_oauth.py` (covers RFC 9728/8414 discovery, DCR + Review Focus #5: non-HTTPS redirect rejection, non-admin `403` at authorize, PKCE `S256` exchange, and refresh-token replay revoking the token family):

```python
import base64
import hashlib
import json
import pytest
from django.core.cache import cache
from django.test import Client
from purchases.models import User


def _s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode('ascii')).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')


@pytest.mark.django_db
def test_oauth_discovery_dcr_pkce_and_replay_revocation(settings):
    from mcp_bridge.models import McpOAuthToken

    cache.clear()
    settings.MCP_ENABLED = True
    settings.MCP_OAUTH_ENABLED = True
    settings.DEBUG = True
    c = Client()

    # Discovery metadata
    r1 = c.get('/.well-known/oauth-protected-resource')
    assert r1.status_code == 200 and 'authorization_servers' in r1.json()
    r2 = c.get('/.well-known/oauth-authorization-server')
    assert r2.status_code == 200 and r2.json()['code_challenge_methods_supported'] == ['S256']

    # Reject non-HTTPS non-localhost redirect URI (Review Focus #5)
    bad = c.post(
        '/mcp/oauth/register',
        data=json.dumps({'client_name': 'Evil', 'redirect_uris': ['http://evil.example/cb']}),
        content_type='application/json',
    )
    assert bad.status_code == 400

    # Valid DCR
    reg = c.post(
        '/mcp/oauth/register',
        data=json.dumps({'client_name': 'Gemini', 'redirect_uris': ['https://gemini.google.com/cb']}),
        content_type='application/json',
    )
    assert reg.status_code == 201
    client_id = reg.json()['client_id']

    # Non-admin user gets 403 at /mcp/oauth/authorize (Review Focus #5)
    req_user = User.objects.create_user(username='req_o', password='pw', role='requester')
    c.force_login(req_user)
    verifier = 'v' * 48
    auth_qs = (
        f'response_type=code&client_id={client_id}'
        f'&redirect_uri=https://gemini.google.com/cb&scope=mcp:read+mcp:write'
        f'&code_challenge={_s256(verifier)}&code_challenge_method=S256&state=s1'
    )
    assert c.get(f'/mcp/oauth/authorize?{auth_qs}').status_code == 403

    # Senior user consents and receives code -> tokens -> rotation -> replay revokes family
    ceo = User.objects.create_user(username='ceo_o', password='pw', role='ceo')
    c.force_login(ceo)
    assert c.get(f'/mcp/oauth/authorize?{auth_qs}').status_code == 200
    resp = c.post(f'/mcp/oauth/authorize?{auth_qs}', {'decision': 'approve', 'scope': 'read_write'})
    assert resp.status_code == 302 and 'code=' in resp['Location']
    code = resp['Location'].split('code=')[1].split('&')[0]

    tok = c.post('/mcp/oauth/token', {
        'grant_type': 'authorization_code', 'client_id': client_id,
        'code': code, 'redirect_uri': 'https://gemini.google.com/cb', 'code_verifier': verifier,
    })
    assert tok.status_code == 200
    rt1 = tok.json()['refresh_token']

    rot = c.post('/mcp/oauth/token', {'grant_type': 'refresh_token', 'client_id': client_id, 'refresh_token': rt1})
    assert rot.status_code == 200
    rt2 = rot.json()['refresh_token']
    assert rt2 != rt1

    # Replaying rt1 must fail and revoke the entire token family (including rt2)
    replay = c.post('/mcp/oauth/token', {'grant_type': 'refresh_token', 'client_id': client_id, 'refresh_token': rt1})
    assert replay.status_code == 400
    assert McpOAuthToken.objects.filter(revoked_at__isnull=True).count() == 0
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_oauth.py -v`
Expected: FAIL (404 on `/.well-known/oauth-protected-resource`).

- [ ] **Step 3: Implement `oauth.py`, OAuth views, Persian consent template, and URL wiring**

1. Implement `syntel/mcp_bridge/oauth.py` with all functions in Interfaces.
2. Create `syntel/mcp_bridge/templates/mcp_bridge/oauth_consent.html` (RTL Persian consent form displaying client name, requested scope, cafe selection checkboxes for global users, and CSRF-protected approve/deny buttons).
3. Implement OAuth & `.well-known` views in `syntel/mcp_bridge/views.py` (return `404` if `not (settings.MCP_ENABLED and settings.MCP_OAUTH_ENABLED)`).
4. Wire `syntel/mcp_bridge/urls.py` and mount `/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`, and `path('mcp/', include('mcp_bridge.urls'))` in `syntel/syntel/urls.py`.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_oauth.py -v`
Expected: PASS (1 passed).

- [ ] **Step 5: Commit**

```bash
git add syntel/mcp_bridge/oauth.py syntel/mcp_bridge/views.py syntel/mcp_bridge/urls.py syntel/mcp_bridge/templates/ syntel/syntel/urls.py syntel/mcp_bridge/tests/test_oauth.py
git commit -m "feat(mcp): implement OAuth 2.1 with PKCE, DCR, and refresh-token rotation"
```

---

### Task 5: Read-Only SQL Guard (`sql_guard.py`)

**Files:**
- Create: `syntel/mcp_bridge/sql_guard.py`
- Create: `syntel/mcp_bridge/tests/test_sql_guard.py`

**Interfaces:**
- Consumes: `is_table_blocked`, `SENSITIVE_FIELD_NAMES` (Task 2), `McpAuthContext` (Task 3).
- Produces:
  - `class SqlGuardError(Exception)`
  - `validate_readonly_sql(sql: str) -> str` (uses `sqlparse.parse`; allows exactly 1 statement whose type is `SELECT` / starts with `SELECT` or `WITH`; strips comments before keyword checks; blocks `INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `ATTACH`, `DETACH`, `PRAGMA`, `VACUUM`, `COPY`, `GRANT`, `REVOKE`, `CREATE`, `REPLACE`, `TRUNCATE`, `EXEC`, `CALL`, `MERGE`, `INTO OUTFILE`; blocks any identifier referencing a Tier-0 blocked table)
  - `execute_readonly_sql(ctx: McpAuthContext, sql: str, params: list | dict | None = None, limit: int = 200) -> dict` returning `{'columns': list[str], 'rows': list[dict], 'row_count': int, 'truncated': bool, 'redacted_columns': list[str]}` (rejects non-global `ctx` with `PermissionError`; enforces `limit <= settings.MCP_SQL_MAX_ROWS`; sets `PRAGMA query_only = ON` + `set_progress_handler` timeout on SQLite or `SET TRANSACTION READ ONLY` + `SET LOCAL statement_timeout` on PostgreSQL; strips any column matching `SENSITIVE_FIELD_NAMES` from output rows)

- [ ] **Step 1: Write the failing test**

Create `syntel/mcp_bridge/tests/test_sql_guard.py` (covers Review Focus #4: comment-hidden DML, multi-statement, `PRAGMA`/`ATTACH`, blocked Tier-0 table, `SELECT * FROM purchases_user` redacting `password`, and non-global cafe-restricted key denial):

```python
import pytest
from purchases.models import Cafe, User


@pytest.mark.django_db
def test_sql_guard_blocks_unsafe_statements_and_redacts_secrets():
    from mcp_bridge.auth import McpAuthContext
    from mcp_bridge.sql_guard import SqlGuardError, execute_readonly_sql, validate_readonly_sql

    ceo = User.objects.create_user(username='ceo_sql', password='supersecretpassword', role='ceo')
    ctx_global = McpAuthContext(
        user=ceo, scope='read_only', is_global=True, allowed_cafe_ids=[],
        api_key=None, oauth_token=None, ip_address='127.0.0.1',
    )

    for bad_sql in [
        'DELETE FROM purchases_product',
        'SELECT 1; DROP TABLE purchases_product',
        '/* safe */ UPDATE purchases_product SET name = "x"',
        'PRAGMA table_info(purchases_user)',
        'ATTACH DATABASE "/tmp/x.db" AS x',
        'WITH x AS (SELECT 1) DELETE FROM purchases_product',
        'SELECT * FROM mcp_bridge_mcpapikey',
        'SELECT * FROM django_session',
    ]:
        with pytest.raises(SqlGuardError):
            validate_readonly_sql(bad_sql)

    res = execute_readonly_sql(ctx_global, 'SELECT * FROM purchases_user WHERE username = %s', ['ceo_sql'])
    assert res['row_count'] == 1
    assert 'password' not in res['columns']
    assert 'password' in res['redacted_columns']
    assert 'password' not in res['rows'][0]

    # Cafe-restricted context is denied run_readonly_sql
    cafe = Cafe.objects.create(name='Restricted', code='rest1')
    ctx_scoped = McpAuthContext(
        user=ceo, scope='read_only', is_global=False, allowed_cafe_ids=[cafe.id],
        api_key=None, oauth_token=None, ip_address='127.0.0.1',
    )
    with pytest.raises(PermissionError):
        execute_readonly_sql(ctx_scoped, 'SELECT 1')
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_sql_guard.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'mcp_bridge.sql_guard'`).

- [ ] **Step 3: Implement `syntel/mcp_bridge/sql_guard.py`**

Implement `SqlGuardError`, `validate_readonly_sql`, and `execute_readonly_sql` supporting both SQLite (`PRAGMA query_only = ON` in a `try/finally` resetting `PRAGMA query_only = OFF`, plus `set_progress_handler` deadline) and PostgreSQL (`transaction.atomic()` with `SET TRANSACTION READ ONLY` and `SET LOCAL statement_timeout`). Fetch `effective_limit + 1` rows to set `truncated` accurately.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_sql_guard.py -v`
Expected: PASS (1 passed).

- [ ] **Step 5: Commit**

```bash
git add syntel/mcp_bridge/sql_guard.py syntel/mcp_bridge/tests/test_sql_guard.py
git commit -m "feat(mcp): add multi-layer read-only SQL guard with timeout and redaction"
```

---

### Task 6: Safety Engine, Automatic Pre-Change Backup & Audit Logging (`safety.py`)

**Files:**
- Create: `syntel/mcp_bridge/safety.py`
- Create: `syntel/mcp_bridge/tests/test_safety.py`

**Interfaces:**
- Consumes: `McpPendingChange`, `McpAuditLog`, `McpSettings` (Task 1), `McpAuthContext`, `require_write_scope`, `build_public_base_url` (Task 3), `purchases.views.backups._sqlite_online_backup`.
- Produces:
  - `class ProposalConflictError(Exception)` (stale hash, expired, already resolved, or read-only mode)
  - `ExecutorFn = Callable[[McpPendingChange, User], dict]`
  - `StateHashFn = Callable[[dict, Cafe | None], str]`
  - `register_proposal_handler(proposal_type: str, executor: ExecutorFn, state_hasher: StateHashFn, requires_backup: bool = False) -> None`
  - `compute_canonical_hash(obj: Any) -> str` (SHA-256 of canonical sorted JSON)
  - `create_pending_change(ctx: McpAuthContext, *, proposal_type: str, cafe: Cafe | None, reason: str, human_summary: str, payload: dict, diff: list[dict], warnings: list[str], record_count: int, expected_state_hash: str, base_url: str) -> dict` (validates `record_count <= settings.MCP_MAX_BATCH_ROWS`, persists `McpPendingChange`, returns dict with `proposal_id`, `status='pending_approval'`, `expires_at`, `approval_url`, `human_summary`, `record_count`, `diff`, `warnings`)
  - `create_pre_change_backup(pending: McpPendingChange) -> str` (SQLite → `_sqlite_online_backup` to `BACKUPS_DIR / 'mcp_pre_change' / f'{pending.id}.sqlite3'`; PostgreSQL → writes JSON snapshot of `pending.diff_json` + `pending.payload_json` to `BACKUPS_DIR / 'mcp_pre_change' / f'{pending.id}.json'`; returns relative path)
  - `execute_pending_change(proposal_id: str | UUID, approving_user: User, ip_address: str = '') -> McpPendingChange` (checks senior role + `McpSettings.read_only_mode == False` + cafe access; inside `transaction.atomic()` locks row with `select_for_update()`, checks `status == 'pending_approval'`, TTL, recomputes state hash via registered `state_hasher` and raises `ProposalConflictError` on mismatch; triggers `create_pre_change_backup` if handler `requires_backup` or `record_count > 5`; executes handler; writes `McpAuditLog`; marks `applied`)
  - `reject_pending_change(proposal_id: str | UUID, rejecting_user: User, rejection_reason: str = '', ip_address: str = '') -> McpPendingChange`
  - `record_tool_audit(ctx: McpAuthContext, tool_name: str, arguments: dict, status: str, duration_ms: int, cafe: Cafe | None = None, error_message: str = '') -> McpAuditLog`

- [ ] **Step 1: Write the failing test**

Create `syntel/mcp_bridge/tests/test_safety.py` (covers Review Focus #2 double-execution idempotency, Review Focus #3 stale state-hash abort, TTL expiry, automatic backup creation, and immutable `McpAuditLog` recording):

```python
from datetime import timedelta
from pathlib import Path
import pytest
from django.conf import settings
from django.utils import timezone
from purchases.models import Cafe, User


@pytest.mark.django_db
def test_pending_change_hash_conflict_idempotency_and_backup():
    from mcp_bridge.auth import McpAuthContext
    from mcp_bridge.models import McpAuditLog, McpPendingChange
    from mcp_bridge.safety import (
        ProposalConflictError, create_pending_change, execute_pending_change,
        register_proposal_handler,
    )

    state = {'v': 1, 'runs': 0}
    register_proposal_handler(
        'test_op',
        executor=lambda p, u: (state.__setitem__('runs', state['runs'] + 1) or {'ok': True}),
        state_hasher=lambda payload, cafe: f"h:{state['v']}",
        requires_backup=True,
    )

    ceo = User.objects.create_user(username='ceo_s', password='x', role='ceo')
    cafe = Cafe.objects.create(name='S1', code='s1')
    ctx = McpAuthContext(
        user=ceo, scope='read_write', is_global=True, allowed_cafe_ids=[],
        api_key=None, oauth_token=None, ip_address='127.0.0.1',
    )

    # Stale state hash aborts execution (Review Focus #3)
    p_stale = create_pending_change(
        ctx, proposal_type='test_op', cafe=cafe, reason='fix', human_summary='تست',
        payload={}, diff=[{'id': 1}], warnings=[], record_count=1,
        expected_state_hash='h:1', base_url='https://syntel.example',
    )
    assert p_stale['approval_url'] == f"https://syntel.example/mcp/approvals/{p_stale['proposal_id']}/"
    state['v'] = 2
    with pytest.raises(ProposalConflictError):
        execute_pending_change(p_stale['proposal_id'], ceo)
    assert state['runs'] == 0

    # Valid execution creates backup, runs once, and second call is rejected (Review Focus #2)
    p_ok = create_pending_change(
        ctx, proposal_type='test_op', cafe=cafe, reason='fix2', human_summary='تست ۲',
        payload={}, diff=[{'id': 1}], warnings=[], record_count=1,
        expected_state_hash='h:2', base_url='https://syntel.example',
    )
    applied = execute_pending_change(p_ok['proposal_id'], ceo)
    assert applied.status == 'applied'
    assert state['runs'] == 1
    assert applied.backup_path and (Path(settings.BACKUPS_DIR) / applied.backup_path).exists()
    assert McpAuditLog.objects.filter(pending_change=applied, status='applied').exists()

    with pytest.raises(ProposalConflictError):
        execute_pending_change(p_ok['proposal_id'], ceo)
    assert state['runs'] == 1

    # Expired proposal rejected
    p_exp = create_pending_change(
        ctx, proposal_type='test_op', cafe=cafe, reason='exp', human_summary='منقضی',
        payload={}, diff=[], warnings=[], record_count=1,
        expected_state_hash='h:2', base_url='https://syntel.example',
    )
    McpPendingChange.objects.filter(pk=p_exp['proposal_id']).update(
        expires_at=timezone.now() - timedelta(seconds=1),
    )
    with pytest.raises(ProposalConflictError):
        execute_pending_change(p_exp['proposal_id'], ceo)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_safety.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'mcp_bridge.safety'`).

- [ ] **Step 3: Implement `syntel/mcp_bridge/safety.py`**

Implement all functions in Interfaces. When backing up SQLite in tests where DB `NAME == ':memory:'`, write a fallback JSON snapshot to `BACKUPS_DIR/mcp_pre_change/{id}.json` so in-memory test runs also exercise backup file creation; on file-based SQLite call `_sqlite_online_backup`. Ensure `record_tool_audit` redacts arguments via `redact_record_dict`.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_safety.py -v`
Expected: PASS (1 passed).

- [ ] **Step 5: Commit**

```bash
git add syntel/mcp_bridge/safety.py syntel/mcp_bridge/tests/test_safety.py
git commit -m "feat(mcp): add out-of-band safety engine, pre-change backup, and audit log"
```

---

### Task 7: MCP Stateless Streamable HTTP Protocol, `/mcp/` Endpoint & Optional `stdio` Command

**Files:**
- Create: `syntel/mcp_bridge/protocol.py`
- Create: `syntel/mcp_bridge/management/__init__.py`
- Create: `syntel/mcp_bridge/management/commands/__init__.py`
- Create: `syntel/mcp_bridge/management/commands/run_mcp_stdio.py`
- Modify: `syntel/mcp_bridge/views.py` (add `mcp_endpoint`)
- Modify: `syntel/mcp_bridge/urls.py` (add `path('', views.mcp_endpoint, name='mcp_endpoint')`)
- Create: `syntel/mcp_bridge/tests/test_protocol.py`

**Interfaces:**
- Consumes: `authenticate_mcp_request`, `require_write_scope`, `check_rate_limit`, `build_public_base_url` (Task 3), `record_tool_audit` (Task 6).
- Produces:
  - `@dataclass class McpToolSpec`: `name: str`, `description: str`, `input_schema: dict`, `handler: Callable[[McpAuthContext, dict, str], Any]`, `requires_write: bool = False`, `annotations: dict`
  - `register_tool(spec: McpToolSpec) -> None`
  - `get_registered_tools() -> dict[str, McpToolSpec]`
  - `handle_jsonrpc_message(message: dict, ctx: McpAuthContext, base_url: str) -> dict | None` (supports `initialize`, `notifications/initialized` → `None` / `202`, `ping`, `tools/list`, `tools/call`; enforces `require_write_scope` + `check_rate_limit` + `record_tool_audit` on every `tools/call`; never exposes any `apply_change` tool)
  - `mcp_endpoint(request: HttpRequest) -> HttpResponse` (`POST /mcp/` → `application/json`, `202` for notifications, `405` for `GET`/`DELETE`, `401` with `WWW-Authenticate: Bearer resource_metadata="..."` when unauthenticated)

- [ ] **Step 1: Write the failing test**

Create `syntel/mcp_bridge/tests/test_protocol.py`:

```python
import json
import pytest
from django.test import Client
from purchases.models import User


@pytest.mark.django_db
def test_mcp_streamable_http_handshake_401_and_no_apply_tool(settings):
    from mcp_bridge.models import McpApiKey

    settings.MCP_ENABLED = True
    settings.DEBUG = True
    c = Client()

    # Unauthenticated returns 401 with RFC 9728 WWW-Authenticate header
    unauth = c.post('/mcp/', data=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}), content_type='application/json')
    assert unauth.status_code == 401
    assert 'resource_metadata=' in unauth['WWW-Authenticate']

    ceo = User.objects.create_user(username='ceo_p', password='x', role='ceo')
    raw, prefix, digest = McpApiKey.generate_key()
    McpApiKey.objects.create(name='p1', key_prefix=prefix, key_hash=digest, user=ceo, scope='read_write')
    hdr = {'HTTP_AUTHORIZATION': f'Bearer {raw}'}

    # GET returns 405 in Stateless Streamable HTTP
    assert c.get('/mcp/', **hdr).status_code == 405

    # initialize
    init = c.post(
        '/mcp/',
        data=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}}),
        content_type='application/json', **hdr,
    )
    assert init.status_code == 200
    body = init.json()
    assert body['result']['serverInfo']['name'] == 'syntel-mcp'
    assert 'tools' in body['result']['capabilities']

    # notifications/initialized -> 202
    notif = c.post(
        '/mcp/',
        data=json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}),
        content_type='application/json', **hdr,
    )
    assert notif.status_code == 202

    # tools/list never exposes direct apply_change
    tl = c.post(
        '/mcp/',
        data=json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}),
        content_type='application/json', **hdr,
    )
    assert tl.status_code == 200
    tool_names = {t['name'] for t in tl.json()['result']['tools']}
    assert 'apply_change' not in tool_names
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_protocol.py -v`
Expected: FAIL (`404` on `/mcp/`).

- [ ] **Step 3: Implement `protocol.py`, `mcp_endpoint` in `views.py`, route in `urls.py`, and `run_mcp_stdio.py`**

Implement JSON-RPC 2.0 protocol dispatcher (`2025-06-18` & `2025-03-26` negotiation) returning standard MCP `content: [{"type": "text", "text": json.dumps(..., ensure_ascii=False)}]` + `structuredContent` on `tools/call`. Add `run_mcp_stdio.py` accepting `--username <user> --scope read_only|read_write` for local debugging.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_protocol.py -v`
Expected: PASS (1 passed).

- [ ] **Step 5: Commit**

```bash
git add syntel/mcp_bridge/protocol.py syntel/mcp_bridge/views.py syntel/mcp_bridge/urls.py syntel/mcp_bridge/management/ syntel/mcp_bridge/tests/test_protocol.py
git commit -m "feat(mcp): add stateless Streamable HTTP JSON-RPC endpoint and stdio runner"
```

---

### Task 8: Discovery, ORM Query, Read-Only SQL, Voucher Diagnostics & Status Tools (Read-Only Tools #1–#6, #12–#13)

**Files:**
- Create: `syntel/mcp_bridge/tools/__init__.py`
- Create: `syntel/mcp_bridge/tools/discovery.py`
- Create: `syntel/mcp_bridge/tools/sql_tools.py`
- Create: `syntel/mcp_bridge/tools/vouchers.py` (read-only `diagnose_vouchers` part; write proposal added in Task 9)
- Create: `syntel/mcp_bridge/tools/status.py`
- Modify: `syntel/mcp_bridge/apps.py` (import `mcp_bridge.tools` in `ready()` to register tools)
- Create: `syntel/mcp_bridge/tests/test_tools_read.py`

**Interfaces:**
- Consumes: `policy.py` (Task 2), `sql_guard.py` (Task 5), `protocol.py` (`register_tool`, Task 7), `WarehouseVoucher`, `WarehouseVoucherItem`, `StockTransaction`, `StockItem`, `McpPendingChange`, `McpAuditLog`.
- Produces (registered MCP tools):
  1. `list_models(cafe_code?)` → list of all non-blocked models with `model_name`, `verbose_name`, `tier`, `count`
  2. `describe_model(model_name)` → fields, types, choices, FKs, `unique_together`, `tier`, `supports_deactivate`
  3. `list_cafes_and_reference_data(cafe_code?)` → cafes, warehouses, departments, units, categories
  4. `query_records(model_name, cafe_code?, filters?, search?, order_by?, fields?, limit=50, offset=0)` → paginated redacted records (`limit <= 200`)
  5. `run_readonly_sql(sql, params?, limit=200)` → wraps `execute_readonly_sql`
  6. `diagnose_vouchers(cafe_code, checks?, date_from?, date_to?, warehouse_id?, product_id?, search?, limit=50)` → checks: `tx_mismatch` (finalized voucher items vs `StockTransaction` ledger), `invalid_values` (zero/negative qty, incompatible unit, transfer with `source_warehouse == destination_warehouse`), `stale_pending` (`draft`/`submitted` older than `stale_days`, default 7), `possible_duplicates` (same cafe, type, warehouses, product, qty within 24h)
  12. `get_pending_change(proposal_id)` and `list_pending_changes(status?, limit=20)`
  13. `list_mcp_audit_logs(limit=20, status?)`

- [ ] **Step 1: Write the failing test**

Create `syntel/mcp_bridge/tests/test_tools_read.py`:

```python
from datetime import timedelta
from decimal import Decimal
import json
import pytest
from django.test import Client
from django.utils import timezone
from purchases.models import (
    Cafe, Product, Unit, User, Warehouse, WarehouseVoucher, WarehouseVoucherItem,
)


def _call_tool(client, raw_token, name, arguments=None):
    resp = client.post(
        '/mcp/',
        data=json.dumps({
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': name, 'arguments': arguments or {}},
        }),
        content_type='application/json',
        HTTP_AUTHORIZATION=f'Bearer {raw_token}',
    )
    assert resp.status_code == 200
    payload = resp.json()['result']
    assert payload.get('isError') is not True
    return payload['structuredContent']


@pytest.mark.django_db
def test_discovery_query_and_diagnose_vouchers(settings):
    from mcp_bridge.models import McpApiKey

    settings.MCP_ENABLED = True
    settings.DEBUG = True
    ceo = User.objects.create_user(username='ceo_r', password='x', role='ceo')
    cafe = Cafe.objects.create(name='Kuker', code='kuker')
    wh = Warehouse.objects.create(name='Main', code='M1', cafe=cafe)
    u = Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=cafe)
    p = Product.objects.create(name='شیر', unit=u, cafe=cafe)

    # Create a problematic finalized voucher with missing StockTransaction + a stale draft
    v_bad = WarehouseVoucher.objects.create(
        cafe=cafe, voucher_type='receipt', status='finalized',
        voucher_number='R-9001', destination_warehouse=wh, created_by=ceo,
    )
    WarehouseVoucherItem.objects.create(voucher=v_bad, product=p, unit=u, base_quantity=Decimal('5'))

    v_stale = WarehouseVoucher.objects.create(
        cafe=cafe, voucher_type='transfer', status='draft',
        voucher_number='T-9002', source_warehouse=wh, destination_warehouse=wh, created_by=ceo,
    )
    WarehouseVoucher.objects.filter(pk=v_stale.pk).update(created_at=timezone.now() - timedelta(days=15))

    raw, prefix, digest = McpApiKey.generate_key()
    McpApiKey.objects.create(name='r1', key_prefix=prefix, key_hash=digest, user=ceo, scope='read_only')
    c = Client()

    models_res = _call_tool(c, raw, 'list_models')
    names = {m['model_name'] for m in models_res['models']}
    assert 'Product' in names and 'McpApiKey' not in names

    q_res = _call_tool(c, raw, 'query_records', {'model_name': 'Product', 'cafe_code': 'kuker'})
    assert q_res['total'] == 1 and q_res['records'][0]['name'] == 'شیر'

    diag = _call_tool(c, raw, 'diagnose_vouchers', {'cafe_code': 'kuker'})
    issue_codes = {(f['voucher_id'], f['issue_code']) for f in diag['findings']}
    assert (v_bad.id, 'tx_mismatch') in issue_codes
    assert (v_stale.id, 'same_source_destination') in issue_codes
    assert (v_stale.id, 'stale_pending') in issue_codes
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_tools_read.py -v`
Expected: FAIL (tools not registered).

- [ ] **Step 3: Implement read tools (`discovery.py`, `sql_tools.py`, `vouchers.py` read part, `status.py`) and register them in `tools/__init__.py` + `apps.py`**

Implement all 8 read-only tools cleanly with strict cafe scoping (`scope_queryset_to_cafes`), Jalali date serialization where helpful, and field redaction (`redact_record_dict`).

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_tools_read.py -v`
Expected: PASS (1 passed).

- [ ] **Step 5: Commit**

```bash
git add syntel/mcp_bridge/tools/ syntel/mcp_bridge/apps.py syntel/mcp_bridge/tests/test_tools_read.py
git commit -m "feat(mcp): add discovery, ORM query, SQL, voucher diagnostic, and status tools"
```

---

### Task 9: Domain-Safe Proposal Tools — Vouchers, Products & Recipes (Tools #7–#9)

**Files:**
- Modify: `syntel/mcp_bridge/tools/vouchers.py` (add `propose_voucher_fix` + `voucher_fix` executor & state hasher)
- Create: `syntel/mcp_bridge/tools/products.py` (`propose_product_changes`, `propose_recipe_changes` + executors & state hashers)
- Modify: `syntel/mcp_bridge/tools/__init__.py` (register tools #7–#9 and their executors)
- Create: `syntel/mcp_bridge/tests/test_tools_vouchers_products.py`

**Interfaces:**
- Consumes:
  - `purchases.services.inventory`: `edit_finalized_voucher`, `reverse_voucher`, `sync_product_unit_on_inventory`, `_plan_movements`
  - `purchases.services.product_sync`: `sync_product`, `sync_raw_material`
  - `safety.py`: `create_pending_change`, `register_proposal_handler`, `compute_canonical_hash`
  - `protocol.py`: `register_tool`
- Produces (registered MCP write-proposal tools + safety executors):
  - Tool #7 `propose_voucher_fix(cafe_code, voucher_id, action, reason, edits?)`:
    - `action` in `('edit_finalized', 'reverse', 'edit_draft')`.
    - Computes stock-delta preview & validates line units/warehouses without mutating DB; hashes current voucher header + items + relevant `StockItem.quantity` values as `expected_state_hash`.
    - Registered executor (`proposal_type='voucher_fix'`, `requires_backup=True`) invokes `edit_finalized_voucher(...)` / `reverse_voucher(...)` / atomic draft update.
  - Tool #8 `propose_product_changes(cafe_code, operations, reason)`:
    - Each operation: `{'op': 'create'|'update'|'deactivate', 'id'?, 'data': {...}}`.
    - Validates fields via `Product.full_clean()` on unsaved/cloned instances without DB writes; flags unit changes and COGS raw-material sync in `warnings`.
    - Registered executor (`proposal_type='product_changes'`, `requires_backup=False`) applies changes inside `transaction.atomic()`, calls `sync_product_unit_on_inventory(product, old_unit=..., new_unit=...)` when `unit` changes, and calls `sync_product(product)` when `base_unit_price` / `name` / linked `KukerItem` applies.
  - Tool #9 `propose_recipe_changes(cafe_code, operations, reason)`:
    - Supports `KukerItem` updates and `KukerRecipeLine` (`add`/`update`/`delete`) with full before/after diff and `sync_raw_material` when raw material price/name changes.

- [ ] **Step 1: Write the failing test**

Create `syntel/mcp_bridge/tests/test_tools_vouchers_products.py` (covers finalized voucher edit proposal → out-of-band approval executing `edit_finalized_voucher` & preserving immutable `StockTransaction`, Review Focus #3 stale voucher edit abort, product unit-change auto-sync with `StockItem`, and `KukerRecipeLine` edit):

```python
from decimal import Decimal
import json
import pytest
from django.test import Client
from purchases.models import (
    Cafe, KukerItem, KukerRecipeLine, Product, StockItem, StockTransaction,
    Unit, User, Warehouse, WarehouseVoucher, WarehouseVoucherItem,
)
from purchases.services.inventory import finalize_voucher


def _call_tool(client, raw_token, name, arguments):
    resp = client.post(
        '/mcp/',
        data=json.dumps({
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': name, 'arguments': arguments},
        }),
        content_type='application/json',
        HTTP_AUTHORIZATION=f'Bearer {raw_token}',
    )
    assert resp.status_code == 200
    res = resp.json()['result']
    assert res.get('isError') is not True, res
    return res['structuredContent']


@pytest.mark.django_db
def test_propose_voucher_fix_and_product_unit_sync(settings):
    from mcp_bridge.models import McpApiKey
    from mcp_bridge.safety import ProposalConflictError, execute_pending_change

    settings.MCP_ENABLED = True
    settings.DEBUG = True
    ceo = User.objects.create_user(username='ceo_vp', password='x', role='ceo')
    cafe = Cafe.objects.create(name='VP', code='vp')
    wh = Warehouse.objects.create(name='W1', code='W1', cafe=cafe)
    kg = Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=cafe)
    g = Unit.objects.create(name='گرم', symbol='g', cafe=cafe)
    prod = Product.objects.create(name='قهوه', unit=kg, cafe=cafe, base_unit_price=Decimal('500'))

    v = WarehouseVoucher.objects.create(
        cafe=cafe, voucher_type='receipt', status='submitted',
        voucher_number='R-100', destination_warehouse=wh, created_by=ceo,
    )
    WarehouseVoucherItem.objects.create(voucher=v, product=prod, unit=kg, base_quantity=Decimal('10'))
    finalize_voucher(v, finalized_by=ceo)
    assert StockItem.objects.get(product=prod, warehouse=wh).quantity == Decimal('10')

    raw, prefix, digest = McpApiKey.generate_key()
    McpApiKey.objects.create(name='vp', key_prefix=prefix, key_hash=digest, user=ceo, scope='read_write')
    c = Client()

    # Propose changing finalized receipt qty 10 -> 12 (must NOT mutate DB yet)
    prop = _call_tool(c, raw, 'propose_voucher_fix', {
        'cafe_code': 'vp', 'voucher_id': v.id, 'action': 'edit_finalized',
        'reason': 'اصلاح خطای شمارش',
        'edits': {'lines': [{'product_id': prod.id, 'unit_id': kg.id, 'quantity': '12'}]},
    })
    assert prop['status'] == 'pending_approval'
    assert StockItem.objects.get(product=prod, warehouse=wh).quantity == Decimal('10')

    # Execute out-of-band via safety engine -> StockItem becomes 12 & immutable edit tx added
    execute_pending_change(prop['proposal_id'], ceo)
    assert StockItem.objects.get(product=prod, warehouse=wh).quantity == Decimal('12')
    assert StockTransaction.objects.filter(voucher=v, reference_type='warehouse_voucher_edit').exists()

    # Propose changing product unit kg -> g -> stock auto-scales 12 kg -> 12000 g
    p_prop = _call_tool(c, raw, 'propose_product_changes', {
        'cafe_code': 'vp', 'reason': 'تغییر واحد به گرم',
        'operations': [{'op': 'update', 'id': prod.id, 'data': {'unit_id': g.id}}],
    })
    execute_pending_change(p_prop['proposal_id'], ceo)
    si = StockItem.objects.get(product=prod, warehouse=wh)
    assert si.unit_id == g.id and si.quantity == Decimal('12000')

    # Recipe line proposal (add + delete)
    menu = KukerItem.objects.create(cafe=cafe, kind=KukerItem.KIND_MENU, name='اسپرسو', key='espresso')
    raw_mat = KukerItem.objects.create(cafe=cafe, kind=KukerItem.KIND_RAW, name='قهوه', key='coffee', product=prod)
    r_prop = _call_tool(c, raw, 'propose_recipe_changes', {
        'cafe_code': 'vp', 'reason': 'افزودن خط رسپی',
        'operations': [{'op': 'add_line', 'parent_id': menu.id, 'material_id': raw_mat.id, 'qty': '18'}],
    })
    execute_pending_change(r_prop['proposal_id'], ceo)
    assert KukerRecipeLine.objects.filter(parent=menu, material=raw_mat, qty=Decimal('18')).exists()

    # Stale voucher hash aborts if voucher changed before approval (Review Focus #3)
    prop2 = _call_tool(c, raw, 'propose_voucher_fix', {
        'cafe_code': 'vp', 'voucher_id': v.id, 'action': 'reverse', 'reason': 'برگشت تست',
    })
    WarehouseVoucher.objects.filter(pk=v.id).update(description='changed concurrently')
    with pytest.raises(ProposalConflictError):
        execute_pending_change(prop2['proposal_id'], ceo)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_tools_vouchers_products.py -v`
Expected: FAIL (tools not registered).

- [ ] **Step 3: Implement `propose_voucher_fix` in `vouchers.py`, `propose_product_changes` & `propose_recipe_changes` in `products.py`, and register them in `tools/__init__.py`**

Ensure dry-run validation never calls `.save()` or triggers cache-invalidating signals; compute exact `expected_state_hash` from current DB rows so concurrent edits always fail safely.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_tools_vouchers_products.py -v`
Expected: PASS (1 passed).

- [ ] **Step 5: Commit**

```bash
git add syntel/mcp_bridge/tools/ syntel/mcp_bridge/tests/test_tools_vouchers_products.py
git commit -m "feat(mcp): add domain-safe proposal tools for vouchers, products, and recipes"
```

---

### Task 10: Excel/CSV Import & Master Catalog Mutation Tools (Tools #10–#11)

**Files:**
- Create: `syntel/mcp_bridge/tools/imports.py`
- Create: `syntel/mcp_bridge/tools/catalog_crud.py`
- Modify: `syntel/mcp_bridge/tools/__init__.py` (register tools #10–#11 and executors)
- Create: `syntel/mcp_bridge/tests/test_tools_imports_catalog.py`

**Interfaces:**
- Consumes: `policy.py` (Tier-3 allowlist + `model_supports_deactivate`), `safety.py` (`create_pending_change`, `register_proposal_handler`, `compute_canonical_hash`), `protocol.py` (`register_tool`), `openpyxl`, `csv`, `purchases.services.product_sync.sync_product`.
- Produces:
  - `normalize_persian_text(value: str) -> str` (converts `ي→ی`, `ك→ک`, Persian/Arabic digits `۰-۹`/`٠-٩→0-9`, trims/collapses whitespace & ZWNJ edge spaces)
  - `parse_excel_or_csv_base64(file_base64: str, file_format: str) -> list[dict]` (enforces `<= 5 MB` decoded payload, parses `.xlsx` via `openpyxl.load_workbook(read_only=True)` or `.csv` via `csv.DictReader`)
  - Tool #10 `propose_excel_import(cafe_code, target_model, reason, rows?, file_base64?, file_format?, column_mapping?, match_by='name', mode='upsert')`:
    - Allowed `target_model`: Tier-3 models only (`Product`, `Category`, `Unit`, `Supplier`, `Department`, `Warehouse`, `MenuSection`, `AssetCategory`, `AssetCatalog`, `KukerItem`, `KukerRecipeLine`).
    - Resolves FKs (`category`, `unit`, `destination_warehouse`, etc.) by normalized Persian name or ID within the same `cafe`.
    - Reports row-level validation errors without aborting inspection; refuses to create `PendingChange` if `valid_changes == 0` or `row_count > settings.MCP_MAX_BATCH_ROWS`.
    - Registered executor (`proposal_type='excel_import'`, `requires_backup=True`) applies all creates/updates inside `transaction.atomic()`.
  - Tool #11 `propose_catalog_mutation(model_name, cafe_code, action, records, reason)`:
    - Allowed `model_name`: Tier-3 master catalog models (`Category`, `Unit`, `Supplier`, `Department`, `Warehouse`, `PaymentLocation`, `PaymentType`, `PaymentAccount`, `MenuSection`, `AssetCategory`, `AssetCatalog`).
    - `action` in `('create', 'update', 'deactivate')`; rejects `deactivate` if `not model_supports_deactivate(model)`.
    - Rejects Tier-1/Tier-2 models (e.g., `Invoice`, `WarehouseVoucher`, `User`) explicitly.

- [ ] **Step 1: Write the failing test**

Create `syntel/mcp_bridge/tests/test_tools_imports_catalog.py` (covers Base64 `.xlsx` import, Review Focus #1 Persian `ي`/`ك`/Persian-digit normalization matching existing records without duplicates, Tier-1 write rejection on `Invoice`, and `propose_catalog_mutation`):

```python
import base64
from decimal import Decimal
import io
import json
import openpyxl
import pytest
from django.test import Client
from purchases.models import Cafe, Category, Product, Supplier, Unit, User


def _make_xlsx_b64(rows: list[list]) -> str:
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return base64.b64encode(buf.getvalue()).decode('ascii')


def _call_tool(client, raw_token, name, arguments):
    resp = client.post(
        '/mcp/',
        data=json.dumps({
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': name, 'arguments': arguments},
        }),
        content_type='application/json',
        HTTP_AUTHORIZATION=f'Bearer {raw_token}',
    )
    assert resp.status_code == 200
    return resp.json()['result']


@pytest.mark.django_db
def test_excel_import_normalizes_persian_and_catalog_blocks_tier1(settings):
    from mcp_bridge.models import McpApiKey
    from mcp_bridge.safety import execute_pending_change

    settings.MCP_ENABLED = True
    settings.DEBUG = True
    ceo = User.objects.create_user(username='ceo_imp', password='x', role='ceo')
    cafe = Cafe.objects.create(name='Imp', code='imp')
    cat = Category.objects.create(name='لبنیات', cafe=cafe)
    u = Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=cafe)
    existing = Product.objects.create(name='شیر پرچرب', category=cat, unit=u, cafe=cafe, base_unit_price=Decimal('100'))

    # Arabic ي/ك and Persian digits + commas in Excel (Review Focus #1)
    xlsx_b64 = _make_xlsx_b64([
        ['نام', 'دسته', 'واحد', 'قیمت'],
        ['شير پرچرب', 'لبنيات', 'كيلوگرم', '۱۵۰٬۰۰۰'],
        ['خامه صبحانه', 'لبنيات', 'كيلوگرم', '۲۰۰٬۰۰۰'],
    ])

    raw, prefix, digest = McpApiKey.generate_key()
    McpApiKey.objects.create(name='imp', key_prefix=prefix, key_hash=digest, user=ceo, scope='read_write')
    c = Client()

    res = _call_tool(c, raw, 'propose_excel_import', {
        'cafe_code': 'imp', 'target_model': 'Product', 'reason': 'بروزرسانی لیست قیمت',
        'file_base64': xlsx_b64, 'file_format': 'xlsx', 'mode': 'upsert',
        'column_mapping': {'نام': 'name', 'دسته': 'category', 'واحد': 'unit', 'قیمت': 'base_unit_price'},
    })
    assert res.get('isError') is not True, res
    sc = res['structuredContent']
    assert sc['summary_counts']['to_update'] == 1
    assert sc['summary_counts']['to_create'] == 1

    execute_pending_change(sc['proposal_id'], ceo)
    existing.refresh_from_db()
    assert existing.base_unit_price == Decimal('150000')
    assert Product.objects.filter(cafe=cafe).count() == 2  # no duplicate created

    # Catalog mutation works for Supplier, blocked for Tier-1 Invoice
    sup_res = _call_tool(c, raw, 'propose_catalog_mutation', {
        'model_name': 'Supplier', 'cafe_code': 'imp', 'action': 'create', 'reason': 'تامین‌کننده جدید',
        'records': [{'name': 'تامین‌کننده الف', 'phone': '09120000000'}],
    })
    assert sup_res.get('isError') is not True
    execute_pending_change(sup_res['structuredContent']['proposal_id'], ceo)
    assert Supplier.objects.filter(cafe=cafe, name='تامین‌کننده الف').exists()

    inv_res = _call_tool(c, raw, 'propose_catalog_mutation', {
        'model_name': 'Invoice', 'cafe_code': 'imp', 'action': 'update', 'reason': 'ممنوع',
        'records': [{'id': 1, 'notes': 'hack'}],
    })
    assert inv_res.get('isError') is True
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_tools_imports_catalog.py -v`
Expected: FAIL (tools not registered).

- [ ] **Step 3: Implement `imports.py`, `catalog_crud.py`, and register them in `tools/__init__.py`**

Implement `normalize_persian_text`, `parse_excel_or_csv_base64`, `propose_excel_import` (+ `excel_import` executor), and `propose_catalog_mutation` (+ `catalog_mutation` executor). Parse numeric strings by normalizing Persian/Arabic digits and stripping `,` and `،` before `Decimal`.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_tools_imports_catalog.py -v`
Expected: PASS (1 passed).

- [ ] **Step 5: Commit**

```bash
git add syntel/mcp_bridge/tools/ syntel/mcp_bridge/tests/test_tools_imports_catalog.py
git commit -m "feat(mcp): add Excel/CSV import and master catalog mutation proposal tools"
```

---

### Task 11: Out-of-Band Web Approval UI, ParsPack Nginx Config & Full E2E Verification

**Files:**
- Modify: `syntel/mcp_bridge/views.py` (add `approval_list_view`, `approval_detail_view`, `approval_decide_view`)
- Modify: `syntel/mcp_bridge/urls.py` (add `/mcp/approvals/`, `/mcp/approvals/<uuid:proposal_id>/`, `/mcp/approvals/<uuid:proposal_id>/decide/`)
- Create: `syntel/mcp_bridge/templates/mcp_bridge/approval_list.html`
- Create: `syntel/mcp_bridge/templates/mcp_bridge/approval_detail.html`
- Create: `syntel/deploy/baremetal/nginx_mcp_snippet.conf`
- Modify: `.env.example` (document MCP env variables)
- Create: `syntel/mcp_bridge/tests/test_approval_ui_e2e.py`

**Interfaces:**
- Consumes: `McpPendingChange`, `McpAuditLog` (Task 1), `is_senior_mcp_user` (Task 2), `execute_pending_change`, `reject_pending_change`, `ProposalConflictError` (Task 6).
- Produces:
  - Authenticated Django web views (require `@login_required` + `is_senior_mcp_user` + cafe scope check; CSRF-enforced on POST):
    - `GET /mcp/approvals/` — lists pending and recent proposals with status badges and links.
    - `GET /mcp/approvals/<uuid:proposal_id>/` — shows Persian summary, proposing user, cafe, expiry countdown, warnings, structured before/after Diff table, and CSRF-protected **«تایید و اجرا»** / **«رد پیشنهاد»** buttons.
    - `POST /mcp/approvals/<uuid:proposal_id>/decide/` — `decision='approve'` calls `execute_pending_change`, `decision='reject'` calls `reject_pending_change`; gracefully displays Persian flash message on `ProposalConflictError` (stale hash / double-click / expired) without 500 error.
  - `syntel/deploy/baremetal/nginx_mcp_snippet.conf` — ready-to-include ParsPack Nginx block putting `location ^~ /.well-known/` before `location ~ /\.` and configuring `location /mcp/` with `proxy_read_timeout 60s;` and `client_max_body_size 10M;`.

- [ ] **Step 1: Write the failing test**

Create `syntel/mcp_bridge/tests/test_approval_ui_e2e.py` (full end-to-end flow: Gemini proposes product update over `/mcp/` → non-senior staff user blocked from approval URL → admin views Diff in web UI → admin clicks Approve → DB updated + Audit Log written → second POST is cleanly rejected without duplicate execution → Gemini checks `get_pending_change` and sees `applied`):

```python
from decimal import Decimal
import json
import pytest
from django.test import Client
from purchases.models import Cafe, Product, Unit, User


@pytest.mark.django_db
def test_full_mcp_propose_to_web_approval_e2e(settings):
    from mcp_bridge.models import McpApiKey, McpAuditLog

    settings.MCP_ENABLED = True
    settings.DEBUG = True
    ceo = User.objects.create_user(username='ceo_e2e', password='pw', role='ceo')
    staff = User.objects.create_user(username='req_e2e', password='pw', role='requester')
    cafe = Cafe.objects.create(name='E2E', code='e2e')
    u = Unit.objects.create(name='عدد', cafe=cafe)
    prod = Product.objects.create(name='لیوان', unit=u, cafe=cafe, base_unit_price=Decimal('10'))

    raw, prefix, digest = McpApiKey.generate_key()
    McpApiKey.objects.create(name='e2e', key_prefix=prefix, key_hash=digest, user=ceo, scope='read_write')
    c = Client()

    # 1. Gemini proposes product price update
    resp = c.post(
        '/mcp/',
        data=json.dumps({
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {
                'name': 'propose_product_changes',
                'arguments': {
                    'cafe_code': 'e2e', 'reason': 'تغییر قیمت',
                    'operations': [{'op': 'update', 'id': prod.id, 'data': {'base_unit_price': '25'}}],
                },
            },
        }),
        content_type='application/json',
        HTTP_AUTHORIZATION=f'Bearer {raw}',
    )
    assert resp.status_code == 200
    pid = resp.json()['result']['structuredContent']['proposal_id']

    # 2. Non-senior user gets 403 on approval page
    c.force_login(staff)
    assert c.get(f'/mcp/approvals/{pid}/').status_code == 403
    assert c.post(f'/mcp/approvals/{pid}/decide/', {'decision': 'approve'}).status_code == 403

    # 3. Senior user views Diff and clicks Approve
    c.force_login(ceo)
    detail = c.get(f'/mcp/approvals/{pid}/')
    assert detail.status_code == 200
    assert 'تغییر قیمت' in detail.content.decode('utf-8')

    dec = c.post(f'/mcp/approvals/{pid}/decide/', {'decision': 'approve'}, follow=True)
    assert dec.status_code == 200
    prod.refresh_from_db()
    assert prod.base_unit_price == Decimal('25')
    assert McpAuditLog.objects.filter(pending_change_id=pid, status='applied').exists()

    # 4. Double-click second POST does not error 500 or re-execute (Review Focus #2)
    dec2 = c.post(f'/mcp/approvals/{pid}/decide/', {'decision': 'approve'}, follow=True)
    assert dec2.status_code == 200

    # 5. Gemini polls get_pending_change and sees status == applied
    status_resp = c.post(
        '/mcp/',
        data=json.dumps({
            'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
            'params': {'name': 'get_pending_change', 'arguments': {'proposal_id': pid}},
        }),
        content_type='application/json',
        HTTP_AUTHORIZATION=f'Bearer {raw}',
    )
    assert status_resp.json()['result']['structuredContent']['status'] == 'applied'
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests/test_approval_ui_e2e.py -v`
Expected: FAIL (`404` on `/mcp/approvals/<uuid>/`).

- [ ] **Step 3: Implement approval views, Persian RTL templates, ParsPack Nginx snippet, and `.env.example` entries**

1. Add `approval_list_view`, `approval_detail_view`, and `approval_decide_view` in `syntel/mcp_bridge/views.py` and register routes in `syntel/mcp_bridge/urls.py`.
2. Create `approval_list.html` and `approval_detail.html` styled with Kuker's CSS variables (`var(--bg-page)`, `var(--bg-card)`, `var(--text-primary)`, `var(--border-default)`) so both light and dark modes render cleanly in RTL Persian.
3. Create `syntel/deploy/baremetal/nginx_mcp_snippet.conf` with `location ^~ /.well-known/` and `location /mcp/` (`proxy_read_timeout 60s;`, `client_max_body_size 10M;`, `Authorization` pass-through) and update `.env.example`.

- [ ] **Step 4: Run full `mcp_bridge` test suite, existing Syntel test suite, and `mypy` check**

Run:
- `.venv\Scripts\pytest.exe syntel/mcp_bridge/tests -v`
- `.venv\Scripts\pytest.exe syntel/purchases/tests/test_security.py syntel/purchases/tests/test_tenant_scoping.py syntel/purchases/tests/test_voucher_edit.py -v`
- `.venv\Scripts\mypy.exe syntel/mcp_bridge`

Expected: All tests PASS with 0 errors and `mypy` clean.

- [ ] **Step 5: Commit**

```bash
git add syntel/mcp_bridge/ syntel/deploy/baremetal/nginx_mcp_snippet.conf .env.example
git commit -m "feat(mcp): add web approval UI, ParsPack Nginx snippet, and E2E tests"
```
