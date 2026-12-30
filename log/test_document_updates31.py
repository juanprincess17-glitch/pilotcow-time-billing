from datetime import date
from io import BytesIO

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from PIL import Image
from pypdfium2 import PdfDocument

from . import nda
from .finance import cipher
from .models import CashEntry, LetterSettings, NDAReplacement, PayslipRevision, Profile, Sheet, StaffDocument
from .notifications import employee_items
from .people25 import encode, read


# Test users reuse numeric IDs across suites. Isolate their signature-attempt counters.
@override_settings(CACHES={"default":{"BACKEND":"django.core.cache.backends.locmem.LocMemCache",
                                     "LOCATION":"document-updates-31"}})
class DocumentUpdates(TestCase):
    docs="/?page=Documents"
    ndas=docs+"&refresh=nda"
    slips=docs+"&refresh=payslips"

    def setUp(self):
        self.admin=User.objects.create_user("admin",is_staff=True)
        self.worker=User.objects.create_user("worker",first_name="Sample",last_name="Employee",password="example-31")
        self.other=User.objects.create_user("other",first_name="Second",last_name="Worker")
        self.client.force_login(self.admin)
        self.config=LetterSettings.objects.create(pk=1,company="Example Studio", location="Cabatuan, Isabela")
        self.post=dict(action="request_nda",employee=self.worker.pk,effective="2026-10-01",
                       address="School Road, Cebu",verified="on")
        self.sign=dict(action="sign",signature="Sample Employee",password="example-31",accept="yes")

    def legacy(self, employee=None):
        person=employee or self.worker
        details=nda.agreement(person.get_full_name(),"School Road, Cebu","October 01, 2026",
                              LetterSettings(company="Pilot Cow Studio Inc.",location="Manila Philippines"))
        details.pop("address")
        details.pop("company")
        details["terms"]=list(details["terms"])
        details["terms"][5]=["Governing Law and Jurisdiction","Old clause referring to Metro Manila, Manila."]
        return nda.create_request(person,self.admin,"2026-10",details)

    def old_slip(self, month, employee=None):
        person=employee or self.worker
        result=self.client.post(self.docs,dict(action="issue_history",employee=person.pk,month=month,
            paid_on=month+"-27",base="20000",allowance="500",verified="on",verified_amount="20500"))
        self.assertEqual(result.status_code,302)
        doc=StaffDocument.objects.get(month=month,employee=person,kind="Payslip")
        payload=read(doc)
        payload["payslip"].update(employee_id=str(person.pk),company="Previous Studio",location="Manila")
        doc.encrypted=encode(payload)
        doc.save()
        return doc

    def tokens(self,url):
        response=self.client.get(url)
        self.assertEqual(response.status_code,200)
        return [row["token"] for row in response.context["update_rows"]]

    def apply(self,url,tokens):
        return self.client.post(url,dict(selected=tokens,confirm="yes"))

    def pdf(self,response):
        self.assertEqual(response["Content-Type"],"application/pdf")
        self.assertIn("no-store",response["Cache-Control"])
        with PdfDocument(response.content) as pdf:
            return " ".join(" ".join(page.get_textpage().get_text_bounded() for page in pdf).split())

    def test_pending_replacement(self):
        old=self.legacy()
        original=self.docs+f"&doc={old.pk}"
        self.assertContains(self.client.get(self.docs),"Update pending NDAs")
        tokens=self.tokens(self.ndas)
        self.assertEqual(len(tokens),1)
        text=self.pdf(self.client.get(self.ndas+"&preview_update="+tokens[0]))
        self.assertIn("PREVIEW ONLY",text)
        self.assertIn("Example Studio",text)
        self.assertIn("Cabatuan, Isabela",text)
        self.assertNotIn("Manila",text)
        self.assertIn("School Road, Cebu",text)
        self.assertIn("October 01, 2026",text)
        self.assertEqual(StaffDocument.objects.count(),1)
        self.assertContains(self.client.post(self.ndas,dict(selected=tokens)),"confirm the changes")
        self.assertEqual(self.apply(self.ndas,tokens).status_code,302)
        new=NDAReplacement.objects.get(original=old).current
        link=self.docs+f"&doc={new.pk}"
        self.assertEqual(old.encrypted,StaffDocument.objects.get(pk=old.pk).encrypted)
        self.assertContains(self.client.get(original),"This request was replaced")
        self.assertContains(self.client.get(link),"View previous request")
        self.assertContains(self.client.post(self.docs,self.post),"already pending")
        self.assertContains(self.apply(self.ndas,tokens),"Nothing was updated")
        self.assertFalse(self.tokens(self.ndas))
        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(original+"&download").status_code,404)
        self.assertEqual(self.client.post(original,dict(self.sign,document=old.pk)).status_code,404)
        self.assertEqual([i["url"] for i in employee_items(self.worker,date.today()) if i["label"]=="Signature requested"],[link])
        self.assertNotContains(self.client.get(link),"View previous request")
        self.assertEqual(self.client.post(link,dict(self.sign,document=new.pk)).status_code,302)
        self.assertNotIn("Manila",self.pdf(self.client.get(link+"&download")))
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(self.docs,self.post).status_code,302)

    def test_signed_or_filed_never_replaced(self):
        old=self.legacy()
        self.legacy(self.other)
        raw=nda.render_pdf(nda.template(),preview=True)
        nda.existing_pdf(self.worker,self.admin,raw,date(2024,1,1))
        tokens=self.tokens(self.ndas)
        self.assertEqual(len(tokens),2)
        self.client.force_login(self.worker)
        self.assertEqual(self.apply(self.ndas,tokens).status_code,403)
        self.assertEqual(self.client.post(self.docs,dict(self.sign,document=old.pk)).status_code,302)
        self.client.force_login(self.admin)
        self.assertContains(self.apply(self.ndas,tokens),"Nothing was updated")
        self.assertFalse(NDAReplacement.objects.exists())
        self.assertEqual(len(self.tokens(self.ndas)),1)

    def test_bulk_ids_and_optional_fields(self):
        first=self.old_slip("2024-02")
        second=self.old_slip("2024-03",self.other)
        Profile.objects.create(user=self.worker,employment_start=date(2023,10,1),verified_by=self.admin)
        tokens=self.tokens(self.slips)
        self.assertEqual(len(tokens),2)
        self.assertContains(self.client.get(self.docs+"&tab=payslips"),"Update past payslips")
        first_token=next(t for t in tokens if t.startswith(str(first.pk)+"."))
        text=self.pdf(self.client.get(self.slips+"&preview_update="+first_token))
        self.assertIn(self.worker.employee_identity.code,text)
        self.assertIn("Previous Studio",text)
        self.assertEqual(self.apply(self.slips,[first_token]).status_code,302)
        self.assertEqual(len(self.tokens(self.slips)),1)
        self.assertEqual(PayslipRevision.objects.get().encrypted,first.encrypted)
        self.assertEqual(StaffDocument.objects.get(pk=second.pk).encrypted,second.encrypted)
        url=self.slips+"&details=1"
        tokens=self.tokens(url)
        self.assertEqual(len(tokens),2)
        self.config.company="Updated Studio"
        self.config.save()
        self.assertContains(self.apply(url,tokens),"Nothing was updated")
        self.assertEqual(PayslipRevision.objects.count(),1)
        self.assertEqual(self.apply(url,self.tokens(url)).status_code,302)
        self.assertFalse(self.tokens(url))
        for doc in (first,second):
            before=read(doc)["payslip"]
            doc.refresh_from_db()
            slip=read(doc)["payslip"]
            self.assertEqual(slip["employee_id"],doc.employee.employee_identity.code)
            self.assertEqual(slip["company"],"Updated Studio")
            for field in ("amounts","net","gross","payday","hours","method","worked"):
                self.assertEqual(slip[field],before[field])
        self.assertEqual(read(first)["payslip"]["joined"],"Oct 01, 2023")
        self.assertEqual(read(second)["payslip"]["joined"],"—")
        self.assertFalse(CashEntry.objects.exists())
        self.assertFalse(Sheet.objects.exists())
        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(self.slips).status_code,403)
        self.assertEqual(self.apply(self.slips,tokens).status_code,403)

    def test_signature_opt_in_and_permissions(self):
        self.legacy()
        self.old_slip("2024-02")
        buf=BytesIO()
        Image.new("RGB",(200,40),"navy").save(buf,"PNG")
        self.config.encrypted=cipher().encrypt(buf.getvalue())
        self.config.save()
        for url in (self.ndas,self.slips):
            signed=url+"&ink=1"
            tokens=self.tokens(signed)
            self.assertEqual(len(tokens),1)
            self.client.force_login(User.objects.create_user("staff"+str(len(url)),is_staff=True))
            self.assertEqual(self.apply(signed,tokens).status_code,403)
            self.client.force_login(self.admin)
            self.assertEqual(self.apply(signed,tokens).status_code,302)
            self.assertFalse(self.tokens(signed))
        self.assertTrue(read(NDAReplacement.objects.get().current)["nda"]["company_signer"]["ink"])
        self.assertTrue(read(StaffDocument.objects.get(kind="Payslip"))["payslip"]["ink"])
