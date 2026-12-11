import pytest
from django.core.cache import cache


@pytest.fixture(autouse=True)
def _cache_limpo():
    """O limite de registro por IP vive no cache (em arquivo): não pode vazar entre testes."""
    cache.clear()
    yield
    cache.clear()
