"""
Django settings for syntel project - PRODUCTION CONFIGURATION.

Inherits unified environment-driven defaults from `syntel.settings` so there
is zero configuration drift between environments.
"""
import os

from .settings import *  # noqa: F401,F403

# Enable MCP Bridge & OAuth 2.1 by default in production (still overridable via env vars).
MCP_ENABLED = os.environ.get('MCP_ENABLED', 'True').strip().lower() in ('true', '1', 'yes')
MCP_OAUTH_ENABLED = os.environ.get('MCP_OAUTH_ENABLED', 'True').strip().lower() in ('true', '1', 'yes')
MCP_PUBLIC_BASE_URL = os.environ.get(
    'MCP_PUBLIC_BASE_URL',
    'https://syntel.apps.teh11.abrhapaas.com',
).strip()
