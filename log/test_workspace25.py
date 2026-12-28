from datetime import date,datetime,timedelta
from django.test import TestCase
from django.utils import timezone
from django.core.files.uploadedfile import SimpleUploadedFile
from . import quizzes,learning
from .models import (User, Training, TrainingCategory, Enrollment, Quiz, Attempt, WatchDay,
                    Client, Sheet, Invoice, StaffDocument, LeaveRequest, Priority, Entry, Profile)
from .views import eligible,occurrence_days


class Workspace25(TestCase):
    def setUp(self):
        self.owner=User.objects.create_user("admin",is_staff=True)
        self.worker=User.objects.create_user("worker",password="test-25")
        self.other=User.objects.create_user("other")
        self.company=Client.objects.create(name="Celato",rate=20)
        self.company.members.add(self.worker)
        self.client.force_login(self.owner)
        self.t=Training.objects.create(title="AI",category=TrainingCategory.objects.first(),status="Published")
        self.l=self.t.lessons.create(title="ChatGPT Models",kind="Reading",content="private reading material")
        self.enroll=Enrollment.objects.create(training=self.t,user=self.worker)
        self.url=f"/?page=Trainings&course={self.t.pk}&lesson={self.l.pk}"

    def test_invoice(self):
        s=Sheet.objects.create(owner=self.owner,month="2026-07")
        for task in ("First","Second"):
            s.entry_set.create(date=date(2026,7,6),minutes=30,client=self.company,task=task)
        url="/?page=Invoices&month=2026-07"
        self.client.post(url,dict(action="create",client=self.company.pk))
        inv=Invoice.objects.get()
        first,second=inv.line_set.all()
        detail=url+"&invoice="+str(inv.pk)
        self.assertContains(self.client.get(detail),"live25")
        data=dict(action="save",revision=0,id=inv.pk,sender="Studio",recipient="Celato",
                  issued="2026-07-10",tax=0,discount=10)
        for line in (first,second):
            data[str(line.pk)+"-description"]=line.description
            data[str(line.pk)+"-rate"]=20
        data["exclude"+str(first.pk)]="on"
        self.client.post(detail,data)
        inv.refresh_from_db()
        self.assertEqual(inv.total,0)
        self.assertTrue(inv.line_set.get(pk=first.pk).excluded)
        self.assertContains(self.client.get(detail),f'name="exclude{first.pk}" checked')
        self.assertEqual(self.client.get(detail+"&pdf").content[:4],b"%PDF")
        self.client.post(detail,dict(action="finalize",revision=inv.revision,id=inv.pk))
        inv.refresh_from_db()
        self.assertTrue(inv.number)
        self.assertEqual(inv.line_set.count(),1)
        self.assertEqual(eligible(self.company,"2026-07").count(),1)
        self.client.post("/?page=ClientInfo",dict(action="client",id=self.company.pk,method="Internal",name="Celato",currency="USD",members=self.worker.pk))
        self.company.refresh_from_db()
        self.assertEqual(self.company.method,"Internal")

    def test_manual_zero(self):
        self.client.post("/?page=Invoices",dict(action="manual_invoice",client=self.company.pk,description="Pro bono",amount="0"))
        self.assertEqual(Invoice.objects.get().total,0)

    def test_quiz(self):
        editor=self.url.replace("Trainings","Library")+"&quiz=1"
        for title,questions in quizzes.BANK.items():
            self.assertEqual(len(questions),10)
            self.assertContains(self.client.get(editor+"&preset="+title),questions[0][0])
            data=dict(title=title,passing=80,prompt=[q[0] for q in questions],correct=[q[2] for q in questions])
            for i in range(4):
                data["choice"+str(i)]=[q[1][i] for q in questions]
            self.assertEqual(self.client.post(editor,data).status_code,302)
        self.client.force_login(self.worker)
        self.assertContains(self.client.get(self.url),"Start quiz")
        for number in (1,2,3):
            self.assertEqual(self.client.post(self.url,{"act":"start_quiz"}).status_code,302)
            locked=self.client.get(self.url)
            self.assertNotContains(locked,"private reading material")
            self.assertContains(locked,"Submit quiz")
            self.assertEqual(self.client.post(self.url,dict(act="done")).status_code,403)
            attempt=Attempt.objects.get(number=number)
            answers={f"q{i}":(q[2]+1)%4 for i,q in enumerate(questions)}
            self.client.post(self.url,dict(act="submit_quiz",attempt=attempt.pk,**answers))
            self.assertContains(self.client.get(self.url),"private reading material")
        self.assertEqual(self.client.post(self.url,{"act":"start_quiz"}).status_code,403)
        self.assertEqual(self.client.get("/?page=QuizResults").status_code,403)
        self.client.force_login(self.owner)
        self.assertContains(self.client.get("/?page=QuizResults"),"Below 80%")

    def test_watch(self):
        self.l.kind="MP4"
        self.l.minutes=30
        self.l.save()
        start=datetime(2026,12,31,23,59,55,tzinfo=learning.MANILA)
        for user in (self.owner,self.worker):
            for offset,state in [(0,"Watching"),(10,"Paused"),(20,"Idle"),(30,"Watching"),(40,"Paused")]:
                learning.pulse(user,dict(tab="t",lesson=str(self.l.pk),state=state,progress="1",ended="1" if offset==40 else "0"),start+timedelta(seconds=offset))
            self.assertEqual(sum(row.seconds for row in WatchDay.objects.filter(user=user)),20)
        url="/?page=Viewing&month=2027-01"
        self.assertContains(self.client.get(url),"15s")
        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(url).status_code,403)

    def test_documents(self):
        url="/?page=Documents"
        self.client.post(url,dict(action="template",title="Terms",kind="Contract",body="Terms for {employee}"))
        self.client.post(url,dict(action="issue",employee=self.worker.pk,month="2026-08",template=self.client.get(url).context["templates"].first().pk))
        doc=StaffDocument.objects.get()
        self.assertNotIn(b"Terms for",bytes(doc.encrypted))
        detail=url+"&doc="+str(doc.pk)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(detail+"&download").status_code,404)
        self.client.force_login(self.worker)
        self.assertContains(self.client.get(detail),"Terms for worker")
        self.client.post(detail,dict(action="sign",document=doc.pk,signature="worker",password="test-25",accept="yes"))
        doc.refresh_from_db()
        self.assertTrue(doc.signed)
        self.assertEqual(self.client.get(detail+"&download").content[:4],b"%PDF")
        self.assertEqual(self.client.post(detail,dict(action="sign",document=doc.pk)).status_code,404)

    def test_pay_and_leave(self):
        Profile.objects.create(user=self.worker,monthly_fee=15200)
        sheet=Sheet.objects.create(owner=self.worker,month="2026-08",status="Approved")
        self.client.post("/?page=Review&month=2026-08",dict(action="pay_sheet",id=sheet.pk,state="paid",amount="15200.00"))
        self.client.post("/?page=Documents",dict(action="issue",employee=self.worker.pk,month="2026-08",kind="Payslip",body="PHP {pay}"))
        self.client.force_login(self.worker)
        self.assertContains(self.client.get("/?page=Documents&doc="+str(StaffDocument.objects.get().pk)),"PHP 15200")
        self.client.post("/?page=Leave",dict(start="2026-07-01",end="2026-07-02",kind="Vacation"))
        item=LeaveRequest.objects.get()
        self.client.force_login(self.owner)
        self.client.post("/?page=Leave",dict(item=item.pk,decision="Approved"))
        item.refresh_from_db()
        self.assertEqual(item.status,"Approved")

    def test_task_deadline(self):
        self.client.post("/?page=Progress",dict(act="deadline",assignment=self.enroll.pk,due="2027-03-05"))
        self.enroll.refresh_from_db()
        self.assertEqual(self.enroll.due,date(2027,3,5))
        self.client.post("/?page=Priorities&priorities=2027-01-31",dict(action="priority",recipient=self.worker.pk,body="Report",repeat="monthly",until="2027-03-31",due_date="2027-02-01"))
        self.assertEqual(Priority.objects.count(),3)
        self.assertContains(self.client.get("/?page=Priorities"),f'new25-{self.worker.pk}')
        self.assertEqual(Priority.objects.get(day="2027-02-28").due_date,date(2027,3,1))

    def test_timer_transcript(self):
        self.assertContains(self.client.post("/?page=Transcripts",dict(captions="WEBVTT\n00 --> 01\nHello")),"Hello")
        self.client.force_login(self.worker)
        url="/quick-timer/"
        start=self.client.post(url,dict(action="start_timer",task="Testing",client=self.company.pk,zone="Asia/Manila"))
        self.assertIn("id",start.json())
        self.client.post(url,dict(action="stop_timer",running_id=start.json()["id"]))
        self.assertEqual(Entry.objects.get().task,"Testing")

    def test_access_and_passing(self):
        from .trainings import save_uploads
        from importlib import import_module
        from django.apps import apps
        add=import_module("log.migrations.0045_model_quizzes").attach
        add(apps,None)
        add(apps,None)
        self.assertEqual(Quiz.objects.count(),1)
        quiz=Quiz.objects.get()
        save_uploads(self.l,[("resource",SimpleUploadedFile("demo.pdf",b"%PDF-1.7"))])
        file="/?page=Trainings&file="+str(self.l.files.get().pk)
        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(file).status_code,200)
        self.client.post(self.url,dict(act="start_quiz"))
        self.assertEqual(self.client.get(file).status_code,403)
        self.assertNotContains(self.client.get(self.url.split("&lesson")[0],follow=True),"private reading material")
        answers={f"q{i}":q[2] for i,q in enumerate(quiz.questions)}
        self.client.post(self.url,dict(act="submit_quiz",attempt=Attempt.objects.get().pk,**answers))
        self.assertEqual(Attempt.objects.get().score,100)
        self.assertEqual(self.client.get(file).status_code,200)
        self.assertEqual(self.client.post(self.url,dict(act="start_quiz")).status_code,403)
        self.assertEqual(self.client.get("/?page=Transcripts").status_code,403)

    def test_project_files(self):
        from .trainings import save_uploads
        from io import BytesIO
        from zipfile import ZipFile
        import json
        self.l.kind="Project"
        self.l.save()
        save_uploads(self.l,[("resource",SimpleUploadedFile("brief.pdf",b"%PDF-1.7"))])
        self.client.force_login(self.worker)
        self.assertContains(self.client.get(self.url),"Project resource")
        stream=BytesIO()
        with ZipFile(stream,"w") as z:
            z.writestr("inside.txt","data")
        files=[SimpleUploadedFile("artwork.pdf",b"%PDF-1.7"),SimpleUploadedFile("art.zip",stream.getvalue())]
        self.client.post(self.url,dict(act="send_project",version=0,work_file=files))
        work=self.l.submissions.get()
        prefix="/?page=Trainings&file="
        zip_url=prefix+str(work.uploads.get(name="art.zip").pk)+"&manifest=1"
        pdf_url=prefix+str(work.uploads.get(name="artwork.pdf").pk)+"&preview_pdf=1"
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(zip_url).status_code,404)
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(zip_url),"inside.txt")
        self.assertEqual(self.client.get(pdf_url)["Content-Type"],"application/pdf")
        review=self.client.get("/?page=Projects&work="+str(work.pk))
        for text in ("art.zip","artwork.pdf","brief.pdf","Preview PDF"):
            self.assertContains(review,text)

    def test_provider_mocks(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from .reports25 import transcript
        with patch("youtube_transcript_api.YouTubeTranscriptApi") as api:
            api.return_value.list.return_value=[SimpleNamespace(language_code="en",fetch=lambda:[SimpleNamespace(text="Hello")])]
            self.assertEqual(transcript(dict(url="https://youtu.be/abcdefghijk")),"Hello")
        with patch.dict("os.environ",DEEPGRAM_API_KEY="test"),patch("requests.post") as send:
            data=dict(url="https://example.org/sample.mp4")
            self.assertFalse(transcript(data))
            send.assert_not_called()
            send.return_value.json.return_value={"results":{"channels":[{"alternatives":[{"transcript":"Hi"}]}]}}
            self.assertEqual(transcript(dict(data,consent="on")),"Hi")
