"""OAuth 2.1 do conector MCP: clientes, códigos de autorização, tokens e o registro de uso.

Nenhum segredo é guardado em claro. Código, access token, refresh token e client_secret
ficam só como SHA-256: quem ler o banco (ou um backup) não consegue se passar pelo
Claude/ChatGPT da recrutadora.
"""

import hashlib
import secrets

from django.conf import settings
from django.db import models
from django.utils import timezone


def new_secret(prefix: str) -> str:
    """Segredo aleatório de 256 bits, com prefixo para reconhecer o tipo em log ou no grep."""
    return f"{prefix}_{secrets.token_urlsafe(32)}"


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class OAuthClient(models.Model):
    """Um conector registrado — o Claude ou o ChatGPT — via Dynamic Client Registration."""

    class AuthMethod(models.TextChoices):
        NONE = "none", "Público (PKCE)"
        POST = "client_secret_post", "Segredo no corpo"
        BASIC = "client_secret_basic", "Segredo no cabeçalho"

    client_id = models.CharField(max_length=64, unique=True)
    client_secret_hash = models.CharField(max_length=64, blank=True)
    client_name = models.CharField(max_length=200, blank=True)
    redirect_uris = models.JSONField(default=list)
    token_endpoint_auth_method = models.CharField(
        max_length=32, choices=AuthMethod.choices, default=AuthMethod.NONE
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "cliente OAuth"
        verbose_name_plural = "clientes OAuth"

    def __str__(self) -> str:
        return self.client_name or self.client_id

    @property
    def is_confidential(self) -> bool:
        return self.token_endpoint_auth_method != self.AuthMethod.NONE


class AuthorizationCode(models.Model):
    """Código de uso único entre o "Autorizar" da recrutadora e a troca por token."""

    code_hash = models.CharField(max_length=64, unique=True)
    client = models.ForeignKey(OAuthClient, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    redirect_uri = models.CharField(max_length=500)
    code_challenge = models.CharField(max_length=128)
    scope = models.CharField(max_length=200, blank=True)
    resource = models.CharField(max_length=500, blank=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)

    def is_usable(self) -> bool:
        return self.used_at is None and self.expires_at > timezone.now()


class AccessToken(models.Model):
    """Um par access + refresh. Cada refresh gira o par e mantém o `family`.

    `family` liga todos os pares que vieram da mesma autorização. Se um refresh token já
    girado for usado de novo, alguém copiou o token: a família inteira é revogada (OAuth
    2.1, seção 4.3.1) e o conector precisa ser autorizado de novo pela recrutadora.
    """

    client = models.ForeignKey(OAuthClient, on_delete=models.CASCADE, related_name="tokens")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="mcp_tokens"
    )
    family = models.CharField(max_length=64, db_index=True)
    access_hash = models.CharField(max_length=64, unique=True)
    refresh_hash = models.CharField(max_length=64, unique=True)
    scope = models.CharField(max_length=200, blank=True)
    resource = models.CharField(max_length=500, blank=True)
    access_expires_at = models.DateTimeField()
    refresh_expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    # Girado: trocado por um par novo no refresh. Continua válido até o access expirar,
    # mas o refresh dele não serve mais.
    rotated_at = models.DateTimeField(null=True, blank=True)
    # Revogado: nem o access vale mais (desconectado pela recrutadora ou reuso detectado).
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def access_valid(self) -> bool:
        return self.revoked_at is None and self.access_expires_at > timezone.now()


class ToolCall(models.Model):
    """Cada ferramenta que a LLM chamou: o rastro do que foi mudado pelo conector."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="mcp_calls"
    )
    client = models.ForeignKey(OAuthClient, on_delete=models.SET_NULL, null=True, blank=True)
    tool = models.CharField(max_length=80)
    arguments = models.JSONField(default=dict, blank=True)
    ok = models.BooleanField(default=True)
    error = models.TextField(blank=True)
    duration_ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "chamada de ferramenta"
        verbose_name_plural = "chamadas de ferramenta"

    def __str__(self) -> str:
        return f"{self.tool} ({'ok' if self.ok else 'erro'})"
