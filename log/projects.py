from pathlib import Path
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from .models import Lesson, LessonDone, Submission


def blocked(user, lesson):
    if user.is_staff:
        return False
    from .trainings import allowed_lessons
    return allowed_lessons(user).filter(
        training_id=lesson.training_id,kind="Project",gate=True
    ).filter(Q(position__lt=lesson.position) | Q(position=lesson.position,pk__lt=lesson.pk)).exclude(
        pk__in=LessonDone.objects.filter(user=user).values("lesson_id")).exists()


def decorate(work):
    from .trainings import resources
    work.urls=list(resources(work.links))
    return work


def workspace(user,lesson):
    versions=list(lesson.submissions.filter(user=user).prefetch_related("uploads"))
    latest=versions[0] if versions else None
    draft=latest if latest and latest.state=="Draft" else None
    return dict(draft=draft, latest=latest, version=latest.version if latest else 0,
                history=[decorate(v) for v in versions if v!=draft],
                editable=not latest or bool(draft) or latest.state=="Revision requested")


@transaction.atomic
def submit(request,lesson,send):
    from .trainings import resources, save_uploads
    lesson=Lesson.objects.select_for_update().get(pk=lesson.pk)
    user=request.user
    data=request.POST
    latest=lesson.submissions.filter(user=user).first()
    if data.get("version")!=str(latest.version if latest else 0):
        raise ValidationError("Your submission changed. Refresh and try again.")
    if latest and latest.state not in ("Draft","Revision requested"):
        raise PermissionDenied
    work=latest if latest and latest.state=="Draft" else Submission.objects.create(
        user=user,lesson=lesson,version=latest.version+1 if latest else 1)
    work.notes=data.get("notes","").strip()
    work.links="\n".join(x.strip() for x in data.getlist("work_link") if x.strip())
    if len(work.notes)>10000 or len(work.links)>16000:
        raise ValidationError("Shorten your notes or links.")
    list(resources(work.links))
    work.uploads.filter(pk__in=data.getlist("discard")).delete()
    uploads=[]
    for f in request.FILES.getlist("work_file"):
        suffix=Path(f.name).suffix.lower()
        if suffix not in (".jpg",".jpeg",".png",".webp",".mp4",".pdf",".zip"):
            raise ValidationError("Upload MP4, JPEG, PNG, WebP, PDF or ZIP files.")
        role="clip" if suffix==".mp4" else "image" if suffix in (".jpg",".jpeg",".png",".webp") else "resource"
        uploads.append((role,f))
    save_uploads(lesson,uploads,submission=work)
    if send:
        if not work.links and not work.uploads.exists():
            raise ValidationError("Attach a file or provide a link before submitting.")
        work.state="For review"
        work.submitted=timezone.now()
    work.save()
    messages.success(request,"Project submitted for review." if send else "Project draft saved.")
    return redirect(f"/?page=Trainings&course={lesson.training_id}&lesson={lesson.pk}")


def queue(request):
    from .trainings import richtext, resources
    items=Submission.objects.exclude(state="Draft").select_related("user","lesson__training")
    if request.GET.get("work"):
        current=decorate(get_object_or_404(items,pk=request.GET["work"]))
        earlier=[decorate(v) for v in items.filter(lesson=current.lesson,user=current.user,version__lt=current.version)]
        return dict(current=current,earlier=earlier,brief=richtext(current.lesson.content),
                    attachments=current.lesson.files.filter(submission=None,role="resource"),references=list(resources(current.lesson.links)))
    state=request.GET.get("state","")
    term=request.GET.get("search","").strip()
    if term:
        items=items.filter(Q(user__first_name__icontains=term)|Q(user__last_name__icontains=term)|
            Q(user__username__icontains=term)|Q(lesson__title__icontains=term)|Q(lesson__training__title__icontains=term))
    if state:
        items=items.filter(state=state)
    return dict(states=["For review","Approved","Revision requested"],items=items.prefetch_related("uploads").order_by("-submitted"),term=term,state=state)


@transaction.atomic
def review(request):
    work=get_object_or_404(Submission.objects.select_for_update(),pk=request.GET.get("work"),state="For review")
    approve=request.POST["act"]=="approve_project"
    work.feedback=request.POST.get("feedback","").strip()
    if not approve and (not work.lesson.revisions or not work.feedback):
        raise ValidationError("Enable revisions and include feedback to request changes.")
    work.state="Approved" if approve else "Revision requested"
    work.reviewer=request.user
    work.reviewed=timezone.now()
    work.save()
    if approve:
        LessonDone.objects.get_or_create(user=work.user,lesson=work.lesson)
    messages.success(request,work.state)
    return redirect(f"/?page=Projects&work={work.pk}")
