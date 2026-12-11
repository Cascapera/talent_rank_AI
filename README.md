# Talent Rank AI — recruiting pipeline with an MCP connector for ChatGPT and Claude

Django app where a technical recruiter keeps jobs, a talent pool and each candidate's pipeline per job. The AI side lives in the recruiter's own assistant (ChatGPT or Claude), connected through an **MCP server with OAuth 2.1**: the assistant reads a job by its number, searches LinkedIn, scores candidates and writes the assessment, and the app stores what it sends.

[![CI](https://github.com/Cascapera/talent_rank_AI/actions/workflows/ci.yml/badge.svg)](https://github.com/Cascapera/talent_rank_AI/actions/workflows/ci.yml)
[![Python 3.10](https://img.shields.io/badge/python-3.10-blue.svg)](https://www.python.org/downloads/)
[![Django](https://img.shields.io/badge/django-5.2-green.svg)](https://www.djangoproject.com/)

---

## Why the app no longer calls a model

Until December 2026 the app sent résumé PDFs to Google Gemini for extraction, scoring and assessments. That code is gone. The recruiter already works inside ChatGPT or Claude, so the assistant does the reading and judging there, and the score it sends is the score that counts. The app keeps the data, prevents duplicates and enforces the rules the assistant must follow.

---

## Features

- Jobs with a visible number (`Nº 42`), status, must-have / nice-to-have / undesirable skills and a rule-based boolean search for LinkedIn Recruiter
- Talent pool with filters (PostgreSQL `unaccent`, seniority, technologies, languages, minimum fit)
- Pipeline per candidate and job: first contact → responded → interview → technical interview → sent to manager → candidate ready → sent to client → hired
- Assessment (parecer) shown on the job page, written by the assistant and approved by the recruiter before saving
- **"Conectar IA" page** (`/conectar-ia/`) with the connector URL, setup steps for Claude and ChatGPT, and the list of active connections with a disconnect button
- Single session per user, plans FREE / BASIC / PREMIUM (PREMIUM shares the talent pool)

---

## MCP server (`mcp_server/`)

- **Transport:** Streamable HTTP at `POST /mcp`, stateless, JSON responses; protocol versions 2025-11-25, 2025-06-18 and 2025-03-26
- **Authorization:** own OAuth 2.1 server — protected resource metadata (RFC 9728), authorization server metadata (RFC 8414), dynamic client registration (RFC 7591) limited to the Claude and ChatGPT callbacks, PKCE S256, `resource` indicators (RFC 8707), `iss` in the response (RFC 9207), rotating refresh tokens with reuse detection. Tokens are stored only as SHA-256
- **Tools:**

| Tool | What it does |
|------|--------------|
| `listar_vagas` | Jobs filtered by keyword, title and status, 10 per page |
| `ver_vaga` | Compact job summary with candidate counts per stage |
| `criar_vaga` | Creates a job from a pasted description, after a summary the recruiter confirms |
| `atualizar_vaga` | Changes a job after showing before → after |
| `listar_candidatos_da_vaga` | Candidates of a job, 10 per page, optional stage filter |
| `verificar_candidatos` | Up to 25 LinkedIn URLs: which ones are already in this job |
| `buscar_candidatos` | Talent pool search, 50 per page; linking asks first |
| `ver_candidato` | Full candidate profile and the jobs they are in |
| `registrar_candidato` | Saves the profile and links it to the job with the assistant's score; never overwrites an existing score |
| `atualizar_candidato_na_vaga` | Stage, score, justification or assessment, after the recruiter confirms |

Writes and errors are logged in `ToolCall`. The scoring rubric and the confirmation rules travel to the assistant in the `initialize` instructions.

### Settings

| Variable | Default | Purpose |
|----------|---------|---------|
| `MCP_PUBLIC_URL` | request host | Public base URL used in OAuth metadata (set it in production) |
| `MCP_ACCESS_TOKEN_TTL_SECONDS` | 3600 | Access token lifetime |
| `MCP_REFRESH_TOKEN_TTL_SECONDS` | 90 days | Refresh token lifetime |
| `MCP_REGISTRATIONS_PER_HOUR` | 30 | Client registrations per IP |

---

## Architecture

```
ChatGPT / Claude ──MCP + OAuth──▶ mcp_server (tools, OAuth)
Browser ─────────────session────▶ core (views, forms)
                                     │
                       core/services · core/domain
                                     │
                                PostgreSQL
```

Views handle HTTP only; `core/services/candidates.py` holds the candidate upsert, the LinkedIn dedupe and the job link, shared by the site and the MCP tools; `core/domain/` holds pure rules (boolean search, LinkedIn URL canonicalization, normalization).

---

## Observability

`GET /metrics` serves Prometheus text format. When `METRICS_TOKEN` is set, the request must carry it in `X-Metrics-Token` or `Authorization: Bearer <token>`; otherwise the endpoint answers 401.

With `DJANGO_DEBUG` off (the default) the app refuses to start without `DJANGO_SECRET_KEY` and turns on secure cookies, SSL redirect and HSTS.

---

## Testing & Code Quality

```bash
pytest            # core + mcp_server, coverage ≥ 78%
ruff check .
ruff format --check .
```

CI runs lint and tests on Python 3.10, 3.12 and 3.13; CD deploys after a green CI on `main`.

---

## Running Locally

Requirements: Python 3.10 and PostgreSQL.

```
DJANGO_SECRET_KEY=your_secret_key
DJANGO_DEBUG=True
ALLOWED_HOSTS=localhost,127.0.0.1

POSTGRES_DB=talent_query
POSTGRES_USER=talent_query
POSTGRES_PASSWORD=talent_query
POSTGRES_HOST=localhost
POSTGRES_PORT=5432
```

```bash
python -m venv .venv
.venv\Scripts\Activate.ps1   # Windows
# source .venv/bin/activate   # Linux/macOS

pip install -r requirements.txt
python manage.py migrate
python manage.py runserver
```

---

## Deployment

Production runs in Docker (`Dockerfile`, `docker-compose.yml`) on a VPS behind a reverse proxy that terminates TLS. Environment variables live in the server's `.env`, never in the repository.

---

## Additional documentation

- [CONTRIBUTING.md](CONTRIBUTING.md) — contributing and standards

---

## Notes

- The app itself never accesses LinkedIn. The recruiter's assistant browses it in the recruiter's own session and sends the results through the connector.
