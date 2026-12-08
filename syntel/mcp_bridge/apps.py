from django.apps import AppConfig


class McpBridgeConfig(AppConfig):
    """پیکربندی اپلیکیشن پل ارتباطی MCP."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'mcp_bridge'
    verbose_name = 'پل ارتباطی MCP'
