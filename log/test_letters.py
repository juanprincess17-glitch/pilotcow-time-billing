from datetime import date, timedelta
from io import BytesIO
from PIL import Image
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from . import letters
from .models import FileRequest, LeaveRequest, LetterSettings, Profile, StaffDocument, StaffTemplate, Sheet
from .people25 import read


class LettersTest(TestCase):
    url="/?page=Documents"
    leave="/?page=Leave"

    def setUp(self):
        self.admin=User.objects.create_user("admin",is_staff=True)
        self.emp=User.objects.create_user("worker",first_name="María",last_name="Cruz")
        self.other=User.objects.create_user("other")
        self.profile=Profile.objects.create(user=self.emp,official_position="Accountant",title="Unverified",
            employment_start=date(2023,10,2),honorific="Ms.",verified_by=self.admin)
        self.client.force_login(self.emp)

    def test_coe_private_and_cached(self):
        params=dict(action="coe",purpose="travel",employee=self.other.pk)
        res=self.client.post(self.url,params)
        self.assertTrue(res.content.startswith(b"%PDF"))
        self.assertIn("no-store",res["Cache-Control"])
        doc=StaffDocument.objects.get()
        self.assertEqual(doc.employee,self.emp)
        self.assertNotIn(b"%PDF",bytes(doc.encrypted))
        body=read(doc)["body"]
        for text in ("Cabatuan, Isabela, Philippines","Ms. María Cruz","Accountant","02 October 2023","travel"):
            self.assertIn(text,body)
        self.assertNotIn("Unverified",body)
        self.assertNotIn("PHP",body)
        self.assertEqual(self.client.post(self.url,params).content,res.content)
        self.assertEqual(StaffDocument.objects.count(),1)
        self.assertContains(self.client.get(self.url),"Download PDF")
        direct=self.url+"&doc="+str(doc.pk)+"&download"
        self.assertEqual(self.client.get(direct).content,res.content)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(direct).status_code,404)
        self.assertContains(self.client.post(self.url,params),"confirm your position")
        self.assertEqual(StaffDocument.objects.count(),1)

    def test_data_source(self):
        self.profile.employment_start=letters.today()+timedelta(days=1)
        self.profile.save()
        self.client.post(self.url,dict(action="coe",purpose="general"))
        self.assertFalse(StaffDocument.objects.exists())
        self.client.force_login(self.admin)
        url="/?page=Employees&person="+str(self.emp.pk)
        self.assertContains(self.client.get(url),"Official position")
        res=self.client.post(url,dict(action="employee",username=self.emp.username,first_name="Maria",last_name="Cruz",
            official_position="Designer",employment_start="2020-06-04",monthly_hours=40))
        self.assertEqual(res.status_code,302)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.verified_by,self.admin)
        self.client.force_login(self.emp)
        self.client.post(self.url,dict(action="coe",purpose="change arbitrary text"))
        self.assertFalse(StaffDocument.objects.exists())
        self.client.post(self.url,dict(action="coe",purpose="general"))
        self.assertIn("Designer",read(StaffDocument.objects.get())["body"])

    def test_approval(self):
        for i in [1,2]:
            self.client.post(self.leave,dict(kind="Vacation",start=f"2027-01-0{i}",end=f"2027-01-0{i}",reason="Private reason"))
        self.assertFalse(StaffDocument.objects.exists())
        a,b=LeaveRequest.objects.order_by("id")
        self.client.force_login(self.admin)
        self.client.post(self.leave,dict(item=a.pk,decision="Rejected"))
        self.assertFalse(StaffDocument.objects.exists())
        self.client.post(self.leave,dict(item=b.pk,decision="Approved"))
        self.assertEqual(self.client.post(self.leave,dict(item=b.pk,decision="Approved")).status_code,404)
        doc=StaffDocument.objects.get()
        b.refresh_from_db()
        self.assertEqual(b.letter,doc)
        self.assertNotIn("Private reason",read(doc)["body"])
        self.client.force_login(self.emp)
        self.assertContains(self.client.get(self.leave),"Download approved leave letter")
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(self.leave),"Download approved leave letter")

    def test_settings_owner(self):
        data=dict(action="configure",company="Example",location="Cabatuan",signatory="Owner",designation="CEO")
        self.assertEqual(self.client.post(self.url,data).status_code,403)
        self.client.force_login(User.objects.create_user("second",is_staff=True))
        self.assertEqual(self.client.post(self.url,data).status_code,403)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(self.url),"Letter settings")
        buf=BytesIO()
        Image.new("RGB",(36,14),"black").save(buf,format="PNG")
        data["signature"]=SimpleUploadedFile("file.png",buf.getvalue())
        self.assertEqual(self.client.post(self.url,data).status_code,302)
        config=LetterSettings.objects.get()
        self.assertTrue(config.encrypted)
        self.assertNotIn(b"PNG",bytes(config.encrypted))
        response=self.client.post(self.url,dict(action="coe",employee=self.emp.pk))
        self.assertEqual(response["Content-Type"],"application/pdf")
        del data["signature"]
        self.client.post(self.url,dict(data,remove="on"))
        config.refresh_from_db()
        self.assertFalse(config.encrypted)
        self.assertEqual(self.client.get(self.url+"&doc="+str(StaffDocument.objects.get().pk)+"&download").content,response.content)

    def test_request(self):
        self.profile.monthly_fee=12000
        self.profile.save()
        sheet=Sheet.objects.create(owner=self.emp,month="2026-12",status="Approved")
        data=dict(action="request_file",month="2026-12",kind="Payslip")
        for i in range(2):
            self.client.post(self.url,data)
        f=FileRequest.objects.get()
        self.assertFalse(StaffDocument.objects.exists())
        self.client.force_login(self.admin)
        url=self.url+"&prepare="+str(f.pk)
        self.assertContains(self.client.get(url),"Total pay")
        post=dict(action="issue",month="2026-12",kind="Payslip",file_request=f.pk,employee=self.other.pk,body="PHP {pay}")
        self.assertEqual(self.client.post(url,post).status_code,404)
        post["employee"]=self.emp.pk
        self.assertContains(self.client.post(url,post),"Mark the worksheet paid")
        self.client.post("/?page=Review&month=2026-12",dict(action="pay_sheet",id=sheet.pk,state="paid",amount="12000.00"))
        self.assertFalse(StaffDocument.objects.exists())
        self.assertEqual(self.client.post(url,post).status_code,302)
        f.refresh_from_db()
        self.assertIn("12000",read(f.document)["body"])
        self.assertEqual(self.client.post(url,post).status_code,404)
