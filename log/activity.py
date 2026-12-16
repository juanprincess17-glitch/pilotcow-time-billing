from calendar import monthrange
from datetime import timedelta
from zoneinfo import ZoneInfo
from django.db.models import Sum
from django.utils import timezone
from .models import User, Entry, duration

MANILA = ZoneInfo("Asia/Manila")


def presence_state(minutes):
    return "Offline" if minutes is None or minutes >= 30 else "Away" if minutes >= 10 else "Online"


def snapshot(period=None):
    now = timezone.now().astimezone(MANILA)
    days = [now.date() - timedelta(days=i) for i in range(6, -1, -1)]
    if period:
        days = [period.replace(day=i) for i in range(1, monthrange(period.year, period.month)[1]+1)]
    logged = {
        (owner, day): minutes for owner, day, minutes in
        Entry.objects.filter(date__range=(days[0], days[-1]), sheet__owner__is_staff=False,
                             sheet__owner__is_active=True)
        .order_by().values_list("sheet__owner_id", "date").annotate(day_total=Sum("minutes"))
    }
    peak = max(480, max(logged.values(), default=0))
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
        trend = []
        for i, day in enumerate(days):
            minutes_logged = logged.get((person.pk, day), 0)
            trend.append(dict(day=day, x=13+i*26, y=41-round(35*minutes_logged/peak),
                              total=duration(minutes_logged)))
        if period:
            values = [logged.get((person.pk, d), 0) for d in days]
            trend = month_points(days, values, peak, now.date())
            rows.append(dict(person=person, trend=trend, total=duration(sum(values)), count=sum(v>0 for v in values)))
            continue
        minutes_today = logged.get((person.pk, days[-1]), 0)
        goal = getattr(getattr(person, "profile", None), "daily_hours", None)
        remaining = goal * 60 - minutes_today if goal else None
        rows.append(dict(trend=trend, goal=goal, met=bool(goal and remaining <= 0),
                         percent=min(100, minutes_today * 100 // (goal * 60)) if goal else 0,
                         remaining=duration(remaining) if goal and remaining > 0 else "",
                         empty=not minutes_today, person=person, state=state, last=last, clock=clock,
                         seconds=max(0,int((now-clock.started).total_seconds())) if clock else 0,
                         total=duration(minutes_today)))
    return dict(rows=rows, period=period, online=0 if period else sum(row["state"]=="Online" for row in rows), now=now)

def month_points(days, values, peak, today):
    return [
        dict(day=day, total=duration(values[i]), x=12+round(i*576/(len(days)-1)),
             y=62-round(values[i]*54/peak), visible=day <= today or bool(values[i]),
             tick=(i%7 == 0 and i < len(days)-3) or i == len(days)-1)
        for i, day in enumerate(days)
    ]
