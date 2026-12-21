import re
import shutil
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from zoneinfo import ZoneInfo

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.db.models import Q, Sum
from django.http import Http404, StreamingHttpResponse, HttpResponse
from django.shortcuts import get_object_or_404 as get, redirect, render
from .training_text import clean_document, plain, richtext
from PIL import Image

from .models import TrainingCategory, Training, Lesson, Enrollment, LessonDone, LessonFile, LessonChunk
from .finance import cipher

ADMIN = {"Library":"Training Library","Assign":"Assign Training","Progress":"Employee Progress",
         "Categories":"Categories","Trainings":"My Trainings"}
MB = 1024**2
MANILA = ZoneInfo("Asia/Manila")


def pending(user):
    done = LessonDone.objects.filter(user=user).values("lesson_id")
    courses = Lesson.objects.exclude(pk__in=done).values("training_id")
    return Enrollment.objects.filter(user=user, training__status="Published",
        training_id__in=courses).select_related("training").order_by("due","id")


def youtube(url):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if host == "youtu.be":
        code = parsed.path.strip("/")
    elif host in ("youtube.com","www.youtube.com","m.youtube.com","www.youtube-nocookie.com"):
        code = parse_qs(parsed.query).get("v",[""])[0] or parsed.path.split("/")[-1]
    else:
        return ""
    return code if re.fullmatch(r"[\w-]{11}",code,re.ASCII) else ""


def resources(value):
    for line in value.splitlines():
        if line.strip():
            name, sep, url = line.partition("|")
            url = (url if sep else name).strip()
            URLValidator(schemes=["https","http"])(url)
            yield name.strip() or url, url


class CategoryForm(forms.ModelForm):
    class Meta:
        model = TrainingCategory
        fields = ("name","icon","color")
        widgets = {"color": forms.TextInput(attrs={"type":"color"})}
        labels = {"icon":"Icon or initials"}

    def clean_color(self):
        value = self.cleaned_data["color"]
        if not re.fullmatch("#[0-9a-fA-F]{6}",value):
            raise ValidationError("Choose a color.")
        return value


class CourseForm(forms.ModelForm):
    def clean_description(self):
        return clean_document(self.cleaned_data["description"])

    class Meta:
        model = Training
        fields = ("title","category","description")
        widgets = {"description": forms.Textarea(attrs={"rows":5})}


class LessonForm(forms.ModelForm):
    def clean_content(self):
        return clean_document(self.cleaned_data["content"])

    class Meta:
        model = Lesson
        fields = ("title","kind","url","content","minutes","links")
        widgets = {"content":forms.Textarea(attrs={"rows":9}),"links":forms.Textarea(attrs={"rows":3})}

    def clean(self):
        data = super().clean()
        kind = data.get("kind")
        url = data.get("url","")
        if kind in ("ClickUp","YouTube"):
            host = urlsplit(url).hostname or ""
            if not url.startswith("https://") or (kind=="YouTube" and not youtube(url)) or (
                kind=="ClickUp" and host!="clickup.com" and not host.endswith(".clickup.com")):
                self.add_error("url","Enter a valid HTTPS link for this provider.")
        else:
            data["url"] = ""
        if kind=="Reading" and not data.get("content"):
            self.add_error("content","Enter reading content.")
        if not data.get("minutes"):
            data["minutes"] = max(1,(len(plain(data.get("content","")).split())+199)//200) if kind=="Reading" else None
        list(resources(data.get("links","")))
        return data


def store_files(request, lesson):
    files = request.FILES
    lesson.files.filter(pk__in=request.POST.getlist("remove")).delete()
    for role in ("image","video"):
        if files.get(role) or lesson.kind != {"image":"Reading","video":"MP4"}[role]:
            lesson.files.filter(role=role).delete()
    if lesson.kind=="MP4" and not (files.get("video") or lesson.files.filter(role="video").exists()):
        raise ValidationError("Choose an MP4 file.")
    uploads = [(k,f) for k in ("video","image","resource") for f in files.getlist(k)]
    size = sum(f.size for k,f in uploads)
    used = LessonFile.objects.aggregate(s=Sum("size"))["s"] or 0
    disk = Path(settings.DATABASES["default"]["NAME"]).parent
    if size and (used+size>350*MB or shutil.disk_usage(disk).free < 4*size+150*MB):
        raise ValidationError("Training storage limit reached. Use a video link or smaller file.")
    for role,file in uploads:
        if not 0 < file.size <= (80 if role=="video" else 10)*MB:
            raise ValidationError("Use a nonempty file up to 80 MB for video or 10 MB for other files.")
        if role=="video" and (lesson.kind!="MP4" or file.read(8)[4:]!=b"ftyp" or not file.name.lower().endswith(".mp4")):
            raise ValidationError("Choose a valid MP4.")
        if role=="image":
            try:
                image = Image.open(file)
                if image.format not in ("JPEG","PNG","WEBP") or lesson.kind!="Reading":
                    raise ValueError
                image.verify()
            except (ValueError,OSError,Image.DecompressionBombError,SyntaxError):
                raise ValidationError("Use a JPEG, PNG or WebP image.")
        file.seek(0)
        asset = lesson.files.create(name=file.name,role=role,size=file.size)
        while block:=file.read(MB):
            LessonChunk.objects.create(asset=asset,encrypted=cipher().encrypt(block))


def serve(request,asset):
    from django.utils.http import content_disposition_header
    size = asset.size
    start,end = 0,size-1
    match = re.fullmatch(r"bytes=(\d+)-(\d*)",request.headers.get("Range",""))
    if match:
        start = int(match[1])
        end = min(end,int(match[2] or end))
        if start>end:
            return HttpResponse(status=416,headers={"Content-Range":f"bytes */{size}"})
    def blocks():
        chunks = asset.lessonchunk_set.order_by("id")[start//MB:end//MB+1]
        for index,row in enumerate(chunks.iterator(chunk_size=1),start//MB):
            offset = index*MB
            yield cipher().decrypt(bytes(row.encrypted))[max(0,start-offset):end-offset+1]
    mime = {"video":"video/mp4","resource":"application/octet-stream"}.get(asset.role)
    if not mime:
        first = cipher().decrypt(bytes(asset.lessonchunk_set.first().encrypted))
        mime = "image/png" if first.startswith(b"\x89PNG") else "image/webp" if first.startswith(b"RIFF") else "image/jpeg"
    response = StreamingHttpResponse(blocks(),content_type=mime,status=206 if match else 200)
    response["Content-Length"] = end-start+1
    response["Accept-Ranges"] = "bytes"
    response["Cache-Control"] = "private, no-store"
    response["Content-Disposition"] = content_disposition_header(asset.role=="resource",asset.name)
    if match:
        response["Content-Range"] = f"bytes {start}-{end}/{size}"
    return response


def summary(course, user, done):
    lessons = list(course.lessons.all())
    for item in lessons:
        item.finished = done.get((user.pk,item.pk))
    finished = [i.finished for i in lessons if i.finished]
    complete = len(finished)==len(lessons) and bool(lessons)
    return dict(course=course, lessons=lessons, count=len(finished), total=len(lessons),
                percent=int(len(finished)*100/max(len(lessons),1)),
                minutes=sum(i.minutes or 0 for i in lessons) if all(i.minutes for i in lessons) else None,
                next=next((i for i in lessons if not i.finished),None),
                state="Completed" if complete else "In progress" if finished else "Not started",
                completed=max(finished).astimezone(MANILA) if complete else None)


def screen(r,page,nav,admin_groups):
    user = r.user
    from .models import Profile
    u = user
    profile = Profile.objects.filter(user=u).first()
    manager = profile and profile.is_manager
    staff = user.is_staff
    q = r.GET
    post = r.POST if r.method=="POST" else None
    now = datetime.now(MANILA)
    month = now.strftime("%Y-%m")
    today = now.date()
    page_title = ADMIN[page]
    if not staff and page!="Trainings":
        raise PermissionDenied
    people = User.objects.filter(is_active=True,is_staff=False).order_by("first_name","username")
    categories = TrainingCategory.objects.all()
    courses = Training.objects.select_related("category").prefetch_related("lessons")
    published = courses.filter(status="Published")
    visible = published if staff else published.filter(enrollments__user=user)
    if q.get("file"):
        return serve(r,get(LessonFile,pk=q["file"],lesson__training__in=courses if staff else visible))
    course = get(courses if staff else visible,pk=q["course"]) if q.get("course") else None
    lesson = get(course.lessons,pk=q["lesson"]) if course and q.get("lesson") else None
    cat = get(categories,pk=q["cat"]) if q.get("cat") and staff else None
    category_form = CategoryForm(instance=cat)
    action = post.get("act") if post is not None else None
    if action and not staff and action!="done":
        raise PermissionDenied
    library = "/?page=Library"
    edit = library+f"&course={course.pk}" if course else library
    mine = "/?page=Trainings"
    if action=="done":
        if not lesson or course.status!="Published":
            raise PermissionDenied
        LessonDone.objects.get_or_create(user=user,lesson=lesson)
        messages.success(r,"Lesson completed!")
        return redirect(mine+f"&course={course.pk}")
    if page=="Categories":
        if action=="archive" and cat:
            cat.archived = not cat.archived
            cat.save()
            return redirect("/?page=Categories")
        if action=="category":
            category_form = CategoryForm(post,instance=cat)
            if category_form.is_valid():
                category_form.save()
                return redirect("/?page=Categories")
    if page=="Library":
        if action=="quickcat":
            from django.http import JsonResponse
            form = CategoryForm(post)
            if form.is_valid():
                obj = form.save()
                return JsonResponse({"id":obj.pk,"name":obj.name})
            return JsonResponse({"error":form.errors.as_text()})
        if action=="status" and course:
            status = post["status"]
            if status not in ("Published","Archived","Draft"):
                raise Http404
            if status=="Published" and not course.lessons.exists():
                messages.error(r,"Add a lesson before publishing.")
                return redirect(edit)
            course.status = status
            course.save(update_fields=["status"])
            return redirect(f"/?page=Assign&course={course.pk}" if "assign" in post else library)
        if action=="move" and lesson:
            items = list(course.lessons.all())
            a = items.index(lesson)
            b = a+(1 if post["step"]=="down" else -1)
            if 0<=b<len(items):
                items[a],items[b] = items[b],items[a]
                for idx,item in enumerate(items):
                    item.position = idx
                Lesson.objects.bulk_update(items,["position"])
            return redirect(edit)
        if course and (lesson or "add" in q):
            form = LessonForm(post,instance=lesson)
            if action=="lesson" and form.is_valid():
                try:
                    with transaction.atomic():
                        obj = form.save(commit=False)
                        obj.training = course
                        if not lesson:
                            obj.position = course.lessons.count()
                        obj.save()
                        store_files(r,obj)
                    return redirect(edit)
                except ValidationError as exc:
                    form.add_error(None,exc)
            initial_html = richtext(form["content"].value() or "")
            mode="lesson"
        elif course or "new" in q:
            form = CourseForm(post,instance=course)
            form.fields["category"].queryset = categories.filter(Q(archived=False)|Q(pk=course.category_id if course else None))
            if action=="course" and form.is_valid():
                obj = form.save()
                return redirect(library+f"&course={obj.pk}"+("&add=1" if "add" in post else ""))
            initial_html = richtext(form["description"].value() or "")
            mode="editor"
    if page=="Assign":
        if action=="assign":
            selected = get(published,pk=post["training"])
            recipients = people if post.get("all") else people.filter(pk__in=post.getlist("person"))
            try:
                due = forms.DateField(required=False).clean(post.get("due"))
            except ValidationError:
                messages.error(r,"Choose a valid deadline.")
                return redirect(f"/?page=Assign&course={selected.pk}")
            if recipients.exists():
                with transaction.atomic():
                    for person in recipients:
                        Enrollment.objects.update_or_create(user=person,training=selected,
                            defaults=dict(due=due,instructions=clean_document(post.get("instructions",""))))
                messages.success(r,"Training assigned. Existing lesson progress was kept.")
                return redirect("/?page=Progress")
            messages.error(r,"Select at least one employee.")
            initial_html = richtext(post.get("instructions",""))
    if page=="Progress":
        data = LessonDone.objects.filter(user__is_staff=False)
        done = {(i.user_id,i.lesson_id):i.finished for i in data}
        groups = []
        total = complete = started = 0
        for person in people:
            entries = person.enrollment_set.select_related("training").prefetch_related("training__lessons")
            if course:
                entries = entries.filter(training=course)
            rows = []
            for entry in entries:
                info = summary(entry.training, person, done)
                rows.append((entry,info))
                total += 1
                complete += bool(info["completed"])
                started += info["state"]=="In progress"
            if rows:
                n = sum(bool(i["completed"]) for e,i in rows)
                groups.append((person,rows,n,int(100*n/len(rows))))
        remaining = total-complete-started
    if page in ("Library","Trainings"):
        done = {(user.pk,i.lesson_id):i.finished for i in LessonDone.objects.filter(user=user)}
        if course:
            info = summary(course,user,done)
            enrollment = course.enrollments.filter(user=user).first()
            if page=="Trainings":
                description_html = richtext(course.description)
                instructions_html = richtext(enrollment.instructions) if enrollment else ""
                preview = course.status!="Published" or "preview" in q
                lesson = lesson or info["next"] or course.lessons.first()
                if lesson:
                    content = richtext(lesson.content)
                    links = list(resources(lesson.links))
                    video_id = youtube(lesson.url) if lesson.kind=="YouTube" else ""
                    assets = lesson.files.all()
        else:
            search = q.get("search","").strip().casefold()
            listing = courses if page=="Library" else visible
            if page=="Library" and q.get("status"):
                listing = listing.filter(status=q["status"])
            if q.get("category"):
                listing = listing.filter(category_id=q["category"])
            grouped = {}
            history = []
            if page=="Trainings":
                past = courses.filter(status="Archived",lessons__lessondone__user=user).distinct()
                history = [summary(item,user,done) for item in past]
            assignments = {e.training_id:e for e in user.enrollment_set.all()}
            from django.db.models import Count
            listing = listing.annotate(employee_count=Count("enrollments",filter=Q(enrollments__user__is_staff=False)))
            for item in listing.order_by("category__name","title"):
                row = summary(item,user,done)
                if search and search not in item.title.casefold() and not any(search in i.title.casefold() for i in row["lessons"]):
                    continue
                if page=="Trainings" and q.get("status") and q["status"]!=row["state"]:
                    continue
                row["assignment"] = assignments.get(item.pk)
                if staff:
                    row["assigned"] = item.employee_count
                grouped.setdefault(item.category,[]).append(row)
            statuses = ["Draft","Published","Archived"] if page=="Library" else ["Not started","In progress","Completed"]
    response = render(r,"trainings.html",locals())
    # YouTube requires the embedding origin for playback and the duration probe.
    # Keep Django's same-origin default elsewhere, including non-video lessons.
    if (page == "Trainings" and lesson and lesson.kind == "YouTube") or (
        page == "Library" and course and (lesson or "add" in q)
    ):
        response["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response
