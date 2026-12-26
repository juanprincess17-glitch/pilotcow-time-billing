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
from django.db.models import Q, Sum, Count, F
from django.http import Http404, StreamingHttpResponse, HttpResponse
from django.shortcuts import get_object_or_404 as get, redirect, render
from .training_text import PREFIX, clean_document, plain, richtext
from PIL import Image, ImageOps
from io import BytesIO
from django.db.models import Prefetch

from .models import TrainingCategory, Training, Lesson, Enrollment, LessonDone, LessonFile, LessonChunk
from .finance import cipher
from .models import LessonVideo, VideoDone

from . import projects, quizzes, headers
from .models import Submission, Quiz, Attempt

ADMIN = {"Library":"Training Library","Assign":"Assign Training","Progress":"Employee Progress","Projects":"Project Submissions",
         "Viewing":"Video history","QuizResults":"Quiz results","Transcripts":"Transcripts","Categories":"Categories","Trainings":"My Trainings"}
MB = 1024**2
MANILA = ZoneInfo("Asia/Manila")


def allowed_lessons(user):
    if user.is_staff:
        return Lesson.objects.all()
    return Lesson.objects.filter(training__enrollments__user=user).filter(
        Q(restricted=False) | Q(pk__in=user.selected_lessons.values("pk")))


def lesson_items(user):
    attempts = Attempt.objects.filter(user=user).only("quiz_id","number","submitted","score").order_by("-number")
    tests = Quiz.objects.defer("questions").prefetch_related(
        Prefetch("attempt_set", queryset=attempts, to_attr="own"))
    return allowed_lessons(user).prefetch_related(Prefetch("quiz", queryset=tests, to_attr="assessment"))


def lesson_prefetch(user, path="lessons"):
    return Prefetch(path,queryset=lesson_items(user),to_attr="accessible_lessons")


@transaction.atomic
def arrange_courses(ids):
    records=list(Training.objects.select_for_update().only("pk","rank"))
    by_id={str(obj.pk):obj for obj in records}
    if len(ids)!=len(records) or set(ids)!=set(by_id):
        raise ValidationError("The training list changed. Reload and try again.")
    for index,key in enumerate(ids):
        by_id[key].rank=index
    Training.objects.bulk_update(records,["rank"])


def pending(user):
    done = LessonDone.objects.filter(user=user).values("lesson_id")
    passed = Attempt.objects.filter(user=user, submitted__isnull=False,
                                    score__gte=F("quiz__passing")).values("quiz_id")
    courses = allowed_lessons(user).filter(optional=False).filter(
        ~Q(pk__in=done) | (Q(quiz__isnull=False) & ~Q(quiz__pk__in=passed))
    ).values("training_id")
    return Enrollment.objects.filter(user=user, training__status="Published",
        training_id__in=courses).select_related("training").order_by("due","id")


def youtube(url):
    url = url.strip()
    try:
        parsed = urlsplit(url if "://" in url else "https://"+url.lstrip("/"))
        host = parsed.hostname or ""
    except ValueError:
        return ""
    if parsed.scheme not in ("http","https") or parsed.username:
        return ""
    parts = parsed.path.strip("/").split("/")
    if host in ("youtu.be","www.youtu.be"):
        code = parts[0]
    elif host in ("youtube.com","www.youtube.com","m.youtube.com","music.youtube.com",
                  "youtube-nocookie.com","www.youtube-nocookie.com"):
        code = parse_qs(parsed.query).get("v",[""])[0]
        if len(parts)==2 and parts[0] in ("shorts","embed","live","v"):
            code = parts[1]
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
    artwork=forms.FileField(required=False)
    remove_cover=forms.BooleanField(required=False)

    gradient = forms.ChoiceField(required=False, choices=[("", "Automatic"), *headers.GRADIENTS.items()])
    logo_ids = forms.MultipleChoiceField(required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.icons = headers.library()
        self.fields["logo_ids"].choices = [(k, icon["name"]) for k,icon in self.icons.items()]
        self.initial.update(gradient=self.instance.gradient, logo_ids=self.instance.logos)

    def clean_logo_ids(self):
        keys = list(dict.fromkeys(self.cleaned_data["logo_ids"]))
        if len(keys)>4:
            raise ValidationError("Choose up to four logos.")
        return keys

    def clean_artwork(self):
        file=self.cleaned_data.get("artwork")
        if not file:
            return None
        if file.size>5*MB:
            raise ValidationError("Choose a cover under 5 MB.")
        try:
            with Image.open(file) as image:
                if image.format not in ("JPEG","WEBP","PNG") or image.width*image.height>20000000:
                    raise ValueError
                image.thumbnail((1200,800))
                result=BytesIO()
                ImageOps.exif_transpose(image).convert("RGB").save(result,"JPEG",quality=82)
                return result.getvalue()
        except (ValueError,OSError,Image.DecompressionBombError,SyntaxError):
            raise ValidationError("Choose a PNG, JPEG or WebP up to 20 megapixels.")

    def save(self,commit=True):
        if "gradient" in self.data or "logo_ids" in self.data:
            self.instance.gradient = self.cleaned_data["gradient"]
            self.instance.logos = self.cleaned_data["logo_ids"]
        if self.cleaned_data.get("artwork"):
            self.instance.cover=self.cleaned_data["artwork"]
        elif self.cleaned_data.get("remove_cover"):
            self.instance.cover=b""
        return super().save(commit)

    def clean_description(self):
        return clean_document(self.cleaned_data["description"])

    class Meta:
        model = Training
        fields = ("title","category","description")
        widgets = {"description": forms.Textarea(attrs={"rows":5})}


class EmployeeChoice(forms.ModelMultipleChoiceField):
    def label_from_instance(self,person):
        return person.get_full_name() or person.username


class LessonForm(forms.ModelForm):
    audience=EmployeeChoice(queryset=User.objects.filter(is_staff=False,is_active=True).order_by("first_name","username"),
                            required=False,widget=forms.CheckboxSelectMultiple)

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        if self.instance.kind=="Project":
            self.fields["kind"].disabled=True
            self.fields["project_due"].widget=forms.DateInput(format="%Y-%m-%d",attrs={"type":"date"})
        else:
            self.fields["kind"].choices=[c for c in self.fields["kind"].choices if c[0]!="Project"]
            for field in ("project_due","gate","optional","revisions"):
                self.fields.pop(field)
        if self.instance.pk:
            if self.instance.kind=="Series":
                self.fields["kind"].disabled=True
            else:
                self.fields["kind"].choices=[choice for choice in self.fields["kind"].choices if choice[0]!="Series"]


    def clean_content(self):
        return clean_document(self.cleaned_data["content"])

    class Meta:
        model = Lesson
        fields = ("title","kind","url","content","minutes","links","practice","restricted","audience","project_due","gate","optional","revisions")
        widgets = {"content":forms.Textarea(attrs={"rows":9}),"links":forms.Textarea(attrs={"rows":3})}

    def clean(self):
        data = super().clean()
        if self.instance.restricted and "access_form" not in self.data and "restricted" not in self.data:
            raise ValidationError("Reload to confirm lesson access before saving.")
        if not data.get("restricted"):
            data["audience"]=User.objects.none()
        elif not data.get("audience"):
            self.add_error("audience","Select at least one employee or choose everyone assigned.")
        kind = data.get("kind")
        url = data.get("url","")
        if self.instance.pk and self.instance.kind=="Series" and kind!="Series":
            self.add_error("kind","Keep the video series type to preserve its videos.")
        if kind in ("ClickUp","YouTube"):
            host = urlsplit(url).hostname or ""
            if not url.startswith("https://") or (kind=="YouTube" and not youtube(url)) or (
                kind=="ClickUp" and host!="clickup.com" and not host.endswith(".clickup.com")):
                self.add_error("url","Enter a valid HTTPS link for this provider.")
        else:
            data["url"] = ""
        if kind=="Project":
            if not plain(data.get("content","")).strip():
                self.add_error("content","Add a project brief.")
            if data.get("optional") and data.get("gate"):
                self.add_error("gate","Optional projects cannot lock later lessons.")
        if kind=="Reading" and not data.get("content"):
            self.add_error("content","Enter reading content.")
        if not data.get("minutes"):
            data["minutes"] = max(1,(len(plain(data.get("content","")).split())+199)//200) if kind=="Reading" else None
        list(resources(data.get("links","")))
        return data


def store_files(request, lesson):
    files = request.FILES
    shared=lesson.files.filter(submission=None)
    shared.exclude(role="clip").filter(pk__in=request.POST.getlist("remove")).delete()
    for role in ("image","video"):
        if files.get(role) or lesson.kind!="Project" and lesson.kind != {"image":"Reading","video":"MP4"}[role]:
            shared.filter(role=role).delete()
    if lesson.kind=="MP4" and not (files.get("video") or lesson.files.filter(role="video").exists()):
        raise ValidationError("Choose an MP4 file.")
    uploads = [(k,f) for k in ("video","image","resource") for f in files.getlist(k)]
    save_uploads(lesson,uploads)


def save_uploads(lesson, uploads, submission=None):
    size = sum(f.size for k,f in uploads)
    used = LessonFile.objects.aggregate(s=Sum("size"))["s"] or 0
    disk = Path(settings.DATABASES["default"]["NAME"]).parent
    if size and (used+size>350*MB or shutil.disk_usage(disk).free < 4*size+150*MB):
        raise ValidationError("Training storage limit reached. Use a video link or smaller file.")
    for role,file in uploads:
        if not 0 < file.size <= (80 if role in ("video","clip") else 10)*MB:
            raise ValidationError("Use a nonempty file up to 80 MB for video or 10 MB for other files.")
        if role in ("video","clip") and (file.read(8)[4:]!=b"ftyp" or not file.name.lower().endswith(".mp4")):
            raise ValidationError("Choose a valid MP4.")
        if role=="image":
            try:
                image = Image.open(file)
                if image.format not in ("JPEG","PNG","WEBP") or lesson.kind not in ("Reading","Project"):
                    raise ValueError
                image.verify()
            except (ValueError,OSError,Image.DecompressionBombError,SyntaxError):
                raise ValidationError("Use a JPEG, PNG or WebP image.")
        file.seek(0)
        asset = lesson.files.create(submission=submission,name=file.name,role=role,size=file.size)
        while block:=file.read(MB):
            LessonChunk.objects.create(asset=asset,encrypted=cipher().encrypt(block))
        if role=="clip" and not submission:
            return asset


class VideoForm(forms.ModelForm):
    upload = forms.FileField(required=False)
    runtime = forms.CharField(max_length=10,widget=forms.TextInput(attrs={"placeholder":"6:53"}))

    class Meta:
        model = LessonVideo
        fields = ("title","source","url","description")
        widgets = {"description":forms.Textarea(attrs={"rows":3})}

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        if self.instance.pk:
            minutes,seconds=divmod(self.instance.seconds,60)
            self.initial["runtime"]=f"{minutes}:{seconds:02d}"

    def clean_runtime(self):
        value=self.cleaned_data["runtime"]
        if not re.fullmatch(r"(?:[0-9]{1,3}:)?[0-9]{1,3}:[0-5][0-9]",value):
            raise ValidationError("Use M:SS or H:MM:SS.")
        parts=list(map(int,value.split(":")))
        seconds=sum(n*60**i for i,n in enumerate(reversed(parts)))
        if not seconds or seconds>86400 or (len(parts)==3 and parts[1]>59):
            raise ValidationError("Enter a duration between 1 second and 24 hours.")
        return seconds

    def clean(self):
        data=super().clean()
        source=data.get("source")
        if source=="MP4":
            data["url"]=""
            if not data.get("upload") and not self.instance.asset_id:
                self.add_error("upload","Choose an MP4 file.")
        elif source:
            url=data.get("url","")
            host=urlsplit(url).hostname or ""
            if not url.startswith("https://") or (source=="YouTube" and not youtube(url)) or (
                    source=="ClickUp" and host!="clickup.com" and not host.endswith(".clickup.com")):
                self.add_error("url","Use an HTTPS video link for the selected provider.")
        return data


class SeriesForms(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        existing=set(self.get_queryset().values_list("pk",flat=True))
        ids=[f.instance.pk for f in self.initial_forms]
        if len(ids)!=len(existing) or set(ids)!=existing:
            raise ValidationError("The video list changed. Reload before editing.")


VideoForms=forms.inlineformset_factory(Lesson,LessonVideo,form=VideoForm,
    formset=SeriesForms,extra=0,min_num=1,validate_min=True,max_num=60,validate_max=True,
    can_order=True,can_delete=True)


def save_series(lesson,forms):
    seconds=0
    for f in forms.deleted_forms:
        clip=f.instance
        if clip.pk:
            asset=clip.asset
            clip.delete()
            if asset:
                asset.delete()
    for position,f in enumerate(forms.ordered_forms):
        clip=f.save(commit=False)
        clip.lesson=lesson
        clip.position=position
        clip.seconds=f.cleaned_data["runtime"]
        seconds+=clip.seconds
        upload=f.cleaned_data.get("upload")
        if clip.source!="MP4" or upload:
            if clip.asset_id:
                clip.asset.delete()
            clip.asset=save_uploads(lesson,[("clip",upload)]) if clip.source=="MP4" else None
        if clip.pk and (upload or {"source","url"}.intersection(f.changed_data)):
            clip.checks.all().delete()
        clip.save()
    # Reordering and description changes keep individual checks intact.
    complete=set(VideoDone.objects.filter(video__lesson=lesson).values("user_id")
        .annotate(n=Count("video")).filter(n=len(forms.ordered_forms)).values_list("user_id",flat=True))
    LessonDone.objects.filter(lesson=lesson).exclude(user_id__in=complete).delete()
    for uid in complete:
        LessonDone.objects.get_or_create(lesson=lesson,user_id=uid)
    lesson.series_seconds=seconds
    lesson.minutes=(seconds+59)//60
    lesson.save(update_fields=["series_seconds","minutes"])


@transaction.atomic
def update_video(request,lesson):
    video=get(lesson.videos,pk=request.POST["video"])
    user=request.user
    if request.POST.get("watched"):
        VideoDone.objects.get_or_create(video=video,user=user)
    else:
        VideoDone.objects.filter(video=video,user=user).delete()
        LessonDone.objects.filter(lesson=lesson,user=user).delete()
    pending=lesson.videos.exclude(checks__user=user).first()
    if not pending:
        LessonDone.objects.get_or_create(lesson=lesson,user=user)
        messages.success(request,"All videos complete. Great work!")
    anchor=f"#clip-{pending.pk}" if pending else "#series-finished"
    return redirect(f"/?page=Trainings&course={lesson.training_id}&lesson={lesson.pk}"+anchor)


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
    if asset.role=="resource" and asset.name.lower().endswith(".zip") and "manifest" in request.GET:
        from zipfile import ZipFile, BadZipFile
        if match or size>10*MB:
            raise Http404
        try:
            with ZipFile(BytesIO(b"".join(blocks()))) as archive:
                rows=archive.infolist()
                listing=[f"{len(rows)} entries · first 200 shown"]
                listing.extend(f"{f.filename[:300]}  ({f.file_size} bytes)" for f in rows[:200])
                return HttpResponse("\n".join(listing),content_type="text/plain; charset=utf-8")
        except (BadZipFile,UnicodeError,ValueError):
            return HttpResponse("Archive preview unavailable.",content_type="text/plain",status=400)
    mime = {"clip":"video/mp4","video":"video/mp4","resource":"application/octet-stream"}.get(asset.role)
    preview_pdf = asset.role=="resource" and asset.name.lower().endswith(".pdf") and "preview_pdf" in request.GET
    if preview_pdf:
        mime="application/pdf"
    if not mime:
        first = cipher().decrypt(bytes(asset.lessonchunk_set.first().encrypted))
        mime = "image/png" if first.startswith(b"\x89PNG") else "image/webp" if first.startswith(b"RIFF") else "image/jpeg"
    response = StreamingHttpResponse(blocks(),content_type=mime,status=206 if match else 200)
    response["Content-Length"] = end-start+1
    response["Accept-Ranges"] = "bytes"
    response["Cache-Control"] = "private, no-store"
    response["Content-Disposition"] = content_disposition_header((asset.role=="resource" and not preview_pdf) or "download" in request.GET,asset.name)
    if match:
        response["Content-Range"] = f"bytes {start}-{end}/{size}"
    return response


def summary(course, user, done):
    lessons = list(course.accessible_lessons) if hasattr(course,"accessible_lessons") else list(lesson_items(user).filter(training=course))
    partial=locked=False
    videos=checked=0
    waiting=set(Submission.objects.filter(user=user,lesson__training=course).values_list("lesson_id",flat=True)) if any(l.kind=="Project" for l in lessons) else set()
    for item in lessons:
        item.locked=locked
        item.quiz_passed = None
        item.quiz_pending = False
        if item.assessment:
            attempts = item.assessment.own
            item.quiz_passed = next((a.submitted for a in attempts if a.submitted and
                                     a.score is not None and a.score >= item.assessment.passing), None)
            item.quiz_pending = not item.quiz_passed
            if item.quiz_passed:
                item.quiz_state = "Passed ✓"
            elif not attempts:
                item.quiz_state = "Not started"
            elif not attempts[0].submitted:
                item.quiz_state = "In progress"
            elif len(attempts) >= quizzes.LIMIT:
                item.quiz_state = "Not passed · No attempts left"
            else:
                item.quiz_state = f"Not passed · {quizzes.LIMIT-len(attempts)} left"
            if attempts and not item.optional:
                partial = True
        if item.pk in waiting and not item.optional:
            partial=True
        if item.kind in ("YouTube","MP4","ClickUp"):
            videos+=1
            checked+=int((user.pk,item.pk) in done)
        if item.kind=="Series":
            item.video_count=item.videos.count()
            item.checked=VideoDone.objects.filter(user=user,video__lesson=item).count()
            partial=partial or bool(item.checked)
            videos+=item.video_count
            checked+=item.checked
        item.finished = done.get((user.pk,item.pk))
        if item.gate and not item.finished and not user.is_staff:
            locked=True
        item.credit = 1 if item.finished else (
            item.checked / item.video_count if item.kind == "Series" and item.video_count else 0)
        item.percent = 100 if item.finished else min(99, round(100 * item.credit))
    required=[i for i in lessons if not i.optional]
    finished = [i.finished for i in required if i.finished]
    passed = [i.quiz_passed for i in required if i.quiz_passed]
    finished.extend(passed)
    total = len(required) + sum(bool(i.assessment) for i in required)
    credit = sum(i.credit for i in required) + len(passed)
    complete = len(finished)==total and bool(total)
    project_count=sum(i.kind=="Project" for i in lessons)
    return dict(course=course, projects=project_count, lesson_count=len(lessons)-project_count, lessons=lessons, count=len(finished), total=total, credit=credit, quizzes=sum(bool(i.assessment) for i in lessons), videos=videos, checked=checked,
                percent=100 if complete else min(99, round(100 * credit / max(total,1))),
                seconds=sum(i.duration_seconds for i in lessons) if all(i.duration_seconds for i in lessons) else None,
                next=next((i for i in required if (not i.finished or i.quiz_pending) and not i.locked and (i.pk not in waiting or i.gate)),None) or next((i for i in required if not i.finished and not i.locked),None),
                state="Completed" if complete else "In progress" if finished or partial else "Not started",
                completed=max(finished).astimezone(MANILA) if complete else None)


def change_due(entry, value, actor):
    if entry.due!=value:
        entry.deadline_history.append(dict(before=str(entry.due or "No due date"),
            after=str(value or "No due date"), actor=actor.get_full_name() or actor.username,
            stamp=datetime.now(MANILA).strftime("%b %d, %Y %H:%M")))
        entry.due=value
        entry.save(update_fields=["due","deadline_history"])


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
    if "software_logo" in q:
        return headers.logo_image(q["software_logo"])
    if staff and page=="Library" and post is not None and "add_logo" in q:
        return headers.upload(r)
    people = User.objects.filter(is_active=True,is_staff=False).order_by("first_name","username")
    categories = TrainingCategory.objects.all()
    courses = Training.objects.select_related("category").prefetch_related(lesson_prefetch(user))
    published = courses.filter(status="Published")
    accessible = allowed_lessons(user)
    visible = published if staff else published.filter(pk__in=accessible.values("training_id"))
    if q.get("cover"):
        item=get(courses if staff else visible,pk=q["cover"])
        if not item.cover:
            raise Http404
        return HttpResponse(bytes(item.cover),content_type="image/jpeg",headers={"Cache-Control":"private, no-store"})
    if q.get("file"):
        asset=get(LessonFile.objects.select_related("submission","lesson"),pk=q["file"],lesson__in=accessible,lesson__training__in=courses if staff else visible)
        if projects.blocked(user,asset.lesson) or quizzes.locked(user,asset.lesson):
            raise PermissionDenied
        if asset.submission_id and asset.submission.user_id!=user.pk and (not staff or asset.submission.state=="Draft"):
            raise Http404
        return serve(r,asset)
    course = get(courses if staff else visible,pk=q["course"]) if q.get("course") else None
    lesson = get(accessible,training=course,pk=q["lesson"]) if course and q.get("lesson") else None
    cat = get(categories,pk=q["cat"]) if q.get("cat") and staff else None
    category_form = CategoryForm(instance=cat)
    action = post.get("act") if post is not None else None
    if lesson and projects.blocked(user,lesson):
        raise PermissionDenied
    if page in ("Viewing","QuizResults","Transcripts"):
        from .reports25 import report
        return report(r,locals())
    if page=="Library" and lesson and "quiz" in q and lesson.kind!="Project":
        quiz=quizzes.Quiz.objects.filter(lesson=lesson).first()
        bank=quizzes.BANK
        preset=q.get("preset")
        questions=bank.get(preset,quiz.questions if quiz else [["",[""]*4,0]])
        if post is not None:
            try:
                return quizzes.save(r,lesson)
            except (ValidationError,ValueError,IndexError,KeyError) as exc:
                error=exc.messages[0] if isinstance(exc,ValidationError) else "Check the quiz fields."
                try:
                    questions=quizzes.questions(post)
                except (ValidationError,ValueError,IndexError):
                    pass
        return render(r,"quiz_editor.html",locals())
    if page=="Trainings" and lesson:
        if action in ("start_quiz","submit_quiz"):
            if "preview" in q or course.status!="Published":
                raise PermissionDenied
            try:
                return quizzes.run(r,lesson)
            except ValidationError as exc:
                error=exc.messages[0]
        if quizzes.locked(user,lesson):
            if action and action!="submit_quiz":
                raise PermissionDenied
            quiz=lesson.quiz
            state=quizzes.status(user,quiz)
            prompts=[(question,choices) for question,choices,_ in quiz.questions]
            return render(r,"quiz_take.html",locals())
    if page in ("Assign","Progress") and action=="deadline":
        assignment=get(Enrollment,pk=post.get("assignment"),user__is_staff=False)
        try:
            value=forms.DateField(required=False).clean(post.get("due"))
            with transaction.atomic():
                change_due(get(Enrollment.objects.select_for_update(),pk=assignment.pk),value,user)
            messages.success(r,"Deadline updated for "+str(assignment.user))
        except ValidationError:
            messages.error(r,"Enter a valid deadline or leave it empty.")
        return redirect(r.get_full_path())
    if page=="Projects":
        if action in ("approve_project","revise_project"):
            try:
                return projects.review(r)
            except ValidationError as exc:
                messages.error(r,exc.messages[0])
        review=projects.queue(r)
    if action in ("draft_project","send_project"):
        if page!="Trainings" or not lesson or lesson.kind!="Project" or course.status!="Published" or "preview" in q:
            raise PermissionDenied
        try:
            return projects.submit(r,lesson,action=="send_project")
        except ValidationError as exc:
            messages.error(r,exc.messages[0])
            action=None
    if action=="done" and lesson and lesson.kind=="Project":
        raise PermissionDenied
    if action=="video":
        if page!="Trainings" or not lesson or lesson.kind!="Series" or course.status!="Published" or "preview" in q:
            raise PermissionDenied
        return update_video(r,lesson)
    if action and not staff and action!="done":
        raise PermissionDenied
    library = "/?page=Library"
    edit = library+f"&course={course.pk}" if course else library
    mine = "/?page=Trainings"
    if page=="Library" and action in ("delete_training","delete_lesson","transfer_lesson"):
        if not staff or not course or (action=="delete_training") != (lesson is None):
            raise PermissionDenied
        target = lesson or course
        if post.get("confirm") != str(target.pk):
            raise PermissionDenied
        with transaction.atomic():
            source = get(Training.objects.select_for_update(), pk=course.pk)
            if action=="delete_training":
                source.delete()
                messages.success(r, "Training deleted.")
                return redirect(library)
            item = get(Lesson.objects.select_for_update(), pk=lesson.pk, training=source)
            if action=="transfer_lesson":
                if not re.fullmatch(r"[0-9]{1,18}", post.get("destination","")):
                    raise Http404
                destination = get(Training.objects.select_for_update().exclude(pk=source.pk),
                                  pk=post.get("destination"))
                last = destination.lessons.order_by("-position").values_list("position",flat=True).first()
                item.position = 0 if last is None else last + 1
                item.training = destination
                item.save(update_fields=["training","position"])
                messages.success(r, f"Lesson moved to {destination.title}.")
                edit = library+f"&course={destination.pk}"
            else:
                item.delete()
                messages.success(r, "Lesson deleted.")
            remaining = list(source.lessons.only("id","position"))
            if remaining:
                for index, row in enumerate(remaining):
                    row.position = index
                Lesson.objects.bulk_update(remaining, ["position"])
            elif source.status=="Published":
                source.status="Draft"
                source.save(update_fields=["status"])
                messages.info(r, f"{source.title} is now a draft because it has no lessons.")
        return redirect(edit)
    if page=="Library" and action=="arrange":
        try:
            arrange_courses(post.getlist("ordered"))
            messages.success(r,"Training order saved.")
        except ValidationError as exc:
            messages.error(r,exc.messages[0])
        return redirect(library)
    if action=="done":
        if page!="Trainings" or "preview" in q or not lesson or lesson.kind in ("Series","Project") or course.status!="Published":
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
        if action=="reorder_outline" and course:
            with transaction.atomic():
                outline=list(course.lessons.select_for_update())
                order=post.getlist("item")
                if sorted(order)!=sorted(str(l.pk) for l in outline):
                    raise PermissionDenied
                for l in outline:
                    l.position=order.index(str(l.pk))
                Lesson.objects.bulk_update(outline,["position"])
            return redirect(edit)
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
            project_mode = lesson.kind=="Project" if lesson else "project" in q
            initial_kind = q.get("type") if q.get("type") in ("Reading","YouTube","Series","MP4") else "Reading"
            form = LessonForm(post,instance=lesson or Lesson(kind="Project" if project_mode else initial_kind))
            shared_files=lesson.files.filter(submission=None) if lesson else []
            is_series = form["kind"].value()=="Series"
            clipset = VideoForms(post if is_series else None, r.FILES if is_series and post is not None else None,
                instance=form.instance, prefix="clips")
            valid_clips = not is_series or post is None or clipset.is_valid()
            if action=="lesson" and form.is_valid() and valid_clips:
                try:
                    with transaction.atomic():
                        obj = form.save(commit=False)
                        obj.training = course
                        if not lesson:
                            obj.position = course.lessons.count()
                        obj.save()
                        form.save_m2m()
                        store_files(r,obj)
                        if is_series:
                            save_series(obj,clipset)
                    messages.success(r, "Lesson saved.")
                    if "view" in post:
                        return redirect(f"{mine}&course={course.pk}&lesson={obj.pk}")
                    return redirect(edit)
                except ValidationError as exc:
                    form.add_error(None,exc)
            initial_html = richtext(form["content"].value() or "")
            saved_overview = richtext(course.description)
            if lesson:
                destinations = Training.objects.exclude(pk=course.pk).only(
                    "id","title","status").order_by("title","pk")
            mode="lesson"
        elif course or "new" in q:
            form = CourseForm(post,r.FILES if post is not None else None,instance=course)
            form.fields["category"].queryset = categories.filter(Q(archived=False)|Q(pk=course.category_id if course else None))
            if action=="course" and form.is_valid():
                obj = form.save()
                messages.success(r, "Training overview saved. Lesson text is saved separately.")
                return redirect(library+f"&course={obj.pk}"+("&add=1" if "add" in post else ""))
            rich_overview = (form["description"].value() or "").startswith(PREFIX)
            initial_html = richtext(form["description"].value() or "")
            auto_tone = list(headers.GRADIENTS)[((form.instance.pk or 1)-1)%len(headers.GRADIENTS)]
            icon_map = {str(c.pk):c.icon for c in form.fields["category"].queryset}
            mode="editor"
    if page in ("Assign","Progress") and action=="unassign":
        if not staff or not re.fullmatch(r"[0-9]{1,18}", post.get("assignment","")):
            raise PermissionDenied
        with transaction.atomic():
            assignment = get(Enrollment.objects.select_for_update(), pk=post["assignment"],
                             user__is_staff=False)
            title = assignment.training.title
            name = assignment.user.get_full_name() or assignment.user.username
            assignment.delete()
        messages.success(r, f"Removed {title} from {name}’s trainings. Saved progress was kept.")
        return redirect(f"/?page={page}" + (f"&course={course.pk}" if course else ""))
    if page=="Assign":
        from .templatetags.training_time import video_time
        previews={}
        for training in published.prefetch_related("lessons__audience","lessons__quiz"):
            pool=[(l,{p.pk for p in l.audience.all()}) for l in training.lessons.all()]
            previews[training.pk]={}
            for member in people:
                items=[l for l,allowed in pool if not l.restricted or member.pk in allowed]
                lessons_n=sum(l.kind!="Project" for l in items)
                quizzes_n=sum(hasattr(l,"quiz") for l in items)
                runtime=video_time(sum(l.duration_seconds for l in items)) if all(l.duration_seconds for l in items) else "Time varies"
                previews[training.pk][member.pk]=f"{lessons_n} lessons · {len(items)-lessons_n} projects · {quizzes_n} quizzes · {runtime}" if items else "No accessible items"
        existing = Enrollment.objects.filter(user__is_staff=False).select_related(
            "training","user").defer("training__cover","training__description","instructions").order_by(
            "training__title","user__first_name","user__username")
        if action=="assign":
            selected = get(published,pk=post["training"])
            recipients = people if post.get("all") else people.filter(pk__in=post.getlist("person"))
            try:
                due = forms.DateField(required=False).clean(post.get("due"))
                deadlines={p.pk:forms.DateField(required=False).clean(post.get(f"due_{p.pk}")) or due for p in recipients}
            except ValidationError:
                messages.error(r,"Choose a valid deadline.")
                return redirect(f"/?page=Assign&course={selected.pk}")
            if recipients.exists():
                with transaction.atomic():
                    for person in recipients:
                        assigned,_ = Enrollment.objects.update_or_create(user=person,training=selected,
                            defaults=dict(instructions=clean_document(post.get("instructions",""))))
                        change_due(assigned,deadlines[person.pk],user)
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
            entries = person.enrollment_set.select_related("training").prefetch_related(lesson_prefetch(person,"training__lessons"))
            if course:
                entries = entries.filter(training=course)
            rows = []
            for entry in entries:
                info = summary(entry.training, person, done)
                if not info["lessons"]:
                    continue
                unfinished=[l for l in info["lessons"] if not l.optional and not l.finished]
                info["estimate"]=sum(round((1-l.credit)*l.duration_seconds) for l in unfinished) if all(l.duration_seconds for l in unfinished) else None
                info["overdue"]=not info["completed"] and entry.due and entry.due<today
                rows.append((entry,info))
                total += 1
                complete += bool(info["completed"])
                started += info["state"]=="In progress"
            if rows:
                n = sum(bool(i["completed"]) for e,i in rows)
                person.overdue_count=sum(bool(i["overdue"]) for e,i in rows)
                person.required_items=sum(i["total"] for _,i in rows)
                person.finished_items=sum(i["count"] for _,i in rows)
                credits=sum(i["credit"] for _,i in rows)
                pct=100 if person.required_items and person.required_items==person.finished_items else min(
                    99,round(100*credits/max(person.required_items,1)))
                groups.append((person,rows,n,pct))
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
                lesson = next((l for l in info["lessons"] if l == lesson), None) or info["next"] or next(iter(info["lessons"]),None)
                if lesson:
                    if quizzes.locked(user,lesson):
                        return redirect(f"/?page=Trainings&course={course.pk}&lesson={lesson.pk}")
                    quiz=quizzes.Quiz.objects.filter(lesson=lesson).first()
                    if quiz:
                        state=quizzes.status(user,quiz)
                    index=info["lessons"].index(lesson)
                    previous_item=info["lessons"][index-1] if index else None
                    next_item=info["lessons"][index+1] if index+1<len(info["lessons"]) else None
                    content = richtext(lesson.content)
                    links = list(resources(lesson.links))
                    video_id = youtube(lesson.url) if lesson.kind=="YouTube" else ""
                    assets = lesson.files.filter(submission=None)
                    if lesson.kind=="Project":
                        work=projects.workspace(user,lesson)
                    if lesson.kind=="Series":
                        clips = list(lesson.videos.all())
                        watched = set(VideoDone.objects.filter(user=user,video__lesson=lesson).values_list("video_id",flat=True))
                        for clip in clips:
                            clip.watched = clip.pk in watched
                            clip.youtube_id = youtube(clip.url) if clip.source=="YouTube" else ""
                        resume = next((v for v in clips if not v.watched), clips[0] if clips else None)
        else:
            arranging = page=="Library" and "arrange" in q
            search = "" if arranging else q.get("search","").strip().casefold()
            sort = "recommended" if arranging else q.get("sort","recommended")
            listing = courses if page=="Library" else visible
            if page=="Library" and not arranging and q.get("status"):
                listing = listing.filter(status=q["status"])
            icons = headers.library()
            progress_rows = []
            cards=[]
            category_counts={}
            history = []
            if page=="Trainings":
                past = courses.filter(status="Archived",lessons__lessondone__user=user).distinct()
                history = [summary(item,user,done) for item in past if any((user.pk,l.pk) in done for l in item.accessible_lessons)]
            assignments = {e.training_id:e for e in user.enrollment_set.all()}
            listing = listing.annotate(employee_count=Count("enrollments",filter=Q(enrollments__user__is_staff=False)))
            for item in listing.order_by("rank","id"):
                row = summary(item,user,done)
                row.update(gradient=headers.tone(item), blurb=plain(item.description),
                           icons=[icons[k] for k in item.logos if k in icons])
                if page=="Trainings":
                    progress_rows.append(row)
                if search and search not in item.title.casefold() and not any(search in i.title.casefold() for i in row["lessons"]):
                    continue
                if page=="Trainings" and q.get("status") and q["status"]!=row["state"]:
                    continue
                row["assignment"] = assignments.get(item.pk)
                if staff:
                    row["assigned"] = item.employee_count
                category_counts[item.category]=category_counts.get(item.category,0)+1
                cards.append(row)
            result_count=len(cards)
            category_buttons=sorted(category_counts.items(),key=lambda pair:pair[0].name.casefold())
            if not arranging and q.get("category"):
                cards=[row for row in cards if str(row["course"].category_id)==q["category"]]
            if sort=="title":
                cards.sort(key=lambda row:row["course"].title.casefold())
            elif sort=="newest":
                cards.sort(key=lambda row:-row["course"].pk)
            elif sort=="progress" and page=="Trainings":
                cards.sort(key=lambda row:-row["percent"])
            if page=="Trainings":
                total_courses = len(progress_rows)
                finished_courses = sum(bool(row["completed"]) for row in progress_rows)
                in_progress = sum(row["state"]=="In progress" for row in progress_rows)
                not_started = total_courses - finished_courses - in_progress
                lesson_total = sum(row["total"] for row in progress_rows)
                lesson_done = sum(row["count"] for row in progress_rows)
                credit = sum(row["credit"] for row in progress_rows)
                has_quizzes = any(row["quizzes"] for row in progress_rows)
                overall = 100 if lesson_total and lesson_done == lesson_total else min(
                    99,round(100 * credit / max(lesson_total,1)))
                buckets=[[],[],[],[]]
                for row in cards:
                    due=row["assignment"].due if row["assignment"] else None
                    if due:
                        row["days"]=(due-today).days
                    bucket=3 if row["completed"] else 0 if row["state"]=="In progress" else 1 if due else 2
                    buckets[bucket].append(row)
                if sort=="recommended":
                    buckets[1].sort(key=lambda row:row["days"])
                groups24=list(zip(["Continue Learning","Upcoming & Due Soon","Learning Library","Completed"],buckets))
                visible_completed = sum(bool(row["completed"]) for row in cards)
                visible_active = len(cards) - visible_completed
            statuses = ["Draft","Published","Archived"] if page=="Library" else ["Not started","In progress","Completed"]
    response = render(r,"trainings.html",locals())
    # YouTube requires the embedding origin for playback and the duration probe.
    # Keep Django's same-origin default elsewhere, including non-video lessons.
    if (page == "Trainings" and lesson and lesson.kind in ("YouTube","Series")) or (
        page == "Library" and course and (lesson or "add" in q)
    ):
        response["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response
