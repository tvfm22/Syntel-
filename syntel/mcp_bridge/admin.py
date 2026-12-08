from django.contrib import admin, messages

from .models import (
    McpApiKey,
    McpAuditLog,
    McpOAuthClient,
    McpOAuthCode,
    McpOAuthToken,
    McpPendingChange,
    McpSettings,
)


@admin.register(McpSettings)
class McpSettingsAdmin(admin.ModelAdmin):
    """مدیریت تنظیمات تک‌نمونه‌ای سرور MCP."""

    list_display = ('id', 'is_enabled', 'read_only_mode', 'updated_at')
    readonly_fields = ('updated_at',)

    def has_add_permission(self, request):
        return not McpSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(McpApiKey)
class McpApiKeyAdmin(admin.ModelAdmin):
    """مدیریت کلیدهای API برای دسترسی MCP."""

    list_display = (
        'name',
        'key_prefix',
        'user',
        'scope',
        'is_active',
        'expires_at',
        'last_used_at',
        'created_at',
    )
    list_filter = ('scope', 'is_active', 'allowed_cafes')
    list_select_related = ('user',)
    search_fields = ('name', 'key_prefix', 'user__username')
    filter_horizontal = ('allowed_cafes',)
    raw_id_fields = ('user',)
    readonly_fields = ('key_prefix', 'key_hash', 'last_used_at', 'last_ip', 'created_at')

    def save_model(self, request, obj, form, change):
        if not change:
            raw_token, key_prefix, key_hash = McpApiKey.generate_key()
            obj.key_prefix = key_prefix
            obj.key_hash = key_hash
            super().save_model(request, obj, form, change)
            messages.warning(
                request,
                f'کلید جدید ایجاد شد و فقط همین یک بار نمایش داده می‌شود: {raw_token}',
            )
            return
        super().save_model(request, obj, form, change)


@admin.register(McpOAuthClient)
class McpOAuthClientAdmin(admin.ModelAdmin):
    """مدیریت کلاینت‌های ثبت‌شده OAuth MCP."""

    list_display = ('client_name', 'client_id', 'token_endpoint_auth_method', 'is_active', 'created_at')
    list_filter = ('is_active', 'token_endpoint_auth_method')
    search_fields = ('client_id', 'client_name')
    readonly_fields = ('created_at',)


@admin.register(McpOAuthCode)
class McpOAuthCodeAdmin(admin.ModelAdmin):
    """مدیریت کدهای احراز هویت OAuth MCP."""

    list_display = ('client', 'user', 'scope', 'expires_at', 'used_at', 'created_at')
    list_filter = ('scope', 'client')
    list_select_related = ('client', 'user')
    raw_id_fields = ('client', 'user')
    readonly_fields = ('code_hash', 'created_at')


@admin.register(McpOAuthToken)
class McpOAuthTokenAdmin(admin.ModelAdmin):
    """مدیریت توکن‌های OAuth MCP."""

    list_display = (
        'client',
        'user',
        'family_id',
        'scope',
        'access_expires_at',
        'rotated_at',
        'revoked_at',
        'created_at',
    )
    list_filter = ('scope', 'client')
    list_select_related = ('client', 'user')
    raw_id_fields = ('client', 'user')
    readonly_fields = ('family_id', 'access_token_hash', 'refresh_token_hash', 'created_at')


@admin.register(McpPendingChange)
class McpPendingChangeAdmin(admin.ModelAdmin):
    """مدیریت تغییرات پیشنهادی MCP در انتظار تأیید."""

    list_display = (
        'id',
        'proposal_type',
        'cafe',
        'proposed_by',
        'status',
        'record_count',
        'expires_at',
        'created_at',
    )
    list_filter = ('status', 'proposal_type', 'cafe')
    list_select_related = ('cafe', 'proposed_by', 'approved_by', 'api_key')
    raw_id_fields = ('cafe', 'proposed_by', 'approved_by', 'api_key')
    search_fields = ('id', 'proposal_type', 'human_summary', 'proposed_by__username')
    readonly_fields = ('id', 'created_at', 'resolved_at')
    date_hierarchy = 'created_at'


@admin.register(McpAuditLog)
class McpAuditLogAdmin(admin.ModelAdmin):
    """مشاهده فقط‌خواندنی گزارش‌های حسابرسی MCP."""

    list_display = ('created_at', 'tool_name', 'status', 'acting_user', 'cafe', 'duration_ms', 'ip_address')
    list_filter = ('status', 'tool_name', 'cafe', 'created_at')
    list_select_related = ('acting_user', 'approved_by', 'api_key', 'cafe', 'pending_change')
    search_fields = ('tool_name', 'acting_user__username', 'error_message')
    date_hierarchy = 'created_at'
    readonly_fields = (
        'created_at',
        'acting_user',
        'approved_by',
        'api_key',
        'cafe',
        'pending_change',
        'tool_name',
        'arguments_redacted',
        'diff_json',
        'backup_path',
        'status',
        'duration_ms',
        'ip_address',
        'error_message',
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
