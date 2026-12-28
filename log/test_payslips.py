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
        self.assertEqual(self.client.post(self.url,dict(self.data,action="save_pay")).status_code,302)
        self.mark(self.sheet,"31400.00")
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
        self.assertIsNotNone(self.sheet.paid_at)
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
            self.assertEqual(self.client.post(self.url,dict(self.data,action="preview_pay",**fields)).status_code,200)
        self.assertFalse(StaffDocument.objects.exists())

    def test_payroll_access_and_snapshot(self):
        query=self.url+f"&pay_data=1&employee={self.worker.pk}&month=2026-12"
        self.assertEqual(self.client.get(query).json()["bonus"],"1000.00")
        self.sheet.paid_at=timezone.now()
        self.sheet.paid_summary=dict(base="50000",bonus="1250",hours="165h 00m",total="51250")
        self.sheet.save()
        self.client.post(self.url,dict(self.data,base="2",bonus="1"))
        self.assertEqual(read(StaffDocument.objects.get())["payslip"]["gross"],"51250.00")
        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(query).status_code,403)
        self.assertEqual(self.client.post(self.url,dict(self.data,action="preview_pay")).status_code,403)

    def mark(self, sheet, amount="33000.00", state="paid"):
        response=self.client.post("/?page=Review&month="+sheet.month,
            dict(action="pay_sheet",id=sheet.pk,state=state,amount=amount))
        self.assertEqual(response.status_code,302)
        sheet.refresh_from_db()
        self.assertEqual(bool(sheet.paid_at),state=="paid")

    def test_release_requires_both_payment_and_staff_action(self):
        from .models import CashEntry, StaffTemplate
        from .notifications import employee_items
        self.assertContains(self.client.post(self.url,self.data),"Mark the worksheet paid")
        template=StaffTemplate.objects.create(kind="Payslip",title="Monthly pay",body="{pay}")
        forged=dict(self.data,kind="Other",template=template.pk)
        self.assertContains(self.client.post(self.url,forged),"Mark the worksheet paid")
        self.assertFalse(StaffDocument.objects.exists())
        self.mark(self.sheet)
        self.assertIsNone(self.sheet.payslip_id)
        self.assertContains(self.client.get("/?page=Review&month=2026-12"),"Review &amp; release payslip")
        url=self.url+f"&pay_for={self.worker.pk}&month=2026-12"
        page=self.client.get(url)
        self.assertContains(page,'id="release28"')
        self.assertContains(page,'PHP 33,000.00')
        self.assertContains(page,'value="'+self.sheet.paid_at.isoformat()+'"')
        history=self.url+"&tab=payslips"
        self.client.force_login(self.worker)
        self.assertContains(self.client.get(history),"No payslips released yet")
        self.assertEqual(self.client.post(self.url,self.data).status_code,403)
        self.assertFalse(StaffDocument.objects.exists())
        self.client.force_login(self.admin)
        self.assertContains(self.client.post(self.url,dict(self.data,payment_stamp="stale")),"Payment changed")
        result=self.client.post(url,dict(self.data,payment_stamp=self.sheet.paid_at.isoformat()))
        self.assertEqual(result.status_code,302)
        self.assertContains(self.client.post(self.url,self.data),"already been released")
        doc=StaffDocument.objects.get()
        self.assertEqual(read(doc)["payslip"]["net"],"33000.00")
        self.assertEqual(CashEntry.objects.filter(payroll=self.sheet,void=False).count(),1)
        self.assertTrue(self.sheet.event_set.filter(actor=self.admin,detail__startswith="Released payslip").exists())
        self.assertContains(self.client.get(history),"Released")
        self.client.force_login(self.worker)
        self.assertContains(self.client.get(history),"December 2026")
        self.assertContains(self.client.get("/?page=Dashboard"),"My payslips")
        self.assertTrue(any(i["label"]=="Payslip available" for i in employee_items(self.worker,date.today())))
        pdf=self.client.get(result.url+"&download")
        self.assertIn("attachment",pdf["Content-Disposition"])
        self.assertIn("no-store",pdf["Cache-Control"])
        self.assertIn("33,000.00",self.pdf_text(pdf))
        self.client.force_login(self.other)
        for suffix in ("","&preview","&download","&download&original"):
            self.assertEqual(self.client.get(result.url+suffix).status_code,404)
        self.assertNotContains(self.client.get(history),"Sample Employee")

    def test_payment_reversal_archives_and_requires_fresh_release(self):
        self.mark(self.sheet)
        old=self.client.post(self.url,dict(self.data,request="on")).url
        original=StaffDocument.objects.get()
        self.mark(self.sheet,state="pending")
        self.assertContains(self.client.get(self.url+"&tab=payslips"),"Archived")
        self.client.force_login(self.worker)
        for suffix in ("","&preview","&download"):
            self.assertEqual(self.client.get(old+suffix).status_code,404)
        self.assertEqual(self.client.post(self.url,dict(action="sign",document=original.pk)).status_code,404)
        self.assertNotContains(self.client.get("/?page=Dashboard"),original.title)
        self.client.force_login(self.admin)
        self.mark(self.sheet)
        self.assertIsNone(self.sheet.payslip_id)
        new=self.client.post(self.url,self.data).url
        self.assertNotEqual(old,new)
        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(old+"&download").status_code,404)
        self.assertEqual(self.client.get(new+"&download").status_code,200)
        self.assertEqual(len(self.client.get(self.url).context["slips"]),1)

    def test_history_keeps_multiple_payroll_months_separate(self):
        self.mark(self.sheet)
        self.client.post(self.url,self.data)
        second=Sheet.objects.create(owner=self.worker,month="2027-01",status="Approved")
        self.assertContains(self.client.post(self.url,dict(self.data,month=second.month)),"Mark the worksheet paid")
        self.mark(second,"32000.00")
        self.client.post(self.url,dict(self.data,month=second.month))
        for person in (self.admin,self.worker):
            self.client.force_login(person)
            history=self.client.get(self.url+"&tab=payslips").context["slips"]
            self.assertEqual([d.month for d in history],["2027-01","2026-12"])
            for d in history:
                res=self.client.get(self.url+f"&doc={d.pk}&download")
                self.assertIn(d.month,res["Content-Disposition"])
                self.assertIn(d.payment.period,self.pdf_text(res))

    def test_legacy_unpaid_document_cannot_be_published_by_a_payment(self):
        from .people25 import encode
        from .notifications import employee_items
        legacy = StaffDocument.objects.create(employee=self.worker, issuer=self.admin,
            month=self.sheet.month, kind="Payslip", title="Legacy draft", requested=True,
            encrypted=encode({"body":"Legacy payroll", "employee":"Sample Employee", "issued_by":"admin"}))
        self.sheet.payslip=legacy
        self.sheet.save(update_fields=["payslip"])
        link=self.url+f"&doc={legacy.pk}"
        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(link+"&download").status_code,404)
        self.assertFalse(any(i["url"]==link for i in employee_items(self.worker,date.today())))
        self.client.force_login(self.admin)
        self.mark(self.sheet)
        self.assertIsNone(self.sheet.payslip_id)
        self.assertEqual(self.client.get(link).status_code,200)
        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(link).status_code,404)

    def test_release_from_worksheet_closes_request_and_locks_paid_amount(self):
        from .models import FileRequest
        req=FileRequest.objects.create(employee=self.worker,month=self.sheet.month,kind="Payslip")
        self.mark(self.sheet)
        payroll=self.client.get(self.url+f"&pay_data=1&employee={self.worker.pk}&month={self.sheet.month}").json()
        self.assertTrue(payroll["finalized"])
        self.assertFalse(payroll["released"])
        posted=dict(action="issue",kind="Payslip",employee=self.worker.pk,
                    month=self.sheet.month,payment_stamp=payroll["payment_stamp"])
        preview=self.client.post(self.url,dict(posted,action="preview_pay"))
        self.assertIn("PREVIEW ONLY",self.pdf_text(preview))
        req.refresh_from_db()
        self.assertIsNone(req.document_id)
        self.assertEqual(self.client.post(self.url,posted).status_code,302)
        req.refresh_from_db()
        self.sheet.refresh_from_db()
        self.assertEqual(req.document_id,self.sheet.payslip_id)
        self.assertEqual(read(req.document)["payslip"]["net"],self.sheet.paid_summary["total"])
        self.client.force_login(self.worker)
        self.assertContains(self.client.post(self.url,dict(action="request_file",month=self.sheet.month,
            kind="Payslip")),"already available")
        self.assertEqual(FileRequest.objects.count(),1)

    def test_edit_released_payslip_retains_payment_and_original(self):
        from .models import CashEntry, LetterSettings
        self.mark(self.sheet)
        link=self.client.post(self.url,self.data).url
        original=StaffDocument.objects.get()
        original_payload=read(original)
        self.assertEqual(original_payload["payslip"]["employee_id"],self.worker.employee_identity.code)
        self.assertContains(self.client.get(self.url+"&tab=payslips"),"Edit payslip")
        paid=Sheet.objects.values("paid_at","paid_summary","payslip_id","pay_details").get()
        count=CashEntry.objects.count()
        LetterSettings.objects.create(pk=1,company="Updated Studio",location="Cabatuan, Isabela")
        edit=link+"&edit_slip=1"
        response=self.client.get(edit)
        self.assertContains(response,"Updated Studio")
        data=dict(stamp=response.context["edit_form"].stamp,action="preview_revision",
                  department="Accounts",position="Designer",method="Wise",days="19",base="100000",
                  employee_id="fake",worked="31",net="999999",company="fake")
        text=self.pdf_text(self.client.post(edit,data))
        self.assertIn("PREVIEW ONLY",text)
        self.assertIn("Updated Studio",text)
        self.assertIn(self.worker.employee_identity.code,text)
        self.assertEqual(StaffDocument.objects.get().encrypted,original.encrypted)
        data["action"]="release_revision"
        self.assertContains(self.client.post(edit,data),"Enter a reason")
        data.update(confirm="on",reason="Correct the address")
        self.assertEqual(self.client.post(edit,data).status_code,302)
        self.assertContains(self.client.post(edit,data),"Reopen the editor")
        self.assertEqual(StaffDocument.objects.count(),1)
        self.assertEqual(original.revisions.get().encrypted,original.encrypted)
        self.assertEqual(Sheet.objects.values("paid_at","paid_summary","payslip_id","pay_details").get(),paid)
        self.assertEqual(CashEntry.objects.count(),count)
        updated=read(StaffDocument.objects.get())["payslip"]
        self.assertEqual(updated["department"],"Accounts")
        for key in ("amounts","net","worked","payday","employee_id"):
            self.assertEqual(updated[key],original_payload["payslip"][key])
        from .notifications import employee_items
        self.assertTrue(any(i["label"]=="Corrected payslip available" and i["url"]==link
                            for i in employee_items(self.worker,date.today())))
        self.assertContains(self.client.get(link),"Version history")
        self.assertNotIn("Updated Studio",self.pdf_text(self.client.get(link+"&revision=1")))
        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(edit).status_code,403)
        self.assertEqual(self.client.post(edit,data).status_code,403)
        self.assertEqual(self.client.get(link+"&revision=1").status_code,403)
        self.assertNotContains(self.client.get(link),"Edit payslip")
        self.assertIn("Updated Studio",self.pdf_text(self.client.get(link+"&download")))
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(link+"&download").status_code,404)

    def test_historical_correction_and_acknowledgment(self):
        link=self.client.post(self.url,dict(action="issue_history",employee=self.worker.pk,
            month="2024-10",paid_on="2024-11-08",base="12345",verified="on",verified_amount="12345")).url
        doc=StaffDocument.objects.get()
        edit=link+"&edit_slip=1"
        stamp=self.client.get(edit).context["edit_form"].stamp
        data=dict(stamp=stamp,action="release_revision",department="Admin",worked=32,leave_days="1.5",
                  joined="2020-03-04",hours="160h",confirm="on",reason="Add missing fields")
        self.assertContains(self.client.post(edit,data),"exceeds the number")
        self.assertEqual(self.client.post(edit,dict(data,worked=21)).status_code,302)
        doc.refresh_from_db()
        self.assertEqual(read(doc)["payslip"]["joined"],"Mar 04, 2020")
        self.assertEqual(read(doc)["payslip"]["worked"],"21")
        self.assertEqual(read(doc)["payslip"]["net"],"12345.00")
        self.assertEqual(doc.historical_paid_on,date(2024,11,8))
        self.assertEqual(Sheet.objects.count(),1)

    def test_correction_requires_new_acknowledgment_and_keeps_prior_signature(self):
        self.mark(self.sheet)
        link=self.client.post(self.url,dict(self.data,request="yes")).url
        doc=StaffDocument.objects.get()
        self.worker.set_password("example-30")
        self.worker.save()
        self.client.force_login(self.worker)
        sign=dict(action="sign",document=doc.pk,accept="yes",signature="Sample Employee",password="example-30")
        self.assertEqual(self.client.post(link,sign).status_code,302)
        self.client.force_login(self.admin)
        edit=link+"&edit_slip=1"
        stamp=self.client.get(edit).context["edit_form"].stamp
        self.assertEqual(self.client.post(edit,dict(action="release_revision",stamp=stamp,department="Finance",
                         confirm="on",reason="Add department")).status_code,302)
        doc.refresh_from_db()
        self.assertIsNone(doc.signed)
        self.assertNotIn("signature",read(doc))
        self.assertIn("Employee acknowledgment",self.pdf_text(self.client.get(link+"&revision=1")))
        self.client.force_login(self.worker)
        self.assertContains(self.client.post(link,sign),"payslip has changed")
        self.assertEqual(self.client.post(link,dict(sign,revision="2")).status_code,302)
