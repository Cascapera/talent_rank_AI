from django.urls import path

from . import oauth, pages, views

urlpatterns = [
    path(".well-known/oauth-protected-resource", oauth.protected_resource_metadata),
    path(".well-known/oauth-protected-resource/mcp", oauth.protected_resource_metadata),
    path(".well-known/oauth-authorization-server", oauth.authorization_server_metadata),
    path("oauth/register", oauth.register, name="oauth_register"),
    path("oauth/authorize", oauth.authorize, name="oauth_authorize"),
    path("oauth/token", oauth.token, name="oauth_token"),
    path("mcp", views.mcp, name="mcp"),
    path("conectar-ia/", pages.connections, name="mcp_connections"),
]
