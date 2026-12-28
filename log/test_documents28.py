from datetime import date

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from pypdfium2 import PdfDocument

from .models import CashEntry, Profile, Sheet, StaffDocument
from .notifications import employee_items
from .people25 import read


class Documents28(TestCase):
    url="/?page=Documents"

    def setUp(self):
        self.admin=User.objects.create_user("admin", is_staff=True)
        self.worker=User.objects.create_user("worker",first_name="Sam",last_name="Reyes",password="example-28")
        self.other=User.objects.create_user("other")
        self.client.force_login(self.admin)
        self.request=dict(action="request_nda",employee=self.worker.pk,effective="2025-05-10",
                          address="Example Road, Manila",verified="on")
        self.history=dict(action="issue_history",employee=self.worker.pk,month="2024-12",paid_on="2025-01-08",
                          base="24000",bonus="300",tax="700",allowance="500",verified="on",verified_amount="24100")

    def pdf_text(self, response, pages=3):
        self.assertEqual(response.status_code,200)
        self.assertIn("no-store",response["Cache-Control"])
        with PdfDocument(response.content) as pdf:
            self.assertEqual(len(pdf),pages)
            return " ".join(page.get_textpage().get_text_bounded() for page in pdf)

    def test_nda_uses_saved_company_and_freezes_it_at_request(self):
        settings = dict(action="configure", company="PilotCow Animation Studio",
                        location="Jacinto St. Saranay Cabatuan, Isabela, Philippines",
                        signatory="Test Signer", designation="Director")
        self.assertEqual(self.client.post(self.url, settings).status_code, 302)
        self.assertContains(self.client.get(self.url), settings["location"])
        request = dict(self.request, address="Example Road, Cebu")
        template = self.url+"&nda_template=pilotcow"

        def check_company(response):
            text = " ".join(self.pdf_text(response).split())
            self.assertIn(settings["company"], text)
            self.assertIn(settings["company"].upper(), text)
            self.assertIn("principal place of business at "+settings["location"], text)
            self.assertNotIn("PILOT COW STUDIO INC.", text)
            self.assertIn("proper courts serving Cabatuan, Isabela, Philippines", text)
            self.assertNotIn("Manila", text)
            return text

        check_company(self.client.get(template))
        check_company(self.client.get(template+"&download"))
        check_company(self.client.post(self.url, dict(request, action="preview_nda")))
        link = self.client.post(self.url, request).url
        doc = StaffDocument.objects.get()
        self.assertIn(settings["location"], read(doc)["body"])
        self.client.post(self.url, dict(settings, company="Other Company", location="Another address"))
        self.assertIn("Another address", self.pdf_text(self.client.get(template)))
        self.client.force_login(self.worker)
        check_company(self.client.get(link+"&preview"))
        sign = dict(action="sign", document=doc.pk, accept="yes", signature="Sam Reyes", password="example-28")
        self.assertEqual(self.client.post(link, sign).status_code, 302)
        self.assertIn("Philippine time", check_company(self.client.get(link+"&download")))

    def test_nda_request_sign_and_keep(self):
        preview=self.client.post(self.url,dict(self.request,action="preview_nda"))
        text=self.pdf_text(preview)
        self.assertIn("PREVIEW ONLY",text)
        self.assertIn("Counterparts",text)
        self.assertFalse(StaffDocument.objects.exists())
        self.assertContains(self.client.post(self.url,dict(self.request,verified="")),"Review the terms")
        link=self.client.post(self.url,self.request).url
        self.assertContains(self.client.post(self.url,self.request),"already pending")
        doc=StaffDocument.objects.get()
        self.assertTrue(doc.requested)
        self.assertIsNone(doc.signed)
        self.assertContains(self.client.get(self.url),"Awaiting signature")
        self.client.force_login(self.other)
        for suffix in ("","&download","&preview","&download&original"):
            self.assertEqual(self.client.get(link+suffix).status_code,404)
        self.assertEqual(self.client.post(self.url,self.request).status_code,403)
        self.assertEqual(self.client.get(self.url+"&nda_template=pilotcow").status_code,403)
        self.assertEqual(self.client.post(self.url,dict(action="sign",document=doc.pk)).status_code,404)
        self.client.force_login(self.worker)
        self.assertContains(self.client.get(self.url),"Review &amp; sign")
        self.assertTrue(any(i["label"]=="Signature requested" for i in employee_items(self.worker,date.today())))
        self.assertIn("AWAITING SIGNATURE",self.pdf_text(self.client.get(link+"&preview")))
        sign=dict(action="sign",document=doc.pk,accept="yes",signature="Sam Reyes",password="bad")
        self.assertContains(self.client.post(link,sign),"Check your password")
        sign["password"]="example-28"
        self.assertEqual(self.client.post(link,sign).status_code,302)
        doc.refresh_from_db()
        self.assertIsNotNone(doc.signed)
        signed=self.client.get(link+"&download")
        self.assertIn("EMPLOYEE SIGNED",self.pdf_text(signed))
        self.assertIn("Sam Reyes",self.pdf_text(signed))
        self.assertEqual(self.client.post(link,sign).status_code,404)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(link+"&download").content,signed.content)

    def test_original_file_is_exact_and_private(self):
        raw=self.client.get(self.url+"&nda_template=pilotcow").content
        def upload():
            return self.client.post(self.url,dict(self.request,action="file_nda",
                original=SimpleUploadedFile("original.pdf",raw)))
        self.assertIn("REFERENCE ONLY",self.pdf_text(self.client.get(self.url+"&nda_template=sample")))
        link=upload().url
        self.assertContains(upload(),"already been filed")
        self.assertFalse(StaffDocument.objects.get().requested)
        self.assertContains(self.client.get(link),"Original NDA preview")
        preview = self.client.get(link+"&preview")
        self.assertTrue(preview["Content-Disposition"].startswith("inline"))
        self.assertEqual(preview.content,raw)
        self.assertIn("no-store",preview["Cache-Control"])
        self.client.force_login(self.worker)
        self.assertContains(self.client.get(self.url),"Original PDF on file")
        self.assertEqual(self.client.get(link+"&download").content,raw)
        page = self.client.get(link+"&preview&render=2")
        self.assertEqual(page["Content-Type"],"image/png")
        self.assertEqual(page["X-Pages"],"3")
        self.assertEqual(self.client.get(link+"&preview&render=4").status_code,404)
        self.assertEqual(upload().status_code,403)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(link+"&download").status_code,404)
        self.assertEqual(self.client.get(link+"&preview&render=1").status_code,404)

    def test_historical_release_no_new_expense(self):
        preview=self.client.post(self.url,dict(self.history,action="preview_history"))
        self.assertIn("24,100.00",self.pdf_text(preview,1))
        self.assertFalse(StaffDocument.objects.exists())
        for change in ({"verified":""},{"verified_amount":"24000"},{"paid_on":"2024-11-10"},{"paid_on":"2999-10-04"}):
            self.assertEqual(self.client.post(self.url,dict(self.history,**change)).status_code,200)
            self.assertFalse(StaffDocument.objects.exists())
        link=self.client.post(self.url,self.history).url
        self.assertContains(self.client.post(self.url,self.history),"already exists")
        doc=StaffDocument.objects.get()
        self.assertEqual(doc.historical_paid_on,date(2025,1,8))
        self.assertEqual(read(doc)["payslip"]["net"],"24100.00")
        self.assertFalse(Sheet.objects.exists())
        self.assertFalse(CashEntry.objects.exists())
        self.client.force_login(self.worker)
        self.assertContains(self.client.get(self.url+"&tab=payslips"),"December 2024")
        text=self.pdf_text(self.client.get(link+"&download"),1)
        self.assertIn("January 08, 2025",text)
        self.assertIn("HISTORICAL PAYROLL",text)
        self.assertEqual(self.client.post(self.url,self.history).status_code,403)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(link+"&download").status_code,404)
        self.client.force_login(self.admin)
        Profile.objects.create(user=self.worker,monthly_fee=24100)
        sheet=Sheet.objects.create(owner=self.worker,month="2024-12",status="Approved")
        self.client.post("/?page=Review&month=2024-12",dict(action="pay_sheet",id=sheet.pk,state="paid",amount="24100.00"))
        sheet.refresh_from_db()
        self.assertIsNone(sheet.paid_at)
        self.assertFalse(CashEntry.objects.exists())

    def test_no_backfill_over_an_approved_worksheet(self):
        Sheet.objects.create(owner=self.worker,month="2024-12",status="Approved")
        self.assertContains(self.client.post(self.url,self.history),"existing worksheet")
        self.assertFalse(StaffDocument.objects.exists())
