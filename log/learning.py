from datetime import date, datetime, timedelta, time
from zoneinfo import ZoneInfo

from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .models import LearningDay, LearningPresence, LessonDone, TrainingCategory
from .trainings import allowed_lessons
from .models import WatchDay
from .quizzes import locked

MANILA = ZoneInfo("Asia/Manila")
ACTIVE = {"Watching", "Reading"}


@transaction.atomic
def pulse(user, data, now):
    tab, state = data.get("tab", ""), data.get("state")
    if not 0 < len(tab) <= 48 or state not in ACTIVE | {"Idle", "Paused", "Away", "Viewing"}:
        return HttpResponseBadRequest()
    try:
        pk = int(data.get("lesson", ""))
    except ValueError:
        return HttpResponseBadRequest()
    lesson = get_object_or_404(allowed_lessons(user), pk=pk, training__status="Published")
    from .projects import blocked
    if blocked(user,lesson) or locked(user,lesson):
        raise PermissionDenied
    clip=0
    if lesson.kind=="Series" and data.get("clip","0")!="0":
        if not data["clip"].isdigit() or len(data["clip"])>10:
            return HttpResponseBadRequest()
        clip=get_object_or_404(lesson.videos,pk=data["clip"],source__in=["YouTube","MP4"]).pk
    def credit(item,part,day,seconds,ended=False):
        if item.kind=="Series":
            video=item.videos.filter(pk=part).first()
            if not video:
                return
            title,length=video.title,video.seconds
        elif item.kind in ("MP4","YouTube"):
            title,length=item.title,item.duration_seconds
        else:
            return
        watch,_=WatchDay.objects.get_or_create(user=user,lesson=item,clip=part,day=day,
            defaults=dict(title=title[:180],duration=length or 0))
        watch.seconds+=seconds
        watch.ended=watch.ended or ended
        watch.save(update_fields=["seconds","ended"])
    # Serialize all tabs for this user and credit only one short interval.
    User.objects.select_for_update().get(pk=user.pk)
    old = LearningPresence.objects.select_for_update().filter(user=user).first()
    if old:
        gap = (now - old.seen).total_seconds()
        if gap < 0 or (tab != old.tab and (state == "Away" or
                (gap < 22 and old.state in ACTIVE and state not in ACTIVE))):
            return HttpResponse(status=204)
        if old.state in ACTIVE and gap <= 22:
            start = old.seen.astimezone(MANILA)
            while start < now:
                end = min(now, datetime.combine(start.date()+timedelta(days=1), time.min, MANILA))
                seconds = int(end.timestamp()) - int(start.timestamp())
                if seconds:
                    row, _ = LearningDay.objects.get_or_create(
                        user=user, lesson_id=old.lesson_id, day=start.date())
                    LearningDay.objects.filter(pk=row.pk).update(seconds=F("seconds")+seconds)
                    if old.state=="Watching" and tab==old.tab and data.get("progress")=="1":
                        credit(old.lesson,old.clip,start.date(),seconds)
                start = end
        if old.tab==tab and old.lesson_id==lesson.pk and old.clip==clip and data.get("ended")=="1":
            credit(lesson,clip,now.astimezone(MANILA).date(),0,True)
    LearningPresence.objects.update_or_create(user=user, defaults=dict(
        lesson=lesson, clip=clip, tab=tab, state=state, seen=now))
    return HttpResponse(status=204)


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def activity(request):
    now = timezone.now().astimezone(MANILA)
    if request.method == "POST":
        return pulse(request.user, request.POST, now)
    if not request.user.is_staff:
        raise PermissionDenied
    today = now.date()
    q = request.GET
    start = end = today
    period = q.get("period")
    if period == "week":
        start -= timedelta(days=6)
    elif period == "month":
        start = today.replace(day=1)
    elif period == "custom":
        try:
            start, end = (date.fromisoformat(q.get(key, "")) for key in ("start", "end"))
        except ValueError:
            return HttpResponseBadRequest()
        if not 0 <= (end-start).days < 366 or end > today or start.year < 1900:
            return HttpResponseBadRequest()
    first = start if period in ("custom", "month") else today-timedelta(days=6)
    days = [(first+timedelta(days=i)).isoformat() for i in range((end-first).days+1)]
    users = User.objects.filter(is_active=True, is_staff=False).order_by("first_name", "username")
    people = [(u.pk, u.get_full_name() or u.username) for u in users]
    live = {p.user_id:p for p in LearningPresence.objects.filter(
        seen__gte=now-timedelta(seconds=35)).exclude(state="Away")}
    rows = []
    for user, (_, name) in zip(users, people):
        if q.get("employee") and str(user.pk) != q["employee"]:
            continue
        lessons = allowed_lessons(user).filter(training__status__in=["Published", "Archived"])
        if q.get("category"):
            if not q["category"].isdigit():
                return HttpResponseBadRequest()
            lessons = lessons.filter(training__category_id=q["category"])
        lookup = {l.pk:l for l in lessons.select_related("training").only(
            "id", "title", "optional", "training__title", "training__status")}
        done = {pk:stamp.astimezone(MANILA).date() for pk,stamp in
                LessonDone.objects.filter(user=user, lesson_id__in=lookup).values_list("lesson_id","finished")}
        courses = {}
        details = []
        durations, counts = [0]*len(days), [0]*len(days)
        for lesson in lookup.values():
            if lesson.optional:
                continue
            courses.setdefault(lesson.training_id, []).append(lesson.pk)
            if lesson.pk in done and start <= done[lesson.pk] <= end:
                details.append((done[lesson.pk], "Lesson", lesson.title))
        total = len(details)
        # A course ends on the last required lesson or quiz pass, whichever is later.
        from .models import Quiz, Attempt
        for lesson_id in Quiz.objects.filter(lesson_id__in=lookup).values_list("lesson_id", flat=True):
            parent = lookup[lesson_id]
            if not parent.optional:
                courses[parent.training_id].append(("quiz", lesson_id))
        for pk, stamp in Attempt.objects.filter(user=user, quiz__lesson_id__in=lookup,
                submitted__isnull=False, score__gte=F("quiz__passing")).values_list("quiz__lesson_id", "submitted"):
            done[("quiz", pk)] = stamp.astimezone(MANILA).date()
        completed = 0
        for ids in courses.values():
            if all(pk in done for pk in ids):
                day = max(done[pk] for pk in ids)
                if first <= day <= end:
                    counts[(day-first).days] += 1
                    if day >= start:
                        completed += 1
                        details.append((day, "Training", lookup[ids[0]].training.title))
        for day, seconds in LearningDay.objects.filter(user=user, lesson_id__in=lookup,
                day__range=(first,end)).values_list("day","seconds"):
            durations[(day-first).days] += seconds
        p = live.get(user.pk)
        current = lookup.get(p.lesson_id) if p else None
        if current and current.training.status != "Published":
            current = None
        rows.append(dict(id=user.pk, name=name, state=p.state if current else "Inactive",
            lesson=current.title if current else "—", course=current.training.title if current else "",
            trainings=completed, lessons=total, seconds=sum(durations[(start-first).days:]),
            details=sorted(details,reverse=True), hours=durations, counts=counts))
    return JsonResponse(dict(rows=rows, days=days, people=people, today=today,
        categories=list(TrainingCategory.objects.order_by("name").values_list("pk","name"))))
