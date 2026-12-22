from django.contrib.auth.models import User
from django.test import TestCase
from .models import Training, TrainingCategory, LessonDone, Enrollment, LessonFile


class ActionTests(TestCase):
    def setUp(self):
        self.admin=User.objects.create_user("admin",is_staff=True)
        self.person=User.objects.create_user("employee")
        self.client.force_login(self.admin)
        category=TrainingCategory.objects.first()
        self.src=Training.objects.create(category=category,title="Source",status="Published")
        self.dst=Training.objects.create(category=category,title="Destination")
        self.dst.lessons.create(title="First",kind="Reading")
        self.lesson=self.src.lessons.create(title="Demo",kind="Reading",restricted=True)
        self.lesson.audience.add(self.person)
        Enrollment.objects.create(user=self.person,training=self.src)
        LessonDone.objects.create(user=self.person,lesson=self.lesson)
        LessonFile.objects.create(lesson=self.lesson,name="file",size=2,role="resource")
        self.course=f"/?page=Library&course={self.src.pk}"
        self.edit=self.course+f"&lesson={self.lesson.pk}"
        self.move=dict(act="transfer_lesson",confirm=self.lesson.pk,destination=self.dst.pk)

    def test_move(self):
        self.assertContains(self.client.get(self.edit),"Move lesson")
        self.assertEqual(self.client.post(self.edit,self.move).status_code,302)
        self.lesson.refresh_from_db()
        self.src.refresh_from_db()
        self.assertEqual(self.src.status,"Draft")
        self.assertEqual(self.lesson.training,self.dst)
        self.assertEqual(self.lesson.position,1)
        self.assertTrue(self.lesson.audience.filter(pk=self.person.pk).exists())
        self.assertTrue(LessonDone.objects.exists() and self.lesson.files.exists())
        self.assertFalse(self.dst.enrollments.exists())
        self.assertEqual(self.client.post(self.edit,self.move).status_code,404)

    def test_delete(self):
        self.assertContains(self.client.get(self.course),"Delete training")
        self.assertEqual(self.client.post(self.course,dict(act="delete_training",confirm=self.src.pk)).status_code,302)
        self.assertFalse(LessonFile.objects.exists() or LessonDone.objects.exists() or Enrollment.objects.exists())
        self.assertTrue(self.dst.lessons.exists())

    def test_lesson(self):
        self.assertEqual(self.client.post(self.edit,dict(act="delete_lesson",confirm=self.lesson.pk)).status_code,302)
        self.assertFalse(self.src.lessons.exists())
        self.assertTrue(self.src.enrollments.exists())

    def test_guards(self):
        self.assertEqual(self.client.post(self.edit,dict(act="delete_lesson")).status_code,403)
        self.assertEqual(self.client.post(self.edit,dict(self.move,destination=self.src.pk)).status_code,404)
        self.client.force_login(self.person)
        self.assertEqual(self.client.post(self.edit,self.move).status_code,403)
        self.assertEqual(self.client.post(self.course,dict(act="delete_training",confirm=self.src.pk)).status_code,403)
        self.assertTrue(self.src.lessons.exists())
