from django.test import TestCase
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from .models import Training, Lesson, Enrollment, LessonDone, LessonFile, TrainingCategory
from .trainings import pending


class TrainingTests(TestCase):
    def test_flow(self):
        admin=User.objects.create_user("owner",is_staff=True)
        employee=User.objects.create_user("employee")
        other=User.objects.create_user("other")
        c=self.client
        c.force_login(admin)
        for page in ["Categories","Library","Assign","Trainings","Progress","Library&new"]:
            self.assertEqual(c.get("/?page="+page).status_code,200)
        lib="/?page=Library"
        mine="/?page=Trainings"
        cat=TrainingCategory.objects.first()
        c.post(lib+"&new",dict(act="course",title="Test",category=cat.pk))
        course=Training.objects.get()
        edit=lib+f"&course={course.pk}"
        self.assertEqual(c.get(edit).status_code,200)
        self.assertEqual(c.get(edit+"&add").status_code,200)
        c.post(edit+"&add",dict(act="lesson",title="Intro",kind="Reading",content="**Hello** <script>bad</script>",links="Test | https://example.com",resource=SimpleUploadedFile("notes.txt",b"notes")))
        lesson=Lesson.objects.get()
        c.post(edit+"&add",dict(act="lesson",title="Film",kind="MP4",video=SimpleUploadedFile("movie.mp4",b"1234ftypdata")))
        film=Lesson.objects.get(title="Film")
        asset=mine+f"&file={film.files.get().pk}"
        learn=mine+f"&course={course.pk}&lesson={lesson.pk}"
        self.assertNotContains(c.get(mine),"Intro")
        c.post(edit,dict(act="status",status="Published"))
        self.assertContains(c.get(mine),"Test")
        self.assertContains(c.get(learn),"&lt;script&gt;")
        c.post(learn,dict(act="done"))
        self.assertEqual(Enrollment.objects.count(),0)
        self.assertContains(c.get("/?page=Progress"),"No employee assignments")
        c.post("/?page=Assign",dict(act="assign",training=course.pk,person=employee.pk,due="2027-01-01"))
        self.assertContains(c.get("/?page=Progress"),"employee")
        self.assertEqual(pending(employee).count(),1)
        c.force_login(other)
        self.assertEqual(c.get(asset).status_code,404)
        self.assertEqual(c.get(learn).status_code,404)
        self.assertEqual(c.get(lib).status_code,403)
        c.force_login(employee)
        self.assertEqual(c.post(learn,dict(act="status")).status_code,403)
        self.assertContains(c.get(mine+"&search=Intro"),"Test")
        self.assertContains(c.get(learn),"Mark lesson complete")
        resp=c.get(asset,HTTP_RANGE="bytes=4-7")
        self.assertEqual(resp.status_code,206)
        self.assertEqual(b"".join(resp.streaming_content),b"ftyp")
        for item in (lesson,film,film):
            c.post(mine+f"&course={course.pk}&lesson={item.pk}",dict(act="done"))
        self.assertFalse(pending(employee).exists())
        self.assertContains(c.get(mine),"Review")
        c.force_login(admin)
        c.post(edit,dict(act="status",status="Archived"))
        self.assertEqual(LessonDone.objects.count(),3)
        self.assertContains(c.get("/?page=Progress"),"1 of 1 complete")
        c.force_login(employee)
        self.assertEqual(c.get(asset).status_code,404)

    def test_backup(self):
        from cryptography.fernet import Fernet
        from pilot.transfer import archive, recover
        from .models import LessonChunk
        from .finance import cipher
        User.objects.create_user("admin",is_staff=True)
        course=Training.objects.create(category=TrainingCategory.objects.first(),title="Backup")
        lesson=course.lessons.create(title="Read",kind="Reading")
        asset=lesson.files.create(role="resource",name="sample.txt",size=3)
        LessonChunk.objects.create(asset=asset,encrypted=cipher().encrypt(b"abc"))
        key=Fernet.generate_key()
        stream=archive(key)
        Training.objects.all().delete()
        User.objects.all().delete()
        recover(key,stream)
        self.assertEqual(cipher().decrypt(bytes(LessonChunk.objects.get().encrypted)),b"abc")
        stream.close()

    def test_categories_lessons_and_assignment(self):
        c=self.client
        admin=User.objects.create_user("owner",is_staff=True)
        c.force_login(admin)
        a=User.objects.create_user("a")
        b=User.objects.create_user("b")
        url="/?page=Library"
        result=c.post(url+"&new",dict(act="quickcat",name="Writing",icon="W",color="#654321"))
        cat=result.json()["id"]
        t=Training.objects.create(category_id=cat,title="Writing")
        edit=url+f"&course={t.pk}"
        for title,kind,link in (("One","YouTube","https://youtu.be/abcdefghijk"),("Two","ClickUp","https://app.clickup.com/t/123")):
            self.assertEqual(c.post(edit+"&add",dict(title=title,kind=kind,url=link,act="lesson")).status_code,302)
        video = t.lessons.first()
        policy = "strict-origin-when-cross-origin"
        self.assertEqual(c.get(edit+"&add")["Referrer-Policy"], policy)
        self.assertEqual(c.get(url)["Referrer-Policy"], "same-origin")
        second=t.lessons.last()
        c.post(edit+f"&lesson={second.id}",dict(act="move",step="up"))
        self.assertEqual(t.lessons.first(),second)
        c.post(edit,dict(act="status",status="Published",assign="1"))
        c.post("/?page=Assign",dict(act="assign",training=t.id,all="on"))
        self.assertEqual(t.enrollments.count(),2)
        self.assertContains(c.get("/?page=Trainings&category="+str(cat)),"Writing")
        c.force_login(b)
        view = f"/?page=Trainings&course={t.pk}&lesson="
        player = c.get(view+str(video.pk), secure=True)
        self.assertContains(player, "youtube-nocookie.com/embed/abcdefghijk")
        self.assertEqual(player["Referrer-Policy"], policy)
        self.assertEqual(c.get(view+str(second.pk))["Referrer-Policy"], "same-origin")
        self.assertContains(c.get("/?page=Dashboard"),"My Trainings · 1 pending")
        c.force_login(admin)
        c.post(edit,dict(act="status",status="Archived"))
        self.assertFalse(pending(a).exists())

    def test_editor_round_trip(self):
        admin=User.objects.create_user("owner",is_staff=True)
        employee=User.objects.create_user("student")
        c=self.client
        c.force_login(admin)
        t=Training.objects.create(title="Training",category=TrainingCategory.objects.first(),status="Published")
        l=t.lessons.create(kind="Reading",title="Lesson",minutes=157,content="**Course structure**")
        edit=f"/?page=Library&course={t.pk}"
        lesson=edit+f"&lesson={l.pk}"
        self.assertContains(c.get(lesson),"<strong>Course structure</strong>")
        value='<!--pilotcow-rich-v1--><h2 class="ql-align-center"><strong>Overview</strong></h2><p><em>Introduction</em></p>'
        self.assertEqual(c.post(lesson,dict(act="lesson",title=l.title,kind=l.kind,content=value,minutes=157)).status_code,302)
        self.assertContains(c.get(lesson),'<h2 class="ql-align-center"><strong>Overview</strong></h2>')
        c.post(edit,dict(act="course",title=t.title,category=t.category_id,description=value))
        c.post("/?page=Assign",dict(act="assign",training=t.id,person=employee.pk,instructions=value))
        c.force_login(employee)
        view=c.get(f"/?page=Trainings&course={t.pk}")
        self.assertContains(view,'<h2 class="ql-align-center"><strong>Overview</strong></h2>',count=3)
        self.assertContains(view,"2h 37min")
        self.assertNotContains(view,'pilotcow-rich-v1')
        t.lessons.create(title="Other",kind="Reading",minutes=1993)
        self.assertContains(c.get("/?page=Trainings"),"35h 50min")

    def test_text(self):
        from .training_text import richtext,PREFIX
        from .templatetags.training_time import training_time
        self.assertEqual(training_time(37),"37min")
        self.assertEqual(training_time(60),"1h")
        self.assertEqual(training_time(65),"1h 05min")
        self.assertEqual(training_time(None),"—")
        value=richtext(PREFIX+'<p onclick="bad"><img src=x><a href="javascript:bad">Keep</a></p>')
        self.assertEqual(value,"<p><a>Keep</a></p>")

    def test_structured_description(self):
        from .training_text import PREFIX, clean_document, richtext
        src = ('<h2>Tools</h2><table><tbody><tr><td data-row="pc-1">Model</td>'
               '<td data-row="pc-1">Task</td></tr></tbody></table>'
               '<p class="ql-panel-prompt">Summarize these notes</p>'
               '<p class="ql-panel-tip">Keep a copy</p>')
        self.assertEqual(richtext(clean_document(PREFIX + src)),src)
        self.assertEqual(richtext(PREFIX + '<img src="https://example.org/test.png">'),"")
        self.assertEqual(richtext(PREFIX + '<img src="data:image/svg+xml;base64,AAAA">'),"")
        self.assertEqual(richtext(PREFIX + '<td data-row="x" onclick="bad">Text</td>'),
                         '<td data-row="x">Text</td>')
