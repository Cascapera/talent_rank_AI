"""Testes do R-41: o cadastro manual do banco de talentos responde com redirect.

Os testes de refresh da importação por PDF saíram junto com a importação (o Gemini foi
removido); o que sobrou é o formulário manual, que segue a mesma regra: POST válido
redireciona, POST inválido renderiza com os erros.
"""

import pytest
from django.urls import reverse


pytestmark = pytest.mark.django_db


class TestBancoDeTalentos:
    def test_cadastro_manual_redireciona(self, client_logged):
        resposta = client_logged.post(
            reverse("talent_pool"),
            {"name": "Fulano", "linkedin_url": "https://linkedin.com/in/fulano"},
        )
        assert resposta.status_code == 302

    def test_formulario_invalido_continua_renderizando_com_erro(self, client_logged):
        """Redirect aqui jogaria fora os erros de validação — de propósito não tem."""
        resposta = client_logged.post(reverse("talent_pool"), {"name": ""})
        assert resposta.status_code == 200
        assert "Confira os campos obrigatórios" in resposta.content.decode()
