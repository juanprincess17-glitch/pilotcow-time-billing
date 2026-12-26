from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django.utils import timezone
from django.contrib import messages
from .models import RunningTimer, Sheet, Entry, Event, duration


def active(user):
    return RunningTimer.objects.select_related("client").filter(owner=user).first()


def check_month(owner, month):
    timer = active(owner)
    if timer and timer.work_date.strftime("%Y-%m") == month:
        raise ValueError(
            "Stop the running timer before submitting or approving this month."
        )


def start(request, entry):
    user = request.user
    if active(user):
        raise ValueError("You already have a running timer.")
    now = timezone.now()
    try:
        zone = ZoneInfo(request.POST.get("zone") or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    day = now.astimezone(zone).date()
    month = day.strftime("%Y-%m")
    if Sheet.objects.filter(owner=user, month=month, status="Approved").exists():
        raise ValueError("This month is approved. Ask an admin to reopen it first.")
    RunningTimer.objects.create(
        owner=user,
        started=now,
        work_date=day,
        client=entry.client,
        task=entry.task,
        link=entry.link,
        billable=entry.billable and entry.client.method != "Internal",
    )
    return f"/?page=Time&month={month}&day={day}"


def finish(request, clients):
    user = request.user
    timer = RunningTimer.objects.filter(
        owner=user, pk=int(request.POST["running_id"])
    ).first()
    if not timer:
        raise ValueError("This timer is no longer running. Refresh My Time.")
    day = timer.work_date
    month = day.strftime("%Y-%m")
    if request.POST["action"] == "cancel_timer":
        timer.delete()
        messages.info(request, "Timer discarded. No time added.")
        return f"/?page=Time&month={month}"
    if not clients.filter(pk=timer.client_id).exists():
        raise ValueError(
            "Client access changed. Ask your admin to restore access or discard this timer."
        )
    end = timezone.now()
    seconds = (end - timer.started).total_seconds()
    minutes = max(1, int((seconds + 30) // 60))
    if minutes > 1440:
        minutes = int(request.POST.get("corrected_minutes") or 0)
        if not 1 <= minutes <= 1440:
            raise ValueError(
                "Timer exceeds 24 hours. Enter the actual minutes worked before saving."
            )
    sheet, _ = Sheet.objects.get_or_create(owner=user, month=month)
    if sheet.status == "Approved":
        raise ValueError("This month is locked. Ask your admin to reopen it.")
    if sheet.status == "Submitted":
        sheet.status = "Draft"
        sheet.save()
        messages.info(request, "Month changed. Submit again for review.")
    item = Entry.objects.create(
        sheet=sheet,
        date=day,
        client=timer.client,
        task=timer.task,
        minutes=minutes,
        link=timer.link,
        billable=timer.billable and timer.client.method != "Internal",
    )
    Event.objects.create(
        sheet=sheet,
        actor=user,
        detail=(
            f"Timer #{timer.pk} · {timer.started.isoformat()} to {end.isoformat()} · "
            f"Entry #{item.pk} · {day} · {item.client} · {item.task} · {item.time}"
        ),
    )
    timer.delete()
    messages.success(
        request, f"Timer stopped. Saved {duration(minutes)} for {item.client}."
    )
    return f"/?page=Time&month={month}&day={day}"


from django.contrib.auth.decorators import login_required
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods


@login_required
@never_cache
@require_http_methods(["GET","POST"])
def quick(request):
    from django.http import JsonResponse
    from django.db import transaction, IntegrityError
    from .views import change
    from .models import Client,User
    user=request.user
    clients=Client.objects.all() if user.is_staff else Client.objects.filter(members=user)
    if request.method=="POST":
        if request.POST.get("action") not in ("start_timer","stop_timer","cancel_timer"):
            return JsonResponse({"error":"Choose a timer action."},status=400)
        try:
            with transaction.atomic():
                User.objects.select_for_update().get(pk=user.pk)
                change(request,None,clients)
        except (ValueError,KeyError,IntegrityError) as exc:
            return JsonResponse({"error":str(exc) if isinstance(exc,ValueError) else "Refresh to check the current timer."},status=400)
    running=active(user)
    if running:
        return JsonResponse(dict(id=running.pk,client=str(running.client),task=running.task,
            elapsed=max(0,int((timezone.now()-running.started).total_seconds()))))
    recent = Entry.objects.filter(sheet__owner=user,client__in=clients).order_by("-pk").values_list("client_id","task","link")[:40]
    return JsonResponse(dict(clients=list(clients.order_by("name").values_list("pk","name","method")),
                             recent=list(dict.fromkeys(recent))))
