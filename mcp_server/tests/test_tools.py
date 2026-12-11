"""Ferramentas do conector, chamadas direto (o transporte já tem teste em test_oauth)."""

import pytest

from core.models import Job
from mcp_server.tools import TOOLS, Context


def call(user, ferramenta, **args):
    return TOOLS[ferramenta].handler(Context(user=user, base_url="https://talentrankai.com"), args)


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


# --- atualizar_vaga ---------------------------------------------------------------


def test_atualizar_muda_so_o_que_veio(user):
    job = Job.objects.create(user=user, title="Dev", stack="Python", salary_min=10000)
    r = call(user, "atualizar_vaga", vaga_id=job.id, salario_min=12000, salario_max=15000)
    job.refresh_from_db()
    assert r["campos_alterados"] == ["salario_min", "salario_max"]
    assert (job.salary_min, job.salary_max, job.stack) == (12000, 15000, "Python")


def test_atualizar_limpa_campo_com_texto_vazio(user):
    job = Job.objects.create(user=user, title="Dev", stack="Python")
    call(user, "atualizar_vaga", vaga_id=job.id, stack="")
    job.refresh_from_db()
    assert job.stack == ""


def test_encerrar_e_reabrir(user):
    job = Job.objects.create(user=user, title="Dev")
    call(user, "atualizar_vaga", vaga_id=job.id, status="CLOSED")
    assert Job.objects.get(id=job.id).status == Job.Status.CLOSED
    call(user, "atualizar_vaga", vaga_id=job.id, status="OPEN")
    assert Job.objects.get(id=job.id).status == Job.Status.OPEN


def test_salvar_busca_booleana(user):
    job = Job.objects.create(user=user, title="Dev")
    r = call(user, "atualizar_vaga", vaga_id=job.id, busca_booleana='"python" AND django')
    assert r["busca_booleana"] == '"python" AND django'


def test_atualizar_invalido_nao_grava(user):
    from mcp_server.tools import ToolError

    job = Job.objects.create(user=user, title="Dev", stack="Python")
    for args in ({"status": "FECHADA"}, {"titulo": ""}, {"prazo": "amanhã"}):
        with pytest.raises(ToolError):
            call(user, "atualizar_vaga", vaga_id=job.id, stack="Java", **args)
    assert Job.objects.get(id=job.id).stack == "Python"


def test_atualizar_vaga_de_outra_recrutadora(user, django_user_model):
    from mcp_server.tools import ToolError

    outra = django_user_model.objects.create_user(username="outra", password="x" * 12)
    job = Job.objects.create(user=outra, title="Dela")
    with pytest.raises(ToolError):
        call(user, "atualizar_vaga", vaga_id=job.id, status="CLOSED")
    assert Job.objects.get(id=job.id).status == Job.Status.OPEN


# --- listar_candidatos_da_vaga ----------------------------------------------------


@pytest.fixture
def vaga_com_25(user):
    from core.models import Candidate, CandidateJob

    job = Job.objects.create(user=user, title="Dev")
    for i in range(25):
        c = Candidate.objects.create(user=user, name=f"C{i}", linkedin_url=f"https://x/{i}")
        CandidateJob.objects.create(
            job=job,
            candidate=c,
            adherence_score=i * 4,
            pipeline_status="ENTREVISTA" if i % 5 == 0 else "",
        )
    return job


def test_lista_de_10_em_10_pela_maior_nota(user, vaga_com_25):
    p1 = call(user, "listar_candidatos_da_vaga", vaga_id=vaga_com_25.id)
    assert (p1["total"], p1["pagina"], p1["total_paginas"]) == (25, 1, 3)
    assert [c["nota"] for c in p1["candidatos"]] == [96, 92, 88, 84, 80, 76, 72, 68, 64, 60]
    p3 = call(user, "listar_candidatos_da_vaga", vaga_id=vaga_com_25.id, pagina=3)
    assert len(p3["candidatos"]) == 5
    # Página além do fim cai na última em vez de vir vazia.
    assert call(user, "listar_candidatos_da_vaga", vaga_id=vaga_com_25.id, pagina=9)["pagina"] == 3


def test_filtro_por_etapa_e_opcional(user, vaga_com_25):
    r = call(user, "listar_candidatos_da_vaga", vaga_id=vaga_com_25.id, etapa="ENTREVISTA")
    assert r["total"] == 5
    assert {c["etapa"] for c in r["candidatos"]} == {"ENTREVISTA"}


# --- verificar_candidatos ---------------------------------------------------------


def test_so_pula_quem_ja_esta_na_mesma_vaga(user):
    from core.models import Candidate, CandidateJob

    vaga = Job.objects.create(user=user, title="Dev")
    outra_vaga = Job.objects.create(user=user, title="QA")
    na_vaga = Candidate.objects.create(
        user=user, name="Ana", linkedin_url="https://www.linkedin.com/in/ana-souza/"
    )
    so_em_outra = Candidate.objects.create(
        user=user, name="Bia", linkedin_url="https://linkedin.com/in/bia"
    )
    CandidateJob.objects.create(job=vaga, candidate=na_vaga, adherence_score=80)
    CandidateJob.objects.create(job=outra_vaga, candidate=so_em_outra, adherence_score=70)

    r = call(
        user,
        "verificar_candidatos",
        vaga_id=vaga.id,
        linkedin_urls=[
            "br.linkedin.com/in/Ana-Souza?trk=busca",  # mesma Ana, escrita diferente
            "https://www.linkedin.com/in/bia/",
            "https://www.linkedin.com/in/carlos",
        ],
    )
    ana, bia, carlos = r["perfis"]
    assert (r["pular"], r["analisar"]) == (1, 2)
    assert ana["acao"] == "PULAR" and ana["nesta_vaga"]["nota"] == 80
    assert bia["acao"] == "ANALISAR" and bia["outras_vagas"][0]["numero_vaga"] == outra_vaga.id
    assert carlos["acao"] == "ANALISAR" and "candidato_id" not in carlos
    assert carlos["linkedin_url"] == "https://www.linkedin.com/in/carlos"


def test_lote_de_no_maximo_25(user):
    from mcp_server.tools import ToolError

    vaga = Job.objects.create(user=user, title="Dev")
    urls = [f"https://www.linkedin.com/in/p{i}" for i in range(26)]
    with pytest.raises(ToolError, match="25"):
        call(user, "verificar_candidatos", vaga_id=vaga.id, linkedin_urls=urls)
    assert (
        call(user, "verificar_candidatos", vaga_id=vaga.id, linkedin_urls=urls[:25])["total"] == 25
    )


# --- buscar_candidatos ------------------------------------------------------------


def test_banco_de_50_em_50_e_deixa_de_fora_quem_ja_esta_na_vaga(user):
    from core.models import Candidate, CandidateJob

    vaga = Job.objects.create(user=user, title="Dev")
    for i in range(60):
        c = Candidate.objects.create(
            user=user,
            name=f"C{i}",
            linkedin_url=f"https://www.linkedin.com/in/c{i}",
            skills="Python, Django" if i % 2 else "Java",
        )
        if i < 4:
            CandidateJob.objects.create(job=vaga, candidate=c)

    tudo = call(user, "buscar_candidatos")
    assert (tudo["total"], tudo["total_paginas"], len(tudo["candidatos"])) == (60, 2, 50)
    assert len(call(user, "buscar_candidatos", pagina=2)["candidatos"]) == 10

    python = call(user, "buscar_candidatos", texto="python django", excluir_vaga_id=vaga.id)
    # 30 têm Python e Django; 2 deles (C1, C3) já estão na vaga.
    assert python["total"] == 28


# --- ver_candidato ----------------------------------------------------------------


def test_ver_candidato_por_id_ou_linkedin_com_as_vagas(user, django_user_model):
    from core.models import Candidate, CandidateJob
    from mcp_server.tools import ToolError

    c = Candidate.objects.create(
        user=user, name="Ana", linkedin_url="https://www.linkedin.com/in/ana", skills="Python"
    )
    vaga = Job.objects.create(user=user, title="Dev")
    CandidateJob.objects.create(job=vaga, candidate=c, adherence_score=85, parecer="Ótima.")

    por_id = call(user, "ver_candidato", candidato_id=c.id)
    por_url = call(user, "ver_candidato", linkedin_url="linkedin.com/in/Ana/")
    assert por_id == por_url
    assert por_id["skills"] == "Python"
    assert por_id["vagas"][0]["nota"] == 85
    assert por_id["vagas"][0]["parecer"] == "Ótima."

    outra = django_user_model.objects.create_user(username="outra", password="x" * 12)
    dela = Candidate.objects.create(user=outra, name="Dela", linkedin_url="https://x/dela")
    with pytest.raises(ToolError):
        call(user, "ver_candidato", candidato_id=dela.id)


# --- registrar_candidato ----------------------------------------------------------


def _registrar(user, **args):
    return call(user, "registrar_candidato", **args)


def test_candidato_novo_entra_no_banco_e_na_vaga(user):
    from core.models import Candidate, CandidateJob

    vaga = Job.objects.create(user=user, title="Dev")
    r = _registrar(
        user,
        linkedin_url="https://br.linkedin.com/in/Joao-Silva/?trk=x",
        nome="João Silva",
        skills=["Python", "Django"],
        anos_experiencia=6.25,
        vaga_id=vaga.id,
        nota=82,
        justificativa="Python e Django sólidos.",
    )
    c = Candidate.objects.get()
    assert r["candidato_novo"] and r["vaga"]["vinculo_novo"]
    assert c.linkedin_url == "https://www.linkedin.com/in/joao-silva"
    assert c.skills == "Python, Django"
    assert str(c.experience_time) == "6.2"
    link = CandidateJob.objects.get()
    assert (link.adherence_score, link.technical_justification) == (82, "Python e Django sólidos.")


def test_quem_ja_esta_no_banco_nao_duplica_e_vazio_nao_apaga(user):
    from core.models import Candidate

    Candidate.objects.create(
        user=user, name="Ana", linkedin_url="https://linkedin.com/in/ana/", location="SP"
    )
    vaga = Job.objects.create(user=user, title="Dev")
    r = _registrar(
        user,
        linkedin_url="https://www.linkedin.com/in/ana",
        cargo_atual="Tech Lead",
        localizacao="",
        vaga_id=vaga.id,
        nota=70,
    )
    c = Candidate.objects.get()
    assert not r["candidato_novo"] and r["vaga"]["vinculo_novo"]
    assert r["campos_atualizados"] == ["cargo_atual"]
    assert (c.current_title, c.location) == ("Tech Lead", "SP")


def test_ja_na_vaga_mantem_nota_e_etapa_e_atualiza_so_o_perfil(user):
    from core.models import Candidate, CandidateJob

    c = Candidate.objects.create(
        user=user, name="Ana", linkedin_url="https://www.linkedin.com/in/ana", current_company="A"
    )
    vaga = Job.objects.create(user=user, title="Dev")
    CandidateJob.objects.create(
        job=vaga,
        candidate=c,
        adherence_score=75,
        technical_justification="original",
        pipeline_status="ENTREVISTA",
    )
    r = _registrar(
        user,
        linkedin_url="linkedin.com/in/ana",
        empresa_atual="B",
        vaga_id=vaga.id,
        nota=95,
        justificativa="nova",
        etapa="PRIMEIRO_CONTATO",
    )
    link = CandidateJob.objects.get()
    assert (link.adherence_score, link.technical_justification, link.pipeline_status) == (
        75,
        "original",
        "ENTREVISTA",
    )
    assert Candidate.objects.get().current_company == "B"
    assert r["vaga"]["vinculo_novo"] is False and "mantidas" in r["aviso"]


def test_ja_na_vaga_dispensa_a_nota(user):
    from core.models import Candidate, CandidateJob

    c = Candidate.objects.create(
        user=user, name="Ana", linkedin_url="https://www.linkedin.com/in/ana"
    )
    vaga = Job.objects.create(user=user, title="Dev")
    CandidateJob.objects.create(job=vaga, candidate=c, adherence_score=75)
    _registrar(user, linkedin_url="https://www.linkedin.com/in/ana", vaga_id=vaga.id)


def test_vinculo_novo_sem_nota_nao_grava_nada(user):
    from core.models import Candidate
    from mcp_server.tools import ToolError

    vaga = Job.objects.create(user=user, title="Dev")
    with pytest.raises(ToolError, match="nota"):
        _registrar(
            user, linkedin_url="https://www.linkedin.com/in/novo", nome="Novo", vaga_id=vaga.id
        )
    assert not Candidate.objects.exists()


def test_so_banco_sem_vaga_e_candidato_novo_precisa_de_nome(user):
    from mcp_server.tools import ToolError

    assert "vaga" not in _registrar(user, linkedin_url="https://www.linkedin.com/in/x", nome="X")
    with pytest.raises(ToolError):
        _registrar(user, linkedin_url="https://www.linkedin.com/in/y")


# --- atualizar_candidato_na_vaga --------------------------------------------------


@pytest.fixture
def vinculo(user):
    from core.models import Candidate, CandidateJob

    c = Candidate.objects.create(
        user=user, name="Ana", linkedin_url="https://www.linkedin.com/in/ana"
    )
    vaga = Job.objects.create(user=user, title="Dev")
    return CandidateJob.objects.create(job=vaga, candidate=c, adherence_score=70)


def _atualizar(user, vinculo, **args):
    return call(
        user,
        "atualizar_candidato_na_vaga",
        vaga_id=vinculo.job_id,
        candidato_id=vinculo.candidate_id,
        **args,
    )


def test_muda_so_o_que_veio(user, vinculo):
    r = _atualizar(user, vinculo, etapa="ENTREVISTA")
    vinculo.refresh_from_db()
    assert r["campos_alterados"] == ["etapa"]
    assert (vinculo.pipeline_status, vinculo.adherence_score) == ("ENTREVISTA", 70)


def test_candidato_pronto_carimba_a_data(user, vinculo):
    r = _atualizar(user, vinculo, etapa="CANDIDATO_PRONTO")
    assert r["pronto_em"] is not None


def test_parecer_com_tipo(user, vinculo):
    _atualizar(user, vinculo, parecer="Candidata sólida.", tipo_parecer="RESUMIDO")
    vinculo.refresh_from_db()
    assert (vinculo.parecer, vinculo.parecer_type) == ("Candidata sólida.", "RESUMIDO")


def test_candidato_fora_da_vaga_ou_nada_para_mudar(user, vinculo):
    from mcp_server.tools import ToolError

    with pytest.raises(ToolError, match="registrar_candidato"):
        call(
            user,
            "atualizar_candidato_na_vaga",
            vaga_id=vinculo.job_id,
            candidato_id=vinculo.candidate_id + 99,
            etapa="ENTREVISTA",
        )
    with pytest.raises(ToolError, match="Nada para mudar"):
        _atualizar(user, vinculo)
    with pytest.raises(ToolError):
        _atualizar(user, vinculo, nota=101)


# --- busca salva no LinkedIn Recruiter ----------------------------------------------


def test_salvar_e_apagar_link_do_recruiter(user):
    job = Job.objects.create(user=user, title="Dev")
    link = "https://www.linkedin.com/talent/hire/123/discover/recruiterSearch?searchContextId=abc"
    r = call(user, "atualizar_vaga", vaga_id=job.id, busca_recruiter_url=link)
    assert r["busca_recruiter_url"] == link
    assert call(user, "ver_vaga", vaga_id=job.id)["busca_recruiter_url"] == link
    call(user, "atualizar_vaga", vaga_id=job.id, busca_recruiter_url="")
    assert Job.objects.get(id=job.id).recruiter_url == ""


def test_link_do_recruiter_so_do_linkedin(user):
    from mcp_server.tools import ToolError

    job = Job.objects.create(user=user, title="Dev")
    for ruim in (
        "https://evil.com/linkedin.com",
        "http://www.linkedin.com/talent/x",
        "javascript:alert(1)",
        "https://linkedin.com.evil.com/x",
    ):
        with pytest.raises(ToolError):
            call(user, "atualizar_vaga", vaga_id=job.id, busca_recruiter_url=ruim)
    assert Job.objects.get(id=job.id).recruiter_url == ""


def test_instrucoes_perguntam_recruiter_ou_linkedin_normal():
    from mcp_server.views import INSTRUCTIONS

    assert "LinkedIn Recruiter ou pelo LinkedIn normal" in INSTRUCTIONS
    assert "busca_recruiter_url" in INSTRUCTIONS
