"""Candidato: quem a usuária enxerga, como achar pelo LinkedIn e como gravar sem duplicar.

Era espalhado entre `views` (escopo) e a importação por PDF (upsert). A importação saiu
junto com o Gemini; quem cadastra candidato agora é o conector MCP, a LLM da própria
recrutadora, e a regra de "não repetir candidato" mora aqui, num lugar só.
"""

from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from django.db.models import Q

from ..domain.linkedin import canonical_linkedin_url, linkedin_slug
from ..models import Candidate, CandidateJob, Profile

# Campos de texto livre do candidato. `None` nunca chega ao banco neles: vira "".
TEXT_FIELDS = (
    "name",
    "current_title",
    "current_company",
    "location",
    "summary",
    "skills",
    "technologies",
    "languages",
    "certifications",
    "seniority",
)
DECIMAL_FIELDS = ("experience_time", "average_tenure")


def uses_shared_pool(user) -> bool:
    """No plano PREMIUM o banco de talentos é compartilhado (seção 15 do plano)."""
    profile, _ = Profile.objects.get_or_create(user=user)
    return profile.plan == Profile.Plan.PREMIUM


def visible_candidates(user):
    """Candidatos que este usuário enxerga — a MESMA regra da listagem do banco de talentos."""
    if uses_shared_pool(user):
        return Candidate.objects.all()
    return Candidate.objects.filter(user=user)


def find_by_linkedin(queryset, url: str) -> Candidate | None:
    """O candidato do `queryset` com esse perfil do LinkedIn, escrito do jeito que for.

    Compara pelo slug do perfil (`/in/<slug>`), não pela string: o banco tem URLs gravadas
    com e sem barra final, com `br.` na frente e em caixas diferentes, de antes desta regra
    existir. Endereço que não é perfil do LinkedIn cai na comparação exata, sem caixa.
    """
    slug = linkedin_slug(url)
    if not slug:
        texto = (url or "").strip()
        if not texto:
            return None
        return queryset.filter(linkedin_url__iexact=texto).order_by("id").first()

    # O filtro do banco só reduz a lista; quem decide é o slug, porque `icontains` de
    # "/in/ana" também traria "/in/ana-maria".
    variantes = {slug, quote(slug, safe="-_.~")}
    filtro = Q()
    for variante in variantes:
        filtro |= Q(linkedin_url__icontains=f"/in/{variante}")
    for candidate in queryset.filter(filtro).order_by("id"):
        if linkedin_slug(candidate.linkedin_url) == slug:
            return candidate
    return None


def _clean_text(field: str, value) -> str:
    texto = "" if value is None else str(value).strip()
    limite = Candidate._meta.get_field(field).max_length
    return texto[:limite] if limite else texto


def _clean_decimal(value) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        numero = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not numero.is_finite():
        return None
    # max_digits=4, decimal_places=1 no modelo: 0 a 99,9 anos.
    numero = min(max(numero, Decimal("0")), Decimal("99.9"))
    return numero.quantize(Decimal("0.1"))


def upsert_candidate(user, data: dict) -> tuple[Candidate, bool, list[str]]:
    """Cria o candidato ou completa o que já existe. Devolve `(candidato, criado, campos)`.

    `campos` são os que mudaram num candidato existente. Valor vazio não apaga o que já
    está gravado: a LLM manda o que achou no perfil, e um campo que ela não achou desta vez
    não é motivo para perder o que a recrutadora já tinha.
    """
    url = canonical_linkedin_url(data.get("linkedin_url", ""))
    if not url:
        raise ValueError("linkedin_url é obrigatório.")

    limpos: dict = {}
    for field in TEXT_FIELDS:
        if field in data:
            limpos[field] = _clean_text(field, data[field])
    for field in DECIMAL_FIELDS:
        if field in data:
            limpos[field] = _clean_decimal(data[field])

    existente = find_by_linkedin(visible_candidates(user), url)
    if existente is None:
        if not limpos.get("name"):
            raise ValueError("name é obrigatório para cadastrar um candidato novo.")
        novos = {field: limpos.get(field, "") for field in TEXT_FIELDS}
        novos.update({field: limpos.get(field) for field in DECIMAL_FIELDS})
        candidate = Candidate.objects.create(user=user, linkedin_url=_clean_text_url(url), **novos)
        return candidate, True, []

    mudaram = []
    for field, value in limpos.items():
        if value in (None, ""):
            continue
        if getattr(existente, field) != value:
            setattr(existente, field, value)
            mudaram.append(field)
    if mudaram:
        existente.save()
    return existente, False, mudaram


def _clean_text_url(url: str) -> str:
    limite = Candidate._meta.get_field("linkedin_url").max_length
    return url[:limite]


def link_candidate_to_job(
    job,
    candidate,
    *,
    score: int | None = None,
    justification: str | None = None,
    pipeline_status: str | None = None,
) -> tuple[CandidateJob, bool, int | None]:
    """Vincula o candidato à vaga, ou atualiza o vínculo. Devolve `(vínculo, criado, nota_anterior)`.

    `None` em qualquer argumento quer dizer "não mexer"; nota e justificativa só são
    gravadas quando vêm. É o mesmo `save()` do modelo, então "Candidato pronto" continua
    carimbando a data como pela tela.
    """
    link, criado = CandidateJob.objects.get_or_create(job=job, candidate=candidate)
    anterior = None if criado else link.adherence_score
    if score is not None:
        link.adherence_score = score
    if justification is not None:
        link.technical_justification = justification
    if pipeline_status is not None:
        link.pipeline_status = pipeline_status
    link.save()
    return link, criado, anterior
