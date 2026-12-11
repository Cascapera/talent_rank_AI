from django.contrib import admin

from .models import AccessToken, OAuthClient, ToolCall


@admin.register(OAuthClient)
class OAuthClientAdmin(admin.ModelAdmin):
    list_display = ("client_name", "client_id", "token_endpoint_auth_method", "created_at")
    readonly_fields = ("client_id", "client_secret_hash", "created_at")


@admin.register(AccessToken)
class AccessTokenAdmin(admin.ModelAdmin):
    list_display = ("user", "client", "created_at", "last_used_at", "rotated_at", "revoked_at")
    list_filter = ("client",)
    readonly_fields = [f.name for f in AccessToken._meta.fields]


@admin.register(ToolCall)
class ToolCallAdmin(admin.ModelAdmin):
    list_display = ("created_at", "user", "client", "tool", "ok", "duration_ms")
    list_filter = ("tool", "ok", "client")
    readonly_fields = [f.name for f in ToolCall._meta.fields]
    date_hierarchy = "created_at"

    def has_add_permission(self, request):
        return False
