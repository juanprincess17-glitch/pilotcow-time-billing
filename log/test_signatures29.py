from io import BytesIO
from struct import pack

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from PIL import Image
from pypdfium2 import PdfDocument

from .models import LetterSettings, StaffDocument


class SignatureTests(TestCase):
    url = "/?page=Documents"
    template = url + "&nda_template=pilotcow"

    def setUp(self):
        self.owner = User.objects.create_user("admin", is_staff=True)
        self.employee = User.objects.create_user("worker", first_name="Sam", last_name="Reyes", password="example-29")
        self.client.force_login(self.owner)
        self.settings_data = dict(action="configure",company="Example",location="Manila",
                                  signatory="Test Signer",designation="Director")
        self.request = dict(action="request_nda",employee=self.employee.pk,effective="2025-01-01",
                            address="Example Road",verified="on",use_signature="yes")

    def png(self, blank=False):
        image = Image.new("RGBA",(2500,1800))
        if not blank:
            image.paste((0,0,100,255),(300,500,1800,600))
        buf = BytesIO()
        image.save(buf,"PNG",compress_level=0 if not blank else 6)
        return SimpleUploadedFile("sample.png",buf.getvalue())

    def test_upload_and_errors(self):
        # Uncompressed 8-bit RGB PSD with a flattened composite.
        header = pack(">4sH6xHIIHH",b"8BPS",1,3,500,1200,8,3)
        psd = SimpleUploadedFile("sample.psd",header+bytes(14)+bytes(3*500*1200))
        png = self.png()
        # Keep the >4 MP fixture under the upload byte limit.
        image = Image.open(png)
        buf = BytesIO()
        image.save(buf, "PNG")
        for file in [psd, SimpleUploadedFile("sample.png",buf.getvalue())]:
            result = self.client.post(self.url,dict(self.settings_data,signature=file),follow=True)
            self.assertContains(result,"Signature uploaded and saved")
            self.assertContains(result,'data-view26="templates" data-current')
            self.assertContains(result,'alt="Your saved signature"')
            self.assertContains(result,"Preview with signature")
            self.assertTrue(LetterSettings.objects.get().encrypted)
        previous = LetterSettings.objects.get().encrypted
        png.seek(0)
        for file,message in [(png,"exceeds 8 MB"),(self.png(True),"No visible ink"),
                             (SimpleUploadedFile("broken.psd",b"8BPS"),"Could not read")]:
            result = self.client.post(self.url,dict(self.settings_data,signature=file))
            self.assertContains(result,message)
            self.assertEqual(previous,LetterSettings.objects.get().encrypted)

    def check_signature(self, response):
        self.assertEqual(response["Content-Type"],"application/pdf")
        with PdfDocument(response.content) as pdf:
            page = pdf[2]
            self.assertIn("Test Signer",page.get_textpage().get_text_bounded())
            area = page.render().to_pil().crop((48,617,270,651)).convert("L")
            self.assertLess(area.getextrema()[0],100)

    def test_signature_is_explicit_private_and_preserved(self):
        self.assertContains(self.client.post(self.url,self.request),"Save a signature")
        buf = BytesIO()
        Image.new("RGB",(200,40),"navy").save(buf,"PNG")
        self.client.post(self.url,dict(self.settings_data,signature=SimpleUploadedFile("sample.png",buf.getvalue())))
        self.check_signature(self.client.get(self.template+"&with_signature=1"))
        with PdfDocument(self.client.get(self.template+"&download").content) as pdf:
            self.assertIn("Authorized signature",pdf[2].get_textpage().get_text_bounded())
        self.check_signature(self.client.post(self.url,dict(self.request,action="preview_nda")))
        self.assertFalse(StaffDocument.objects.exists())
        self.client.force_login(User.objects.create_user("other",is_staff=True))
        self.assertEqual(self.client.get(self.template+"&with_signature=1").status_code,403)
        self.assertEqual(self.client.post(self.url,self.request).status_code,403)
        self.assertNotContains(self.client.get(self.url),'alt="Your saved signature"')
        self.client.force_login(self.owner)
        link = self.client.post(self.url,self.request).url
        self.client.post(self.url,dict(self.settings_data,remove="on"))
        self.assertFalse(LetterSettings.objects.get().encrypted)
        self.client.force_login(self.employee)
        self.check_signature(self.client.get(link+"&preview"))
        doc = StaffDocument.objects.get()
        self.assertEqual(self.client.post(link,dict(action="sign",document=doc.pk,accept="yes",
            signature="Sam Reyes",password="example-29")).status_code,302)
        self.check_signature(self.client.get(link+"&download"))
