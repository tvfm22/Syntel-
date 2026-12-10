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
    path('approvals/', views.approval_list_view, name='mcp_approval_list'),
    path('approvals/<uuid:proposal_id>/', views.approval_detail_view, name='mcp_approval_detail'),
    path('approvals/<uuid:proposal_id>/decide/', views.approval_decide_view, name='mcp_approval_decide'),
    path('dashboard/', views.mcp_dashboard_view, name='mcp_dashboard'),
    path('dashboard/settings/', views.mcp_dashboard_settings_view, name='mcp_dashboard_settings'),
    path('dashboard/keys/create/', views.mcp_dashboard_key_create_view, name='mcp_dashboard_key_create'),
    path('dashboard/keys/<int:key_id>/toggle/', views.mcp_dashboard_key_toggle_view, name='mcp_dashboard_key_toggle'),
    path('dashboard/oauth/<int:token_id>/revoke/', views.mcp_dashboard_oauth_revoke_view, name='mcp_dashboard_oauth_revoke'),
]
