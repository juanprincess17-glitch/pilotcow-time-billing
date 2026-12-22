from django.contrib.auth.models import User
from django.test import TestCase
from django.core.files.uploadedfile import SimpleUploadedFile
from .models import Training,TrainingCategory,Enrollment,LessonDone,LessonVideo,VideoDone
from .trainings import pending
from io import BytesIO
from PIL import Image


class LibraryTests(TestCase):
    def setUp(self):
        self.admin=User.objects.create_user("admin",is_staff=True)
        self.a=User.objects.create_user("alice")
        self.b=User.objects.create_user("betty")
        self.cat=TrainingCategory.objects.first()
        self.t=Training.objects.create(title="Shared",category=self.cat,status="Published")
        for p in (self.a,self.b):
            Enrollment.objects.create(training=self.t,user=p)
        self.hidden=self.t.lessons.create(title="Private",kind="Reading",content="Secret text",minutes=50)
        self.open=self.t.lessons.create(title="General",kind="Reading",content="Visible",minutes=5)
        self.client.force_login(self.admin)
        self.mine="/?page=Trainings"
        self.course=self.mine+f"&course={self.t.pk}"
        self.direct=self.course+f"&lesson={self.hidden.pk}"
        self.edit=self.direct.replace('Trainings','Library')
        self.post=dict(act="lesson",title="Private",content="Secret text",kind="Reading",minutes=50,
                       access_form="1",restricted="True",audience=[self.a.pk])
        self.assertEqual(self.client.post(self.edit,self.post).status_code,302)

    def test_permissions(self):
        asset=self.hidden.files.create(name="notes.pdf",size=2,role="resource")
        self.client.force_login(self.a)
        self.assertContains(self.client.get(self.direct),"Secret text")
        self.client.force_login(self.b)
        self.assertNotContains(self.client.get(self.course),"Secret text")
        self.assertContains(self.client.get(self.course),"Visible")
        self.assertContains(self.client.get(self.mine),"5min")
        self.assertNotContains(self.client.get(self.mine+"&search=Private"),"Shared")
        self.assertEqual(self.client.get(self.direct).status_code,404)
        self.assertEqual(self.client.post(self.direct,{"act":"done"}).status_code,404)
        self.assertEqual(self.client.get(self.mine+f"&file={asset.pk}").status_code,404)
        self.client.post(self.course+f"&lesson={self.open.pk}",{"act":"done"})
        self.assertFalse(pending(self.b).exists())
        self.assertContains(self.client.get(self.mine),"Completed")
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(self.direct),"Secret text")
        groups=self.client.get('/?page=Progress').context["groups"]
        self.assertEqual([g[1][0][1]["total"] for g in groups],[2,1])
        self.assertContains(self.client.get(self.edit),'value="True" checked')

    def test_hide_restore(self):
        self.open.delete()
        LessonDone.objects.create(user=self.a,lesson=self.hidden)
        self.client.post(self.edit,dict(self.post,audience=[self.b.pk]))
        self.client.force_login(self.a)
        self.assertNotContains(self.client.get(self.mine),"Shared")
        self.assertNotContains(self.client.get(self.mine),self.cat.name)
        self.assertEqual(self.client.get(self.course).status_code,404)
        self.client.force_login(self.admin)
        self.client.post(self.edit,dict(self.post,restricted="False"))
        self.client.force_login(self.a)
        self.assertContains(self.client.get(self.mine),"Completed")

    def test_video_block(self):
        self.hidden.refresh_from_db()
        self.hidden.kind="Series"
        self.hidden.save()
        clip=LessonVideo.objects.create(lesson=self.hidden,title="Film",position=1,source="ClickUp",seconds=120)
        self.client.force_login(self.b)
        self.assertEqual(self.client.post(self.direct,dict(act="video",video=clip.pk,watched="on")).status_code,404)
        self.assertFalse(VideoDone.objects.exists())

    def test_order(self):
        other=Training.objects.create(title="Another",category=self.cat,status="Published")
        url="/?page=Library&arrange=1"
        self.assertContains(self.client.get(url),"Save order")
        data=dict(act="arrange",ordered=[other.pk,self.t.pk])
        self.assertEqual(self.client.post(url,data).status_code,302)
        self.assertEqual(self.client.get(self.mine).context["cards"][0]["course"],other)
        self.client.post(url,dict(act="arrange",ordered=[self.t.pk,self.t.pk]))
        self.assertEqual(self.client.get(self.mine).context["cards"][0]["course"],other)
        self.client.force_login(self.b)
        self.assertEqual(self.client.post(url,data).status_code,403)
        self.assertNotContains(self.client.get(self.mine),"Another")

    def test_cover(self):
        buf=BytesIO()
        Image.new('RGB',(100,60)).save(buf,'PNG')
        path=f"/?page=Library&course={self.t.pk}"
        response=self.client.post(path,dict(title=self.t.title,category=self.cat.pk,act='course',
            artwork=SimpleUploadedFile('test.png',buf.getvalue())))
        self.assertEqual(response.status_code,302)
        cover=self.mine+f"&cover={self.t.pk}"
        self.client.force_login(self.b)
        self.assertEqual(self.client.get(cover)['Content-Type'],'image/jpeg')
        self.client.force_login(User.objects.create_user("other"))
        self.assertEqual(self.client.get(cover).status_code,404)
