"""Ferramentas do conector, chamadas direto (o transporte já tem teste em test_oauth)."""

import pytest

from core.models import Job
from mcp_server.tools import TOOLS, Context


def call(user, nome, **args):
    return TOOLS[nome].handler(Context(user=user, base_url="https://talentrankai.com"), args)


# --- listar_vagas -----------------------------------------------------------------


@pytest.fixture
def vagas(user, django_user_model):
    backend = Job.objects.create(
        user=user, title="Desenvolvedor Backend", stack="Python", must_have="Django, AWS"
    )
    front = Job.objects.create(user=user, title="Desenvolvedor Frontend", stack="React")
    fechada = Job.objects.create(
        user=user, title="Backend Java", stack="Java", status=Job.Status.CLOSED
    )
    outra = django_user_model.objects.create_user(username="outra", password="x" * 12)
    Job.objects.create(user=outra, title="Desenvolvedor Backend de outra recrutadora")
    return backend, front, fechada


def _numeros(resultado):
    return [v["numero"] for v in resultado["vagas"]]


def test_sem_filtro_traz_as_abertas_mais_recentes_primeiro(user, vagas):
    backend, front, _ = vagas
    assert _numeros(call(user, "listar_vagas")) == [front.id, backend.id]


def test_todas_inclui_encerradas(user, vagas):
    assert len(call(user, "listar_vagas", status="TODAS")["vagas"]) == 3


def test_palavra_chave_procura_em_tudo_da_vaga_e_exige_todas(user, vagas):
    backend, _, _ = vagas
    # "django" só está nos requisitos; "python" só na stack.
    assert _numeros(call(user, "listar_vagas", palavra_chave="django python")) == [backend.id]
    assert _numeros(call(user, "listar_vagas", palavra_chave="django react")) == []


def test_cargo_procura_so_no_titulo(user, vagas):
    _, front, _ = vagas
    assert _numeros(call(user, "listar_vagas", cargo="frontend")) == [front.id]
    assert _numeros(call(user, "listar_vagas", cargo="react")) == []


def test_so_ve_as_proprias_vagas(user, vagas):
    resultado = call(user, "listar_vagas", status="TODAS", cargo="backend")
    assert all("outra" not in v["titulo"] for v in resultado["vagas"])
    assert resultado["total"] == 2


def test_numero_da_vaga_aparece_no_site(client_logged, vagas):
    backend, _, _ = vagas
    assert f"<strong>{backend.id}</strong>" in client_logged.get("/vagas/").content.decode()
    detalhe = client_logged.get(f"/vagas/{backend.id}/").content.decode()
    assert f"Nº {backend.id}" in detalhe


# --- ver_vaga ---------------------------------------------------------------------


def test_ver_vaga_traz_o_essencial_para_avaliar(user):
    from core.models import Candidate, CandidateJob
    from mcp_server.tools import ToolError

    job = Job.objects.create(
        user=user,
        title="Dev Backend",
        seniority="Senior",
        stack="Python",
        language="Inglês avançado",
        must_have="Django",
        nice_to_have="AWS",
        undesirable="Só freelas",
        boolean_search='"python" AND "django"',
        summary="palavra " * 200,
        salary_min=10000,
        notes="segredo da recrutadora",
    )
    for i, etapa in enumerate(["ENTREVISTA", "ENTREVISTA", ""]):
        c = Candidate.objects.create(user=user, name=f"C{i}", linkedin_url=f"https://x/{i}")
        CandidateJob.objects.create(job=job, candidate=c, pipeline_status=etapa)

    vaga = call(user, "ver_vaga", vaga_id=job.id)

    assert vaga["numero"] == job.id
    assert vaga["idioma"] == "Inglês avançado"
    assert vaga["obrigatorios"] == "Django"
    assert vaga["indesejaveis"] == "Só freelas"
    assert vaga["busca_booleana"] == '"python" AND "django"'
    assert vaga["total_candidatos"] == 3
    assert vaga["candidatos_por_etapa"] == {"Entrevista": 2, "Sem etapa": 1}
    assert vaga["url"] == f"https://talentrankai.com/vagas/{job.id}/"
    assert len(vaga["resumo"]) <= 601 and vaga["resumo"].endswith("…")
    for fora in (
        "salario_min",
        "salario_max",
        "prazo",
        "prioridade",
        "observacoes",
        "departamento",
    ):
        assert fora not in vaga

    with pytest.raises(ToolError):
        call(user, "ver_vaga", vaga_id=job.id + 999)


def test_ver_vaga_de_outra_recrutadora_nao_aparece(user, django_user_model):
    from mcp_server.tools import ToolError

    outra = django_user_model.objects.create_user(username="outra", password="x" * 12)
    job = Job.objects.create(user=outra, title="Dela")
    with pytest.raises(ToolError):
        call(user, "ver_vaga", vaga_id=job.id)


# --- criar_vaga -------------------------------------------------------------------


def test_criar_vaga_com_a_descricao_completa(user):
    descricao = "Empresa X busca dev backend sênior. " * 40
    vaga = call(
        user,
        "criar_vaga",
        titulo="Dev Backend Sênior",
        resumo=descricao,
        senioridade="Senior",
        stack="Python/Django",
        salario_min=12000,
        salario_max=16000,
        tipo_contrato="CLT",
        obrigatorios=["Python", "Django", "PostgreSQL"],
        prazo="2027-01-31",
    )
    job = Job.objects.get(id=vaga["numero"])
    assert job.user == user
    assert job.status == Job.Status.OPEN
    assert job.summary == descricao.strip()  # o texto inteiro fica no site
    assert job.must_have == "Python, Django, PostgreSQL"
    assert (job.salary_min, job.salary_max) == (12000, 16000)
    assert str(job.deadline) == "2027-01-31"
    assert vaga["url"].endswith(f"/vagas/{job.id}/")


@pytest.mark.parametrize(
    "args",
    [
        {"titulo": ""},
        {"titulo": "x" * 201},
        {"titulo": "Dev", "prazo": "31/01/2027"},
        {"titulo": "Dev", "salario_min": 9000, "salario_max": 5000},
    ],
)
def test_criar_vaga_recusa_dado_invalido_sem_criar(user, args):
    from mcp_server.tools import ToolError

    with pytest.raises(ToolError):
        call(user, "criar_vaga", **args)
    assert not Job.objects.exists()
