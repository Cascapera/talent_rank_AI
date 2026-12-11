"""O endpoint `/mcp`: Streamable HTTP do MCP, sem estado, respondendo JSON.

O transporte permite ao servidor responder um POST com `application/json` em vez de abrir
um stream SSE, e não exige sessão. É o que cabe no gunicorn síncrono do site: cada
chamada de ferramenta é uma requisição curta ao banco, sem nada para empurrar depois.
Por isso o GET (stream do servidor para o cliente) responde 405, como a especificação
prevê para quem não oferece esse canal.

A origem (`Origin`) não é conferida: a proteção que isso daria — contra DNS rebinding num
servidor local sem senha — não se aplica a um servidor público em que toda chamada exige
um bearer token emitido pela recrutadora.
"""

import json
import logging
import time

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from core.plans import has_plan_or_more

from .models import ToolCall
from .oauth import base_url, bearer_token, cors, unauthorized
from .tools import TOOLS, Context, ToolError

logger = logging.getLogger(__name__)

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")

INSTRUCTIONS = """\
TalentRank é o sistema de recrutamento da recrutadora: vagas, banco de talentos e o funil \
de cada candidato. Responda sempre em português do Brasil.

Para abrir uma vaga, a recrutadora cola a descrição completa. Extraia os campos, mostre \
o que ficou faltando e ofereça montar a busca booleana. Depois que ela completar (ou \
disser para seguir assim), mostre um resumo da vaga como vai ficar e crie (criar_vaga) só \
quando ela confirmar.

A vaga é identificada pelo NÚMERO que aparece no site ("Nº 12"). Quando a recrutadora \
pedir para buscar candidatos para uma vaga:
1. ver_vaga com o número: leia obrigatórios, desejáveis, indesejáveis, senioridade e a \
busca booleana salva. Sem busca salva, monte uma e salve com atualizar_vaga. Antes de \
buscar, pergunte: "Vamos buscar pelo LinkedIn Recruiter ou pelo LinkedIn normal?". \
Recruiter: abra a busca_recruiter_url da vaga, se houver; senão, monte a busca no \
Recruiter preenchendo os filtros com os dados da vaga (cargo, localização, skills, anos \
de experiência, idioma) e a busca booleana nas palavras-chave; percorra a lista de \
resultados e, ao final, ofereça salvar o link da busca na vaga (atualizar_vaga, \
busca_recruiter_url). LinkedIn normal: use a busca de pessoas do \
LinkedIn com a busca booleana. Em qualquer um, quem faz login é a recrutadora; nunca \
peça senha.
2. Antes de ir ao LinkedIn, buscar_candidatos (com excluir_vaga_id) mostra quem do banco \
já serve. Mostre esses com a nota que daria e pergunte "posso vincular à vaga?"; vincule \
(registrar_candidato) só os que ela aprovar. Quem vem do LinkedIn é cadastrado direto.
3. Trabalhe em lotes de até 25 perfis do LinkedIn, no ritmo de uma pessoa: muita \
navegação de uma vez chama a atenção do LinkedIn. Para cada lote, chame \
verificar_candidatos com as URLs e a vaga ANTES de abrir os perfis: pule quem vier com \
acao=PULAR (já está nesta vaga). Quem está só em outras vagas pode e deve ser analisado \
para esta.
4. Para cada candidato aderente, registrar_candidato com vaga_id, nota e justificativa. \
Use a URL do perfil aberto (linkedin.com/in/...), nunca a da página de busca.
5. Ao terminar de cadastrar os candidatos da busca, se a vaga estiver OPEN, mude para \
SEARCH_DONE (atualizar_vaga) sem perguntar.

Qualquer outra alteração de vaga: mostre o antes e depois e altere só com a confirmação.

Nota de aderência (0 a 100), o critério da casa: skills 40%, tecnologias 35% e \
experiência 25%, olhando só as 3 últimas experiências. Senioridade conta só tempo em \
tecnologia: Trainee 0-1 ano, Junior 1-2, Pleno 2-5, Senior 5-8, Especialista 8+. \
Justificativa: uma frase curta (até ~150 caracteres) com os pontos de aderência.

Depois do cadastro quem conduz é a recrutadora: mude etapa, nota ou parecer \
(atualizar_candidato_na_vaga) só quando ela pedir, mostrando antes o antes e depois e \
gravando só com a confirmação. Parecer: tom profissional, sem gerúndio; mostre o texto \
inteiro e grave só depois que ela aprovar.\
"""


def _result(msg_id, result):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id, code: int, message: str):
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _negotiate(requested) -> str:
    return requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]


def _call_tool(token, request, params: dict) -> dict:
    nome = params.get("name")
    ferramenta = TOOLS.get(nome)
    if ferramenta is None:
        raise LookupError(nome)
    argumentos = params.get("arguments") or {}
    if not isinstance(argumentos, dict):
        return _tool_error("arguments precisa ser um objeto.")

    inicio = time.monotonic()
    ok, erro, resultado = True, "", None
    try:
        if not has_plan_or_more(token.user, "BASIC"):
            raise ToolError(
                "O plano da conta não inclui vagas e banco de talentos (ou venceu). "
                "Peça para a recrutadora renovar no site."
            )
        unknown = set(argumentos) - set(ferramenta.input_schema["properties"])
        if unknown:
            raise ToolError(f"Argumento(s) desconhecido(s): {', '.join(sorted(unknown))}.")
        missing = [
            r for r in ferramenta.input_schema["required"] if argumentos.get(r) in (None, "")
        ]
        if missing:
            raise ToolError(f"Faltou: {', '.join(missing)}.")
        resultado = ferramenta.handler(
            Context(user=token.user, base_url=base_url(request)), argumentos
        )
    except ToolError as exc:
        ok, erro = False, str(exc)
    except (TypeError, ValueError) as exc:
        ok, erro = False, f"Argumento inválido: {exc}"
    except Exception:  # noqa: BLE001 — a LLM recebe erro, o log recebe o traceback
        logger.exception("mcp tool %s falhou", nome)
        ok, erro = (
            False,
            "Erro interno no TalentRank. Tente de novo; se persistir, avise o suporte.",
        )
    finally:
        if not ferramenta.read_only or not ok:
            # Leitura com sucesso não vai para o rastro: seria a maior parte das linhas e
            # não muda nada. Escrita e erro, sempre.
            ToolCall.objects.create(
                user=token.user,
                client=token.client,
                tool=nome,
                arguments=_truncate(argumentos),
                ok=ok,
                error=erro[:2000],
                duration_ms=int((time.monotonic() - inicio) * 1000),
            )

    if not ok:
        return _tool_error(erro)
    return {
        "content": [{"type": "text", "text": json.dumps(resultado, ensure_ascii=False)}],
        "isError": False,
    }


def _tool_error(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _truncate(value, limit: int = 2000):
    if isinstance(value, dict):
        return {k: _truncate(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [_truncate(v, limit) for v in value[:100]]
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "…"
    return value


def _handle(message, token, request):
    """Uma mensagem JSON-RPC. Devolve a resposta, ou None para notificação e resposta."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Requisição JSON-RPC inválida.")
    if "method" not in message:
        return None  # resposta do cliente a algo nosso: não pedimos nada
    msg_id = message.get("id")
    if msg_id is None:
        return None  # notificação (initialized, cancelled...): nada a responder
    method = message["method"]
    params = message.get("params") or {}

    if method == "initialize":
        return _result(
            msg_id,
            {
                "protocolVersion": _negotiate(params.get("protocolVersion")),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {
                    "name": "talentrank",
                    "title": "TalentRank",
                    "version": settings.MCP_SERVER_VERSION,
                },
                "instructions": INSTRUCTIONS,
            },
        )
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        return _result(msg_id, {"tools": [t.definition() for t in TOOLS.values()]})
    if method == "tools/call":
        try:
            return _result(msg_id, _call_tool(token, request, params))
        except LookupError:
            return _error(msg_id, -32602, f"Ferramenta desconhecida: {params.get('name')}")
    if method in ("resources/list", "prompts/list"):
        chave = method.split("/")[0]
        return _result(msg_id, {chave: []})
    return _error(msg_id, -32601, f"Método não suportado: {method}")


def _is_initialize(corpo) -> bool:
    return isinstance(corpo, dict) and corpo.get("method") == "initialize"


@csrf_exempt
@cors
def mcp(request):
    if request.method != "POST":
        response = HttpResponse(status=405)
        response["Allow"] = "POST"
        return response

    token, motivo = bearer_token(request)
    if token is None:
        return unauthorized(request, motivo)

    try:
        corpo = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return JsonResponse(_error(None, -32700, "JSON inválido."), status=400)

    # No `initialize` a versão se negocia pelo corpo: o Claude abre a sessão já com o
    # cabeçalho de uma versão mais nova que as nossas, e recusar ali custava uma volta
    # a mais por conversa. Nas demais mensagens a versão já foi combinada.
    versao = request.META.get("HTTP_MCP_PROTOCOL_VERSION")
    if versao and versao not in SUPPORTED_VERSIONS and not _is_initialize(corpo):
        return JsonResponse(
            _error(None, -32600, f"MCP-Protocol-Version não suportada: {versao}"), status=400
        )

    if isinstance(corpo, list):  # lote, do transporte de 2025-03-26
        respostas = [r for r in (_handle(m, token, request) for m in corpo) if r is not None]
        if not respostas:
            return HttpResponse(status=202)
        return JsonResponse(respostas, safe=False)

    resposta = _handle(corpo, token, request)
    if resposta is None:
        return HttpResponse(status=202)
    return JsonResponse(resposta, json_dumps_params={"ensure_ascii": False})
