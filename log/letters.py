"""Generate private, immutable snapshots for employment and approved leave letters."""
import base64
import hashlib
import json
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import reportlab
from django import forms
from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from PIL import Image, ImageOps
from reportlab.lib.colors import HexColor, white
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph

from .finance import cipher
from .models import LetterSettings, Profile, StaffDocument, FileRequest

MANILA = ZoneInfo("Asia/Manila")
PURPOSES = {
    "general": "general employment verification",
    "travel": "travel purposes",
    "visa": "a visa application",
    "bank": "banking purposes",
    "loan": "a loan application",
    "housing": "a housing application",
    "school": "educational purposes",
}
LEAVE_KINDS = ("Vacation", "Sick leave", "Emergency", "Unpaid", "Other")
REQUEST_KINDS = ("Payslip", "Tax document", "Contract", "Other")
fonts = Path(reportlab.__file__).parent / "fonts"
pdfmetrics.registerFont(TTFont("PCRegular", str(fonts / "Vera.ttf")))
pdfmetrics.registerFont(TTFont("PCBold", str(fonts / "VeraBd.ttf")))
pdfmetrics.registerFontFamily("PCRegular",normal="PCRegular",bold="PCBold")


def today():
    return timezone.now().astimezone(MANILA).date()


def defaults():
    return LetterSettings.objects.filter(pk=1).first() or LetterSettings(pk=1)


def signature_png(upload):
    """Normalize a signature for white paper without preserving file metadata."""
    if upload.size > 8 * 1024**2:
        raise forms.ValidationError("This file exceeds 8 MB. Crop the signature and export it as PNG.")
    try:
        with Image.open(upload, formats=["PNG", "JPEG", "PSD", "WEBP"]) as source:
            if source.width * source.height > 16_000_000 or max(source.size) > 16384:
                raise Image.DecompressionBombError
            source.draft(None, (2400, 2400))
            source.thumbnail((3200, 3200))
            ImageOps.exif_transpose(source, in_place=True)
            im = source.convert("RGBA")
        # Measure the visible ink on white paper, ignoring transparent pixels.
        paper = Image.new("L", im.size, 255)
        paper.paste(im.convert("L"), mask=im.getchannel("A"))
        bounds = paper.point(lambda v: 255 if v < 235 else 0).getbbox()
        if not bounds:
            raise forms.ValidationError(
                "No visible ink on white paper. Export a PNG with dark ink on a transparent or white background.")
        im = im.crop(bounds)
        im.thumbnail((900, 400))
        im.info.clear()
        data = BytesIO()
        im.save(data, format="PNG")
    except Image.DecompressionBombError:
        raise forms.ValidationError("Image dimensions are too large. Crop to 16 megapixels or less, for example 4000 × 3000.")
    except (OSError, ValueError, SyntaxError, KeyError, IndexError, OverflowError, EOFError):
        raise forms.ValidationError("Could not read the signature. Export the visible layers as a PNG, then select it again.")
    return data.getvalue()


class SettingsForm(forms.ModelForm):
    signature = forms.FileField(required=False, widget=forms.FileInput(attrs={
        "accept": ".png,.jpg,.jpeg,.psd,.webp",
    }))
    remove = forms.BooleanField(required=False)

    class Meta:
        model = LetterSettings
        fields = ["company", "location", "signatory", "designation"]

    def clean_signature(self):
        upload = self.cleaned_data.get("signature")
        if not upload:
            return None
        return cipher().encrypt(signature_png(upload))

    def clean(self):
        data = super().clean()
        if data.get("signature") and data.get("remove"):
            raise forms.ValidationError("Uncheck Remove signature before uploading a replacement.")
        return data

    def saved_thumbnail(self):
        if not self.instance.encrypted:
            return ""
        with Image.open(BytesIO(cipher().decrypt(bytes(self.instance.encrypted)))) as image:
            image.thumbnail((240, 90))
            buf = BytesIO()
            image.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("ascii")

    def save(self):
        instance = super().save(commit=False)
        if self.cleaned_data["remove"]:
            instance.encrypted = b""
        elif self.cleaned_data["signature"]:
            instance.encrypted = self.cleaned_data["signature"]
        elif "signatory" in self.changed_data:
            instance.encrypted = b""
        instance.save()
        return instance


def render_pdf(config, title, parts, issued, sample=False):
    buf = BytesIO()
    paper = canvas.Canvas(buf, pagesize=(612,792))
    paper.setTitle(title)
    paper.setAuthor(config.company)
    purple = HexColor("#4c246d")
    paper.setFillColor(purple)
    paper.rect(0,772,612,20,stroke=0,fill=1)
    paper.rect(0,0,612,36,stroke=0,fill=1)
    paper.drawImage(str(settings.BASE_DIR/"static"/"invoice25.png"),240,660,132,46,
                    preserveAspectRatio=True,mask="auto")
    paper.setFont("PCBold",16)
    paper.drawCentredString(306,600,title.upper())
    if sample:
        paper.setFont("PCBold",10)
        paper.setFillColor(HexColor("#ac2365"))
        paper.drawCentredString(306,573,"SAMPLE ONLY")
    # Bold spans are produced here. User-supplied text is always escaped.
    for size in (12,11,10,9):
        style=ParagraphStyle("body",fontName="PCRegular",fontSize=size,leading=size*1.57,
                             textColor=HexColor("#231f2c"))
        paragraphs=[]
        y=535
        for part in parts:
            para=Paragraph("".join(("<b>"+escape(s)+"</b>") if bold else escape(s)
                                    for s,bold in part),style)
            y-=para.wrap(432,500)[1]
            paragraphs.append((para,y))
            y-=22
        if y>=200:
            break
    if y<200:
        raise ValueError("The letter is too long. Shorten the company, position or employee name.")
    for para,ypos in paragraphs:
        para.drawOn(paper,90,ypos)
    if config.encrypted:
        ink = cipher().decrypt(bytes(config.encrypted))
        paper.drawImage(ImageReader(BytesIO(ink)),337,171,164,58,preserveAspectRatio=True,mask="auto")
    for line,face,baseline in [(config.signatory,"PCBold",152),(config.designation,"PCRegular",133)]:
        paper.setFont(face,min(12,260/pdfmetrics.stringWidth(line,face,1)))
        paper.drawCentredString(419,baseline,line)
    paper.setFont("PCRegular",9)
    paper.setFillColor(white)
    paper.drawCentredString(306,14,"Issued "+issued.strftime("%B %d, %Y"))
    paper.save()
    return buf.getvalue()


def contents(person, profile, config, issued, purpose=None, leave=None):
    name=" ".join(filter(None,(profile.honorific,person.get_full_name().strip() or person.username)))
    if leave:
        period=leave.start.strftime("%B %d, %Y")
        if leave.half_day:
            period+=" (half day)"
        if leave.end!=leave.start:
            period+=" through "+leave.end.strftime("%B %d, %Y")
        return "Approved leave letter",[
            [("Dear ",False),(name,True),(",",False)],
            [("Your request for leave covering ",False),(period,True),(" has been approved.",False)],
            [("Please coordinate with your team to hand over any pending tasks before your leave. "
              "We wish you well and look forward to your return.",False)],
        ]
    return "Certificate of employment",[
        [("This is to certify that ",False),(name,True),(" has been employed by ",False),
         (config.company,True),(" since "+profile.employment_start.strftime("%d %B %Y")+
         " and currently holds the position of ",False),(profile.official_position,True),(".",False)],
        [("This certificate is issued at the employee’s request for "+PURPOSES[purpose]+" only.",False)],
        [("Issued on "+issued.strftime("%B %d, %Y")+" in "+config.location+".",False)],
    ]


def store(person,profile,issuer,day,purpose=None,leave=None):
    config=defaults()
    title,parts=contents(person,profile,config,day,purpose,leave)
    kind="Leave letter" if leave else "COE"
    body="\n\n".join("".join(s for s,_ in part) for part in parts)
    identity=[person.pk,kind,str(day),body,config.signatory,config.designation,
              hashlib.sha256(bytes(config.encrypted)).hexdigest(),leave.pk if leave else None]
    key=hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    prior=StaffDocument.objects.filter(generation_key=key,employee=person).first()
    if prior:
        return prior
    blob=render_pdf(config,title,parts,day)
    payload=dict(body=body,employee=person.get_full_name() or person.username,
                 issued_by=config.signatory,designation=config.designation,
                 letter_pdf=base64.b64encode(blob).decode())
    return StaffDocument.objects.create(employee=person,issuer=issuer,kind=kind,
        title=title+(" · "+PURPOSES[purpose] if purpose else " · "+leave.start.strftime("%b %d, %Y")),
        month=day.strftime("%Y-%m"),generation_key=key,
        encrypted=cipher().encrypt(json.dumps(payload).encode()))


def ready(employee,profile):
    return bool(employee.is_active and not employee.is_staff and employee.get_full_name().strip()
                and profile and profile.official_position.strip() and profile.verified_by_id
                and profile.employment_start and profile.employment_start<=today())


@transaction.atomic
def coe(r):
    pk=r.POST.get("employee") if r.user.is_staff else r.user.pk
    person=get_object_or_404(User.objects.select_for_update(),pk=pk,is_staff=False,is_active=True)
    profile=Profile.objects.filter(user=person).first()
    if not ready(person,profile):
        raise ValueError("Ask an admin to confirm your position and start date in Team directory.")
    purpose=r.POST.get("purpose","general")
    if purpose not in PURPOSES:
        raise ValueError("Choose a listed purpose.")
    return store(person,profile,r.user if r.user.is_staff else profile.verified_by,today(),purpose=purpose)


def approved_letter(item):
    if item.status!="Approved" or not item.reviewer_id or item.letter_id:
        raise PermissionDenied
    profile=Profile.objects.filter(user=item.employee).first() or Profile()
    item.letter=store(item.employee,profile,item.reviewer,today(),leave=item)
    item.save(update_fields=["letter"])


@transaction.atomic
def request_file(r):
    if r.user.is_staff:
        raise PermissionDenied
    from datetime import datetime
    kind=r.POST.get("kind")
    month=datetime.strptime(r.POST.get("month",""),"%Y-%m").strftime("%Y-%m")
    if kind not in REQUEST_KINDS:
        raise ValueError("Choose a supported document type.")
    User.objects.select_for_update().get(pk=r.user.pk)
    if kind=="Payslip":
        from .payslips import employee_documents
        if employee_documents(r.user).filter(kind=kind,month=month).exists():
            raise ValueError("This payslip is already available in the Payslips tab.")
    FileRequest.objects.get_or_create(employee=r.user,kind=kind,month=month,declined=False,document=None,
                                      defaults={"note":r.POST.get("note","").strip()[:300]})
