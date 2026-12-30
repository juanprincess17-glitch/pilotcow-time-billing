from io import BytesIO
from datetime import date

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image
from pypdfium2 import PdfDocument

from . import nda
from .finance import cipher
from .models import LetterSettings, StaffDocument
from .people25 import read


@override_settings(CACHES={"default":{"BACKEND":"django.core.cache.backends.locmem.LocMemCache",
                                     "LOCATION":"employee-signature-31"}})
class EmployeeSignature(TestCase):
    url="/?page=Documents"

    @staticmethod
    def image(color="navy",fmt="PNG"):
        buf=BytesIO()
        image=Image.new("RGB",(220,40),color)
        image.save(buf,format=fmt)
        return SimpleUploadedFile("image."+fmt.lower(),buf.getvalue())

    def setUp(self):
        self.admin=User.objects.create_user("admin",is_staff=True)
        self.worker=User.objects.create_user("worker",first_name="Sam",last_name="Reyes",password="employee-31")
        self.other=User.objects.create_user("other")
        self.config=LetterSettings.objects.create(pk=1,signatory="Company Signer",
            encrypted=cipher().encrypt(self.image("green").read()))
        self.client.force_login(self.admin)
        self.link=self.client.post(self.url,dict(action="request_nda",employee=self.worker.pk,
                         effective="2026-06-01",address="Test Road",verified="yes",use_signature="yes")).url
        self.doc=StaffDocument.objects.get()
        self.data=dict(document=self.doc.pk,action="sign",accept="yes",signature_method="upload",
                       signature="Sam Reyes",password="employee-31")
        self.client.force_login(self.worker)

    def preview(self,image):
        return self.client.post(self.link,dict(action="preview_employee_signature",document=self.doc.pk,
                                               employee_signature=image))

    def test_preview_and_confirm(self):
        self.assertContains(self.client.get(self.link),"Upload signature")
        result=self.preview(self.image())
        self.assertEqual(result["Content-Type"],"image/png")
        self.assertIn("no-store",result["Cache-Control"])
        self.assertEqual(self.doc.encrypted,StaffDocument.objects.get().encrypted)
        self.assertEqual(self.client.post(self.link,dict(self.data,employee_signature=self.image())).status_code,302)
        self.doc.refresh_from_db()
        self.assertTrue(self.doc.signed)
        data=read(self.doc)
        self.assertEqual(data["signature_method"],"upload")
        self.assertNotIn("employee_ink",data["nda"])
        self.assertEqual(self.config.encrypted,LetterSettings.objects.get().encrypted)
        self.assertNotContains(self.client.get(self.link),"Upload signature")
        self.assertEqual(self.preview(self.image()).status_code,404)
        self.assertEqual(self.client.post(self.link,dict(self.data,employee_signature=self.image())).status_code,404)
        signed=self.client.get(self.link+"&download")
        self.assertIn("no-store",signed["Cache-Control"])
        with PdfDocument(signed.content) as pdf:
            self.assertEqual(len(pdf),3)
            page=pdf[2]
            text=page.get_textpage().get_text_bounded()
            for phrase in ("Company Signer","Sam Reyes","EMPLOYEE SIGNED","password confirmation"):
                self.assertIn(phrase,text)
            bitmap=page.render().to_pil().convert("RGB")
            left=bitmap.getpixel((100,634))
            right=bitmap.getpixel((365,634))
            self.assertGreater(left[1],left[2])
            self.assertGreater(right[2],right[1])
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.link+"&download").content,signed.content)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.link+"&preview").status_code,404)

    def test_image_cannot_replace_consent_name_password_or_valid_upload(self):
        for field,value,error in (("password","bad","Check your password"),("signature","Wrong","confirm consent"),
                                  ("accept","","confirm consent")):
            response=self.client.post(self.link,{**self.data,field:value,"employee_signature":self.image()})
            self.assertContains(response,error)
        self.assertContains(self.client.post(self.link,self.data),"Choose one signature image")
        self.assertContains(self.client.post(self.link,dict(self.data,employee_signature=self.image("white"))),
                            "No visible ink")
        self.assertContains(self.preview(SimpleUploadedFile("file.png",b"invalid")),"Could not read",status_code=400)
        self.assertEqual(self.preview(self.image(fmt="JPEG")).status_code,200)
        self.assertEqual(self.doc.encrypted,StaffDocument.objects.get().encrypted)
        typed=dict(self.data,signature_method="typed")
        self.assertEqual(self.client.post(self.link,typed).status_code,302)
        self.doc.refresh_from_db()
        self.assertEqual(read(self.doc)["signature_method"],"typed")

    def test_only_employee_with_a_pending_nda_can_use_upload(self):
        for user in (self.admin,self.other):
            self.client.force_login(user)
            self.assertEqual(self.preview(self.image()).status_code,404)
            self.assertEqual(self.client.post(self.link,dict(self.data,employee_signature=self.image())).status_code,404)
        self.client.force_login(self.worker)
        doc=nda.existing_pdf(self.worker,self.admin,nda.render_pdf(nda.template()),date(2023,1,1))
        self.assertNotContains(self.client.get(self.url+f"&doc={doc.pk}"),"Upload signature")
        self.assertEqual(self.client.post(self.url,dict(self.data,document=doc.pk,employee_signature=self.image())).status_code,404)
        self.doc.kind="Contract"
        self.doc.save(update_fields=["kind"])
        self.assertEqual(self.preview(self.image()).status_code,403)
        self.assertEqual(self.client.post(self.link,dict(self.data,employee_signature=self.image())).status_code,403)
        self.assertIsNone(StaffDocument.objects.get(pk=self.doc.pk).signed)
