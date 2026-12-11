"""URL de perfil do LinkedIn na forma canônica, para reconhecer o mesmo candidato.

O mesmo perfil chega escrito de muitos jeitos: com e sem `www`, por subdomínio de país
(`br.linkedin.com`), com barra no fim, com `?miniProfileUrn=...` grudado pela tela de
busca, em caixa diferente. Comparar a string crua deixaria passar o mesmo candidato duas
vezes — que é justamente o que o conector MCP precisa impedir.

Regra pura: não importa Django.
"""

from urllib.parse import unquote, urlsplit

_HOSTS_LINKEDIN = ("linkedin.com",)


def linkedin_slug(url: str) -> str:
    """O identificador do perfil (`/in/<slug>`) em minúsculas, ou "" se não for um.

    >>> linkedin_slug("https://br.linkedin.com/in/Joao-Silva-123/?trk=x")
    'joao-silva-123'
    """
    if not url:
        return ""
    texto = url.strip()
    if "://" not in texto:
        texto = "https://" + texto.lstrip("/")
    partes = urlsplit(texto)
    host = (partes.hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in _HOSTS_LINKEDIN):
        return ""
    segmentos = [s for s in partes.path.split("/") if s]
    if len(segmentos) < 2 or segmentos[0].lower() != "in":
        return ""
    return unquote(segmentos[1]).strip().lower()


def canonical_linkedin_url(url: str) -> str:
    """`https://www.linkedin.com/in/<slug>` para perfil do LinkedIn; o resto, só aparado.

    Endereço que não é perfil (`/company/...`, outro site) volta como veio, sem as pontas
    em branco: melhor guardar o que a recrutadora mandou do que inventar uma forma.
    """
    slug = linkedin_slug(url)
    if not slug:
        return (url or "").strip()
    return f"https://www.linkedin.com/in/{slug}"
