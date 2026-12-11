"""A tela "Conectar IA": o endereço do conector, o passo a passo e as conexões ativas."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Max, Min
from django.shortcuts import redirect, render
from django.utils import timezone

from .models import AccessToken
from .oauth import mcp_resource_url


@login_required
def connections(request):
    if request.method == "POST":
        familia = request.POST.get("family", "")
        revogados = AccessToken.objects.filter(
            user=request.user, family=familia, revoked_at__isnull=True
        ).update(revoked_at=timezone.now())
        if revogados:
            messages.success(request, "Conexão removida. A IA precisa ser autorizada de novo.")
        return redirect("mcp_connections")

    agora = timezone.now()
    ativas = (
        AccessToken.objects.filter(
            user=request.user, revoked_at__isnull=True, refresh_expires_at__gt=agora
        )
        .values("family", "client__client_name")
        .annotate(desde=Min("created_at"), ultimo_uso=Max("last_used_at"))
        .order_by("-desde")
    )
    return render(
        request,
        "mcp_server/connections.html",
        {"mcp_url": mcp_resource_url(request), "conexoes": list(ativas)},
    )
