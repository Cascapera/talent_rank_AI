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
