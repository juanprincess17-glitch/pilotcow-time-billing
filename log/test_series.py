from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from .models import Training,TrainingCategory,Lesson,LessonDone,VideoDone
from .trainings import pending


class SeriesTests(TestCase):
    def setUp(self):
        self.admin=User.objects.create_user("owner",is_staff=True)
        self.employee=User.objects.create_user("employee")
        self.client.force_login(self.admin)
        self.t=Training.objects.create(title="Advance Magnific Guide",category=TrainingCategory.objects.first(),status="Published")
        self.t.enrollments.create(user=self.employee)
        self.base=f"/?page=Library&course={self.t.pk}"
        self.data=dict(kind="Series",act="lesson",title="Seedance",practice="Make a short film")
        self.data.update({"clips-TOTAL_FORMS":"3","clips-INITIAL_FORMS":"0"})
        for i,(source,time,url) in enumerate([("YouTube","6:53","https://youtu.be/abcdefghijk"),("MP4","4:24",""),("ClickUp","6:42","https://app.clickup.com/t/123")]):
            for k,v in dict(title=f"Part {i}",source=source,runtime=time,url=url,ORDER=i+1).items():
                self.data[f"clips-{i}-{k}"]=v
        self.data['clips-1-upload']=SimpleUploadedFile('film.mp4',b'1234ftypdata')

    def create(self):
        r=self.client.post(self.base+"&add",self.data)
        if r.status_code!=302:
            self.fail(str((r.context['form'].errors,r.context['clipset'].errors,r.context['clipset'].non_form_errors())))
        return Lesson.objects.get()

    def test_series(self):
        self.assertContains(self.client.get(self.base+"&add"),"Add video")
        lesson=self.create()
        self.assertEqual(lesson.series_seconds,1079)
        a,b,c=lesson.videos.all()
        view=f"/?page=Trainings&course={self.t.pk}&lesson={lesson.pk}"
        self.client.force_login(self.employee)
        self.assertContains(self.client.get(view),"17min 59s")
        self.assertContains(self.client.get(view),"Make a short film")
        media=f"/?page=Trainings&file={b.asset_id}"
        r=self.client.get(media,HTTP_RANGE="bytes=4-7")
        self.assertEqual(r["Content-Type"],"video/mp4")
        self.assertEqual(b"".join(r.streaming_content),b"ftyp")
        for clip in (a,b,c):
            if clip==b:
                self.assertContains(self.client.get(view),"1 of 3 videos complete · 33%")
            self.assertEqual(self.client.get(view).context["resume"],clip)
            self.assertEqual(self.client.post(view,dict(act="video",video=clip.pk,watched="on")).status_code,302)
        self.assertFalse(pending(self.employee).exists())
        self.assertEqual(LessonDone.objects.count(),1)
        self.assertEqual(VideoDone.objects.count(),3)
        self.client.post(view,dict(act="video",video=b.pk))
        self.assertTrue(pending(self.employee).exists())
        self.assertEqual(self.client.get(view).context["resume"],b)
        self.client.force_login(User.objects.create_user("other"))
        self.assertEqual(self.client.get(media).status_code,404)
        self.assertEqual(self.client.post(view,dict(act='video',video=b.pk,watched='on')).status_code,404)

    def test_order(self):
        lesson=self.create()
        data=self.data
        data.pop("clips-1-upload")
        data["clips-INITIAL_FORMS"]="3"
        for i,v in enumerate(lesson.videos.all()):
            data[f"clips-{i}-id"]=v.pk
            data[f"clips-{i}-ORDER"]=3-i
        edit=self.base+f"&lesson={lesson.pk}"
        reopened=self.client.get(edit)
        self.assertEqual(reopened.context["clipset"].initial_form_count(),3)
        self.assertContains(reopened,'value="6:53"')
        self.assertEqual(self.client.post(edit,data).status_code,302)
        self.assertEqual(lesson.videos.first().title,"Part 2")
        self.assertEqual(lesson.files.count(),1)

    def test_errors(self):
        self.data['clips-0-runtime']="1:88"
        r=self.client.post(self.base+"&add",self.data)
        self.assertContains(r,"M:SS")
        self.assertFalse(Lesson.objects.exists())
