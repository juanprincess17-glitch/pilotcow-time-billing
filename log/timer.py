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
