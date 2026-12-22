from hashlib import sha256
from zoneinfo import ZoneInfo

from django.contrib.auth.decorators import login_required
from django.db.models import Max, Q
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .models import EmployeeReminder, NotificationRead, Priority, PriorityDone, Sheet, TeamReminder
from .trainings import pending
from .views import priority_lines


def alert(key, label, text, url, order, urgent=False):
    return dict(token=sha256(key.encode()).hexdigest(), label=label, text=text,
                url=url, order=order, urgent=urgent)


def admin_items(today):
    sheets = Sheet.objects.filter(owner__is_staff=False, paid_at=None).filter(
        Q(status="Submitted") | Q(status="Approved", expected_salary__lte=today)
    ).select_related("owner").annotate(submission=Max("event__id",filter=Q(event__detail__startswith="submit")))
    for sheet in sheets:
        name = sheet.owner.get_full_name() or sheet.owner.username
        url = f"/?page=Review&month={sheet.month}&show_sheet={sheet.pk}#sheet-{sheet.pk}"
        if sheet.status == "Submitted":
            yield alert(f"submit:{sheet.pk}:{sheet.submission}", "Worksheet submitted",
                        f"{name} · {sheet.period}", url, sheet.submission or 0)
        else:
            overdue = sheet.expected_salary < today
            yield alert(f"pay:{sheet.pk}:{sheet.expected_salary}:{overdue}:{sheet.submission}",
                        "Salary overdue" if overdue else "Salary due today",
                        f"{name} · Unpaid · {sheet.expected_salary:%b %d, %Y}",
                        url, -sheet.expected_salary.toordinal(), True)


def employee_items(user,today):
    dashboard = "/?page=Dashboard#"
    tasks = Priority.objects.filter(day__lte=today, notified_at__isnull=False).filter(
        Q(recipient=None)|Q(recipient=user)).filter(Q(client=None)|Q(client__members=user)).distinct()
    done = set(PriorityDone.objects.filter(employee=user).values_list("task_key",flat=True))
    for task in tasks:
        for key,line in priority_lines(task):
            if key not in done:
                yield alert(f"task:{task.pk}:{task.notified_at}:{key}",
                            "New task" if task.recipient_id else "New team task",
                            line[:150], dashboard+"task-"+key,task.notified_at.timestamp())
    for item,scope,label in [
        (TeamReminder.objects.filter(pk=1).first(),"team","Team reminder"),
        (EmployeeReminder.objects.filter(employee=user).first(),user.pk,"Personal reminder")
    ]:
        if item and item.notified_at and item.body.strip():
            yield alert(f"reminder:{scope}:{item.notified_at}:{item.body}",label,
                        item.body.strip()[:150],dashboard+f"message-{scope}",item.notified_at.timestamp())
    for entry in pending(user).filter(notified_at__isnull=False).defer("training__cover","training__description"):
        yield alert(f"training:{entry.pk}:{entry.notified_at}","Training assigned",
                    entry.training.title,f"/?page=Trainings&course={entry.training_id}",entry.notified_at.timestamp())


@login_required
@never_cache
@require_http_methods(["GET","POST"])
def inbox(request):
    user = request.user
    today = timezone.now().astimezone(ZoneInfo("Asia/Manila")).date()
    items = list(admin_items(today) if user.is_staff else employee_items(user,today))
    seen = NotificationRead.objects.filter(user=user)
    if request.method=="POST":
        selected = set(request.POST.getlist("token"))
        NotificationRead.objects.bulk_create(
            [NotificationRead(user=user,token=i["token"]) for i in items if i["token"] in selected],
            ignore_conflicts=True)
    tokens = set(seen.filter(token__in=[i["token"] for i in items]).values_list("token",flat=True))
    for item in items:
        item["read"] = item["token"] in tokens
    items.sort(key=lambda i:(i["urgent"],not i["read"],i["order"]),reverse=True)
    return JsonResponse({"items":items,"unread":sum(not i["read"] for i in items)})
