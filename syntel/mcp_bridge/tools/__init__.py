"""MCP tool package registration (idempotent across repeated imports / ready() calls)."""
from __future__ import annotations

from mcp_bridge.tools.catalog_crud import register_catalog_tools
from mcp_bridge.tools.discovery import register_discovery_tools
from mcp_bridge.tools.imports import register_import_tools
from mcp_bridge.tools.products import register_product_tools
from mcp_bridge.tools.sql_tools import register_sql_tools
from mcp_bridge.tools.status import register_status_tools
from mcp_bridge.tools.vouchers import register_voucher_tools


def register_all_tools() -> None:
    """Register all MCP tools into the global protocol registry (idempotent)."""
    register_discovery_tools()
    register_sql_tools()
    register_voucher_tools()
    register_product_tools()
    register_import_tools()
    register_catalog_tools()
    register_status_tools()


register_all_tools()
