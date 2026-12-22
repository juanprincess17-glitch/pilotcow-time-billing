from datetime import timedelta
from zoneinfo import ZoneInfo
from django.test import TestCase
from django.utils import timezone
from django.contrib.auth.models import User
from .models import (Sheet, EmployeeReminder, TeamReminder, Enrollment, Training, TrainingCategory,
                     Priority, PriorityDone, Profile, Client, LessonDone)
from .views import priority_lines


class NotificationTests(TestCase):
    def setUp(self):
        self.a, self.b, self.admin = [User.objects.create_user(n,is_staff=n=="admin") for n in ("a","b","admin")]
        self.today=timezone.now().astimezone(ZoneInfo("Asia/Manila")).date()
        self.url="/notifications/"

    def fetch(self,user):
        self.client.force_login(user)
        return self.client.get(self.url).json()

    def test_personal_team_and_read(self):
        TeamReminder.objects.create(pk=1,body="Team")
        EmployeeReminder.objects.create(employee=self.a,body="Private")
        Priority.objects.create(day=self.today+timedelta(days=1),body="Tomorrow")
        Priority.objects.create(day=self.today,client=Client.objects.create(name="Private"),body="Hidden")
        task=Priority.objects.create(day=self.today,body="Task",recipient=self.a)
        self.assertEqual(self.fetch(self.b)["unread"],1)
        data=self.fetch(self.a)
        self.assertEqual(data["unread"],3)
        self.assertEqual(self.client.post(self.url,{"token":[i["token"] for i in data["items"]]}).json()["unread"],0)
        self.assertEqual(self.fetch(self.b)["unread"],1)
        PriorityDone.objects.create(priority=task,employee=self.a,task_key=next(priority_lines(task))[0])
        self.assertEqual(len(self.fetch(self.a)["items"]),2)

    def test_training(self):
        t=Training.objects.create(category=TrainingCategory.objects.first(),status="Published",title="Private")
        l=t.lessons.create(title="Restricted",restricted=True)
        entry=Enrollment.objects.create(user=self.a,training=t)
        self.assertFalse(self.fetch(self.a)["items"])
        l.audience.add(self.a)
        self.assertEqual(self.fetch(self.a)["unread"],1)
        self.assertFalse(self.fetch(self.b)["items"])
        entry.delete()
        self.assertFalse(self.fetch(self.a)["items"])

    def test_admin(self):
        Profile.objects.update_or_create(user=self.b,defaults={"is_manager":True})
        s=Sheet.objects.create(owner=self.a,month="2026-10",status="Submitted")
        self.assertFalse(self.fetch(self.b)["items"])
        self.assertEqual(self.fetch(self.admin)["items"][0]["label"],"Worksheet submitted")
        s.status="Approved"
        s.expected_salary=self.today+timedelta(days=1)
        s.save()
        self.assertFalse(self.fetch(self.admin)["items"])
        s.expected_salary=self.today
        s.save()
        item=self.fetch(self.admin)["items"][0]
        self.assertEqual(item["label"],"Salary due today")
        self.client.post(self.url,{"token":item["token"]})
        s.expected_salary=self.today-timedelta(days=1)
        s.save()
        self.assertEqual(self.fetch(self.admin)["unread"],1)
        s.paid_at=timezone.now()
        s.save()
        self.assertFalse(self.fetch(self.admin)["items"])
