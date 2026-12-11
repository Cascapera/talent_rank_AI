"""As ferramentas que a LLM da recrutadora (Claude ou ChatGPT) usa no TalentRank.

Tudo é escopado pelo dono do token: a LLM só vê e muda as vagas da própria recrutadora,
e os candidatos que ela enxergaria na tela. Nenhuma ferramenta apaga nada: encerrar uma
vaga é trocar o status, e um candidato vinculado por engano a recrutadora tira pelo site.

Os nomes dos campos são em português de propósito: é a língua em que a recrutadora fala
com a LLM, e a LLM acerta mais o argumento quando ele tem o nome da coisa na conversa.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import urlsplit

from django.db import connection
from django.db.models import Count, F, Q

from core.domain.linkedin import canonical_linkedin_url
from core.models import Candidate, CandidateJob, Job
from core.services.candidates import (
    DECIMAL_FIELDS,
    find_by_linkedin,
    link_candidate_to_job,
    upsert_candidate,
    visible_candidates,
)


class ToolError(Exception):
    """Erro que a LLM consegue corrigir sozinha: volta como resultado, não como falha."""


@dataclass
class Context:
    user: Any
    base_url: str


@dataclass
class Tool:
    name: str
    title: str
    description: str
    input_schema: dict
    handler: Callable[[Context, dict], dict]
    read_only: bool = False
    idempotent: bool = False

    def definition(self) -> dict:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": self.read_only,
                "destructiveHint": False,
                "idempotentHint": self.read_only or self.idempotent,
                "openWorldHint": False,
            },
        }


TOOLS: dict[str, Tool] = {}


def tool(name, title, description, properties, required=(), *, read_only=False, idempotent=False):
    def decorator(fn):
        TOOLS[name] = Tool(
            name=name,
            title=title,
            description=description,
            input_schema={
                "type": "object",
                "properties": properties,
                "required": list(required),
                "additionalProperties": False,
            },
            handler=fn,
            read_only=read_only,
            idempotent=idempotent,
        )
        return fn

    return decorator


# ---------------------------------------------------------------------------
# Esquemas e conversões
# ---------------------------------------------------------------------------

JOB_STATUS = [c.value for c in Job.Status]
PIPELINE = [c.value for c in CandidateJob.PipelineStatus]
PARECER = [c.value for c in CandidateJob.ParecerType if c != CandidateJob.ParecerType.NONE]

_STATUS_VAGA_TXT = ", ".join(f"{c.value} = {c.label}" for c in Job.Status)
_PIPELINE_TXT = ", ".join(f"{c.value} = {c.label}" for c in CandidateJob.PipelineStatus)

VAGA_ID = {"type": "integer", "minimum": 1, "description": "Número da vaga (o 'Nº' do site)."}
CANDIDATO_ID = {"type": "integer", "minimum": 1, "description": "candidato_id do TalentRank."}
NOTA = {
    "type": "integer",
    "minimum": 0,
    "maximum": 100,
    "description": "Aderência do candidato à vaga, de 0 a 100. É a nota que aparece no site.",
}
LISTA_OU_TEXTO = {
    "anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
}


def _lista(descricao: str) -> dict:
    return {**LISTA_OU_TEXTO, "description": descricao + " Texto separado por vírgula ou lista."}


def _texto(descricao: str, max_length: int | None = None) -> dict:
    esquema = {"type": "string", "description": descricao}
    if max_length:
        esquema["maxLength"] = max_length
    return esquema


def _as_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return ", ".join(str(item).strip() for item in value if str(item).strip())
    return str(value).strip()


POR_PAGINA = 10
# Perfis do LinkedIn por lote: pouco de cada vez, para a busca no LinkedIn da recrutadora
# andar no ritmo de uma pessoa e não chamar a atenção da plataforma.
LOTE_LINKEDIN = 25
# O banco de talentos é do site, sem LinkedIn no meio: a página pode ser maior.
POR_PAGINA_BANCO = 50


def _limit(args: dict, padrao: int, maximo: int) -> tuple[int, int]:
    limite = args.get("limite") or padrao
    deslocamento = args.get("deslocamento") or 0
    return max(1, min(int(limite), maximo)), max(0, int(deslocamento))


def _job(ctx: Context, vaga_id) -> Job:
    job = Job.objects.filter(user=ctx.user, id=vaga_id).first()
    if job is None:
        raise ToolError(
            f"Vaga {vaga_id} não encontrada entre as suas. Use listar_vagas para ver os números."
        )
    return job


def _candidate(ctx: Context, candidato_id) -> Candidate:
    candidate = visible_candidates(ctx.user).filter(id=candidato_id).first()
    if candidate is None:
        raise ToolError(f"Candidato {candidato_id} não encontrado no seu banco de talentos.")
    return candidate


def _decimal(value) -> float | None:
    return float(value) if value is not None else None


def _job_url(ctx: Context, job: Job) -> str:
    return f"{ctx.base_url}/vagas/{job.id}/"


def _job_summary(job: Job, total: int | None = None) -> dict:
    return {
        "numero": job.id,
        "titulo": job.title,
        "status": job.status,
        "status_descricao": job.get_status_display(),
        "senioridade": job.seniority,
        "localizacao": job.location,
        "departamento": job.department,
        "criada_em": job.created_at.date().isoformat(),
        "total_candidatos": total,
    }


# A descrição vai cortada: a LLM precisa do contexto, não do texto inteiro (está no site).
_RESUMO_MAX = 600


def _job_full(ctx: Context, job: Job) -> dict:
    """A vaga como a LLM precisa para buscar e dar nota — o resto a recrutadora vê no site.

    Ficam de fora de propósito salário, prazo, prioridade, contrato, área e observações:
    não mudam a avaliação de um candidato, e cada campo a mais é texto que a LLM carrega
    em toda a conversa. O `url` leva ao resto.
    """
    por_status = dict(
        job.candidate_links.values_list("pipeline_status").annotate(n=Count("id")).order_by()
    )
    resumo = job.summary or ""
    if len(resumo) > _RESUMO_MAX:
        resumo = resumo[:_RESUMO_MAX].rsplit(" ", 1)[0] + "…"
    return {
        "numero": job.id,
        "titulo": job.title,
        "status": job.status,
        "status_descricao": job.get_status_display(),
        "senioridade": job.seniority,
        "stack": job.stack,
        "localizacao": job.location,
        "idioma": job.language,
        "obrigatorios": job.must_have,
        "desejaveis": job.nice_to_have,
        "indesejaveis": job.undesirable,
        "busca_booleana": job.boolean_search,
        "busca_recruiter_url": job.recruiter_url,
        "resumo": resumo,
        "total_candidatos": sum(por_status.values()),
        "candidatos_por_etapa": {
            (CandidateJob.PipelineStatus(k).label if k else "Sem etapa"): v
            for k, v in por_status.items()
        },
        "url": _job_url(ctx, job),
    }


def _candidate_summary(c: Candidate) -> dict:
    return {
        "candidato_id": c.id,
        "nome": c.name,
        "cargo_atual": c.current_title,
        "empresa_atual": c.current_company,
        "localizacao": c.location,
        "senioridade": c.seniority,
        "linkedin_url": c.linkedin_url,
    }


def _candidate_full(c: Candidate) -> dict:
    return {
        **_candidate_summary(c),
        "resumo": c.summary,
        "skills": c.skills,
        "tecnologias": c.technologies,
        "idiomas": c.languages,
        "certificacoes": c.certifications,
        "anos_experiencia": _decimal(c.experience_time),
        "tempo_medio_por_empresa": _decimal(c.average_tenure),
        "tem_curriculo_pdf": bool(c.resume_pdf),
        "atualizado_em": c.updated_at.isoformat(timespec="seconds"),
    }


def _link_info(link: CandidateJob) -> dict:
    return {
        "numero_vaga": link.job_id,
        "titulo_vaga": link.job.title,
        "nota": link.adherence_score,
        "justificativa": link.technical_justification,
        "etapa": link.pipeline_status,
        "etapa_descricao": link.get_pipeline_status_display() if link.pipeline_status else "",
    }


# Campos da vaga: argumento da ferramenta -> campo do modelo.
JOB_FIELDS = {
    "titulo": "title",
    "resumo": "summary",
    "departamento": "department",
    "senioridade": "seniority",
    "localizacao": "location",
    "stack": "stack",
    "tipo_contrato": "contract_type",
    "salario_min": "salary_min",
    "salario_max": "salary_max",
    "idioma": "language",
    "prioridade": "priority",
    "prazo": "deadline",
    "obrigatorios": "must_have",
    "desejaveis": "nice_to_have",
    "indesejaveis": "undesirable",
    "busca_booleana": "boolean_search",
    "busca_recruiter_url": "recruiter_url",
    "observacoes": "notes",
    "status": "status",
}

_JOB_LIST_FIELDS = {"obrigatorios", "desejaveis", "indesejaveis"}


def _job_max(campo: str) -> int | None:
    return Job._meta.get_field(campo).max_length


JOB_PROPERTIES = {
    "titulo": _texto("Título da vaga.", _job_max("title")),
    "resumo": _texto("Descrição da vaga: contexto, responsabilidades, time."),
    "departamento": _texto("Área ou cliente.", _job_max("department")),
    "senioridade": _texto("Trainee, Junior, Pleno, Senior ou Especialista.", _job_max("seniority")),
    "localizacao": _texto("Cidade/UF, ou Remoto/Híbrido.", _job_max("location")),
    "stack": _texto("Stack principal, ex.: Python/Django.", _job_max("stack")),
    "tipo_contrato": _texto("CLT, PJ etc.", _job_max("contract_type")),
    "salario_min": {"type": ["integer", "null"], "minimum": 0},
    "salario_max": {"type": ["integer", "null"], "minimum": 0},
    "idioma": _texto("Idioma exigido, ex.: Inglês avançado.", _job_max("language")),
    "prioridade": _texto("Alta, Média ou Baixa.", _job_max("priority")),
    "prazo": {
        "type": ["string", "null"],
        "format": "date",
        "description": "Data limite, AAAA-MM-DD.",
    },
    "obrigatorios": _lista("Requisitos obrigatórios (must have)."),
    "desejaveis": _lista("Diferenciais (nice to have)."),
    "indesejaveis": _lista("O que desqualifica."),
    "busca_booleana": _texto("String de busca booleana do LinkedIn para esta vaga."),
    "busca_recruiter_url": _texto(
        "Link da busca ou do projeto salvo no LinkedIn Recruiter para esta vaga "
        '(linkedin.com). "" apaga.',
        _job_max("recruiter_url"),
    ),
    "observacoes": _texto("Anotações livres da recrutadora."),
    "status": {
        "type": "string",
        "enum": JOB_STATUS,
        "description": f"Etapa da vaga: {_STATUS_VAGA_TXT}. CLOSED encerra a vaga.",
    },
}


def _is_linkedin_url(url: str) -> bool:
    partes = urlsplit(url)
    host = (partes.hostname or "").lower()
    return partes.scheme == "https" and (host == "linkedin.com" or host.endswith(".linkedin.com"))


def _apply_job_fields(job: Job, args: dict) -> list[str]:
    mudaram = []
    for arg, campo in JOB_FIELDS.items():
        if arg not in args:
            continue
        valor = args[arg]
        if arg in _JOB_LIST_FIELDS:
            valor = _as_text(valor)
        elif arg == "prazo":
            if valor in (None, ""):
                valor = None
            else:
                try:
                    valor = date.fromisoformat(str(valor))
                except ValueError:
                    raise ToolError("prazo deve estar no formato AAAA-MM-DD.")
        elif arg in ("salario_min", "salario_max"):
            valor = None if valor in (None, "") else int(valor)
        elif arg == "busca_recruiter_url":
            valor = _as_text(valor).strip()
            if valor and not _is_linkedin_url(valor):
                raise ToolError("busca_recruiter_url deve ser um link https do linkedin.com.")
            limite = _job_max(campo)
            if len(valor) > limite:
                raise ToolError(f"{arg} passa de {limite} caracteres.")
        elif arg == "status":
            if valor not in JOB_STATUS:
                raise ToolError(f"status inválido. Use um destes: {_STATUS_VAGA_TXT}.")
        else:
            valor = _as_text(valor)
            limite = _job_max(campo)
            if limite and len(valor) > limite:
                raise ToolError(f"{arg} passa de {limite} caracteres.")
        if getattr(job, campo) != valor:
            setattr(job, campo, valor)
            mudaram.append(arg)
    if not job.title:
        raise ToolError("titulo é obrigatório.")
    if job.salary_min and job.salary_max and job.salary_min > job.salary_max:
        raise ToolError("salario_min maior que salario_max.")
    return mudaram


# ---------------------------------------------------------------------------
# Vagas
# ---------------------------------------------------------------------------


# Onde a palavra-chave da vaga é procurada: tudo que descreve a vaga.
_JOB_TEXT_FIELDS = (
    "title",
    "department",
    "location",
    "stack",
    "seniority",
    "summary",
    "must_have",
    "nice_to_have",
    "notes",
)


def _contains(campo: str, termo: str) -> Q:
    """`icontains` que, no PostgreSQL, também ignora acento ("senior" acha "Sênior")."""
    if connection.vendor == "postgresql":
        return Q(**{f"{campo}__unaccent__icontains": termo})
    return Q(**{f"{campo}__icontains": termo})


@tool(
    "listar_vagas",
    "Listar vagas",
    "Lista as vagas da recrutadora, mais recentes primeiro. Por padrão traz só as que "
    "não estão encerradas. Filtra por palavra-chave (em tudo da vaga) e por cargo (só no "
    "título). Use o `numero` para as outras ferramentas.",
    {
        "palavra_chave": _texto(
            "Palavras procuradas em título, área, local, stack, senioridade, descrição, "
            "requisitos e observações. Com várias palavras, todas precisam aparecer."
        ),
        "cargo": _texto("Trecho do título da vaga, ex.: 'desenvolvedor backend'."),
        "status": {
            "type": "string",
            "enum": [*JOB_STATUS, "TODAS"],
            "description": f"Filtra pela etapa ({_STATUS_VAGA_TXT}) ou TODAS. "
            "Sem filtro: todas menos CLOSED.",
        },
        "limite": {"type": "integer", "minimum": 1, "maximum": 100},
    },
    read_only=True,
)
def listar_vagas(ctx: Context, args: dict) -> dict:
    qs = Job.objects.filter(user=ctx.user)
    status = args.get("status")
    if status == "TODAS":
        pass
    elif status:
        qs = qs.filter(status=status)
    else:
        qs = qs.exclude(status=Job.Status.CLOSED)
    for termo in _as_text(args.get("palavra_chave")).replace(",", " ").split()[:10]:
        filtro = Q()
        for campo in _JOB_TEXT_FIELDS:
            filtro |= _contains(campo, termo)
        qs = qs.filter(filtro)
    cargo = _as_text(args.get("cargo"))
    if cargo:
        qs = qs.filter(_contains("title", cargo))
    limite, _ = _limit(args, 50, 100)
    qs = qs.annotate(total=Count("candidate_links")).order_by("-created_at", "-id")
    vagas = [_job_summary(job, job.total) for job in qs[:limite]]
    return {"total": len(vagas), "vagas": vagas}


@tool(
    "ver_vaga",
    "Ver vaga",
    "O essencial de uma vaga pelo número, para buscar e avaliar candidatos: cargo, "
    "senioridade, stack, local, idioma, obrigatórios, desejáveis, indesejáveis, busca "
    "booleana salva, resumo da descrição e quantos candidatos há em cada etapa. Salário, "
    "prazo e outros detalhes ficam no site (campo `url`). Leia antes de buscar ou avaliar.",
    {"vaga_id": VAGA_ID},
    required=("vaga_id",),
    read_only=True,
)
def ver_vaga(ctx: Context, args: dict) -> dict:
    return _job_full(ctx, _job(ctx, args["vaga_id"]))


@tool(
    "criar_vaga",
    "Criar vaga",
    "Abre uma vaga nova (nasce Aberta) e devolve o número dela. A recrutadora costuma "
    "colar a descrição completa: extraia dela cada campo e guarde o texto inteiro em "
    "`resumo`. ANTES de chamar, diga quais campos importantes ficaram faltando (senioridade, "
    "stack, local, idioma, salário, tipo de contrato, obrigatórios, desejáveis, "
    "indesejáveis) e ofereça montar a busca booleana; pergunte se ela quer completar. "
    "Depois, mostre um resumo da vaga como vai ficar (cargo, senioridade, stack, local, "
    "salário, contrato, obrigatórios, desejáveis, indesejáveis, busca booleana) e só "
    "chame quando ela confirmar.",
    {k: v for k, v in JOB_PROPERTIES.items() if k != "status"},
    required=("titulo",),
)
def criar_vaga(ctx: Context, args: dict) -> dict:
    job = Job(user=ctx.user)
    _apply_job_fields(job, args)
    job.save()
    return {"vaga_criada": True, **_job_full(ctx, job)}


@tool(
    "atualizar_vaga",
    "Atualizar vaga",
    'Muda campos de uma vaga. Só os campos enviados mudam; mande "" para limpar um '
    "texto. Para encerrar a vaga, status=CLOSED; para reabrir, status=OPEN. Também é "
    "como se salva a busca booleana (`busca_booleana`). ANTES de chamar, mostre à "
    "recrutadora o antes e depois de cada campo (ex.: 'Salário: 10.000–12.000 → "
    "12.000–15.000') e só chame quando ela confirmar. Única exceção: ao terminar de "
    "cadastrar os candidatos de uma busca, mude status de OPEN para SEARCH_DONE sem "
    "perguntar (só se a vaga estiver OPEN).",
    {"vaga_id": VAGA_ID, **JOB_PROPERTIES},
    required=("vaga_id",),
    idempotent=True,
)
def atualizar_vaga(ctx: Context, args: dict) -> dict:
    job = _job(ctx, args["vaga_id"])
    mudaram = _apply_job_fields(job, {k: v for k, v in args.items() if k != "vaga_id"})
    if mudaram:
        job.save()
    return {"campos_alterados": mudaram, **_job_full(ctx, job)}


# ---------------------------------------------------------------------------
# Candidatos
# ---------------------------------------------------------------------------


@tool(
    "listar_candidatos_da_vaga",
    "Listar candidatos da vaga",
    "Candidatos já vinculados a uma vaga, da maior nota para a menor, 10 por página, com "
    "nota, justificativa, etapa e LinkedIn. Filtro opcional por etapa. Para ver mais, peça "
    "a página seguinte (`pagina`) só se a recrutadora quiser.",
    {
        "vaga_id": VAGA_ID,
        "etapa": {
            "type": "string",
            "enum": PIPELINE,
            "description": f"Opcional: só quem está nesta etapa. {_PIPELINE_TXT}.",
        },
        "pagina": {"type": "integer", "minimum": 1, "description": "Página, a partir de 1."},
    },
    required=("vaga_id",),
    read_only=True,
)
def listar_candidatos_da_vaga(ctx: Context, args: dict) -> dict:
    job = _job(ctx, args["vaga_id"])
    links = job.candidate_links.select_related("candidate", "job")
    if args.get("etapa"):
        links = links.filter(pipeline_status=args["etapa"])
    total = links.count()
    total_paginas = max(1, -(-total // POR_PAGINA))
    pagina = min(max(1, int(args.get("pagina") or 1)), total_paginas)
    inicio = (pagina - 1) * POR_PAGINA
    links = links.order_by(F("adherence_score").desc(nulls_last=True), "-updated_at", "-id")
    itens = [
        {**_candidate_summary(link.candidate), **_link_info(link)}
        for link in links[inicio : inicio + POR_PAGINA]
    ]
    return {
        "numero_vaga": job.id,
        "total": total,
        "pagina": pagina,
        "total_paginas": total_paginas,
        "candidatos": itens,
    }


@tool(
    "verificar_candidatos",
    "Verificar candidatos",
    "Confere, ANTES de abrir e analisar os perfis, quais já estão NESTA vaga. Mande as "
    "URLs de perfil (linkedin.com/in/...) de um lote de até 25 e o número da vaga. Quem "
    "já está na vaga vem com acao=PULAR. Quem está só em outras vagas vem com "
    "acao=ANALISAR: a mesma pessoa pode participar de várias vagas, então analise e "
    "cadastre normalmente.",
    {
        "vaga_id": VAGA_ID,
        "linkedin_urls": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": LOTE_LINKEDIN,
            "description": f"URLs de perfil do LinkedIn, até {LOTE_LINKEDIN} por vez.",
        },
    },
    required=("vaga_id", "linkedin_urls"),
    read_only=True,
)
def verificar_candidatos(ctx: Context, args: dict) -> dict:
    job = _job(ctx, args["vaga_id"])
    urls = args["linkedin_urls"]
    if not isinstance(urls, list):
        raise ToolError("linkedin_urls deve ser uma lista.")
    if len(urls) > LOTE_LINKEDIN:
        raise ToolError(
            f"Mande no máximo {LOTE_LINKEDIN} perfis por vez — lotes pequenos, no ritmo de "
            "uma pessoa, para não chamar a atenção do LinkedIn."
        )
    visiveis = visible_candidates(ctx.user)
    resultado = []
    for url in urls:
        candidate = find_by_linkedin(visiveis, str(url))
        item = {"linkedin_url": canonical_linkedin_url(str(url))}
        links = []
        if candidate is not None:
            links = list(candidate.job_links.filter(job__user=ctx.user).select_related("job"))
            item.update({"candidato_id": candidate.id, "nome": candidate.name})
        na_vaga = next((link for link in links if link.job_id == job.id), None)
        item["ja_na_vaga"] = na_vaga is not None
        item["acao"] = "PULAR" if na_vaga is not None else "ANALISAR"
        if na_vaga is not None:
            item["nesta_vaga"] = _link_info(na_vaga)
        outras = [_link_info(link) for link in links if link.job_id != job.id]
        if outras:
            item["outras_vagas"] = outras
        resultado.append(item)
    return {
        "numero_vaga": job.id,
        "total": len(resultado),
        "pular": sum(1 for r in resultado if r["acao"] == "PULAR"),
        "analisar": sum(1 for r in resultado if r["acao"] == "ANALISAR"),
        "perfis": resultado,
    }


@tool(
    "buscar_candidatos",
    "Buscar no banco de talentos",
    "Procura no banco de talentos do site por palavras (nome, cargo, empresa, skills, "
    "tecnologias, resumo — todas as palavras precisam aparecer), local e senioridade. "
    "Use para achar no banco gente que serve para uma vaga antes de ir ao LinkedIn. "
    f"{POR_PAGINA_BANCO} por página; peça a seguinte (`pagina`) se precisar. Quem servir "
    "do banco NÃO é vinculado direto: mostre os nomes com a nota que daria e pergunte "
    "'posso vincular à vaga?'; só então use registrar_candidato.",
    {
        "texto": _texto("Palavras, ex.: 'python django aws'."),
        "localizacao": _texto("Trecho do local."),
        "senioridade": _texto("Trecho da senioridade."),
        "excluir_vaga_id": {
            **VAGA_ID,
            "description": "Deixa de fora quem já está nesta vaga.",
        },
        "pagina": {"type": "integer", "minimum": 1, "description": "Página, a partir de 1."},
    },
    read_only=True,
)
def buscar_candidatos(ctx: Context, args: dict) -> dict:
    qs = visible_candidates(ctx.user)
    for termo in _as_text(args.get("texto")).replace(",", " ").split()[:10]:
        qs = qs.filter(
            Q(name__icontains=termo)
            | Q(current_title__icontains=termo)
            | Q(current_company__icontains=termo)
            | Q(skills__icontains=termo)
            | Q(technologies__icontains=termo)
            | Q(summary__icontains=termo)
            | Q(certifications__icontains=termo)
        )
    if args.get("localizacao"):
        qs = qs.filter(location__icontains=_as_text(args["localizacao"]))
    if args.get("senioridade"):
        qs = qs.filter(seniority__icontains=_as_text(args["senioridade"]))
    if args.get("excluir_vaga_id"):
        job = _job(ctx, args["excluir_vaga_id"])
        qs = qs.exclude(job_links__job=job)
    total = qs.count()
    total_paginas = max(1, -(-total // POR_PAGINA_BANCO))
    pagina = min(max(1, int(args.get("pagina") or 1)), total_paginas)
    inicio = (pagina - 1) * POR_PAGINA_BANCO
    itens = []
    for c in qs.order_by("-updated_at", "-id")[inicio : inicio + POR_PAGINA_BANCO]:
        itens.append(
            {
                **_candidate_summary(c),
                "skills": c.skills[:300],
                "tecnologias": c.technologies[:300],
                "anos_experiencia": _decimal(c.experience_time),
            }
        )
    return {
        "total": total,
        "pagina": pagina,
        "total_paginas": total_paginas,
        "candidatos": itens,
    }


@tool(
    "ver_candidato",
    "Ver candidato",
    "Perfil completo de um candidato do banco, pelo candidato_id ou pela URL do "
    "LinkedIn, com as vagas em que está, nota, etapa e parecer de cada uma.",
    {
        "candidato_id": CANDIDATO_ID,
        "linkedin_url": _texto("URL do perfil, se não souber o candidato_id."),
    },
    read_only=True,
)
def ver_candidato(ctx: Context, args: dict) -> dict:
    if args.get("candidato_id"):
        candidate = _candidate(ctx, args["candidato_id"])
    elif args.get("linkedin_url"):
        candidate = find_by_linkedin(visible_candidates(ctx.user), args["linkedin_url"])
        if candidate is None:
            raise ToolError("Nenhum candidato do banco com esse LinkedIn.")
    else:
        raise ToolError("Informe candidato_id ou linkedin_url.")
    vinculos = []
    for link in candidate.job_links.filter(job__user=ctx.user).select_related("job"):
        vinculos.append(
            {
                **_link_info(link),
                "status_vaga": link.job.get_status_display(),
                "parecer": link.parecer,
                "tipo_parecer": link.parecer_type,
                "pronto_em": link.ready_at.isoformat() if link.ready_at else None,
            }
        )
    return {**_candidate_full(candidate), "vagas": vinculos}


CANDIDATE_FIELDS = {
    "nome": "name",
    "cargo_atual": "current_title",
    "empresa_atual": "current_company",
    "localizacao": "location",
    "resumo": "summary",
    "skills": "skills",
    "tecnologias": "technologies",
    "idiomas": "languages",
    "certificacoes": "certifications",
    "senioridade": "seniority",
    "anos_experiencia": "experience_time",
    "tempo_medio_por_empresa": "average_tenure",
}

CANDIDATE_PROPERTIES = {
    "linkedin_url": _texto(
        "URL do PERFIL (https://www.linkedin.com/in/...), aberta no perfil — não a da "
        "página de busca. É o que identifica o candidato."
    ),
    "nome": _texto("Nome completo."),
    "cargo_atual": _texto("Cargo atual."),
    "empresa_atual": _texto("Empresa atual."),
    "localizacao": _texto("Cidade/UF ou país."),
    "resumo": _texto("Resumo da trajetória, em poucas linhas."),
    "skills": _lista("Competências."),
    "tecnologias": _lista("Linguagens, frameworks, ferramentas."),
    "idiomas": _lista("Idiomas e nível."),
    "certificacoes": _lista("Certificações."),
    "senioridade": _texto(
        "Trainee (0-1 ano), Junior (1-2), Pleno (2-5), Senior (5-8) ou Especialista (8+), "
        "contando só experiência em tecnologia."
    ),
    "anos_experiencia": {"type": ["number", "null"], "minimum": 0, "maximum": 99.9},
    "tempo_medio_por_empresa": {
        "type": ["number", "null"],
        "minimum": 0,
        "maximum": 99.9,
        "description": "Média de permanência por empresa, em anos.",
    },
}


def _check_score(valor) -> int | None:
    if valor is None:
        return None
    # 85.0 é 85; 85.5 não é nota do site, que guarda inteiro.
    if isinstance(valor, float) and valor.is_integer():
        valor = int(valor)
    if isinstance(valor, bool) or not isinstance(valor, int) or not 0 <= valor <= 100:
        raise ToolError("nota deve ser um inteiro de 0 a 100.")
    return valor


@tool(
    "registrar_candidato",
    "Registrar candidato",
    "Cadastra um candidato encontrado (ou completa o cadastro de quem já está no banco, "
    "reconhecido pelo LinkedIn) e, com `vaga_id`, vincula à vaga com a nota e a "
    "justificativa. Nunca duplica: o mesmo LinkedIn é sempre o mesmo candidato. Se ele JÁ "
    "está nesta vaga, a nota, a justificativa e a etapa de lá NÃO mudam — só o perfil é "
    "atualizado; nesse caso mande apenas os campos do perfil que mudaram de forma "
    "relevante (cargo, empresa, novas skills ou tecnologias), não o perfil inteiro de novo. "
    "Para mudar nota ou etapa depois, use atualizar_candidato_na_vaga.",
    {
        **CANDIDATE_PROPERTIES,
        "vaga_id": {
            **VAGA_ID,
            "description": "Vaga em que o candidato entra. Sem ela, "
            "o candidato só vai para o banco de talentos.",
        },
        "nota": {
            **NOTA,
            "description": NOTA["description"]
            + " Obrigatória quando o candidato entra na vaga agora.",
        },
        "justificativa": _texto(
            "Uma frase curta (até ~150 caracteres) com os principais pontos de aderência."
        ),
        "etapa": {
            "type": "string",
            "enum": PIPELINE,
            "description": f"Etapa inicial, se a recrutadora pediu: {_PIPELINE_TXT}.",
        },
    },
    required=("linkedin_url",),
)
def registrar_candidato(ctx: Context, args: dict) -> dict:
    job = _job(ctx, args["vaga_id"]) if args.get("vaga_id") else None
    nota = _check_score(args.get("nota"))
    if args.get("etapa") and args["etapa"] not in PIPELINE:
        raise ToolError(f"etapa inválida. Use uma destas: {_PIPELINE_TXT}.")

    # Decide antes de gravar qualquer coisa se o candidato já está na vaga: é isso que diz
    # se a nota é obrigatória, e um erro aqui não pode deixar o perfil meio atualizado.
    existente = find_by_linkedin(visible_candidates(ctx.user), str(args.get("linkedin_url", "")))
    ja_na_vaga = None
    if job is not None and existente is not None:
        ja_na_vaga = CandidateJob.objects.filter(job=job, candidate=existente).first()
    if job is not None and ja_na_vaga is None and nota is None:
        raise ToolError("Para colocar o candidato na vaga, mande a nota (0 a 100).")

    dados = {"linkedin_url": args.get("linkedin_url", "")}
    for arg, campo in CANDIDATE_FIELDS.items():
        if arg in args:
            valor = args[arg]
            dados[campo] = valor if campo in DECIMAL_FIELDS else _as_text(valor)
    try:
        candidate, criado, mudaram = upsert_candidate(ctx.user, dados)
    except ValueError as exc:
        raise ToolError(str(exc))

    resposta = {
        "candidato_id": candidate.id,
        "nome": candidate.name,
        "linkedin_url": candidate.linkedin_url,
        "candidato_novo": criado,
        "campos_atualizados": [arg for arg, campo in CANDIDATE_FIELDS.items() if campo in mudaram],
    }
    if job is None:
        return resposta

    if ja_na_vaga is not None:
        resposta["vaga"] = {
            "numero_vaga": job.id,
            "vinculo_novo": False,
            "nota": ja_na_vaga.adherence_score,
            "etapa": ja_na_vaga.pipeline_status,
        }
        resposta["aviso"] = (
            "O candidato já estava nesta vaga: nota, justificativa e etapa foram mantidas; "
            "só o perfil foi atualizado."
        )
        return resposta

    link, _, _ = link_candidate_to_job(
        job,
        candidate,
        score=nota,
        justification=_as_text(args["justificativa"]) if "justificativa" in args else None,
        pipeline_status=args.get("etapa") or None,
    )
    resposta["vaga"] = {
        "numero_vaga": job.id,
        "vinculo_novo": True,
        "nota": link.adherence_score,
        "etapa": link.pipeline_status,
    }
    return resposta


@tool(
    "atualizar_candidato_na_vaga",
    "Atualizar candidato na vaga",
    "Muda o que é do candidato naquela vaga: etapa do funil, nota, justificativa ou "
    'parecer. Só os campos enviados mudam; etapa "" tira o candidato de qualquer etapa. '
    "ANTES de chamar, mostre à recrutadora o antes e depois (ex.: 'Etapa: Primeiro contato "
    "→ Entrevista') e só chame quando ela confirmar. Parecer: escreva, mostre o texto "
    "inteiro e grave só depois que ela aprovar (ajuste o que ela pedir antes).",
    {
        "vaga_id": VAGA_ID,
        "candidato_id": CANDIDATO_ID,
        "etapa": {
            "type": "string",
            "enum": [*PIPELINE, ""],
            "description": f"Etapa do funil: {_PIPELINE_TXT}.",
        },
        "nota": NOTA,
        "justificativa": _texto("Frase curta com os pontos de aderência."),
        "parecer": _texto(
            "Parecer para o gestor/cliente, em português, tom profissional, sem gerúndio."
        ),
        "tipo_parecer": {
            "type": "string",
            "enum": PARECER,
            "description": "RESUMIDO (1 parágrafo), COMPLETO (2) ou ROBUSTO (4).",
        },
    },
    required=("vaga_id", "candidato_id"),
    idempotent=True,
)
def atualizar_candidato_na_vaga(ctx: Context, args: dict) -> dict:
    job = _job(ctx, args["vaga_id"])
    link = (
        CandidateJob.objects.select_related("candidate", "job")
        .filter(job=job, candidate_id=args["candidato_id"])
        .first()
    )
    if link is None:
        raise ToolError(
            f"O candidato {args['candidato_id']} não está na vaga {job.id}. "
            "Para incluir, use registrar_candidato com vaga_id."
        )
    mudaram = []
    if "etapa" in args:
        if args["etapa"] not in (*PIPELINE, ""):
            raise ToolError(f"etapa inválida. Use uma destas: {_PIPELINE_TXT}.")
        link.pipeline_status = args["etapa"]
        mudaram.append("etapa")
    if "nota" in args:
        link.adherence_score = _check_score(args["nota"])
        mudaram.append("nota")
    if "justificativa" in args:
        link.technical_justification = _as_text(args["justificativa"])
        mudaram.append("justificativa")
    if "parecer" in args:
        link.parecer = _as_text(args["parecer"])
        mudaram.append("parecer")
        if "tipo_parecer" not in args and link.parecer and not link.parecer_type:
            link.parecer_type = CandidateJob.ParecerType.COMPLETO
    if "tipo_parecer" in args:
        if args["tipo_parecer"] not in PARECER:
            raise ToolError("tipo_parecer deve ser RESUMIDO, COMPLETO ou ROBUSTO.")
        link.parecer_type = args["tipo_parecer"]
        mudaram.append("tipo_parecer")
    if not mudaram:
        raise ToolError("Nada para mudar: mande etapa, nota, justificativa ou parecer.")
    link.save()
    return {
        "campos_alterados": mudaram,
        **_candidate_summary(link.candidate),
        **_link_info(link),
        "parecer": link.parecer,
        "tipo_parecer": link.parecer_type,
        "pronto_em": link.ready_at.isoformat() if link.ready_at else None,
    }
