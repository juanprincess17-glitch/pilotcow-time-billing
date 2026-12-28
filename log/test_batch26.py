from datetime import date
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone

from . import finance, people25, payslips
from .models import (User, Profile, StaffDocument, Client, Sheet, Entry, Training,
                     TrainingCategory, Enrollment, LessonDone, Quiz, Attempt)
from .reports25 import transcript


class Batch26(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("admin", is_staff=True)
        self.emp = User.objects.create_user("employee", first_name="Emma", last_name="Reyes")
        self.other = User.objects.create_user("other")
        self.client.force_login(self.admin)

    def test_salary(self):
        s = Sheet.objects.create(owner=self.emp, month="2026-12", status="Approved")
        Profile.objects.create(user=self.emp,monthly_fee=40000)
        data=dict(action="save_pay",employee=self.emp.pk,month=s.month,kind="Payslip",
                  extra_pay="500",incentive="3200",allowance="1500",income_tax="1500",sss="1200",pag_ibig="200")
        url="/?page=Documents"
        self.assertEqual(self.client.post(url,data).status_code,302)
        self.assertFalse(StaffDocument.objects.exists())
        s.refresh_from_db()
        self.assertEqual(finance.payroll(s)["total"],"42300.00")
        self.client.post(url,dict(data,others="50000"))
        s.refresh_from_db()
        self.assertEqual(finance.payroll(s)["total"],"42300.00")
        mark=dict(action="pay_sheet",id=s.pk,state="paid",amount="42300.00")
        for _ in range(2):
            self.client.post("/?page=Review&month=2026-12",mark)
        s.refresh_from_db()
        self.assertFalse(StaffDocument.objects.exists())
        self.assertEqual(self.client.post(url,dict(data,action="issue")).status_code,302)
        s.refresh_from_db()
        doc=StaffDocument.objects.get()
        self.assertEqual(s.payslip_id,doc.pk)
        result=people25.read(doc)["payslip"]
        self.assertEqual(result["gross"],"45200.00")
        self.assertEqual(result["net"],"42300.00")
        self.assertEqual(result["payday"],payslips.payment_date(s).strftime("%B %d, %Y"))
        self.assertEqual(payslips.payday("2028-02"),date(2028,3,8))
        self.client.force_login(self.emp)
        link=url+"&doc="+str(doc.pk)
        for op,mode in [("preview","inline"),("download","attachment")]:
            res=self.client.get(link+"&"+op)
            self.assertTrue(res.content.startswith(b"%PDF"))
            self.assertIn(mode,res["Content-Disposition"])
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(link+"&preview").status_code,404)
        self.assertEqual(self.client.post(url,data).status_code,403)

    def test_coe(self):
        Profile.objects.create(user=self.emp,official_position="Designer",employment_start=date(2025,5,12),
                               verified_by=self.admin,honorific="Ms.")
        self.client.force_login(self.emp)
        res=self.client.post("/?page=Documents",dict(action="preview_coe",employee=self.other.pk))
        self.assertTrue(res.content.startswith(b"%PDF"))
        self.assertIn("inline",res["Content-Disposition"])
        self.assertFalse(StaffDocument.objects.exists())

    def test_timer(self):
        self.client.force_login(self.emp)
        for method in ("Internal","Flat fee","Hourly"):
            c=Client.objects.create(method=method,name=method)
            c.members.add(self.emp)
            result=self.client.post("/quick-timer/",dict(action="start_timer",client=c.pk,zone="Asia/Manila",
                                    billable="on" if method=="Internal" else "")).json()
            self.assertIn("id",result)
            self.client.post("/quick-timer/",dict(action="stop_timer",running_id=result["id"]))
            self.assertEqual(Entry.objects.get(client=c).billable,method!="Internal")

    def test_quiz_progress(self):
        course=Training.objects.create(title="Models",category=TrainingCategory.objects.first(),status="Published")
        Enrollment.objects.create(user=self.emp,training=course)
        for hidden in (False,True):
            lesson=course.lessons.create(title="Intro",kind="Reading",restricted=hidden)
            quiz=Quiz.objects.create(lesson=lesson,title="Hidden quiz" if hidden else "Knowledge check",questions=[["Test",["a","b","c","d"],0]])
            if not hidden:
                visible=quiz
                LessonDone.objects.create(user=self.emp,lesson=lesson)
        self.client.force_login(self.emp)
        from .trainings import pending
        self.assertTrue(pending(self.emp).exists())
        self.assertContains(self.client.get("/?page=Trainings"),"1/2 done · 50%")
        path="/?page=Trainings&course="+str(course.pk)
        view=self.client.get(path)
        self.assertContains(view,"Quiz · Knowledge check")
        self.assertNotContains(view,"Hidden quiz")
        Attempt.objects.create(quiz=visible,user=self.emp,number=1,submitted=timezone.now(),score=35)
        self.assertContains(self.client.get(path),"Not passed · 2 left")
        self.assertContains(self.client.get("/?page=Trainings"),"1/2 done · 50%")
        Attempt.objects.create(quiz=visible,user=self.emp,number=2,submitted=timezone.now(),score=95)
        self.assertFalse(pending(self.emp).exists())
        self.assertContains(self.client.get("/?page=Trainings"),"2/2 done · 100%")
        self.client.force_login(self.admin)
        self.assertContains(self.client.get("/?page=Progress"),"Passed ✓")

    def test_header(self):
        f=BytesIO()
        Image.new("RGB",(18,18)).save(f,format="PNG")
        upload="/?page=Library&add_logo=1"
        self.assertEqual(self.client.post(upload,dict(name="Bad",logo=SimpleUploadedFile("x.svg",b"<svg/>"))).status_code,400)
        data=self.client.post(upload,dict(name="Photo",logo=SimpleUploadedFile("x.png",f.getvalue()))).json()
        create=dict(act="course",title="Demo",category=TrainingCategory.objects.first().pk,description="Try this",
                    logo_ids=["chatgpt",data["key"]],gradient="rose")
        self.assertEqual(self.client.post("/?page=Library&new",create).status_code,302)
        page=self.client.get("/?page=Library")
        self.assertContains(page,'data-tone="rose"')
        self.assertContains(page,"chatgpt.png")
        self.assertContains(page,"software_logo=")
        self.assertEqual(Training.objects.get().logos,create["logo_ids"])
        self.client.force_login(self.emp)
        self.assertEqual(self.client.get(data["src"])["Content-Type"],"image/png")
        self.assertEqual(self.client.post(upload,{}).status_code,403)

    @patch("youtube_transcript_api.YouTubeTranscriptApi")
    def test_transcript(self,api):
        url="www.youtube.com/shorts/abcdefghijk/?si=key"
        api.return_value.list.return_value=[
            SimpleNamespace(language_code="en",fetch=lambda:[]),
            SimpleNamespace(language_code="en-GB",is_generated=True,fetch=lambda:[SimpleNamespace(text="Hello world")])]
        self.assertEqual(transcript(dict(url=url)),"Hello world")
        api.return_value.list.assert_called_once_with("abcdefghijk")
        r=self.client.post("/?page=Transcripts",dict(url=url))
        self.assertContains(r,"Copy transcript")
        self.assertContains(r,"Hello world")
        api.return_value.list.return_value=[]
        self.assertContains(self.client.post("/?page=Transcripts",dict(url=url)),"No available captions")

    def test_assignee_specific_deadlines_and_access(self):
        course=Training.objects.create(title="Team",category=TrainingCategory.objects.first(),status="Published")
        lesson=course.lessons.create(title="Managers",kind="Reading",restricted=True)
        lesson.audience.add(self.emp)
        preview=self.client.get("/?page=Assign").context["previews"][course.pk]
        self.assertIn("1 lesson",preview[self.emp.pk])
        self.assertEqual(preview[self.other.pk],"No accessible items")
        data={"act":"assign","person":[self.emp.pk,self.other.pk],"training":course.pk,
              f"due_{self.emp.pk}":"2027-02-03","due":"2027-02-01"}
        self.assertEqual(self.client.post("/?page=Assign",data).status_code,302)
        for user,day in ((self.emp,3),(self.other,1)):
            item=Enrollment.objects.get(user=user,training=course)
            self.assertEqual(item.due,date(2027,2,day))
            self.assertEqual(item.deadline_history[0]["actor"],"admin")

    def test_private_leave_attachment(self):
        from .models import LeaveRequest
        self.client.force_login(self.emp)
        content=b"%PDF-1.4 test"
        self.client.post("/?page=Leave",dict(start="2027-01-08",end="2027-01-08",kind="Vacation",
             half_day="on",attachment=SimpleUploadedFile("proof.pdf",content)))
        item=LeaveRequest.objects.get()
        self.assertTrue(item.half_day)
        self.assertNotEqual(bytes(item.attachment),content)
        url=f"/?page=Leave&attachment={item.pk}"
        self.assertEqual(self.client.get(url).content,content)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code,404)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(url).content,content)

    def test_sent_is_idempotent(self):
        from .models import Invoice, InvoiceEvent
        inv=Invoice.objects.create(client=Client.objects.create(name="Acme",rate=20),number="INV-5",
             month="2026-12",issued=date(2026,12,12),due_date=date(2026,12,19),currency="PHP")
        for _ in range(2):
            self.client.post("/?page=Invoices&month=2026-12",dict(action="invoice_sent",id=inv.pk))
        inv.refresh_from_db()
        self.assertIsNotNone(inv.sent_at)
        self.assertEqual(InvoiceEvent.objects.filter(invoice=inv,state="Sent").count(),1)
        self.assertFalse(inv.overdue)
