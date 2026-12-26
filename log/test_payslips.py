from datetime import date
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from pypdfium2 import PdfDocument
from .models import Client, Profile, Sheet, StaffDocument, LeaveRequest
from .people25 import read


class PayslipTests(TestCase):
    url="/?page=Documents"

    def setUp(self):
        self.admin=User.objects.create_user("admin",is_staff=True)
        self.worker=User.objects.create_user("worker",first_name="Sample",last_name="Employee")
        self.other=User.objects.create_user("other")
        self.profile=Profile.objects.create(user=self.worker,official_position="Designer",monthly_fee=32000,
            monthly_hours=160,extra=250,employment_start=date(2024,3,1))
        self.sheet=Sheet.objects.create(owner=self.worker,month="2026-12",status="Approved")
        client=Client.objects.create(name="Sample")
        for day in range(1,21):
            self.sheet.entry_set.create(client=client,minutes=480,date=date(2026,12,day),task="Work")
        self.sheet.entry_set.create(client=client,minutes=240,date=date(2026,12,20),task="Extra")
        LeaveRequest.objects.create(employee=self.worker,status="Approved",start="2026-11-30",end="2026-12-02",kind="Vacation")
        self.data=dict(employee=self.worker.pk,kind="Payslip",month="2026-12",action="issue",allowance="1500",
            income_tax="1200",sss="1600",pag_ibig="200",tax="25",others="75",payment_method="Bank transfer",
            department="Marketing",pay_days="21")
        self.client.force_login(self.admin)

    def pdf_text(self,response):
        self.assertEqual(response["Content-Type"],"application/pdf")
        with PdfDocument(response.content) as doc:
            self.assertEqual(len(doc),1)
            return doc[0].get_textpage().get_text_bounded()

    def test_preview_and_issued(self):
        response=self.client.post(self.url,dict(self.data,action="preview_pay"))
        self.assertIn("PREVIEW ONLY",self.pdf_text(response))
        self.assertFalse(StaffDocument.objects.exists())
        issued=self.client.post(self.url,self.data)
        self.assertEqual(issued.status_code,302)
        slip=read(StaffDocument.objects.get())["payslip"]
        self.assertEqual(slip["worked"],20)
        self.assertEqual(slip["leave_days"],2)
        self.assertEqual(slip["gross"],"34500.00")
        self.assertEqual(slip["deductions"],"3100.00")
        self.assertEqual(slip["net"],"31400.00")
        self.sheet.refresh_from_db()
        self.assertIsNone(self.sheet.paid_at)
        self.profile.monthly_fee=1
        self.profile.save()
        self.client.force_login(self.worker)
        pdf=self.client.get(issued.url+"&download")
        text=self.pdf_text(pdf)
        for label in ("Basic Salary","Misc. Allowance","Overtime Pay","Income Tax","Social Security System",
                      "Pag-IBIG Fund","Others","CEO SIGNATURE","PHP 31,400.00","Sample Employee","Bank transfer"):
            self.assertIn(label,text)
        self.assertNotIn("Father",text)
        self.assertNotIn("PREVIEW ONLY",text)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(issued.url+"&download").status_code,404)

    def test_invalid_amounts(self):
        for fields in ({"tax":"-1"},{"sss":"nan"},{"allowance":"1.234"},{"pay_days":"32"},{"others":"65500"}):
            self.assertEqual(self.client.post(self.url,dict(self.data,**fields)).status_code,200)
        self.assertFalse(StaffDocument.objects.exists())

    def test_payroll_access_and_snapshot(self):
        query=self.url+f"&pay_data=1&employee={self.worker.pk}&month=2026-12"
        self.assertEqual(self.client.get(query).json()["bonus"],"1000.00")
        self.sheet.paid_at=timezone.now()
        self.sheet.paid_summary=dict(base="50000",bonus="1250",hours="165h 00m",total="51250")
        self.sheet.save()
        self.client.post(self.url,dict(self.data,base="2",bonus="1"))
        self.assertEqual(read(StaffDocument.objects.get())["payslip"]["gross"],"52750.00")
        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(query).status_code,403)
        self.assertEqual(self.client.post(self.url,dict(self.data,action="preview_pay")).status_code,403)
