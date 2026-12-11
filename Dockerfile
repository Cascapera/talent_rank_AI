# Imagem do Talent Rank AI (gunicorn). Quem fala com a internet é o nginx do
# compose (docker/nginx.conf), atrás do Caddy do servidor.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# Os estáticos vão para dentro da imagem e o WhiteNoise os serve. A chave aqui
# só existe para o settings carregar no build: não é usada em runtime.
RUN DJANGO_SECRET_KEY=build-only python manage.py collectstatic --noinput \
    && test -s staticfiles/staticfiles.json

# UID 1000 é o mesmo dono dos PDFs que vieram da Lightsail (ubuntu).
# /app/cache é o FileBasedCache do Django: o collectstatic acima o cria como root,
# e sem o chown o app não grava nele (o limite de cadastro do conector MCP dava 500).
RUN useradd --uid 1000 --create-home app \
    && mkdir -p /app/media /app/cache \
    && chown -R app:app /app/media /app/cache
USER app

EXPOSE 8000

# Mesmos parâmetros do systemd da Lightsail: 1 worker com threads (R-49). As
# importações rodam em threads daemon dentro do worker.
CMD ["gunicorn", "--workers", "1", "--worker-class", "gthread", "--threads", "4", \
     "--bind", "0.0.0.0:8000", "--access-logfile", "-", "talent_query.wsgi:application"]
