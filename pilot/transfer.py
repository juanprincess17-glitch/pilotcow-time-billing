import os
import tempfile
from django.http import FileResponse
from log.business import owner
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
def snapshot(key, *, separate=False):
    if models.RunningTimer.objects.exists():
        raise ValueError("Stop all timers first.")
    def rows():
        for model in chain([User], models.Client._meta.app_config.get_models()):
            if separate and model in (models.FinanceFile, models.LessonChunk):
                continue
            for row in model.objects.all():
                if isinstance(row, (models.FinanceFile, models.LessonChunk, models.StatementRevision, models.StaffDocument, models.PayslipRevision, models.LetterSettings)) and row.encrypted:
                    row.encrypted = cipher().decrypt(bytes(row.encrypted))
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
    if b"\"log.trainingcategory\"" in raw:
        models.TrainingCategory.objects.all().delete()
    for obj in serializers.deserialize("json", raw):
        row = obj.object
        if isinstance(row, models.Profile) and row.bank_data:
            row.bank_data = cipher().encrypt(row.bank_data.encode()).decode()
        if isinstance(row, (models.FinanceFile, models.LessonChunk, models.StatementRevision, models.StaffDocument, models.PayslipRevision, models.LetterSettings)) and row.encrypted:
            row.encrypted = cipher().encrypt(bytes(row.encrypted))
        obj.save()
    from django.apps import apps
    from log.numbering import backfill
    backfill(apps)
    from log import employee_ids
    employee_ids.backfill(apps)
    if not User.objects.filter(is_staff=True, is_active=True).exists():
        raise ValueError("Missing administrator")


@never_cache
@login_required
def export(request):
    if not owner(request.user):
        raise Http404
    if request.method == "POST":
        key = request.session.pop("export_key", None)
        if key and request.POST.get("key") == key and request.user.check_password(request.POST.get("password","")):
            if models.RunningTimer.objects.exists():
                return HttpResponse("Stop all timers, then reload the backup page.", status=409)
            return FileResponse(archive(key), as_attachment=True, filename="PilotCow.pcbackup",
                                content_type="application/octet-stream")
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
        if file and file.size <= 1024**3:
            try:
                recover(key, file)
                return redirect("/login/")
            except (InvalidToken, ValueError):
                pass
        return HttpResponse("Check the encrypted backup and Render transfer key.", status=400)
    return render(request, "transfer.html")

# A fresh key for each archive binds all indexed records to the same export.
@transaction.atomic
def archive(key):
    stream = tempfile.SpooledTemporaryFile(max_size=2**20)
    files = models.FinanceFile.objects.order_by("pk")
    chunks = models.LessonChunk.objects.order_by("pk")
    if not files.exists() and not chunks.exists():
        stream.write(snapshot(key))
    else:
        secret = Fernet.generate_key()
        stream.write(b"PCF1\n"+Fernet(key).encrypt(secret+str(files.count()+chunks.count()).encode())+b"\n")
        stream.write(snapshot(secret, separate=True)+b"\n")
        for i, row in enumerate(chain(files.iterator(chunk_size=1), chunks.iterator(chunk_size=1))):
            row.encrypted = cipher().decrypt(bytes(row.encrypted))
            raw = serializers.serialize("json", [row]).encode()
            stream.write(Fernet(secret).encrypt(i.to_bytes(8,"big")+raw)+b"\n")
    stream.seek(0)
    return stream


@transaction.atomic
def recover(key, stream):
    if stream.read(5)!=b"PCF1\n":
        stream.seek(0)
        return restore(key, stream.read(64*1024**2))
    header = Fernet(key).decrypt(stream.readline(512).strip())
    secret, count = header[:44], int(header[44:])
    restore(secret, stream.readline(64*1024**2).strip())
    for i in range(count):
        raw = Fernet(secret).decrypt(stream.readline(12*1024**2).strip())
        if raw[:8]!=i.to_bytes(8,"big"):
            raise InvalidToken
        obj, = serializers.deserialize("json", raw[8:])
        obj.object.encrypted = cipher().encrypt(bytes(obj.object.encrypted))
        obj.save()
    if stream.read(1):
        raise InvalidToken
