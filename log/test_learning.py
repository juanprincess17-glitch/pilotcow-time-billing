from datetime import datetime, timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from .learning import MANILA
from .models import Enrollment, LearningDay, LessonDone, Training, TrainingCategory


class LearningTests(TestCase):
    url = '/learning-activity/'

    def setUp(self):
        self.admin = User.objects.create_user("owner", is_staff=True)
        self.employee = User.objects.create_user("person")
        self.t = Training.objects.create(title="Shared",category=TrainingCategory.objects.first(),status="Published")
        Enrollment.objects.create(user=self.employee,training=self.t)
        self.l = self.t.lessons.create(title="Intro",kind="Reading")
        self.now = datetime(2026,12,31,23,59,55,tzinfo=MANILA)

    def beat(self, seconds, state="Reading", tab="one"):
        self.client.force_login(self.employee)
        with patch('log.learning.timezone.now',return_value=self.now+timedelta(seconds=seconds)):
            return self.client.post(self.url,dict(tab=tab,state=state,lesson=self.l.pk)).status_code

    def report(self, seconds=10, **q):
        self.client.force_login(self.admin)
        with patch('log.learning.timezone.now',return_value=self.now+timedelta(seconds=seconds)):
            return self.client.get(self.url,q).json()['rows'][0]

    def test_cross_midnight(self):
        self.beat(0)
        self.beat(10)
        self.assertEqual(self.report()['seconds'],5)
        self.assertEqual(self.report(period='week')['seconds'],10)
        self.assertEqual(self.report(period='month')['seconds'],5)
        self.assertEqual(self.report(period='custom',start='2026-12-31',end='2026-12-31')['seconds'],5)

    def test_parallel_and_pause(self):
        self.beat(0)
        self.beat(4,'Watching','two')
        self.beat(7,'Away')
        self.beat(10,'Paused','two')
        self.beat(20,'Paused','two')
        self.assertEqual(self.report(20,period='week')['seconds'],10)
        self.assertEqual(self.report(20)['state'],'Paused')
        self.assertEqual(self.report(61)['state'],'Inactive')
        self.beat(70)
        self.beat(120)
        self.assertEqual(self.report(120,period='week')['seconds'],10)

    def test_access(self):
        self.assertEqual(self.beat(0),204)
        self.assertEqual(self.client.get(self.url).status_code,403)
        self.l.restricted=True
        self.l.save()
        self.assertEqual(self.beat(10),404)
        self.assertEqual(self.report()['lesson'],'—')
        self.assertFalse(LearningDay.objects.exists())
        self.l.audience.add(self.employee)
        Enrollment.objects.all().delete()
        self.assertEqual(self.beat(20),404)

    def test_progress(self):
        self.t.lessons.create(title="Restricted",kind="Reading",restricted=True,position=2)
        done=LessonDone.objects.create(user=self.employee,lesson=self.l)
        LessonDone.objects.filter(pk=done.pk).update(finished=self.now)
        self.assertEqual(self.report()['trainings'],0)
        row=self.report(period='week',employee=self.employee.pk,category=self.t.category_id)
        self.assertEqual((row['trainings'],row['lessons']),(1,1))
        self.assertEqual(len(row['details']),2)
