from zoneinfo import ZoneInfo
from django.db.models import Sum
from django.utils import timezone
from .models import User, Entry, duration

MANILA = ZoneInfo("Asia/Manila")


def presence_state(minutes):
    return "Offline" if minutes is None or minutes >= 30 else "Away" if minutes >= 10 else "Online"


def snapshot():
    now = timezone.now().astimezone(MANILA)
    logged = dict(Entry.objects.filter(date=now.date()).values_list("sheet__owner_id")
                  .annotate(minutes_today=Sum("minutes")))
    rows = []
    people = User.objects.filter(is_active=True, is_staff=False).select_related(
        "presence", "profile", "runningtimer__client").order_by("first_name", "username")
    for person in people:
        seen = getattr(getattr(person, "presence", None), "seen", None)
        minutes = int((now-seen).total_seconds() // 60) if seen else None
        state = presence_state(minutes)
        last = ("No activity yet" if seen is None else "Just now" if minutes < 1 else
                f"{minutes} min ago" if minutes < 60 else seen.astimezone(MANILA).strftime("%b %d, %I:%M %p"))
        clock = getattr(person, "runningtimer", None)
        minutes_today = logged.get(person.pk, 0)
        goal = getattr(getattr(person, "profile", None), "daily_hours", None)
        remaining = goal * 60 - minutes_today if goal else None
        rows.append(dict(goal=goal, met=bool(goal and remaining <= 0),
                         percent=min(100, minutes_today * 100 // (goal * 60)) if goal else 0,
                         remaining=duration(remaining) if goal and remaining > 0 else "",
                         empty=not minutes_today, person=person, state=state, last=last, clock=clock,
                         seconds=max(0,int((now-clock.started).total_seconds())) if clock else 0,
                         total=duration(minutes_today)))
    return dict(rows=rows, online=sum(row["state"]=="Online" for row in rows), now=now)
