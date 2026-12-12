import os
import zlib
from itertools import chain
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core import serializers
from django.core.cache import cache
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import render, redirect
from django.views.decorators.cache import never_cache
from log import models
from log.finance import cipher


class LoginLimit:
    # Single worker, shared memory across threads. Bound total login attempts too.
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path == "/login/" and request.method == "POST":
            for key, limit in [("all", 60), ("user-" + request.POST.get("username", "").strip().casefold()[:150], 10)]:
                cache.add(key, 0, 60)
                if cache.incr(key) > limit:
                    return HttpResponse("Wait one minute before trying again.", status=429)
        return self.get_response(request)


@transaction.atomic
def snapshot(key):
    if models.RunningTimer.objects.exists():
        raise ValueError("Stop all timers first.")
    def rows():
        for model in chain([User], models.Client._meta.app_config.get_models()):
            for row in model.objects.all():
                if isinstance(row, models.Profile) and row.bank_data:
                    row.bank_data = cipher().decrypt(row.bank_data.encode()).decode()
                yield row
    raw = serializers.serialize("json", rows()).encode()
    return Fernet(key).encrypt(zlib.compress(raw))


@transaction.atomic
def restore(key, data):
    if User.objects.exists() or models.Client.objects.exists():
        raise Http404
    raw = zlib.decompress(Fernet(key).decrypt(data))
    for obj in serializers.deserialize("json", raw):
        row = obj.object
        if isinstance(row, models.Profile) and row.bank_data:
            row.bank_data = cipher().encrypt(row.bank_data.encode()).decode()
        obj.save()
    if not User.objects.filter(is_staff=True, is_active=True).exists():
        raise ValueError("Missing administrator")


@never_cache
@login_required
def export(request):
    if not request.user.is_staff:
        raise Http404
    if request.method == "POST":
        key = request.session.pop("export_key", None)
        if key and request.POST.get("key") == key and request.user.check_password(request.POST.get("password","")):
            if models.RunningTimer.objects.exists():
                return HttpResponse("Stop all timers, then reload the backup page.", status=409)
            return HttpResponse(snapshot(key), content_type="application/octet-stream",
                                headers={"Content-Disposition": 'attachment; filename="PilotCow.pcbackup"'})
        return HttpResponse("Reload the backup page and check your password.", status=403)
    request.session["export_key"] = Fernet.generate_key().decode()
    return render(request, "transfer.html", {"key": request.session["export_key"]})


@never_cache
def setup(request):
    key = os.getenv("PILOTCOW_TRANSFER_KEY", "").strip()
    if not settings.HOSTED or not key or User.objects.exists():
        raise Http404
    if request.method == "POST":
        file = request.FILES.get("backup")
        if file and file.size <= 16000000:
            try:
                restore(key, file.read())
                return redirect("/login/")
            except (InvalidToken, ValueError):
                pass
        return HttpResponse("Check the encrypted backup and Render transfer key.", status=400)
    return render(request, "transfer.html")
