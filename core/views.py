import hmac
from collections import defaultdict
from urllib.parse import quote, urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import connection
from django.db.models import Count, F, Func, Q
from django.db.models.functions import Lower
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.text import slugify
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from .domain.boolean_search import build_boolean_search_from
from .domain.normalization import normalize
from .filters import collect_filters
from .forms import CandidateForm, JobForm, SignupForm
from .models import Candidate, CandidateJob, Job
from .plans import required_plan
from .services.candidates import uses_shared_pool, visible_candidates

# Filtro do banco de talentos -> campo do modelo Candidate.
# A ORDEM define a ordem dos parâmetros na URL que a usuária vê e compartilha.
_TALENT_POOL_FILTERS = {
    "name": "name",
    "location": "location",
    "seniority": "seniority",
    "company": "current_company",
    "technologies": "technologies",
    "current_title": "current_title",
    "skills": "skills",
    "certifications": "certifications",
    "languages": "languages",
}

# Filtro da tela da vaga -> (campo do CandidateJob, prefixo do alias do unaccent).
# `pipeline_status` e `min_adherence` ficam de fora: não são `icontains`.
_JOB_CANDIDATE_FILTERS = {
    "candidate_seniority": ("candidate__seniority", "seniority"),
    "candidate_location": ("candidate__location", "location"),
    "candidate_name": ("candidate__name", "name"),
    "candidate_language": ("candidate__languages", "language"),
    "candidate_must_have": ("candidate__skills", "skills"),
    "candidate_technologies": ("candidate__technologies", "technologies"),
}

# Ordem completa dos filtros da vaga na querystring, incluindo os dois especiais.
_JOB_FILTERS = (
    "pipeline_status",
    *_JOB_CANDIDATE_FILTERS,
    "min_adherence",
)


def _metrics_token_ok(request) -> bool:
    """Confere o token do /metrics (R-22).

    Aceita `X-Metrics-Token: <token>` e `Authorization: Bearer <token>` — o segundo
    porque o Prometheus manda esse header nativamente (`authorization` no scrape_config)
    e nao exige configurar header customizado.
    """
    esperado = settings.METRICS_TOKEN
    if not esperado:
        # Sem token configurado o endpoint segue aberto: e o passo "expand" do
        # expand-contract, para o deploy nao derrubar um scraper ja existente.
        return True
    enviado = request.headers.get("X-Metrics-Token", "")
    if not enviado:
        autorizacao = request.headers.get("Authorization", "")
        prefixo, _, valor = autorizacao.partition(" ")
        if prefixo.lower() == "bearer":
            enviado = valor.strip()
    # compare_digest e nao `==`: comparacao de string vaza o tamanho do prefixo comum
    # pelo tempo de resposta. Em bytes, e nao em str, porque a versao str aceita so
    # ASCII: um header com acento levantaria TypeError e viraria 500 em vez de 401.
    return hmac.compare_digest(enviado.encode("utf-8"), esperado.encode("utf-8"))


def metrics_view(request):
    """Endpoint Prometheus (texto exposition format)."""
    if not _metrics_token_ok(request):
        # 401 seco, sem redirect para a tela de login: scraper nao segue redirect.
        return HttpResponse("unauthorized", status=401, content_type="text/plain")
    return HttpResponse(generate_latest(), content_type=CONTENT_TYPE_LATEST)


def home(request):
    return render(request, "core/home.html")


# Mesma regra da listagem do banco de talentos; mora em services.candidates para o
# conector MCP enxergar exatamente o que a tela mostra.
_uses_shared_pool = uses_shared_pool
_visible_candidates = visible_candidates


def _apply_unaccent_filter(qs, field: str, term: str, alias_prefix: str):
    if not term:
        return qs
    if connection.vendor != "postgresql":
        return qs.filter(**{f"{field}__icontains": term})
    # R-36: era `_normalize_term`, que não aparava as pontas. Filtrar por " python "
    # com espaço sobrando procurava literalmente " python " no campo e não achava nada.
    normalized = normalize(term)
    alias = f"{alias_prefix}_{field.replace('__', '_')}"
    qs = qs.annotate(**{alias: Lower(Func(F(field), function="unaccent"))})
    return qs.filter(Q(**{f"{field}__icontains": term}) | Q(**{f"{alias}__contains": normalized}))


def signup(request):
    if request.user.is_authenticated:
        return redirect("dashboard")
    if request.method == "POST":
        form = SignupForm(request.POST)
        if form.is_valid():
            form.save()
            return redirect("login")
    else:
        form = SignupForm()
    return render(request, "registration/signup.html", {"form": form})


@login_required
def dashboard(request):
    return render(request, "core/dashboard.html")


@login_required
@required_plan("BASIC")
def jobs(request):
    jobs_qs = Job.objects.filter(user=request.user)
    status = request.GET.get("status", "").strip()
    seniority = request.GET.get("seniority", "").strip()
    location = request.GET.get("location", "").strip()
    department = request.GET.get("department", "").strip()
    title = request.GET.get("title", "").strip()

    if status:
        jobs_qs = jobs_qs.filter(status=status)
    if seniority:
        jobs_qs = jobs_qs.filter(seniority__icontains=seniority)
    if location:
        jobs_qs = jobs_qs.filter(location__icontains=location)
    if department:
        jobs_qs = jobs_qs.filter(department__icontains=department)
    if title:
        jobs_qs = jobs_qs.filter(title__icontains=title)

    context = {
        "jobs": jobs_qs,
        "filters": {
            "status": status,
            "seniority": seniority,
            "location": location,
            "department": department,
            "title": title,
        },
        "status_choices": Job.Status.choices,
    }
    return render(request, "core/jobs.html", context)


@login_required
def search(request):
    return render(request, "core/search.html")


@login_required
@required_plan("BASIC")
def talent_pool(request):
    message = ""
    form = CandidateForm()
    shared_pool = _uses_shared_pool(request.user)

    if request.method == "POST":
        form = CandidateForm(request.POST)
        if form.is_valid():
            linkedin_url = form.cleaned_data["linkedin_url"].strip()
            candidate = Candidate.objects.filter(
                user=request.user, linkedin_url__iexact=linkedin_url
            ).first()
            if candidate:
                changed = False
                for field, value in form.cleaned_data.items():
                    if value in (None, ""):
                        continue
                    if getattr(candidate, field) != value:
                        setattr(candidate, field, value)
                        changed = True
                if changed:
                    candidate.save()
                    messages.success(request, "Candidato atualizado com novos dados.")
                else:
                    messages.info(request, "Nenhuma alteração detectada para esse candidato.")
            else:
                c = form.save(commit=False)
                c.user = request.user
                c.save()
                messages.success(request, "Candidato cadastrado com sucesso.")
            return redirect(request.get_full_path())
        else:
            # Sem redirect aqui de propósito: o formulário precisa voltar com os erros
            # de validação, que um redirect jogaria fora. Reenviar um POST inválido não
            # cria nada, então o refresh é inofensivo.
            message = "Confira os campos obrigatórios."

    filters = collect_filters(request, _TALENT_POOL_FILTERS)

    candidates = (
        Candidate.objects.all() if shared_pool else Candidate.objects.filter(user=request.user)
    )

    for param, campo in _TALENT_POOL_FILTERS.items():
        valor = filters[param]
        if valor:
            candidates = candidates.filter(**{f"{campo}__icontains": valor})

    candidates = candidates.order_by("-updated_at", "-created_at")

    # Paginação: 10 candidatos por página
    paginator = Paginator(candidates, 10)
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)

    context = {
        "form": form,
        "candidates": page_obj,
        "page_obj": page_obj,
        "message": message,
        "shared_pool": shared_pool,
        "filters": filters.values,
        "query_string": filters.query_string,
    }
    return render(request, "core/talent_pool.html", context)


@login_required
@required_plan("BASIC")
def resume_download(request, candidate_id: int):
    """R-23: entrega o PDF do curriculo por rota autenticada.

    Antes disto o arquivo saia do Nginx direto de `/media/`, **sem passar pelo Django**:
    quem tivesse a URL baixava, logado ou nao, para sempre — inclusive depois de um
    candidato pedir exclusao. E dado pessoal (LGPD). O nome tem um `uuid4`, entao ninguem
    enumerava; o risco e a URL vazar em log, referrer ou backup.

    Nao e so protecao: o app e de onde a recrutadora recupera o PDF quando perde da
    propria maquina, entao o download precisa existir de verdade — vai como **anexo**.

    404 e nao 403 de proposito: 403 confirmaria que aquele candidato existe.
    """
    candidate = get_object_or_404(_visible_candidates(request.user), id=candidate_id)
    if not candidate.resume_pdf:
        raise Http404("Candidato sem curriculo em PDF.")

    filename = f"{slugify(candidate.name) or 'curriculo'}.pdf"

    if settings.USE_X_ACCEL_REDIRECT:
        # Resposta vazia: o corpo quem preenche e o Nginx. Sem isto o PDF inteiro
        # atravessaria o worker do gunicorn, que fica bloqueado enquanto isso.
        response = HttpResponse(content_type="application/pdf")
        response["X-Accel-Redirect"] = settings.PROTECTED_MEDIA_PREFIX + quote(
            candidate.resume_pdf.name
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    return FileResponse(
        candidate.resume_pdf.open("rb"),
        as_attachment=True,
        filename=filename,
        content_type="application/pdf",
    )


@login_required
@required_plan("PREMIUM")
def reports(request):
    # Resumo geral (apenas dados do usuário)
    jobs_qs = Job.objects.filter(user=request.user)
    total_jobs = jobs_qs.count()
    jobs_by_status = dict(
        jobs_qs.values("status").annotate(cnt=Count("id")).values_list("status", "cnt")
    )
    status_labels = dict(Job.Status.choices)
    jobs_by_status_display = [
        (status_labels.get(s, s), jobs_by_status.get(s, 0))
        for s in [
            Job.Status.OPEN,
            Job.Status.SEARCH_DONE,
            Job.Status.CANDIDATES_SENT,
            Job.Status.CLOSED,
        ]
    ]

    candidates_qs = Candidate.objects.filter(user=request.user)
    total_candidates = candidates_qs.count()
    candidates_ready = candidates_qs.filter(ready_at__isnull=False).count()
    total_links = CandidateJob.objects.filter(job__user=request.user).count()
    candidates_hired = CandidateJob.objects.filter(
        job__user=request.user, pipeline_status=CandidateJob.PipelineStatus.HIRED
    ).count()

    # Vagas com contagem de candidatos e funil
    pipeline_status_order = [
        CandidateJob.PipelineStatus.FIRST_CONTACT,
        CandidateJob.PipelineStatus.RESPONDED,
        CandidateJob.PipelineStatus.INTERVIEW,
        CandidateJob.PipelineStatus.TECH_INTERVIEW,
        CandidateJob.PipelineStatus.SENT_MANAGER,
        CandidateJob.PipelineStatus.CANDIDATE_READY,
        CandidateJob.PipelineStatus.SENT_CLIENT,
        CandidateJob.PipelineStatus.HIRED,
    ]
    pipeline_labels = dict(CandidateJob.PipelineStatus.choices)

    # D-9: isto era um laço aninhado — para cada vaga, um `count()` do total, oito dos
    # estágios do funil e mais um dos contratados. 10 queries por vaga, sobre até 50
    # vagas. Uma agregação única resolve, e o custo passa a não depender do número de
    # vagas — que é o que `test_the_funnel_does_not_scale_with_the_number_of_jobs` trava.
    jobs_page = list(jobs_qs.order_by("-created_at")[:50])
    contagens: dict[int, dict[str, int]] = defaultdict(dict)
    for linha in (
        CandidateJob.objects.filter(job_id__in=[job.id for job in jobs_page])
        .values("job_id", "pipeline_status")
        .annotate(cnt=Count("id"))
    ):
        contagens[linha["job_id"]][linha["pipeline_status"]] = linha["cnt"]

    jobs_with_funnel = []
    for job in jobs_page:
        por_etapa = contagens.get(job.id, {})
        jobs_with_funnel.append(
            {
                "job": job,
                # Soma TODOS os vínculos, inclusive os sem etapa preenchida — é o que o
                # `links.count()` fazia. A soma do funil pode ser menor que este total,
                # e isso é correto.
                "total_candidates": sum(por_etapa.values()),
                "funnel": [
                    {"label": pipeline_labels.get(ps, ps), "count": por_etapa.get(ps, 0)}
                    for ps in pipeline_status_order
                ],
                "hired": por_etapa.get(CandidateJob.PipelineStatus.HIRED, 0),
            }
        )

    funnel_headers = [pipeline_labels.get(ps, ps) for ps in pipeline_status_order]

    context = {
        "total_jobs": total_jobs,
        "jobs_by_status_display": jobs_by_status_display,
        "total_candidates": total_candidates,
        "candidates_ready": candidates_ready,
        "total_links": total_links,
        "candidates_hired": candidates_hired,
        "jobs_with_funnel": jobs_with_funnel,
        "funnel_headers": funnel_headers,
    }
    return render(request, "core/reports.html", context)


@login_required
def logout_then_home(request):
    logout(request)
    return redirect("home")


@login_required
@required_plan("BASIC")
def job_create(request):
    if request.method == "POST":
        form = JobForm(request.POST)
        if form.is_valid():
            job = form.save(commit=False)
            job.user = request.user
            job.save()
            return redirect("jobs")
    else:
        form = JobForm()
    return render(request, "core/job_create.html", {"form": form})


@login_required
@required_plan("BASIC")
def job_detail(request, job_id: int):
    job = get_object_or_404(Job, id=job_id, user=request.user)

    def split_list(value: str):
        return [item.strip() for item in value.split(",") if item.strip()]

    filters_storage_key = f"job_filters_{job.id}"
    if request.GET.get("clear_filters") == "1":
        request.session.pop(filters_storage_key, None)
    else:
        # Era um `set` literal: a ordem dos parâmetros na URL do redirect variava entre
        # reinícios do servidor (hash randomization). Com a tupla, é estável.
        current_params = {k: request.GET.get(k, "").strip() for k in _JOB_FILTERS}
        if any(v for v in current_params.values()):
            request.session[filters_storage_key] = current_params
        else:
            saved_filters = request.session.get(filters_storage_key, {})
            if saved_filters:
                return redirect(f"{request.path}?{urlencode(saved_filters)}")

    filters = collect_filters(request, _JOB_FILTERS)

    candidate_links = job.candidate_links.select_related("candidate")
    if filters["pipeline_status"]:
        candidate_links = candidate_links.filter(pipeline_status=filters["pipeline_status"])
    for param, (campo, alias) in _JOB_CANDIDATE_FILTERS.items():
        valor = filters[param]
        if valor:
            candidate_links = _apply_unaccent_filter(candidate_links, campo, valor, alias)
    if filters["min_adherence"].isdigit():
        candidate_links = candidate_links.filter(adherence_score__gte=int(filters["min_adherence"]))
    candidate_links = candidate_links.order_by(F("adherence_score").desc(nulls_last=True))

    # Paginação: 10 candidatos por página
    paginator = Paginator(candidate_links, 10)
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)

    context = {
        "job": job,
        "must_have_list": split_list(job.must_have),
        "nice_to_have_list": split_list(job.nice_to_have),
        "undesirable_list": split_list(job.undesirable),
        "candidate_links": page_obj,
        "page_obj": page_obj,
        "candidate_filters": filters.values,
        "query_string": filters.query_string,
        "pipeline_status_choices": job.candidate_links.model.PipelineStatus.choices,
        "job_status_choices": Job.Status.choices,
    }
    return render(request, "core/job_detail.html", context)


@login_required
@required_plan("BASIC")
def update_candidate_status(request, job_id: int, candidate_job_id: int):
    if request.method != "POST":
        return JsonResponse({"error": "Método não permitido"}, status=405)

    try:
        job = get_object_or_404(Job, id=job_id, user=request.user)
        candidate_job = get_object_or_404(CandidateJob, id=candidate_job_id, job=job)

        new_status = request.POST.get("pipeline_status", "").strip()

        # Permite status vazio para limpar o status
        if new_status:
            valid_statuses = [choice[0] for choice in CandidateJob.PipelineStatus.choices]
            if new_status not in valid_statuses:
                return JsonResponse({"error": f"Status inválido: {new_status}"}, status=400)
            candidate_job.pipeline_status = new_status
        else:
            candidate_job.pipeline_status = ""

        candidate_job.save()

        return JsonResponse(
            {
                "success": True,
                "pipeline_status": candidate_job.pipeline_status or "",
                "pipeline_status_display": candidate_job.get_pipeline_status_display() or "-",
                "ready_at": candidate_job.ready_at.strftime("%d/%m/%Y")
                if candidate_job.ready_at
                else None,
            }
        )
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@login_required
@required_plan("BASIC")
def update_job_status(request, job_id: int):
    if request.method != "POST":
        return JsonResponse({"error": "Método não permitido"}, status=405)

    try:
        job = get_object_or_404(Job, id=job_id, user=request.user)

        new_status = request.POST.get("status", "").strip()

        if new_status:
            valid_statuses = [choice[0] for choice in Job.Status.choices]
            if new_status not in valid_statuses:
                return JsonResponse({"error": f"Status inválido: {new_status}"}, status=400)
            job.status = new_status
        else:
            job.status = Job.Status.OPEN

        job.save()

        return JsonResponse(
            {
                "success": True,
                "status": job.status,
                "status_display": job.get_status_display(),
            }
        )
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@login_required
@required_plan("BASIC")
def generate_boolean_search(request, job_id: int):
    if request.method != "POST":
        return JsonResponse({"error": "Método não permitido"}, status=405)

    try:
        job = get_object_or_404(Job, id=job_id, user=request.user)
        job.boolean_search = build_boolean_search_from(job)
        job.save(update_fields=["boolean_search"])
        return JsonResponse(
            {
                "success": True,
                "boolean_search": job.boolean_search or "",
            }
        )
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@login_required
@required_plan("BASIC")
def job_edit(request, job_id: int):
    job = get_object_or_404(Job, id=job_id, user=request.user)
    if request.method == "POST":
        form = JobForm(request.POST, instance=job)
        if form.is_valid():
            if request.POST.get("action") == "generate":
                job = form.save(commit=False)
                job.boolean_search = build_boolean_search_from(job)
                job.save()
            else:
                form.save()
            return redirect("job_detail", job_id=job.id)
    else:
        form = JobForm(instance=job)
    return render(request, "core/job_edit.html", {"form": form, "job": job})
