"""Servidor de autorização OAuth 2.1 do conector MCP, no próprio TalentRank.

O que o Claude e o ChatGPT precisam para virar "conector personalizado", e nada além:

- metadados do recurso protegido (RFC 9728) e do servidor de autorização (RFC 8414);
- registro dinâmico de cliente (RFC 7591) — os dois se registram sozinhos;
- código de autorização com PKCE S256 obrigatório, `resource` (RFC 8707) e `iss` na volta
  (RFC 9207, que faz o ChatGPT usar o callback fixo);
- refresh token com rotação e revogação da família inteira em caso de reuso.

A recrutadora entra com o login normal do site e vê uma tela de consentimento dizendo
**qual** aplicativo está pedindo acesso e para onde o código vai voltar. Só endereços de
volta conhecidos (Claude, ChatGPT e loopback) são aceitos no registro: um registro aberto
com qualquer `redirect_uri` seria um atalho para phishing com a cara do site.
"""

import base64
import hashlib
import hmac
import json
import secrets
from datetime import timedelta
from functools import wraps
from urllib.parse import unquote, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.core.cache import cache
from django.db import transaction
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from core.plans import has_plan_or_more

from .models import AccessToken, AuthorizationCode, OAuthClient, digest, new_secret

SCOPE = "talentrank"

# ---------------------------------------------------------------------------
# Endereços
# ---------------------------------------------------------------------------


def base_url(request) -> str:
    """Origem pública do site. `MCP_PUBLIC_URL` fixa; sem ela, vem do próprio pedido."""
    fixa = getattr(settings, "MCP_PUBLIC_URL", "")
    if fixa:
        return fixa.rstrip("/")
    return f"{request.scheme}://{request.get_host()}"


def mcp_resource_url(request) -> str:
    return base_url(request) + "/mcp"


def _canonical(url: str) -> str:
    """Esquema e host em minúsculas, sem barra final: a comparação do RFC 8707."""
    partes = urlsplit(url.strip())
    caminho = partes.path.rstrip("/")
    return urlunsplit((partes.scheme.lower(), partes.netloc.lower(), caminho, partes.query, ""))


def resource_ok(resource: str, request) -> bool:
    """`resource` vazio (cliente antigo) ou apontando para este servidor MCP."""
    if not resource:
        return True
    aceitos = {_canonical(mcp_resource_url(request)), _canonical(base_url(request))}
    return _canonical(resource) in aceitos


def redirect_uri_allowed(uri: str) -> bool:
    """Só os callbacks do Claude e do ChatGPT, e loopback para clientes de desktop."""
    try:
        partes = urlsplit(uri)
    except ValueError:
        return False
    if partes.fragment or not partes.scheme or not partes.netloc:
        return False
    if partes.scheme == "http":
        return getattr(settings, "MCP_ALLOW_LOOPBACK_REDIRECT", True) and partes.hostname in (
            "localhost",
            "127.0.0.1",
            "::1",
        )
    if partes.scheme != "https":
        return False
    for permitido in settings.MCP_ALLOWED_REDIRECT_URIS:
        if uri == permitido or (permitido.endswith("/") and uri.startswith(permitido)):
            return True
    return False


def is_loopback(uri: str) -> bool:
    return urlsplit(uri).scheme == "http"


# ---------------------------------------------------------------------------
# Utilidades HTTP
# ---------------------------------------------------------------------------


def cors(view):
    """CORS aberto e sem cookie: os clientes de navegador (inspetor MCP) leem os metadados.

    Não abre nada que não estivesse aberto: nenhuma destas rotas usa a sessão do site, e
    sem cookie um site de terceiro não consegue agir em nome da recrutadora.
    """

    @wraps(view)
    def _wrapped(request, *args, **kwargs):
        if request.method == "OPTIONS":
            response = HttpResponse(status=204)
        else:
            response = view(request, *args, **kwargs)
        response["Access-Control-Allow-Origin"] = "*"
        response["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response["Access-Control-Allow-Headers"] = (
            "Authorization, Content-Type, Mcp-Protocol-Version, Mcp-Session-Id"
        )
        response["Access-Control-Expose-Headers"] = "WWW-Authenticate, Mcp-Session-Id"
        return response

    return _wrapped


def _no_store(response):
    response["Cache-Control"] = "no-store"
    response["Pragma"] = "no-cache"
    return response


def _oauth_error(error: str, description: str, status: int = 400):
    return _no_store(
        JsonResponse({"error": error, "error_description": description}, status=status)
    )


def _client_ip(request) -> str:
    # O Caddy põe o IP real em X-Real-IP e o nginx interno repassa. Sem ele, REMOTE_ADDR
    # seria sempre o do nginx e o limite valeria para o mundo todo junto.
    return request.META.get("HTTP_X_REAL_IP") or request.META.get("REMOTE_ADDR", "")


# ---------------------------------------------------------------------------
# Descoberta
# ---------------------------------------------------------------------------


@cors
def protected_resource_metadata(request):
    """RFC 9728: onde está o servidor de autorização deste MCP."""
    return JsonResponse(
        {
            "resource": mcp_resource_url(request),
            "authorization_servers": [base_url(request)],
            "scopes_supported": [SCOPE],
            "bearer_methods_supported": ["header"],
            "resource_name": "TalentRank",
        }
    )


@cors
def authorization_server_metadata(request):
    """RFC 8414."""
    base = base_url(request)
    return JsonResponse(
        {
            "issuer": base,
            "authorization_endpoint": base + "/oauth/authorize",
            "token_endpoint": base + "/oauth/token",
            "registration_endpoint": base + "/oauth/register",
            "scopes_supported": [SCOPE],
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": [m.value for m in OAuthClient.AuthMethod],
            "authorization_response_iss_parameter_supported": True,
        }
    )


# ---------------------------------------------------------------------------
# Registro dinâmico (RFC 7591)
# ---------------------------------------------------------------------------


@csrf_exempt
@cors
def register(request):
    if request.method != "POST":
        return _oauth_error("invalid_request", "Use POST.", status=405)

    chave = f"mcp:register:{_client_ip(request)}"
    tentativas = cache.get(chave, 0)
    if tentativas >= settings.MCP_REGISTRATIONS_PER_HOUR:
        return _oauth_error("invalid_request", "Muitos registros. Tente mais tarde.", 429)
    cache.set(chave, tentativas + 1, 60 * 60)

    try:
        dados = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return _oauth_error("invalid_client_metadata", "Corpo não é JSON.")
    if not isinstance(dados, dict):
        return _oauth_error("invalid_client_metadata", "Corpo não é um objeto JSON.")

    uris = dados.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > 10:
        return _oauth_error("invalid_redirect_uri", "redirect_uris é obrigatório (1 a 10).")
    for uri in uris:
        if not isinstance(uri, str) or len(uri) > 500 or not redirect_uri_allowed(uri):
            return _oauth_error(
                "invalid_redirect_uri",
                f"Endereço de retorno não permitido: {str(uri)[:200]}",
            )

    metodo = dados.get("token_endpoint_auth_method") or OAuthClient.AuthMethod.NONE
    if metodo not in OAuthClient.AuthMethod.values:
        return _oauth_error(
            "invalid_client_metadata", f"token_endpoint_auth_method não suportado: {metodo}"
        )
    tipos = dados.get("grant_types") or ["authorization_code"]
    if not isinstance(tipos, list) or not set(tipos) <= {"authorization_code", "refresh_token"}:
        return _oauth_error("invalid_client_metadata", "grant_types não suportado.")
    respostas = dados.get("response_types") or ["code"]
    if respostas != ["code"]:
        return _oauth_error("invalid_client_metadata", "Só response_types=['code'].")

    nome = str(dados.get("client_name") or "")[:200]
    client = OAuthClient(
        client_id=secrets.token_urlsafe(24),
        client_name=nome,
        redirect_uris=uris,
        token_endpoint_auth_method=metodo,
    )
    segredo = None
    if client.is_confidential:
        segredo = new_secret("trcs")
        client.client_secret_hash = digest(segredo)
    client.save()

    corpo = {
        "client_id": client.client_id,
        "client_id_issued_at": int(client.created_at.timestamp()),
        "client_name": nome,
        "redirect_uris": uris,
        "token_endpoint_auth_method": metodo,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": SCOPE,
    }
    if segredo:
        corpo["client_secret"] = segredo
        corpo["client_secret_expires_at"] = 0
    return _no_store(JsonResponse(corpo, status=201))


# ---------------------------------------------------------------------------
# Autorização
# ---------------------------------------------------------------------------

_PARAMS = (
    "response_type",
    "client_id",
    "redirect_uri",
    "state",
    "scope",
    "code_challenge",
    "code_challenge_method",
    "resource",
)


def _redirect_with(uri: str, params: dict) -> HttpResponseRedirect:
    partes = urlsplit(uri)
    extra = urlencode({k: v for k, v in params.items() if v})
    query = f"{partes.query}&{extra}" if partes.query else extra
    return HttpResponseRedirect(urlunsplit(partes._replace(query=query)))


def _error_page(request, message: str, status: int = 400):
    return render(request, "mcp_server/authorize_error.html", {"message": message}, status=status)


def authorize(request):
    """Tela de consentimento. GET mostra, POST decide (com CSRF da sessão do site)."""
    fonte = request.POST if request.method == "POST" else request.GET
    p = {nome: (fonte.get(nome) or "").strip() for nome in _PARAMS}

    # Enquanto cliente e redirect_uri não estiverem validados, erro é página, nunca
    # redirect: mandar a recrutadora para um endereço não conferido é o open redirect.
    client = OAuthClient.objects.filter(client_id=p["client_id"]).first()
    if client is None:
        return _error_page(
            request, "Aplicativo desconhecido. Remova e adicione o conector de novo."
        )
    if not p["redirect_uri"] and len(client.redirect_uris) == 1:
        p["redirect_uri"] = client.redirect_uris[0]
    if p["redirect_uri"] not in client.redirect_uris:
        return _error_page(request, "Endereço de retorno não confere com o registrado.")

    iss = base_url(request)

    def erro(codigo: str, descricao: str):
        return _redirect_with(
            p["redirect_uri"],
            {"error": codigo, "error_description": descricao, "state": p["state"], "iss": iss},
        )

    if p["response_type"] != "code":
        return erro("unsupported_response_type", "Só response_type=code.")
    if not p["code_challenge"] or p["code_challenge_method"] != "S256":
        return erro("invalid_request", "PKCE com S256 é obrigatório.")
    if not resource_ok(p["resource"], request):
        return erro("invalid_target", "Este servidor só emite token para o próprio MCP.")

    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    if not has_plan_or_more(request.user, "BASIC"):
        return _error_page(
            request,
            "Seu plano não inclui vagas e banco de talentos, então o conector não teria o que "
            "acessar. Fale com o suporte para ativar o plano.",
            status=403,
        )

    if request.method != "POST":
        return render(
            request,
            "mcp_server/authorize.html",
            {
                "client": client,
                "params": p,
                "redirect_host": urlsplit(p["redirect_uri"]).netloc,
                "loopback": is_loopback(p["redirect_uri"]),
            },
        )

    if request.POST.get("decision") != "allow":
        return erro("access_denied", "A recrutadora recusou o acesso.")

    codigo = new_secret("trac")
    AuthorizationCode.objects.create(
        code_hash=digest(codigo),
        client=client,
        user=request.user,
        redirect_uri=p["redirect_uri"],
        code_challenge=p["code_challenge"],
        scope=SCOPE,
        resource=p["resource"],
        expires_at=timezone.now() + timedelta(seconds=settings.MCP_CODE_TTL_SECONDS),
    )
    return _redirect_with(p["redirect_uri"], {"code": codigo, "state": p["state"], "iss": iss})


# ---------------------------------------------------------------------------
# Token
# ---------------------------------------------------------------------------


def _authenticate_client(request) -> OAuthClient | None:
    client_id = request.POST.get("client_id", "")
    segredo = request.POST.get("client_secret", "")
    cabecalho = request.META.get("HTTP_AUTHORIZATION", "")
    if cabecalho.lower().startswith("basic "):
        try:
            par = base64.b64decode(cabecalho[6:].strip()).decode()
            client_id, _, segredo = par.partition(":")
            client_id, segredo = unquote(client_id), unquote(segredo)
        except (ValueError, UnicodeDecodeError):
            return None
    client = OAuthClient.objects.filter(client_id=client_id).first() if client_id else None
    if client is None:
        return None
    if client.is_confidential:
        if not segredo or not hmac.compare_digest(digest(segredo), client.client_secret_hash):
            return None
    return client


def _pkce_ok(verifier: str, challenge: str) -> bool:
    if not 43 <= len(verifier) <= 128:
        return False
    calculado = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    return hmac.compare_digest(calculado, challenge)


def _issue(client, user, *, scope: str, resource: str, family: str | None = None):
    access = new_secret("trat")
    refresh = new_secret("trrt")
    agora = timezone.now()
    AccessToken.objects.create(
        client=client,
        user=user,
        family=family or secrets.token_hex(16),
        access_hash=digest(access),
        refresh_hash=digest(refresh),
        scope=scope,
        resource=resource,
        access_expires_at=agora + timedelta(seconds=settings.MCP_ACCESS_TOKEN_TTL_SECONDS),
        refresh_expires_at=agora + timedelta(seconds=settings.MCP_REFRESH_TOKEN_TTL_SECONDS),
    )
    return _no_store(
        JsonResponse(
            {
                "access_token": access,
                "token_type": "Bearer",
                "expires_in": settings.MCP_ACCESS_TOKEN_TTL_SECONDS,
                "refresh_token": refresh,
                "scope": scope,
            }
        )
    )


@csrf_exempt
@cors
def token(request):
    if request.method != "POST":
        return _oauth_error("invalid_request", "Use POST.", status=405)

    client = _authenticate_client(request)
    if client is None:
        return _oauth_error("invalid_client", "Cliente não reconhecido.", status=401)

    tipo = request.POST.get("grant_type", "")
    if tipo == "authorization_code":
        return _grant_code(request, client)
    if tipo == "refresh_token":
        return _grant_refresh(request, client)
    return _oauth_error("unsupported_grant_type", f"grant_type não suportado: {tipo}")


def _grant_code(request, client):
    codigo = AuthorizationCode.objects.filter(
        code_hash=digest(request.POST.get("code", "")), client=client
    ).first()
    if codigo is None or not codigo.is_usable():
        return _oauth_error("invalid_grant", "Código inválido, expirado ou já usado.")
    redirect_uri = request.POST.get("redirect_uri", "")
    if redirect_uri and redirect_uri != codigo.redirect_uri:
        return _oauth_error("invalid_grant", "redirect_uri diferente do da autorização.")
    if not _pkce_ok(request.POST.get("code_verifier", ""), codigo.code_challenge):
        return _oauth_error("invalid_grant", "code_verifier não confere (PKCE).")
    resource = request.POST.get("resource", "") or codigo.resource
    if not resource_ok(resource, request):
        return _oauth_error("invalid_target", "Este servidor só emite token para o próprio MCP.")
    if not codigo.user.is_active:
        return _oauth_error("invalid_grant", "Usuário desativado.")

    # Marca o uso antes de emitir, num UPDATE condicional: dois pedidos simultâneos com o
    # mesmo código não levam dois tokens.
    usados = AuthorizationCode.objects.filter(pk=codigo.pk, used_at__isnull=True).update(
        used_at=timezone.now()
    )
    if usados != 1:
        return _oauth_error("invalid_grant", "Código já usado.")
    return _issue(client, codigo.user, scope=codigo.scope, resource=resource)


def _grant_refresh(request, client):
    atual = (
        AccessToken.objects.select_related("user")
        .filter(refresh_hash=digest(request.POST.get("refresh_token", "")), client=client)
        .first()
    )
    if atual is None or atual.revoked_at is not None:
        return _oauth_error("invalid_grant", "Refresh token inválido.")
    agora = timezone.now()
    if atual.rotated_at is not None:
        # Dois refresh quase juntos do próprio cliente (rede instável) não são roubo; fora
        # dessa janela, o token girado voltou a ser usado — a família toda cai.
        if agora - atual.rotated_at > timedelta(seconds=settings.MCP_REFRESH_REUSE_GRACE_SECONDS):
            AccessToken.objects.filter(family=atual.family, revoked_at__isnull=True).update(
                revoked_at=agora
            )
        return _oauth_error("invalid_grant", "Refresh token já usado.")
    if atual.refresh_expires_at <= agora:
        return _oauth_error("invalid_grant", "Refresh token expirado. Conecte de novo.")
    if not atual.user.is_active:
        return _oauth_error("invalid_grant", "Usuário desativado.")
    resource = request.POST.get("resource", "") or atual.resource
    if not resource_ok(resource, request):
        return _oauth_error("invalid_target", "Este servidor só emite token para o próprio MCP.")

    with transaction.atomic():
        girados = AccessToken.objects.filter(
            pk=atual.pk, rotated_at__isnull=True, revoked_at__isnull=True
        ).update(rotated_at=agora)
        if girados != 1:
            return _oauth_error("invalid_grant", "Refresh token já usado.")
        return _issue(client, atual.user, scope=atual.scope, resource=resource, family=atual.family)


# ---------------------------------------------------------------------------
# Bearer no /mcp
# ---------------------------------------------------------------------------


def bearer_token(request) -> tuple[AccessToken | None, str]:
    """O token do cabeçalho, já conferido. Devolve `(token, motivo_da_recusa)`.

    O motivo vai no `WWW-Authenticate`, que é latin-1 no HTTP: fica sem acento.
    """
    cabecalho = request.META.get("HTTP_AUTHORIZATION", "")
    if not cabecalho.lower().startswith("bearer "):
        return None, ""
    valor = cabecalho[7:].strip()
    tok = (
        AccessToken.objects.select_related("user", "client")
        .filter(access_hash=digest(valor))
        .first()
    )
    if tok is None or not tok.access_valid():
        return None, "Token invalido ou expirado."
    if not tok.user.is_active:
        return None, "Usuario desativado."
    if not resource_ok(tok.resource, request):
        return None, "Token emitido para outro recurso."
    agora = timezone.now()
    if tok.last_used_at is None or agora - tok.last_used_at > timedelta(minutes=5):
        AccessToken.objects.filter(pk=tok.pk).update(last_used_at=agora)
    return tok, ""


def unauthorized(request, motivo: str = ""):
    metadados = base_url(request) + "/.well-known/oauth-protected-resource/mcp"
    partes = [f'resource_metadata="{metadados}"', f'scope="{SCOPE}"']
    if motivo:
        partes.insert(0, 'error="invalid_token"')
        partes.append(f'error_description="{motivo}"')
    response = JsonResponse(
        {"error": "unauthorized", "message": motivo or "Faça login."}, status=401
    )
    response["WWW-Authenticate"] = "Bearer " + ", ".join(partes)
    return response
