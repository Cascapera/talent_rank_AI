"""OAuth do conector: do registro dinâmico ao refresh, como o Claude e o ChatGPT fazem."""

import base64
import hashlib
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from django.utils import timezone

from mcp_server.models import AccessToken, AuthorizationCode, OAuthClient

CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
RESOURCE = "http://testserver/mcp"
VERIFIER = "v" * 64


def _challenge(verifier: str = VERIFIER) -> str:
    return (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )


def _register(client, **extra):
    corpo = {"redirect_uris": [CLAUDE_CALLBACK], "client_name": "Claude", **extra}
    return client.post("/oauth/register", json.dumps(corpo), content_type="application/json")


def _authorize_params(client_id, **extra):
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CLAUDE_CALLBACK,
        "state": "xyz",
        "code_challenge": _challenge(),
        "code_challenge_method": "S256",
        "resource": RESOURCE,
        **extra,
    }


def _get_code(client, client_id) -> str:
    resp = client.post("/oauth/authorize", {**_authorize_params(client_id), "decision": "allow"})
    assert resp.status_code == 302
    query = parse_qs(urlsplit(resp["Location"]).query)
    assert query["state"] == ["xyz"]
    assert query["iss"] == ["http://testserver"]
    return query["code"][0]


def _exchange(client, client_id, code, verifier=VERIFIER):
    return client.post(
        "/oauth/token",
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CLAUDE_CALLBACK,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": RESOURCE,
        },
    )


@pytest.fixture
def registered(client, db):
    return _register(client).json()["client_id"]


@pytest.fixture
def tokens(client_logged, registered):
    code = _get_code(client_logged, registered)
    resp = _exchange(client_logged, registered, code)
    assert resp.status_code == 200, resp.content
    return registered, resp.json()


# --- descoberta ---------------------------------------------------------------


def test_metadados_do_recurso_apontam_para_o_servidor_de_autorizacao(client, db):
    for caminho in (
        "/.well-known/oauth-protected-resource/mcp",
        "/.well-known/oauth-protected-resource",
    ):
        dados = client.get(caminho).json()
        assert dados["resource"] == RESOURCE
        assert dados["authorization_servers"] == ["http://testserver"]


def test_metadados_do_servidor_exigem_pkce_s256_e_anunciam_iss(client, db):
    dados = client.get("/.well-known/oauth-authorization-server").json()
    assert dados["issuer"] == "http://testserver"
    assert dados["code_challenge_methods_supported"] == ["S256"]
    assert dados["registration_endpoint"] == "http://testserver/oauth/register"
    assert dados["authorization_response_iss_parameter_supported"] is True


def test_mcp_sem_token_responde_401_com_resource_metadata(client, db):
    resp = client.post("/mcp", "{}", content_type="application/json")
    assert resp.status_code == 401
    assert (
        'resource_metadata="http://testserver/.well-known/oauth-protected-resource/mcp"'
        in (resp["WWW-Authenticate"])
    )


def test_public_url_fixa_vence_o_host_do_pedido(client, db, settings):
    settings.MCP_PUBLIC_URL = "https://talentrankai.com/"
    dados = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert dados["resource"] == "https://talentrankai.com/mcp"


# --- registro -----------------------------------------------------------------


def test_registro_publico_nao_devolve_segredo(client, db):
    resp = _register(client)
    assert resp.status_code == 201
    dados = resp.json()
    assert "client_secret" not in dados
    assert OAuthClient.objects.get(client_id=dados["client_id"]).client_name == "Claude"


def test_registro_confidencial_guarda_so_o_hash_do_segredo(client, db):
    dados = _register(client, token_endpoint_auth_method="client_secret_post").json()
    salvo = OAuthClient.objects.get(client_id=dados["client_id"])
    assert dados["client_secret"]
    assert salvo.client_secret_hash == hashlib.sha256(dados["client_secret"].encode()).hexdigest()


@pytest.mark.parametrize(
    "uri",
    [
        "https://evil.example/callback",
        "https://claude.ai/outra-coisa",
        "http://evil.example/callback",
        "https://chatgpt.com/connector/oauth/abc#frag",
        "javascript:alert(1)",
    ],
)
def test_registro_recusa_callback_desconhecido(client, db, uri):
    resp = _register(client, redirect_uris=[uri])
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_redirect_uri"


@pytest.mark.parametrize(
    "uri",
    [
        "https://chatgpt.com/connector_platform_oauth_redirect",
        "https://chatgpt.com/connector/oauth/AbC123",
        "https://claude.com/api/mcp/auth_callback",
        "http://localhost:6274/oauth/callback",
        "http://127.0.0.1:33418/callback",
    ],
)
def test_registro_aceita_callbacks_conhecidos(client, db, uri):
    assert _register(client, redirect_uris=[uri]).status_code == 201


def test_registro_tem_limite_por_ip(client, db, settings):
    settings.MCP_REGISTRATIONS_PER_HOUR = 2
    assert _register(client, client_name="a").status_code == 201
    assert _register(client, client_name="b").status_code == 201
    assert _register(client, client_name="c").status_code == 429


# --- autorização ----------------------------------------------------------------


def test_autorizar_sem_login_manda_para_o_login(client, registered):
    resp = client.get("/oauth/authorize", _authorize_params(registered))
    assert resp.status_code == 302
    assert resp["Location"].startswith("/login/?next=")


def test_tela_de_consentimento_mostra_o_aplicativo_e_o_destino(client_logged, registered):
    resp = client_logged.get("/oauth/authorize", _authorize_params(registered))
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "Autorizar Claude" in html
    assert "claude.ai" in html


def test_redirect_uri_diferente_vira_pagina_e_nao_redirect(client_logged, registered):
    params = _authorize_params(registered, redirect_uri="https://evil.example/cb")
    resp = client_logged.get("/oauth/authorize", params)
    assert resp.status_code == 400
    assert "Endereço de retorno" in resp.content.decode()


def test_sem_pkce_volta_erro_para_o_cliente(client_logged, registered):
    params = _authorize_params(registered)
    del params["code_challenge"]
    resp = client_logged.get("/oauth/authorize", params)
    assert resp.status_code == 302
    assert "error=invalid_request" in resp["Location"]


def test_resource_de_outro_servidor_e_recusado(client_logged, registered):
    params = _authorize_params(registered, resource="https://outro.example/mcp")
    resp = client_logged.get("/oauth/authorize", params)
    assert "error=invalid_target" in resp["Location"]


def test_cancelar_volta_access_denied(client_logged, registered):
    resp = client_logged.post(
        "/oauth/authorize", {**_authorize_params(registered), "decision": "deny"}
    )
    assert "error=access_denied" in resp["Location"]
    assert not AuthorizationCode.objects.exists()


def test_plano_free_nao_autoriza(client_logged, registered, user):
    user.profile.plan = "FREE"
    user.profile.save()
    resp = client_logged.get("/oauth/authorize", _authorize_params(registered))
    assert resp.status_code == 403


def test_consentimento_exige_csrf(registered, user):
    from django.test import Client

    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(user)
    resp = csrf_client.post(
        "/oauth/authorize", {**_authorize_params(registered), "decision": "allow"}
    )
    assert resp.status_code == 403
    assert not AuthorizationCode.objects.exists()


# --- token ----------------------------------------------------------------------


def test_troca_do_codigo_por_token(tokens):
    _, dados = tokens
    assert dados["token_type"] == "Bearer"
    assert dados["access_token"].startswith("trat_")
    assert dados["refresh_token"].startswith("trrt_")
    salvo = AccessToken.objects.get()
    assert dados["access_token"] not in (salvo.access_hash, salvo.refresh_hash)
    assert salvo.resource == RESOURCE


def test_codigo_vale_uma_vez(client_logged, registered):
    code = _get_code(client_logged, registered)
    assert _exchange(client_logged, registered, code).status_code == 200
    resp = _exchange(client_logged, registered, code)
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_grant"


def test_verifier_errado_nao_troca(client_logged, registered):
    code = _get_code(client_logged, registered)
    resp = _exchange(client_logged, registered, code, verifier="x" * 64)
    assert resp.json()["error"] == "invalid_grant"


def test_codigo_expirado_nao_troca(client_logged, registered):
    code = _get_code(client_logged, registered)
    AuthorizationCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    assert _exchange(client_logged, registered, code).json()["error"] == "invalid_grant"


def test_codigo_de_outro_cliente_nao_troca(client_logged, registered, client):
    outro = _register(client, client_name="Outro").json()["client_id"]
    code = _get_code(client_logged, registered)
    assert _exchange(client_logged, outro, code).json()["error"] == "invalid_grant"


def test_cliente_confidencial_precisa_do_segredo(client_logged, client):
    dados = _register(client, token_endpoint_auth_method="client_secret_basic").json()
    code = _get_code(client_logged, dados["client_id"])
    sem = _exchange(client_logged, dados["client_id"], code)
    assert sem.status_code == 401

    basic = base64.b64encode(f"{dados['client_id']}:{dados['client_secret']}".encode()).decode()
    resp = client_logged.post(
        "/oauth/token",
        urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": CLAUDE_CALLBACK,
                "code_verifier": VERIFIER,
            }
        ),
        content_type="application/x-www-form-urlencoded",
        HTTP_AUTHORIZATION=f"Basic {basic}",
    )
    assert resp.status_code == 200, resp.content


def _refresh(client, client_id, refresh_token):
    return client.post(
        "/oauth/token",
        {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id},
    )


def test_refresh_gira_o_par(client, tokens):
    client_id, dados = tokens
    novo = _refresh(client, client_id, dados["refresh_token"])
    assert novo.status_code == 200
    assert novo.json()["refresh_token"] != dados["refresh_token"]
    assert AccessToken.objects.count() == 2
    assert AccessToken.objects.values("family").distinct().count() == 1


def test_refresh_reusado_logo_depois_nao_derruba_a_familia(client, tokens):
    client_id, dados = tokens
    novo = _refresh(client, client_id, dados["refresh_token"]).json()
    assert _refresh(client, client_id, dados["refresh_token"]).status_code == 400
    assert _refresh(client, client_id, novo["refresh_token"]).status_code == 200


def test_refresh_reusado_fora_da_janela_revoga_a_familia(client, tokens):
    client_id, dados = tokens
    novo = _refresh(client, client_id, dados["refresh_token"]).json()
    AccessToken.objects.filter(rotated_at__isnull=False).update(
        rotated_at=timezone.now() - timedelta(minutes=5)
    )
    assert _refresh(client, client_id, dados["refresh_token"]).status_code == 400
    # Quem roubou e quem é legítimo perdem juntos: a recrutadora reconecta.
    assert _refresh(client, client_id, novo["refresh_token"]).status_code == 400
    assert not AccessToken.objects.filter(revoked_at__isnull=True).exists()


def test_refresh_expirado(client, tokens):
    client_id, dados = tokens
    AccessToken.objects.update(refresh_expires_at=timezone.now() - timedelta(seconds=1))
    assert _refresh(client, client_id, dados["refresh_token"]).json()["error"] == "invalid_grant"


# --- uso do token no /mcp -------------------------------------------------------


def _initialize(client, access):
    return client.post(
        "/mcp",
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {access}",
    )


def test_token_valido_abre_o_mcp(client, tokens):
    _, dados = tokens
    resp = _initialize(client, dados["access_token"])
    assert resp.status_code == 200
    assert resp.json()["result"]["protocolVersion"] == "2025-06-18"


def test_token_expirado_ou_revogado_da_401(client, tokens):
    _, dados = tokens
    AccessToken.objects.update(access_expires_at=timezone.now() - timedelta(seconds=1))
    resp = _initialize(client, dados["access_token"])
    assert resp.status_code == 401
    assert 'error="invalid_token"' in resp["WWW-Authenticate"]


def test_desconectar_pela_tela_revoga(client_logged, tokens):
    _, dados = tokens
    family = AccessToken.objects.get().family
    assert client_logged.get("/conectar-ia/").status_code == 200
    client_logged.post("/conectar-ia/", {"family": family})
    assert _initialize(client_logged, dados["access_token"]).status_code == 401


def test_desconectar_so_afeta_o_proprio_usuario(client, tokens, django_user_model):
    outro = django_user_model.objects.create_user(username="outra", password="x" * 12)
    client.force_login(outro)
    client.post("/conectar-ia/", {"family": AccessToken.objects.get().family})
    assert AccessToken.objects.get().revoked_at is None


def test_pagina_conectar_ia_traz_o_manual_das_ferramentas(client_logged):
    html = client_logged.get("/conectar-ia/").content.decode()
    assert "Como usar as ferramentas" in html
    assert html.count("<details>") == 9
    assert "Busque candidatos para a vaga Nº 12" in html


def test_initialize_com_cabecalho_de_versao_nova_negocia_em_vez_de_recusar(client, tokens):
    _, dados = tokens
    auth = {"HTTP_AUTHORIZATION": f"Bearer {dados['access_token']}"}
    resp = client.post(
        "/mcp",
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2099-01-01", "capabilities": {}},
            }
        ),
        content_type="application/json",
        HTTP_MCP_PROTOCOL_VERSION="2099-01-01",
        **auth,
    )
    assert resp.status_code == 200
    assert resp.json()["result"]["protocolVersion"] == "2025-11-25"

    # depois de negociada, versão desconhecida no cabeçalho continua sendo recusada
    resp = client.post(
        "/mcp",
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
        content_type="application/json",
        HTTP_MCP_PROTOCOL_VERSION="2099-01-01",
        **auth,
    )
    assert resp.status_code == 400


def test_endpoints_de_maquina_nao_exigem_csrf(tokens):
    """O cliente de teste pula o CSRF; o Claude e o ChatGPT não mandam cookie nem token.

    Sem este teste, um `@csrf_exempt` fora do lugar passou na suíte e derrubou o
    conector em produção com 403.
    """
    from django.test import Client

    _, dados = tokens
    sem_csrf = Client(enforce_csrf_checks=True)
    resp = sem_csrf.post(
        "/mcp",
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {dados['access_token']}",
    )
    assert resp.status_code == 200, resp.content[:200]
    for caminho in ("/oauth/register", "/oauth/token"):
        assert sem_csrf.post(caminho, {}).status_code != 403, caminho
