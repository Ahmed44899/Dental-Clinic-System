from django.urls import include, path
from . import views
from .transport import mcp_endpoint


oauth_patterns = [
    path('mcp/oauth/authorize/', views.ClinicAuthorizationView.as_view(), name='authorize'),
    path('mcp/oauth/token/', views.ClinicTokenView.as_view(), name='token'),
    path('mcp/oauth/revoke/', views.ClinicRevokeView.as_view(), name='revoke-token'),
    path('.well-known/oauth-authorization-server', views.ServerMetadataView.as_view(),
         name='oauth-server-metadata'),
    path('.well-known/oauth-protected-resource', views.ResourceMetadataView.as_view(),
         name='oauth-resource-metadata'),
    path('.well-known/oauth-protected-resource/mcp', views.ResourceMetadataView.as_view()),
]

urlpatterns = [
    path('mcp', mcp_endpoint, name='mcp-endpoint'),
    path('', include((oauth_patterns, 'oauth2_provider'), namespace='oauth2_provider')),
    path('mcp/oauth/login/', views.ClinicLoginView.as_view(), name='mcp-login'),
    path('mcp/oauth/status/', views.LinkStatusView.as_view(), name='mcp-link-status'),
    path('mcp/account/', views.account_context, name='mcp-account'),
]
