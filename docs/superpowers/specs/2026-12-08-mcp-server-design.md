# طراحی بخش MCP برای Syntel (اتصال امن جمینای به سرور آنلاین پارس‌پک)

## ۱. هدف و چرایی (Intent & Why)
ساخت یک لایهٔ استاندارد **Model Context Protocol (MCP)** داخل پروژهٔ **Syntel** تا مدیر/کاربر ارشد سیستم بتواند از طریق کلاینت ابری **جمینای** (روی HTTPS با احراز هویت OAuth 2.1 یا Bearer Token) به سرور آنلاین (پارس‌پک) وصل شود و تسک‌های عملیاتی و مدیریتی را به زبان طبیعی به جمینای بسپارد؛ از جمله:
- بررسی کل دیتابیس و یافتن داده‌های مشکل‌دار یا مشکوک (مثلاً حواله‌های انبار مورددار، مغایرت موجودی و تراکنش، کالاهای ناقص یا تکراری).
- پیشنهاد اصلاح امن حواله‌ها، محصولات، رسپی‌ها و اطلاعات پایه مطابق قوانین مالی و انبارداری Syntel.
- اعتبارسنجی و آماده‌سازی ورود دسته‌جمعی داده از فایل‌های اکسل/CSV به دیتابیس.

اصل محوری این طراحی **«قدرت تحلیل کامل + ضمانت فنی احتیاط کامل»** است: جمینای به خواندن و تحلیل کل دیتابیس دسترسی دارد، اما **از نظر فنی قادر به اعمال هیچ تغییری بدون کلیک تایید انسانی در پنل وب Syntel نیست**.

---

## ۲. اهداف، غیر-اهداف و خط قرمزها (Goals, Non-Goals, Anti-Goals)

### اهداف (Goals)
- ارائهٔ اندپوینت استاندارد **MCP Streamable HTTP** (`/mcp/`) به‌صورت بومی داخل Django (Stateless JSON-RPC 2.0) بدون نیاز به سرویس دوم یا تغییر Gunicorn/WSGI.
- پشتیبانی کامل از **OAuth 2.1 + PKCE + Dynamic Client Registration (RFC 7591) + Refresh Tokens** در نسخهٔ اول (v1) برای اتصال مستقیم کلاینت‌های ابری/وب جمینای، در کنار **Bearer Token** برای کلاینت‌های API/CLI.
- **خواندن کامل دیتابیس** (کشف اسکیما و جستجو روی تمام ~۵۰ مدل غیرمحرمانه + اجرای کوئری `SELECT`-only امن برای کاربران سراسری + ابزار تخصصی عیب‌یابی حواله‌ها).
- **تایید واقعی بیرون از LLM (Out-of-Band Human Approval):** هر ابزار نوشتنیِ MCP فقط یک `McpPendingChange` با پیش‌نمایش و Diff کامل می‌سازد و لینک صفحهٔ تایید در وب Syntel را برمی‌گرداند؛ اجرای واقعی تغییر منحصراً پس از بررسی و کلیک **«تایید و اجرا»** توسط مدیر لاگین‌شده در مرورگر انجام می‌شود.
- **نوشتن قانون‌مند و ایمن در v1** روی حواله‌های انبار (از طریق سرویس‌های `inventory.py`)، محصولات و رسپی‌ها (با همگام‌سازی `inventory.py` و `product_sync.py`)، و اطلاعات پایه / ایمپورت اکسل.
- بکاپ خودکار قبل از اجرای تغییرات حساس، تراکنش اتمیک، بررسی تغییر همزمان (Snapshot Hash)، Audit Log تغییرناپذیر و کلید قطع اضطراری (Kill Switch).

### غیر-اهداف (Non-Goals)
- جایگزینی رابط کاربری وب یا اپلیکیشن موبایل برای عملیات روزمرهٔ کارکنان غیرمدیریتی.
- پشتیبانی از اتصال‌های SSE طولانی‌مدت (Persistent Streaming) روی ورکرهای `sync` Gunicorn.
- اجرای `DDL` (تغییر ساختار جداول/مایگریشن)، دستورات Shell، یا کوئری‌های نوشتنی خام SQL (`INSERT`/`UPDATE`/`DELETE`/`DROP`/`TRUNCATE`).
- نوشتن/تغییر مستقیم روی مدل‌های مالی و سیگنال‌محور (`Invoice`، `Payment`، `Debt`، `PurchaseRequest`، `User`) در نسخهٔ اول (در صورت نیاز در فاز ۲ با ابزار دامنه‌ای اختصاصی اضافه می‌شوند).

### خط قرمزها (Anti-Goals)
- هرگونه مسیر یا ابزار MCP که به LLM اجازه دهد خودش تغییری را بدون تایید بیرون از باند (وب Syntel) روی دیتابیس اعمال کند.
- دستکاری مستقیم دفترهای تغییرناپذیر (`StockTransaction`، `ActivityLog`، `McpAuditLog`، `AssetMovement`، `PriceHistory`، `ProductPriceEntry`) یا دور زدن سرویس‌های اتمیک `inventory.py` هنگام اصلاح حواله.
- نشت اطلاعات محرمانه در خروجی ابزارها (هش رمز عبور، توکن‌های DRF/MCP/OAuth، کلیدهای گوگل درایو، نشست‌های Django).
- قفل کردن ۲ ورکر `sync` Gunicorn یا ایجاد خطای `database is locked` روی SQLite برای کاربران آنلاین کافه.
- حذف فیزیکی دسته‌جمعی رکوردها.

---

## ۳. محدودیت‌های پروژه و محیط استقرار (پارس‌پک)
- **پشتهٔ فنی:** Django 5.2 + Django REST Framework، پایتون 3.11/3.12؛ کتابخانه‌های موجود شامل `openpyxl`، `jdatetime`، `sqlparse` و `psycopg2-binary`.
- **زیرساخت سرور پارس‌پک:** Nginx جلوی Gunicorn (`workers = 2`، `worker_class = 'sync'`، `timeout = 120` در `syntel/gunicorn_config.py`).
  - در `syntel/deploy/baremetal/nginx_server.conf` فعلی دو نکتهٔ کلیدی وجود دارد که در استقرار باید اصلاح شود:
    1. قانون `location ~ /\. { deny all; }` جلوی مسیر `/.well-known/*` مورد نیاز OAuth 2.1 را می‌گیرد؛ باید قبل از آن `location ^~ /.well-known/` به `syntel_backend` پروکسی شود.
    2. `proxy_read_timeout` روی `30s` است؛ برای `location /mcp/` و `location /mcp/approvals/` باید `proxy_read_timeout 60s;`، عبور هدر `Authorization` و **اجبار HTTPS با گواهی معتبر** تنظیم شود.
- **دیتابیس دوگانه (SQLite WAL یا PostgreSQL):** مطابق `syntel/syntel/settings.py`، اگر `DB_HOST` تنظیم باشد PostgreSQL و در غیر این صورت SQLite (WAL با `busy_timeout=30000`) فعال است. موتور بکاپ و محافظ `SELECT`-only باید از هر دو پشتیبانی کنند.
- **معماری چندکافه‌ای (Multi-Tenant):** مسیرهای `/mcp/` و `/.well-known/` باید به `CafeMiddleware.EXEMPT_PATHS` اضافه شوند (صفحهٔ وب تایید `/mcp/approvals/` از لاگین و سشن عادی Django استفاده می‌کند و باید از ریدایرکت اجباری انتخاب کافه برای ادمین‌های سراسری به‌درستی معاف یا سازگار شود).
- **سرویس‌های حساس موجود که مستقیماً استفاده می‌شوند:**
  - `purchases/services/inventory.py`: `edit_finalized_voucher`، `reverse_voucher`، `finalize_voucher`، `sync_product_unit_on_inventory`، `sync_all_desynced_product_units`.
  - `purchases/services/product_sync.py`: همگام‌سازی دوطرفهٔ `Product` و `KukerItem` (`kind='raw'`).
  - `purchases/views/backups.py`: `_sqlite_online_backup`.

---

## ۴. رویکردهای بررسی‌شده و رویکرد انتخاب‌شده
1. **رویکرد ۱ (انتخاب‌شده): ماژول بومی Django MCP (`mcp_bridge`) با Stateless Streamable HTTP + OAuth 2.1 + تایید وب بیرون از LLM**
   - *دلیل انتخاب:* سازگار ۱۰۰٪ با Gunicorn `sync` روی پارس‌پک، بدون سرویس دوم و بدون ریسک قفل SQLite بین دو پروسه، اتصال مستقیم به سرویس‌های واقعی Syntel و تضمین فنی غیرقابل دور زدن برای تایید انسانی در مرورگر.
2. **رویکرد ۲ (ردشده): سرویس MCP مجزا با `FastMCP` روی ASGI/Uvicorn**
   - *دلیل رد:* پیچیدگی استقرار دو سرویس روی پارس‌پک، مصرف رم اضافه و ریسک قفل دیتابیس در حالت SQLite.
3. **رویکرد ۳ (ردشده): لایهٔ نازک MCP فقط روی REST APIهای موجود**
   - *دلیل رد:* پاسخگوی نیاز کشف آزاد دیتابیس، عیب‌یابی حواله‌ها و ایمپورت انعطاف‌پذیر اکسل نیست.

---

## ۵. طراحی دقیق معماری

### ۵.۱. ساختار اپلیکیشن جدید (`syntel/mcp_bridge/`)
اپلیکیشن جدید `mcp_bridge` به `INSTALLED_APPS` اضافه می‌شود:
- `models.py`: مدل‌های `McpApiKey`، `McpOAuthClient`، `McpOAuthCode`، `McpOAuthToken`، `McpPendingChange`، `McpAuditLog` و `McpSettings` (تک‌رکوردی برای Kill Switch و حالت Read-Only آنی بدون نیاز به ری‌استارت سرور).
- `protocol.py`: لایهٔ استاندارد MCP Streamable HTTP (JSON-RPC 2.0، پشتیبانی از `initialize`، `notifications/initialized`، `ping`، `tools/list`، `tools/call` با خروجی `application/json` و پشتیبانی از هدر `MCP-Protocol-Version`).
- `oauth.py`: سرور استاندارد OAuth 2.1 + PKCE (`S256`) + Dynamic Client Registration (RFC 7591) + چرخش Refresh Token + متادیتای RFC 9728 (`/.well-known/oauth-protected-resource`) و RFC 8414 (`/.well-known/oauth-authorization-server`) + هدر `WWW-Authenticate` استاندارد در پاسخ `401`.
- `auth.py`: احراز هویت یکپارچه روی `/mcp/` (پذیرش هر دو نوع توکن: OAuth Access Token و Static Bearer `McpApiKey`) + بررسی واجدشرایط بودن نقش کاربر (`is_superuser` یا `role` در `{ceo, manager, admin}`) + بررسی Kill Switch و Rate Limit.
- `policy.py`: جدول سیاست دسترسی دقیق مدل‌ها، فیلدهای سانسورشده و قواعد کافه.
- `safety.py`: ساخت و مدیریت چرخهٔ حیات `McpPendingChange` (`pending_approval` → `applied` / `rejected` / `expired` / `failed`)، محاسبهٔ Snapshot Hash، بکاپ خودکار قبل از اجرا و ثبت `McpAuditLog`.
- `sql_guard.py`: محافظ چندلایهٔ اجرای `SELECT`-only (پارس با `sqlparse`، مسدودسازی جداول سطح ۰، تراکنش فقط-خواندنی، تایم‌اوت ۱۰ ثانیه، سقف ۲۰۰ سطر و سانسور ستون‌های محرمانه).
- `tools/`: ابزارهای MCP تفکیک‌شده (`discovery.py`، `sql_tools.py`، `vouchers.py`، `products.py`، `imports.py`، `catalog_crud.py`، `status.py`).
- `views.py`:
  - اندپوینت `/mcp/` (`csrf_exempt`، کنترل `Host`/`Origin`، `POST` برای JSON-RPC و `405` برای `GET`/`DELETE` مطابق حالت Stateless).
  - اندپوینت‌های OAuth 2.1 (`/mcp/oauth/register`، `/mcp/oauth/authorize`، `/mcp/oauth/token`، `/mcp/oauth/revoke` و `/.well-known/...`).
  - **صفحات وب تایید تغییرات انسانی (`/mcp/approvals/` و `/mcp/approvals/<uuid>/`)** با احراز هویت سشن Django، CSRF کامل، نمایش Diff فارسی قبل/بعد (رنگ‌بندی‌شده و خوانا) و دکمه‌های «تایید و اجرا» و «رد تغییر».
- `admin.py`: مدیریت `McpSettings` (Kill Switch / Read-Only)، کلیدهای `McpApiKey` (نمایش یک‌بارهٔ توکن خام)، کلاینت‌ها و توکن‌های OAuth، لیست `McpPendingChange` و مشاهدهٔ فقط-خواندنی `McpAuditLog`.
- `management/commands/run_mcp_stdio.py`: کامند اختیاری برای تست محلی ابزارها از طریق `stdio`.

---

### ۵.۲. احراز هویت، OAuth 2.1 و کنترل دسترسی

#### الف) واجدشرایط بودن نقش کاربر (تصمیم طراحی)
- دسترسی به MCP (هم در صدور `McpApiKey` و هم در صفحهٔ رضایت OAuth 2.1) **منحصراً به کاربران ارشد** محدود است: `user.is_superuser` یا `user.role in ('ceo', 'manager', 'admin')` و `user.is_active == True`.
- برای هر توکن/کلید، محدودهٔ کاربری شامل دو بعد است:
  - `scope`: یکی از `read_only` (پیش‌فرض امن) یا `read_write` (اجازهٔ ثبت `Proposal` — باز هم بدون اجازهٔ اعمال مستقیم!).
  - `allowed_cafes`: اگر کاربر به یک کافه محدود باشد، فقط همان کافه مجاز است؛ اگر کاربر سراسری (`cafe=None` یا `is_superuser`) باشد، می‌تواند روی همهٔ کافه‌ها یا زیرمجموعهٔ تعیین‌شده کار کند.

#### ب) جریان OAuth 2.1 + PKCE + Dynamic Client Registration (در v1)
1. **کشف خودکار (Discovery):**
   - `GET /.well-known/oauth-protected-resource` → معرفی `authorization_servers` و `scopes_supported` (`mcp:read`, `mcp:write`).
   - `GET /.well-known/oauth-authorization-server` → معرفی `authorization_endpoint`، `token_endpoint`، `registration_endpoint`، `revocation_endpoint`، `code_challenge_methods_supported: ["S256"]`، `grant_types_supported: ["authorization_code", "refresh_token"]`.
   - هر درخواست بدون توکن معتبر به `/mcp/` پاسخ `401 Unauthorized` با هدر استاندارد `WWW-Authenticate: Bearer resource_metadata="https://<host>/.well-known/oauth-protected-resource"` برمی‌گرداند تا کلاینت جمینای جریان OAuth را خودکار آغاز کند.
2. **ثبت پویا کلاینت (`POST /mcp/oauth/register` — RFC 7591):**
   - با محدودیت نرخ سخت‌گیرانه (مثلاً ۱۰ درخواست در ساعت به ازای هر IP) و اعتبارسنجی `redirect_uris` (فقط HTTPS یا `http://localhost` / `http://127.0.0.1` مجاز است؛ همچنین امکان محدودسازی دامنهٔ مجاز redirect از طریق env مانند `MCP_OAUTH_ALLOWED_REDIRECT_HOSTS`).
3. **احراز هویت و صفحهٔ رضایت (`/mcp/oauth/authorize`):**
   - کاربر ابتدا با لاگین عادی Syntel وارد می‌شود؛ بررسی می‌شود کاربر نقش ارشد مجاز دارد.
   - صفحهٔ رضایت فارسی نمایش داده می‌شود: نام کلاینت، اسکوپ درخواستی (`فقط خواندن` یا `خواندن + پیشنهاد تغییر`) و امکان انتخاب کافه‌های مجاز توسط خود کاربر.
   - پس از تایید، کد یک‌بارمصرف کوتاه‌مدت (۶۰ ثانیه) با PKCE `S256` صادر می‌شود.
4. **توکن و چرخش (`/mcp/oauth/token`):**
   - تمام توکن‌ها (Access Token با عمر ۱ ساعت و Refresh Token با عمر ۳۰ روز) به‌صورت **هش SHA-256** ذخیره می‌شوند.
   - چرخش Refresh Token (Rotation) با تشخیص استفادهٔ مجدد (Replay Detection: در صورت استفادهٔ مجدد از توکن منقضی/چرخیده‌شده، کل خانوادهٔ توکن باطل می‌شود).
5. **Bearer Token ایستا (`McpApiKey`):**
   - برای استفاده از Gemini CLI، AI Studio، اسکریپت‌ها یا تست سریع؛ قابل ساخت و ابطال فوری از پنل ادمین.

#### پ) کلیدهای اضطراری و محدودیت نرخ
- `MCP_ENABLED` در `.env` (پیش‌فرض `False`): در حالت `False` اندپوینت `/mcp/` و OAuth پاسخ `404` می‌دهند.
- `McpSettings.is_enabled` و `McpSettings.read_only_mode` در پنل ادمین: قطع فوری یا سوییچ به حالت فقط-خواندنی بدون ری‌استارت سرور.
- Rate Limit در `django.core.cache`: پیش‌فرض ۶۰ درخواست خواندنی/دقیقه و ۱۵ درخواست پیشنهاد تغییر/دقیقه به ازای هر توکن.
- اجبار HTTPS وقتی `not settings.DEBUG`.

---

### ۵.۳. سیاست دسترسی مدل‌ها در نسخهٔ اول (`policy.py`)
قانون پیش‌فرض: هر مدل جدید یا ذکرنشده به‌صورت خودکار **فقط-خواندنی** است.

| سطح | مدل‌ها | خواندن (ORM) | خواندن (`run_readonly_sql`) | نوشتن در v1 (فقط با Proposal + تایید وب) |
|---|---|---|---|---|
| **سطح ۰ — مسدود مطلق** | `django_migrations`، `django_session`، `authtoken_token`، `mcp_bridge.McpApiKey`، `mcp_bridge.McpOAuthCode`، `mcp_bridge.McpOAuthToken`، `auth_permission`، `django_content_type` | ممنوع | ممنوع | ممنوع |
| **سطح ۱ — فقط-خواندنی در v1** | **دفترهای تغییرناپذیر:** `StockTransaction`، `ActivityLog`، `McpAuditLog`، `McpPendingChange`، `AssetMovement`، `PriceHistory`، `ProductPriceEntry`، `KukerItemCostHistory`<br>**مدل‌های مالی/سیگنال‌محور (فاز ۲):** `Invoice`، `InvoiceItem`، `InvoiceIssue`، `PurchaseInvoice`، `Payment`، `PaymentAllocation`، `Debt`، `DebtPayment`، `PurchaseRequest`، `PurchaseItem`، `PurchaseDraft`، `PurchaseDraftItem`، `PurchaseOrder`، `PurchaseOrderItem`، `StockRequest`، `StockRequestItem`، `WarehouseRequest`، `WarehouseRequestItem`، `OfficerAssignment`، `DepartmentAssetStock`، `AssetUnit`، `AssetAudit`، `AssetAuditItem`، `ReconciliationPeriod`، `PeriodInventoryCount`، `PeriodWarehouseAuditMode`، `CogsReport`، `CogsReportLine`، `Notification`، `SupplierEvaluation`، `User`، `Cafe`، `Requester` | مجاز (با سانسور فیلدهای محرمانه و اعمال اسکوپ کافه) | مجاز فقط برای کلید/توکن سراسری (با سانسور ستون‌های محرمانه) | ممنوع در v1 |
| **سطح ۲ — فقط ابزار دامنه‌ای** | `WarehouseVoucher`، `WarehouseVoucherItem`، `StockItem` (غیرمستقیم) | مجاز | مجاز فقط برای کلید/توکن سراسری | فقط از طریق `propose_voucher_fix` (اجرا با `edit_finalized_voucher` / `reverse_voucher` / ویرایش پیش‌نویس در `inventory.py`) |
| **سطح ۳ — محصولات، رسپی و اطلاعات پایه (v1)** | **محصولات و رسپی:** `Product`، `KukerItem`، `KukerRecipeLine`<br>**اطلاعات پایه و کاتالوگ:** `Category`، `Unit`، `Supplier`، `Department`، `Warehouse`، `PaymentLocation`، `PaymentType`، `PaymentAccount`، `MenuSection`، `AssetCategory`، `AssetCatalog` | مجاز | مجاز فقط برای کلید/توکن سراسری | از طریق `propose_product_changes`، `propose_recipe_changes`، `propose_excel_import` یا `propose_catalog_mutation` |

- **سانسور محرمانه (در تمام ابزارهای خواندنی و SQL):** فیلدها/ستون‌های `password`، `key_hash`، `token_hash`، `secret`، `client_secret_hash`، `session_data` هرگز در خروجی برگردانده نمی‌شوند.
- **حذف امن (`deactivate`):** فقط روی مدل‌هایی مجاز است که فیلد `is_active` دارند؛ برای `KukerRecipeLine` (که `is_active` ندارد) حذف ردیف رسپی منحصراً از طریق ابزار اختصاصی `propose_recipe_changes` با نمایش کامل Diff قبل/بعد پشتیبانی می‌شود.
- **محدودیت `run_readonly_sql` (تصمیم طراحی):** به‌دلیل نداشتن Row-Level Security در SQLite و روابط چندمرحله‌ای کافه در برخی جداول، ابزار `run_readonly_sql` **فقط برای توکن/کلیدهای سراسری** (`allowed_cafes` خالی و کاربر دارای دسترسی سراسری) فعال است؛ کلیدهای محدود به یک کافه از ابزارهای ORM (`query_records`، `diagnose_vouchers`) استفاده می‌کنند که جداسازی کافه را ۱۰۰٪ تضمین می‌کنند.

---

### ۵.۴. موتور ایمنی «احتیاط کامل» — چرخهٔ تایید بیرون از LLM (Out-of-Band)

```text
[مدیر در چت جمینای تسک می‌دهد]
        │
        ▼
1. تحلیل و کشف (ابزارهای Read-Only)
   - جمینای حواله‌های مشکل‌دار را پیدا می‌کند / محصولات را بررسی می‌کند / اکسل را می‌خواند.
        │
        ▼
2. ثبت پیشنهاد تغییر (propose_*)
   - اجرای اعتبارسنجی کامل (full_clean، قوانین کافه، بررسی پیش‌شرط‌های سرویس انبار)
     بدون ایجاد هیچ اثر جانبی در دیتابیس یا کش!
   - محاسبهٔ دقیق Diff (رکورد به رکورد: مقدار قبل → مقدار بعد)
   - محاسبهٔ expected_state_hash از وضعیت فعلی تمام رکوردهای درگیر
   - ذخیرهٔ McpPendingChange با وضعیت `pending_approval` و انقضای ۳۰ دقیقه‌ای
   - خروجی ابزار به جمینای:
       • summary فارسی + جدول Diff
       • approval_url: لینک مستقیم به صفحهٔ تایید در وب Syntel
         (مثلاً https://syntel-domain/mcp/approvals/<uuid>/)
   - **توجه امنیتی:** هیچ ابزار MCP برای اعمال/تایید این پیشنهاد وجود ندارد!
        │
        ▼
3. بررسی و تصمیم انسانی در وب Syntel
   - مدیر روی approval_url کلیک می‌کند (لاگین‌شده در Syntel با همان کاربر یا سوپرادمین).
   - صفحهٔ وب خلاصه، کافه، کاربر درخواست‌کننده، تعداد رکورد، جدول Diff قبل/بعد و هشدارهای
     احتمالی (مثل تغییر موجودی انبار یا همگام‌سازی واحد) را نمایش می‌دهد.
   - مدیر دکمهٔ «تایید و اجرا» (POST با CSRF) یا «رد پیشنهاد» را می‌زند.
        │
        ▼
4. اجرای اتمیک و ممیزی در سمت سرور (پس از کلیک مدیر)
   - بررسی وضعیت `pending_approval`، عدم انقضا و تطابق `expected_state_hash`
     (در صورت تغییر رکورد در فاصلهٔ ثبت پیشنهاد تا تایید، اجرا متوقف و خطای تداخل نمایش داده می‌شود).
   - برای تغییرات حساس (هر اصلاح/برگشت حواله، هر ایمپورت اکسل، یا تغییر بیش از ۵ رکورد):
       • گرفتن بکاپ خودکار قبل از اجرا در `BACKUPS_DIR/mcp_pre_change/`:
         - در SQLite: `_sqlite_online_backup`
         - در PostgreSQL: ذخیرهٔ اسنپ‌شات JSON کامل رکوردهای متاثر + ساختار پیش‌تغییر
   - اجرای کل عملیات داخل `transaction.atomic()` با `select_for_update()` روی رکورد `McpPendingChange`
     (تضمین Idempotency در برابر دابل‌کلیک).
   - ثبت `McpAuditLog` تغییرناپذیر (شامل کاربر پیشنهاددهنده، کاربر تاییدکننده، Diff قبل/بعد،
     مسیر بکاپ، نتیجه و زمان اجرا) و تغییر وضعیت به `applied`.
        │
        ▼
5. پیگیری نتیجه توسط جمینای (اختیاری)
   - جمینای می‌تواند با `get_pending_change(proposal_id)` ببیند آیا مدیر تغییر را تایید/رد کرده
     و نتیجهٔ دقیق اجرا را گزارش دهد.
```

- **سقف‌های ایمنی سخت (Hard Limits):**
  - سقف سطر خروجی `run_readonly_sql` و `query_records`: `200` سطر (با pagination).
  - تایم‌اوت کوئری `SELECT`: `10` ثانیه (SQLite `set_progress_handler` / PostgreSQL `SET LOCAL statement_timeout = 10000`).
  - سقف رکورد در هر `McpPendingChange`: `500` رکورد (فایل‌های اکسل بزرگ‌تر در دسته‌های ≤۵۰۰ ردیفی پیشنهاد می‌شوند).
  - سقف حجم فایل Base64 در ایمپورت اکسل: `5 MB`.

---

### ۵.۵. کاتالوگ ابزارهای MCP در نسخهٔ اول (۱۳ ابزار)

#### گروه ۱: کشف و خواندن کامل دیتابیس (Read-Only — ۶ ابزار)
1. `list_models`: فهرست تمام مدل‌های غیرمسدود با نام فارسی، سطح دسترسی در v1 و تعداد رکورد.
2. `describe_model(model_name)`: فیلدها، نوع‌ها، روابط، `choices` و قیود یکتایی مدل.
3. `list_cafes_and_reference_data(cafe_code)`: لیست کافه‌ها، انبارها، بخش‌ها، واحدها و دسته‌بندی‌ها.
4. `query_records(model_name, cafe_code, filters, search, order_by, fields, limit, offset)`: جستجوی ساختاریافته روی تمام مدل‌های سطح ۱، ۲ و ۳ با رعایت کامل اسکوپ کافه و سانسور فیلدهای محرمانه.
5. `run_readonly_sql(sql, params, limit)`: اجرای کوئری `SELECT` / `WITH ... SELECT` امن (فقط برای توکن/کلیدهای سراسری) با پارسر `sqlparse`، مسدودسازی کلیدواژه‌های نوشتنی/سیستمی و جداول سطح ۰، تراکنش فقط-خواندنی، تایم‌اوت ۱۰ ثانیه و سانسور ستون‌های محرمانه.
6. `diagnose_vouchers(cafe_code, checks, date_from, date_to, warehouse_id, product_id, search, limit)`: عیب‌یابی تخصصی حواله‌های مشکل‌دار شامل:
   - عدم تطابق اقلام حوالهٔ نهایی‌شده با `StockTransaction`های ثبت‌شده؛
   - مقدار صفر/منفی/غیرعادی، واحد ناسازگار با واحد محصول، یا انبار مبدأ و مقصد یکسان در انتقال؛
   - حواله‌های `draft` / `submitted` معلق بیش از N روز؛
   - حواله‌های تکراری مشکوک در بازهٔ کوتاه.

#### گروه ۲: ابزارهای دامنه‌ای امن (فقط ثبت Proposal — ۳ ابزار)
7. `propose_voucher_fix(cafe_code, voucher_id, action, reason, edits)`:
   - `action='edit_finalized'`: پیش‌نمایش اصلاح حوالهٔ نهایی‌شده (اجرا در زمان تایید از طریق `edit_finalized_voucher` با نمایش دقیق دلتای موجودی هر انبار و بررسی کفایت موجودی).
   - `action='reverse'`: پیش‌نمایش برگشت حوالهٔ نهایی‌شده (اجرا از طریق `reverse_voucher`).
   - `action='edit_draft'`: پیش‌نمایش اصلاح حوالهٔ پیش‌نویس/ثبت‌شدهٔ غیرنهایی.
8. `propose_product_changes(cafe_code, operations, reason)`:
   - ایجاد/ویرایش/غیرفعال‌سازی تکی یا گروهی `Product`.
   - در صورت تغییر `unit`، به‌طور خودکار در زمان اجرا `sync_product_unit_on_inventory` را اجرا می‌کند و در پیش‌نمایش اثر آن را اعلام می‌کند.
   - در صورت وجود `KukerItem` مرتبط، همگام‌سازی `purchases/services/product_sync.py` را در همان تراکنش اعمال می‌کند.
9. `propose_recipe_changes(cafe_code, operations, reason)`:
   - ویرایش امن `KukerItem` و `KukerRecipeLine` (افزودن/تغییر/حذف خط رسپی با نمایش کامل Diff قبل و بعد).

#### گروه ۳: ورود داده از اکسل / CSV و اطلاعات پایه (فقط ثبت Proposal — ۲ ابزار)
10. `propose_excel_import(cafe_code, target_model, rows, file_base64, file_format, column_mapping, match_by, mode, reason)`:
    - پذیرش دوگانه: آرایهٔ ردیف‌های JSON (پارس‌شده توسط جمینای) یا فایل خام `.xlsx`/`.csv` به‌صورت Base64 (پارس در سرور با `openpyxl`/`csv`).
    - پشتیبانی در v1 برای مدل‌های سطح ۳ (`Product`، `Category`، `Unit`، `Supplier`، `Department`، `Warehouse`، `MenuSection`، `AssetCategory`، `AssetCatalog`، `KukerItem`، `KukerRecipeLine`).
    - نرمال‌سازی حروف و ارقام فارسی، تطبیق خودکار نام واحد/دسته/انبار در همان کافه، گزارش ردیف‌های خطادار و ساخت `PendingChange` با جدول خلاصه (ایجاد / آپدیت / بدون تغییر / خطا).
11. `propose_catalog_mutation(model_name, cafe_code, action, records, reason)`:
    - ایجاد، ویرایش یا غیرفعال‌سازی (`deactivate` فقط روی مدل‌های دارای `is_active`) برای سایر مدل‌های اطلاعات پایهٔ سطح ۳ (`Category`، `Unit`، `Supplier`، `Department`، `Warehouse`، `PaymentLocation`، `PaymentType`، `PaymentAccount`، `MenuSection`، `AssetCategory`، `AssetCatalog`).

#### گروه ۴: پیگیری وضعیت پیشنهادها و ممیزی (Read-Only — ۲ ابزار)
12. `get_pending_change(proposal_id)` و `list_pending_changes(status, limit)`: مشاهدهٔ وضعیت پیشنهادها (`pending_approval`، `applied`، `rejected`، `expired`) و لینک تایید وب.
13. `list_mcp_audit_logs(limit, status)`: مشاهدهٔ تاریخچهٔ عملیات انجام‌شده توسط MCP.

*(توجه: هیچ ابزار `apply_change` در MCP وجود ندارد تا اجرای بدون تایید انسانی از نظر فنی ناممکن باشد.)*

---

## ۶. نیازمندی‌های استقرار روی پارس‌پک (Infrastructure Notes)
- فعال‌سازی HTTPS با گواهی معتبر روی دامنهٔ سرور پارس‌پک.
- به‌روزرسانی تنظیمات Nginx سرور (الگوی مستندشده در `syntel/deploy/baremetal/nginx_mcp_snippet.conf`):
  - افزودن `location ^~ /.well-known/` **قبل از** `location ~ /\. { deny all; }` و پروکسی آن به `syntel_backend`.
  - افزودن `location /mcp/` با `proxy_read_timeout 60s;`، `client_max_body_size 10M;` و عبور هدر `Authorization`.
- تنظیم متغیرهای محیطی در `.env`:
  - `MCP_ENABLED=True`
  - `MCP_OAUTH_ENABLED=True`
  - `MCP_PUBLIC_BASE_URL=https://<your-domain>` (برای ساخت دقیق لینک‌های `approval_url` و متادیتای OAuth)
  - `MCP_MAX_BATCH_ROWS=500`
  - `MCP_PENDING_TTL_SECONDS=1800` (۳۰ دقیقه مهلت بررسی انسانی در وب)

---

## ۷. تصمیمات طراح (Our Calls) و موارد سپرده‌شده به پیاده‌ساز
- **تصمیمات گرفته‌شده در این سند برای اطلاع و بررسی کارفرما:**
  1. **محدودیت `run_readonly_sql` به توکن‌های سراسری:** کلید/توکن‌های محدود به یک کافه فقط از ابزارهای ORM (با جداسازی کافهٔ تضمینی) استفاده می‌کنند؛ کوئری SQL آزاد فقط برای دسترسی سراسری مجاز است.
  2. **محدودیت نقش کاربر MCP به نقش‌های ارشد:** فقط `is_superuser`، `ceo`، `manager` و `admin` مجاز به اتصال به MCP (چه از طریق OAuth و چه از طریق کلید ایستا) هستند.
  3. **پیاده‌سازی بومی Streamable HTTP بدون ASGI:** پاسخ استاندارد `application/json` روی Gunicorn `sync` فعلی پارس‌پک برای جلوگیری از قفل ورکرها و تداخل کتابخانه‌ای.
  4. **مهلت ۳۰ دقیقه‌ای برای تایید وب (`MCP_PENDING_TTL_SECONDS=1800`):** چون تایید بیرون از چت و در مرورگر انجام می‌شود، ۳۰ دقیقه (به جای ۱۰ دقیقه) زمان راحت‌تری به مدیر می‌دهد، در حالی که `expected_state_hash` جلوی اعمال روی دادهٔ تغییریافته را می‌گیرد.
  5. **سقف ۵۰۰ ردیف در هر پیشنهاد و ۵ مگابایت برای فایل اکسل:** سازگار با تایم‌اوت Nginx/Gunicorn و ایمنی بکاپ.
- **موارد سپرده‌شده به پیاده‌ساز در مرحلهٔ پلن و کدنویسی:**
  - ساختار دقیق مایگریشن‌ها، ایندکس‌های دیتابیس و فرم‌های ادمین `mcp_bridge`.
  - JSON Schema دقیق ورودی و خروجی هر ۱۳ ابزار.
  - طراحی قالب HTML صفحهٔ تایید وب `/mcp/approvals/` و صفحهٔ رضایت OAuth (هماهنگ با تم روشن/تاریک فعلی Kuker).
  - مجموعهٔ کامل تست‌های `pytest` (پروتکل JSON-RPC، OAuth 2.1 + PKCE + DCR + Replay Detection، محافظ SQL، عدم وجود مسیر اعمال خودسرانه، Race Condition / Snapshot Hash، جداسازی کافه، اصلاح/برگشت حواله با `inventory.py`، همگام‌سازی واحد و `product_sync.py`، ایمپورت اکسل و Kill Switch).
