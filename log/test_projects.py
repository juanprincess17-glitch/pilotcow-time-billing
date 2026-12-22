from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from .models import Training,TrainingCategory,Enrollment,Submission,LessonDone


class ProjectsTest(TestCase):
    def setUp(self):
        self.admin=User.objects.create_user("admin",is_staff=True)
        self.employee=User.objects.create_user("employee")
        self.other=User.objects.create_user("other")
        self.course=Training.objects.create(title="Film",category=TrainingCategory.objects.first(),status="Published")
        for user in (self.employee,self.other):
            Enrollment.objects.create(user=user,training=self.course)
        self.client.force_login(self.admin)
        edit=f"/?page=Library&course={self.course.pk}&add&project=1"
        self.assertContains(self.client.get(edit),"Add project")
        result=self.client.post(edit,dict(act="lesson",title="Sunset",content="Make a film",gate="on",revisions="on"))
        if result.status_code!=302:
            self.fail(str(result.context["form"].errors))
        self.project=self.course.lessons.get()
        self.assertEqual(self.project.kind,"Project")
        self.url=f"/?page=Trainings&course={self.course.pk}&lesson={self.project.pk}"
        self.client.force_login(self.employee)

    def test_flow(self):
        later=self.course.lessons.create(kind="Reading",title="Next",position=1)
        nxt=f"/?page=Trainings&course={self.course.pk}&lesson={later.pk}"
        self.assertEqual(self.client.get(nxt).status_code,403)
        self.assertEqual(self.client.post(self.url,dict(act="done")).status_code,403)
        self.assertContains(self.client.get(self.url),"Submit project")
        video=SimpleUploadedFile("movie.mp4",b"0000ftypmp42")
        self.assertEqual(self.client.post(self.url,dict(act="draft_project",version=0,work_file=video)).status_code,302)
        work=Submission.objects.get()
        file=f"/?page=Trainings&file={work.uploads.get().pk}"
        review=f"/?page=Projects&work={work.pk}"
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(file).status_code,404)
        self.assertEqual(self.client.get(review).status_code,404)
        self.client.force_login(self.employee)
        self.assertEqual(self.client.post(self.url,dict(act="send_project",version=1)).status_code,302)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(file).status_code,404)
        self.assertEqual(self.client.get(review).status_code,403)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get('/notifications/'),"Project submitted")
        self.assertContains(self.client.get(review),"movie.mp4")
        self.assertEqual(self.client.get(file,HTTP_RANGE="bytes=0-3").status_code,206)
        self.client.post(review,dict(act="revise_project",feedback="Change music"))
        self.client.force_login(self.employee)
        self.assertContains(self.client.get(self.url),"Change music")
        self.client.post(self.url,dict(act="send_project",version=1,work_link="https://example.com/film"))
        self.assertEqual(Submission.objects.count(),2)
        self.client.force_login(self.admin)
        review=f"/?page=Projects&work={Submission.objects.first().pk}"
        self.assertContains(self.client.get(review),"movie.mp4")
        self.client.post(review,dict(act="approve_project"))
        self.client.force_login(self.employee)
        self.assertContains(self.client.get('/notifications/'),"Project approved")
        self.assertEqual(self.client.get(nxt).status_code,200)
        self.client.post(nxt,dict(act="done"))
        self.assertContains(self.client.get("/?page=Trainings"),"Completed trainings · 1")

    def test_optional(self):
        self.project.optional=True
        self.project.gate=False
        self.project.save()
        later=self.course.lessons.create(kind="Reading",title="Next",position=1)
        LessonDone.objects.create(user=self.employee,lesson=later)
        self.assertContains(self.client.get("/?page=Trainings"),"Completed trainings · 1")
        self.client.post(self.url,dict(act="send_project",version=0))
        self.assertFalse(Submission.objects.exists())
