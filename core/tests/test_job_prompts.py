"""Golden tests da busca booleana (R-16).

**A string produzida é contrato.** A descrição vai direto no prompt do LLM: mudar uma
palavra, uma ordem ou um `-` muda o resultado do ranking de todos os candidatos. A busca
booleana é o texto que a recrutadora cola no LinkedIn Recruiter.

Os valores esperados abaixo foram **capturados da implementação antiga**, quando as duas
funções ainda moravam em `views.py`, e colados aqui literalmente. É o que prova que a
mudança de camada não mexeu em um byte.

Rodam **sem banco e sem HTTP** — nem `django_db`, nem client. É o ponto de mover para
`domain/`: a regra passa a ser testável sozinha.
"""

from types import SimpleNamespace

from core.domain.boolean_search import build_boolean_search, build_boolean_search_from

VAGA_COMPLETA = {
    "title": "Desenvolvedor Backend",
    "summary": "Time de plataforma",
    "seniority": "Senior",
    "location": "São Paulo",
    "stack": "Python",
    "department": "Tecnologia",
    "contract_type": "CLT",
    "language": "Inglês",
    "must_have": "Django, K8s",
    "nice_to_have": "React, AWS",
    "undesirable": "PHP",
    "notes": "Remoto 2x",
}

VAGA_VAZIA = dict.fromkeys(VAGA_COMPLETA, "") | {"title": "Dev"}

# --- capturados da implementação de views.py, antes do R-16 ---

BUSCA_COMPLETA = (
    '"Desenvolvedor Backend" AND "Python" AND "Senior" AND "São Paulo" AND "Tecnologia" '
    'AND "Django" AND ("K8s" OR "kubernetes") '
    'AND (("React" OR "reactjs") OR ("AWS" OR "amazon web services")) '
    'AND NOT ("PHP")'
)

BUSCA_VAZIA = '"Dev"'


def _campos_da_busca(campos: dict) -> dict:
    usados = (
        "title",
        "stack",
        "seniority",
        "location",
        "department",
        "must_have",
        "nice_to_have",
        "undesirable",
    )
    return {k: campos[k] for k in usados}


class TestBooleanSearch:
    def test_full_job_matches_the_golden_byte_for_byte(self):
        assert build_boolean_search(**_campos_da_busca(VAGA_COMPLETA)) == BUSCA_COMPLETA

    def test_only_the_title_produces_a_single_quoted_term(self):
        assert build_boolean_search(**_campos_da_busca(VAGA_VAZIA)) == BUSCA_VAZIA

    def test_adapter_produces_the_same_string(self):
        vaga = SimpleNamespace(**VAGA_COMPLETA)

        assert build_boolean_search_from(vaga) == BUSCA_COMPLETA

    def test_synonyms_are_expanded(self):
        """`K8s` vira `("K8s" OR "kubernetes")` — o dicionário unificado no R-13."""
        resultado = build_boolean_search(title="", must_have="K8s")

        assert resultado == '("K8s" OR "kubernetes")'

    def test_must_have_terms_are_joined_with_and(self):
        resultado = build_boolean_search(title="", must_have="Django, Flask")

        assert resultado == '"Django" AND "Flask"'

    def test_nice_to_have_terms_are_joined_with_or(self):
        resultado = build_boolean_search(title="", nice_to_have="Django, Flask")

        assert resultado == '("Django" OR "Flask")'

    def test_undesirable_terms_go_into_a_not_group(self):
        resultado = build_boolean_search(title="", undesirable="PHP, Delphi")

        assert resultado == 'NOT ("PHP" OR "Delphi")'

    def test_everything_empty_produces_an_empty_string(self):
        assert build_boolean_search() == ""
