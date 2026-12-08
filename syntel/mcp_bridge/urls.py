"""URL routing for MCP Bridge endpoints."""
from django.urls import path

from mcp_bridge import views

app_name = 'mcp_bridge'

urlpatterns = [
    path('', views.mcp_endpoint, name='mcp_endpoint'),
    path('oauth/register', views.oauth_register, name='oauth_register'),
    path('oauth/authorize', views.oauth_authorize, name='oauth_authorize'),
    path('oauth/token', views.oauth_token, name='oauth_token'),
    path('oauth/revoke', views.oauth_revoke, name='oauth_revoke'),
]
