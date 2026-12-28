from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase
from pypdfium2 import PdfDocument

from .models import CashEntry, Profile, Sheet, StaffDocument
from .notifications import employee_items
from .people25 import read


class SalaryLetters(TestCase):
    url="/?page=Documents"

    def setUp(self):
        self.admin=User.objects.create_user("admin",is_staff=True)
        self.worker=User.objects.create_user("worker",first_name="Maya",last_name="Santos")
        self.other=User.objects.create_user("other")
        self.profile=Profile.objects.create(user=self.worker,monthly_fee=30000)
        self.client.force_login(self.admin)
        self.data={"action":"release_increase","increase-employee":self.worker.pk,
                   "increase-previous":"30000.00","increase-new":"33000.00",
                   "increase-effective":"2027-01-01","increase-first_pay":"2027-02-08",
                   "increase-verified":"on"}

    def pdf_text(self,r):
        self.assertEqual(r.status_code,200)
        self.assertIn("no-store",r["Cache-Control"])
        self.assertEqual(r["Content-Type"],"application/pdf")
        with PdfDocument(r.content) as doc:
            self.assertEqual(len(doc),1)
            return " ".join(doc[0].get_textpage().get_text_bounded().split())

    def test_private_preview_release_and_download(self):
        self.assertContains(self.client.get(self.url),"Preview letter")
        preview=self.client.post(self.url,dict(self.data,action="preview_increase"))
        text=self.pdf_text(preview)
        for item in ("Maya Santos","PREVIEW ONLY","30,000.00","33,000.00","3,000.00","10% increase",
                     "January 1, 2027","February 8, 2027","Thank you for your dedication"):
            self.assertIn(item,text)
        self.assertNotIn("animators",text.lower())
        self.assertFalse(StaffDocument.objects.exists())
        link=self.client.post(self.url,self.data).url
        doc=StaffDocument.objects.get()
        self.assertEqual(doc.employee,self.worker)
        self.assertEqual(doc.issuer,self.admin)
        self.assertNotIn(b"33,000",bytes(doc.encrypted))
        self.assertContains(self.client.post(self.url,self.data),"already has a letter")
        self.assertEqual(StaffDocument.objects.count(),1)
        original=self.client.get(link+"&download")
        self.assertNotIn("PREVIEW ONLY",self.pdf_text(original))
        self.assertIn("Salary-Increase",original["Content-Disposition"])
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.monthly_fee,30000)
        self.assertFalse(Sheet.objects.exists())
        self.assertFalse(CashEntry.objects.exists())
        self.worker.first_name="Changed"
        self.worker.save()
        self.client.force_login(self.worker)
        self.assertContains(self.client.get(self.url),doc.title)
        self.assertNotContains(self.client.get(self.url),"Release letter")
        self.assertEqual(self.client.get(link+"&download").content,original.content)
        self.assertIn("inline",self.client.get(link+"&preview")["Content-Disposition"])
        alerts=[a for a in employee_items(self.worker,date.today()) if a["url"]==link]
        self.assertEqual(len(alerts),1)
        self.assertNotIn("33000",str(alerts))
        self.client.force_login(self.other)
        for suffix in ("","&preview","&download"):
            self.assertEqual(self.client.get(link+suffix).status_code,404)
        for action in ["preview_increase","release_increase"]:
            self.assertEqual(self.client.post(self.url,dict(self.data,action=action)).status_code,403)

    def test_validate_and_customize(self):
        for key,val in [("new","30000"),("previous","0"),("new","0.001"),("first_pay","2026-12-31"),
                        ("verified",""),("employee",self.admin.pk),("note","x"*241)]:
            r=self.client.post(self.url,{**self.data,"increase-"+key:val})
            self.assertEqual(r.status_code,200)
            self.assertFalse(StaffDocument.objects.exists())
        self.client.post(self.url,{**self.data,"increase-note":"Thank you for your dedication & care.",
                                  "increase-first_pay":""})
        body=read(StaffDocument.objects.get())["body"]
        self.assertIn("dedication & care",body)
        self.assertNotIn("February",body)
