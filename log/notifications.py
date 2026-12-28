from hashlib import sha256
from zoneinfo import ZoneInfo

from django.contrib.auth.decorators import login_required
from django.db.models import Max, Q
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .models import EmployeeReminder, NotificationRead, Priority, PriorityDone, Sheet, TeamReminder
from .trainings import pending, allowed_lessons
from .models import Submission
from .views import priority_lines


def alert(key, label, text, url, order, urgent=False):
    return dict(token=sha256(key.encode()).hexdigest(), label=label, text=text,
                url=url, order=order, urgent=urgent)


def admin_items(today):
    from .models import FileRequest
    for file in FileRequest.objects.filter(document=None,declined=False).select_related("employee"):
        yield alert(f"file:{file.pk}","File requested",f"{file.employee} · {file.kind} · {file.month}",
                    f"/?page=Documents&prepare={file.pk}#issue26",file.pk)
    from .models import LeaveRequest
    for req in LeaveRequest.objects.filter(status="Pending").select_related("employee"):
        yield alert(f"leave:{req.pk}","Leave request",f"{req.employee} · {req.start} – {req.end}","/?page=Leave",req.pk)
    for work in Submission.objects.filter(state="For review").select_related("lesson","user"):
        yield alert(f"submission:{work.pk}", "Project submitted",
                    f"{work.user.get_full_name() or work.user.username} · {work.lesson.title}",
                    f"/?page=Projects&work={work.pk}",work.pk)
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
    from .models import FileRequest
    from .payslips import employee_documents
    visible = employee_documents(user)
    from .salary_letters import KIND as SALARY_LETTER
    for letter in visible.filter(kind=SALARY_LETTER).order_by("-created").only("created")[:12]:
        yield alert(f"increase:{letter.pk}", "New employee document", "Salary increase letter",
                    f"/?page=Documents&doc={letter.pk}", letter.created.timestamp())
    releases = visible.filter(kind="Payslip", requested=False).annotate(
        revised=Max("revisions__changed_at")).only("month").order_by("-month")
    for slip in releases[:12]:
        key = f"payslip:{slip.pk}"
        if slip.revised:
            key += ":" + slip.revised.isoformat()
        yield alert(key, "Corrected payslip available" if slip.revised else "Payslip available", slip.month,
                    f"/?page=Documents&doc={slip.pk}", slip.revised.timestamp() if slip.revised else slip.pk)
    for file in FileRequest.objects.filter(employee=user).filter(Q(document__in=visible.exclude(kind="Payslip"))|Q(declined=True)).order_by("-pk")[:10]:
        yield alert(f"request-outcome:{file.pk}","Request declined" if file.declined else "File ready",
            f"{file.kind} · {file.month}","/?page=Documents"+(f"&doc={file.document_id}" if file.document_id else ""),file.pk)
    from .models import LeaveRequest
    for req in LeaveRequest.objects.filter(employee=user,decided__isnull=False).order_by("-decided")[:10]:
        yield alert(f"decision:{req.pk}","Leave "+req.status.lower(),str(req.start),"/?page=Leave",req.pk)
    for doc in visible.filter(requested=True,signed=None).annotate(revised=Max("revisions__changed_at")):
        key = f"doc:{doc.pk}" + (":" + doc.revised.isoformat() if doc.revised else "")
        yield alert(key,"Signature requested",doc.title,f"/?page=Documents&doc={doc.pk}",doc.pk)
    projects=allowed_lessons(user).filter(kind="Project",training__status="Published")
    latest={}
    for work in Submission.objects.filter(user=user,lesson__in=projects):
        latest.setdefault(work.lesson_id,work)
    for project in projects:
        from .projects import blocked
        if blocked(user,project):
            continue
        url=f"/?page=Trainings&course={project.training_id}&lesson={project.pk}"
        work=latest.get(project.pk)
        if work and work.state=="For review":
            continue
        if work and work.reviewed:
            yield alert(f"review:{work.pk}", "Project approved" if work.state=="Approved" else "Revision requested",
                        project.title,url,work.reviewed.timestamp())
            if work.state=="Approved":
                continue
        overdue=project.project_due and project.project_due<today
        if overdue or not work:
            yield alert(f"brief:{project.pk}:{project.project_due}:{bool(overdue)}",
                        "Project overdue" if overdue else "New project",project.title,url,project.pk,bool(overdue))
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
