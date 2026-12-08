import hashlib
import secrets
import uuid

from django.db import models


class McpSettings(models.Model):
    """تنظیمات کلی سرور MCP (تک‌نمونه‌ای با شناسه ۱)."""

    is_enabled = models.BooleanField(default=True, verbose_name='فعال')
    read_only_mode = models.BooleanField(default=False, verbose_name='حالت فقط خواندنی')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='تاریخ بروزرسانی')

    class Meta:
        verbose_name = 'تنظیمات MCP'
        verbose_name_plural = 'تنظیمات MCP'

    def __str__(self):
        state = 'فعال' if self.is_enabled else 'غیرفعال'
        mode = 'فقط خواندنی' if self.read_only_mode else 'خواندن و نوشتن'
        return f'تنظیمات MCP ({state} - {mode})'

    def save(self, *args, **kwargs):
        # تضمین وجود تنها یک رکورد تنظیمات با کلید اصلی ۱
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls) -> 'McpSettings':
        """برگرداندن یا ایجاد رکورد یکتای تنظیمات MCP (pk=1)."""
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class McpApiKey(models.Model):
    """کلید دسترسی API برای اتصال کلاینت‌های MCP به سامانه."""

    SCOPE_CHOICES = [
        ('read_only', 'فقط خواندنی'),
        ('read_write', 'خواندن و نوشتن'),
    ]

    name = models.CharField(max_length=150, verbose_name='نام کلید')
    key_prefix = models.CharField(max_length=24, db_index=True, verbose_name='پیشوند کلید')
    key_hash = models.CharField(max_length=64, unique=True, verbose_name='هش کلید')
    user = models.ForeignKey(
        'purchases.User',
        on_delete=models.CASCADE,
        related_name='mcp_api_keys',
        verbose_name='کاربر',
    )
    allowed_cafes = models.ManyToManyField(
        'purchases.Cafe',
        blank=True,
        related_name='mcp_api_keys',
        verbose_name='کافه‌های مجاز',
    )
    scope = models.CharField(
        max_length=20,
        choices=SCOPE_CHOICES,
        default='read_only',
        verbose_name='سطح دسترسی',
    )
    is_active = models.BooleanField(default=True, db_index=True, verbose_name='فعال')
    expires_at = models.DateTimeField(null=True, blank=True, verbose_name='تاریخ انقضا')
    last_used_at = models.DateTimeField(null=True, blank=True, verbose_name='آخرین استفاده')
    last_ip = models.GenericIPAddressField(null=True, blank=True, verbose_name='آخرین آی‌پی')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='تاریخ ایجاد')

    class Meta:
        verbose_name = 'کلید API MCP'
        verbose_name_plural = 'کلیدهای API MCP'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.name} ({self.key_prefix}...)'

    @classmethod
    def generate_key(cls) -> tuple[str, str, str]:
        """تولید توکن خام جدید به همراه پیشوند و هش SHA-256."""
        raw_token = 'syntel_mcp_' + secrets.token_urlsafe(32)
        key_prefix = raw_token[:16]
        key_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        return raw_token, key_prefix, key_hash


class McpOAuthClient(models.Model):
    """کلاینت ثبت‌شده OAuth 2.1 برای اتصال به سرور MCP."""

    client_id = models.CharField(max_length=64, unique=True, verbose_name='شناسه کلاینت')
    client_name = models.CharField(max_length=200, verbose_name='نام کلاینت')
    redirect_uris = models.JSONField(default=list, verbose_name='آدرس‌های بازگشت')
    grant_types = models.JSONField(default=list, verbose_name='انواع مجوز')
    token_endpoint_auth_method = models.CharField(
        max_length=32,
        default='none',
        verbose_name='روش احراز هویت نقطه توکن',
    )
    is_active = models.BooleanField(default=True, verbose_name='فعال')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='تاریخ ایجاد')

    class Meta:
        verbose_name = 'کلاینت OAuth MCP'
        verbose_name_plural = 'کلاینت‌های OAuth MCP'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.client_name} ({self.client_id})'


class McpOAuthCode(models.Model):
    """کد موقت احراز هویت OAuth با پشتیبانی از PKCE."""

    code_hash = models.CharField(max_length=64, unique=True, verbose_name='هش کد')
    client = models.ForeignKey(
        McpOAuthClient,
        on_delete=models.CASCADE,
        related_name='auth_codes',
        verbose_name='کلاینت',
    )
    user = models.ForeignKey(
        'purchases.User',
        on_delete=models.CASCADE,
        related_name='mcp_oauth_codes',
        verbose_name='کاربر',
    )
    redirect_uri = models.URLField(max_length=500, verbose_name='آدرس بازگشت')
    scope = models.CharField(max_length=32, verbose_name='سطح دسترسی')
    allowed_cafe_ids = models.JSONField(default=list, verbose_name='شناسه‌های کافه مجاز')
    code_challenge = models.CharField(max_length=128, verbose_name='چالش کد PKCE')
    code_challenge_method = models.CharField(
        max_length=10,
        default='S256',
        verbose_name='روش چالش کد',
    )
    expires_at = models.DateTimeField(verbose_name='تاریخ انقضا')
    used_at = models.DateTimeField(null=True, blank=True, verbose_name='زمان استفاده')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='تاریخ ایجاد')

    class Meta:
        verbose_name = 'کد احراز هویت OAuth MCP'
        verbose_name_plural = 'کدهای احراز هویت OAuth MCP'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.client.client_id} - {self.user.username}'


class McpOAuthToken(models.Model):
    """توکن دسترسی و تازه‌سازی OAuth به همراه ردیابی خانواده چرخش."""

    family_id = models.UUIDField(default=uuid.uuid4, db_index=True, verbose_name='شناسه خانواده توکن')
    access_token_hash = models.CharField(max_length=64, unique=True, verbose_name='هش توکن دسترسی')
    refresh_token_hash = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        verbose_name='هش توکن تازه‌سازی',
    )
    client = models.ForeignKey(
        McpOAuthClient,
        on_delete=models.CASCADE,
        related_name='tokens',
        verbose_name='کلاینت',
    )
    user = models.ForeignKey(
        'purchases.User',
        on_delete=models.CASCADE,
        related_name='mcp_oauth_tokens',
        verbose_name='کاربر',
    )
    scope = models.CharField(max_length=32, verbose_name='سطح دسترسی')
    allowed_cafe_ids = models.JSONField(default=list, verbose_name='شناسه‌های کافه مجاز')
    access_expires_at = models.DateTimeField(verbose_name='انقضای توکن دسترسی')
    refresh_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='انقضای توکن تازه‌سازی',
    )
    rotated_at = models.DateTimeField(null=True, blank=True, verbose_name='زمان چرخش')
    revoked_at = models.DateTimeField(null=True, blank=True, verbose_name='زمان لغو')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='تاریخ ایجاد')

    class Meta:
        verbose_name = 'توکن OAuth MCP'
        verbose_name_plural = 'توکن‌های OAuth MCP'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.client.client_id} - {self.user.username}'


class McpPendingChange(models.Model):
    """پیشنهاد تغییر پیشنهادی از طریق MCP در انتظار تأیید انسان."""

    STATUS_CHOICES = [
        ('pending_approval', 'در انتظار تأیید'),
        ('applied', 'اعمال‌شده'),
        ('rejected', 'ردشده'),
        ('expired', 'منقضی‌شده'),
        ('failed', 'ناموفق'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, verbose_name='شناسه')
    proposal_type = models.CharField(max_length=64, db_index=True, verbose_name='نوع پیشنهاد')
    cafe = models.ForeignKey(
        'purchases.Cafe',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='mcp_pending_changes',
        verbose_name='کافه',
    )
    proposed_by = models.ForeignKey(
        'purchases.User',
        on_delete=models.CASCADE,
        related_name='mcp_proposed_changes',
        verbose_name='پیشنهاددهنده',
    )
    approved_by = models.ForeignKey(
        'purchases.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='mcp_approved_changes',
        verbose_name='تأییدکننده',
    )
    api_key = models.ForeignKey(
        McpApiKey,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pending_changes',
        verbose_name='کلید API',
    )
    status = models.CharField(
        max_length=24,
        choices=STATUS_CHOICES,
        default='pending_approval',
        db_index=True,
        verbose_name='وضعیت',
    )
    reason = models.TextField(blank=True, verbose_name='دلیل')
    human_summary = models.TextField(verbose_name='خلاصه خوانا')
    payload_json = models.JSONField(default=dict, verbose_name='داده پیشنهادی')
    diff_json = models.JSONField(default=list, verbose_name='تغییرات')
    warnings_json = models.JSONField(default=list, verbose_name='هشدارها')
    record_count = models.PositiveIntegerField(default=0, verbose_name='تعداد رکورد')
    expected_state_hash = models.CharField(max_length=64, verbose_name='هش وضعیت مورد انتظار')
    expires_at = models.DateTimeField(db_index=True, verbose_name='تاریخ انقضا')
    resolved_at = models.DateTimeField(null=True, blank=True, verbose_name='زمان تعیین تکلیف')
    rejection_reason = models.TextField(blank=True, verbose_name='دلیل رد')
    execution_result_json = models.JSONField(default=dict, verbose_name='نتیجه اجرا')
    backup_path = models.CharField(max_length=500, blank=True, verbose_name='مسیر پشتیبان')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='تاریخ ایجاد')

    class Meta:
        verbose_name = 'تغییر در انتظار تأیید MCP'
        verbose_name_plural = 'تغییرات در انتظار تأیید MCP'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status', 'expires_at']),
            models.Index(fields=['cafe', 'status']),
        ]

    def __str__(self):
        return f'{self.proposal_type} ({self.get_status_display()})'


class McpAuditLog(models.Model):
    """گزارش حسابرسی فراخوانی‌های ابزارها و تغییرات MCP (فقط افزودنی)."""

    STATUS_CHOICES = [
        ('ok', 'موفق'),
        ('error', 'خطا'),
        ('denied', 'رد دسترسی'),
        ('applied', 'اعمال‌شده'),
        ('rejected', 'ردشده'),
    ]

    created_at = models.DateTimeField(auto_now_add=True, db_index=True, verbose_name='تاریخ ایجاد')
    acting_user = models.ForeignKey(
        'purchases.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='mcp_audit_logs',
        verbose_name='کاربر عامل',
    )
    approved_by = models.ForeignKey(
        'purchases.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='mcp_approved_audit_logs',
        verbose_name='تأییدکننده',
    )
    api_key = models.ForeignKey(
        McpApiKey,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='audit_logs',
        verbose_name='کلید API',
    )
    cafe = models.ForeignKey(
        'purchases.Cafe',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='mcp_audit_logs',
        verbose_name='کافه',
    )
    pending_change = models.ForeignKey(
        McpPendingChange,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='audit_logs',
        verbose_name='تغییر در انتظار',
    )
    tool_name = models.CharField(max_length=100, db_index=True, verbose_name='نام ابزار')
    arguments_redacted = models.JSONField(default=dict, verbose_name='آرگومان‌های پالایش‌شده')
    diff_json = models.JSONField(default=list, verbose_name='تغییرات')
    backup_path = models.CharField(max_length=500, blank=True, verbose_name='مسیر پشتیبان')
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        db_index=True,
        verbose_name='وضعیت',
    )
    duration_ms = models.PositiveIntegerField(default=0, verbose_name='مدت زمان (میلی‌ثانیه)')
    ip_address = models.GenericIPAddressField(null=True, blank=True, verbose_name='آدرس آی‌پی')
    error_message = models.TextField(blank=True, verbose_name='پیام خطا')

    class Meta:
        verbose_name = 'گزارش حسابرسی MCP'
        verbose_name_plural = 'گزارش‌های حسابرسی MCP'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tool_name', 'created_at']),
            models.Index(fields=['cafe', 'created_at']),
        ]

    def __str__(self):
        return f'{self.tool_name} - {self.status}'
