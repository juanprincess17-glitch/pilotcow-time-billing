"""NDA requests, immutable PDF copies and privately filed original agreements."""
import base64
import json
from datetime import date, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from reportlab.lib.colors import HexColor
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Paragraph

from . import letters
from .business import owner
from .finance import cipher
from .models import StaffDocument

TERMS = json.loads(Path(__file__).with_name("nda_terms.json").read_text())
DUTIES = """The Receiving Party agrees to:
a. Use the Confidential Information solely for the Purpose stated in this Agreement.
b. Safeguard and protect the confidentiality of the Confidential Information using at least the same degree of care as it uses to protect its own confidential information of a similar nature.
c. Not disclose, reproduce, distribute, or use the Confidential Information for any purpose other than the Purpose without the prior written consent of the Disclosing Party."""
SAMPLE = [
    ("Purpose of the Agreement", "The First Party and Second Party hereby agree to enter into the agreement to protect the confidential and proprietary information of Second Party, which includes, but is not limited to, information, software codes, trade secrets, and any other confidential information that is not generally known to the public."),
    ("Confidential Information", DUTIES),
    ("Obligations", DUTIES),
    ("Exclusions", """The obligations set forth in Section 3 shall not apply to information that:
a. Is or becomes publicly available through no fault of the Receiving Party.
b. Is already in the possession of the Receiving Party without an obligation of confidentiality.
c. Is independently developed by the Receiving Party without reference to the Confidential Information."""),
    ("Duration", "The obligations of confidentiality shall persist until the completion of the project for which the Confidential Information is disclosed, regardless of the number of years, from the date of disclosure of each item of Confidential Information. Upon the completion of the project, both parties shall be released from their confidentiality obligations under this Agreement."),
    ("Return or Destruction of Information", "Upon the written request of the Disclosing Party or the termination of discussions related to the Purpose, the Receiving Party shall promptly return or, at the Disclosing Party's option, destroy all copies of the Confidential Information."),
    ("Governing Law", "This Agreement shall be governed by and construed in accordance with the laws of Gujarat High Court, India"),
    ("Miscellaneous", """a. This Agreement constitutes the entire understanding between the parties and supersedes all prior agreements, whether oral or written, relating to the Confidential Information.
b. Any amendments or modifications to this Agreement must be in writing and signed by both parties.
c. The failure of either party to enforce any provision of this Agreement shall not be construed as a waiver of such provision or the right to enforce it."""),
]


def agreement(person, address, effective, config):
    intro = (f'This Non-Disclosure Agreement (the "Agreement") is entered into between {config.company} '
             f'("Pilot Cow"), having its principal place of business at {config.location}, '
             f'and {person} ("Contractor"), having an address at {address}, on the Effective Date ({effective}).')
    return dict(employee=person, address=address, company=config.company, intro=intro, terms=TERMS, effective=effective,
                closing="IN WITNESS WHEREOF, the parties hereto have executed this Agreement as of the Effective Date.")


def template(sample=False, *, config=None):
    if not sample:
        return agreement("[Contractor name]", "[Contractor address]", "[Effective date]", config or letters.defaults())
    return dict(employee="[Second Party]", effective="[Effective date]", sample=True, terms=SAMPLE,
                intro='This Non-Disclosure Agreement (the "Agreement") is entered into as of [Effective date], by and between [First Party, address and email] and [Second Party, address and email].',
                closing="IN WITNESS WHEREOF, the parties hereto have executed this Non-Disclosure Agreement as of the date mentioned while sign.")


def add_company_signature(data, actor, config):
    """Freeze the owner's chosen signature with the agreement before countersigning."""
    if not owner(actor):
        raise PermissionDenied
    if not config.encrypted:
        raise ValueError("Save a signature in Templates & signatures before using it on an NDA.")
    data["company_signer"] = {
        "name": config.signatory, "position": config.designation,
        "date": letters.today().strftime("%d %B %Y"),
        "ink": base64.b64encode(cipher().decrypt(bytes(config.encrypted))).decode("ascii"),
    }


def render_pdf(data, *, preview=False, signature="", stamp="", employee_ink=None):
    buf = BytesIO()
    c = Canvas(buf, pagesize=(612,792))
    c.setTitle("Non-Disclosure Agreement")
    sample = data.get("sample")
    purple, ink, muted, pink = "#472057", "#28223B", "#615973", "#B41461"
    pages = [(0,2),(2,5),(5,8)] if sample else [(0,3),(3,6),(6,10)]
    flag = ("PROJECT SAMPLE   /   REFERENCE ONLY" if sample else "PREVIEW ONLY" if preview
            else "EMPLOYEE SIGNED" if signature else "AWAITING SIGNATURE")

    def label(x,y,value,size=10,color=ink,bold=False,width=508,right=False):
        face = "PCBold" if bold else "PCRegular"
        c.setFont(face,min(size,width/max(1,pdfmetrics.stringWidth(value,face,1))))
        c.setFillColor(HexColor(color))
        (c.drawRightString if right else c.drawString)(x,y,value)

    def rule(y):
        c.setStrokeColor(HexColor("#DFD9E7"))
        c.line(48,y,564,y)

    for n,(first,end) in enumerate(pages,1):
        c.setFillColor(HexColor(purple))
        c.rect(0,785,612,7,stroke=0,fill=1)
        c.setFillColor(HexColor(pink))
        c.rect(463,785,149,7,stroke=0,fill=1)
        c.drawImage(str(settings.BASE_DIR/"static"/"invoice25.png"),48,714,107,40,
                    preserveAspectRatio=True,mask="auto",anchor="w")
        label(564,736,flag,9,pink,True,315,True)
        label(564,720,data["effective"],9,muted,False,315,True)
        rule(701)
        label(48,669,"Non-Disclosure Agreement",21,purple,True)
        label(564,670,f"{n:02}  /  03",10,muted,True,90,True)
        sections = list(enumerate(data["terms"][first:end],first+1))
        if n==1:
            sections.insert(0,(0,("",data["intro"])))
        if n==3:
            sections.append((0,("",data["closing"])))
        for size in [10.3,10,9.6,9.2,8.8,8.5]:
            style = ParagraphStyle("text",fontName="PCRegular",fontSize=size,
                                   leading=size*1.43,textColor=HexColor(ink))
            y=650
            parts=[]
            for index,(title,body) in sections:
                if index:
                    y-=18
                    parts.append((y,index,title))
                    y-=9
                for paragraph in body.splitlines():
                    para=Paragraph(escape(paragraph),style)
                    y-=para.wrap(482,640)[1]
                    parts.append((y,0,para))
                    y-=6
                y-=4
            if y >= (212 if n==3 else 56):
                break
        else:
            raise ValueError("Please shorten the name or address so the agreement fits.")
        for y,index,item in parts:
            if index:
                label(48,y,f"{index:02}",10,pink,True)
                label(82,y,item,12,purple,True)
            else:
                item.drawOn(c,82,y)
        if n==3:
            rule(205)
            # Older pending requests predate the company snapshot. Keep their original party.
            company = data.get("company", "Pilot Cow Studio Inc.")
            label(48,181,"FIRST PARTY" if sample else company.upper(),9,muted,True,237)
            label(315,181,"SECOND PARTY" if sample else "CONTRACTOR",9,muted,True)
            signer = data.get("company_signer")
            if signer:
                ink_image = ImageReader(BytesIO(base64.b64decode(signer["ink"])))
                c.drawImage(ink_image,48,141,222,34,mask="auto",preserveAspectRatio=True,anchor="w")
                label(48,120,signer["name"],10,purple,True,237)
                label(48,105,signer["position"],9,muted,False,237)
                label(48,90,("Preview only" if preview else "Signed") + " · " + signer["date"],9,muted)
            else:
                label(48,151,"Authorized signature",10,muted)
                label(48,117,"Date  ______________________",9,muted)
            if employee_ink:
                c.drawImage(ImageReader(BytesIO(employee_ink)),315,141,222,34,
                            mask="auto",preserveAspectRatio=True,anchor="w")
                label(315,120,signature or data["employee"],10,purple,True,245)
            else:
                label(315,151,signature or data["employee"],12,purple,True,245)
            c.line(48,138,285,138)
            c.line(315,138,564,138)
            if preview and employee_ink:
                label(315,105,"Preview only · Awaiting your confirmation",9,muted,False,248)
            elif signature:
                when=datetime.fromisoformat(stamp).astimezone(letters.MANILA)
                y = 105 if employee_ink else 117
                label(315,y,"Signed electronically with password confirmation",8,muted,False,248)
                label(315,y-15,when.strftime("%d %B %Y, %I:%M %p Philippine time"),9,muted,False,248)
            else:
                label(315,117,"Signature and date",9,muted)
        rule(52)
        label(48,31,"CONFIDENTIAL",8,purple,True)
        label(564,31,data["employee"],9,muted,False,355,True)
        c.showPage()
    c.save()
    return buf.getvalue()


def response(raw, filename, inline=False):
    disposition="inline" if inline else "attachment"
    return HttpResponse(raw,content_type="application/pdf",headers={
        "Content-Disposition":f'{disposition}; filename="{filename}.pdf"',
        "Cache-Control":"private, no-store","X-Content-Type-Options":"nosniff"})


def existing_pdf(employee, actor, raw, recorded):
    from .people25 import encode, name
    if not actor.is_staff or employee.is_staff:
        raise PermissionDenied
    if not raw.startswith(b"%PDF-") or len(raw)>8*1024**2:
        raise ValueError("Choose the original PDF, up to 8 MB.")
    if recorded>letters.today():
        raise ValueError("The record date cannot be in the future.")
    key=sha256(b"nda-original:"+raw).hexdigest()
    if StaffDocument.objects.filter(generation_key=key).exists():
        raise ValueError("This PDF has already been filed. Check the existing record.")
    return StaffDocument.objects.create(employee=employee,issuer=actor,title="Non-disclosure agreement",
        generation_key=key,kind="NDA",month=recorded.strftime("%Y-%m"),
        encrypted=encode(dict(employee=name(employee),issued_by=name(actor),
          body="Original agreement on file. Record date "+recorded.strftime("%B %d, %Y")+".",
          nda_pdf=base64.b64encode(raw).decode(), digest=sha256(raw).hexdigest())))


@transaction.atomic
def prepare(r):
    from .people25 import name
    if not r.user.is_staff:
        raise PermissionDenied
    p=r.POST
    employee=get_object_or_404(User.objects.select_for_update(),pk=int(p["employee"]),is_staff=False,is_active=True)
    person=name(employee)
    effective=date.fromisoformat(p["effective"])
    if p["action"]=="file_nda":
        if not p.get("verified") or not r.FILES.get("original"):
            raise ValueError("Check the employee and confirm the original PDF.")
        return existing_pdf(employee,r.user,r.FILES["original"].read(),effective)
    address=" ".join(p.get("address","").split())
    if not employee.get_full_name().strip() or not address or len(address)>240:
        raise ValueError("Confirm the employee’s full name and enter an address of up to 240 characters.")
    config=letters.defaults()
    details=agreement(person,address,effective.strftime("%B %d, %Y"),config)
    if p.get("use_signature"):
        add_company_signature(details, r.user, config)
    if p["action"]=="preview_nda":
        return response(render_pdf(details,preview=True),"PilotCow-NDA-preview",True)
    if not p.get("verified"):
        raise ValueError("Review the terms and confirm the employee before requesting a signature.")
    if StaffDocument.objects.filter(employee=employee,kind="NDA",requested=True,signed=None,replaced_by__isnull=True).exists():
        raise ValueError("A signature request is already pending for this employee.")
    return create_request(employee, r.user, effective.strftime("%Y-%m"), details)


def create_request(employee, actor, month, details):
    from .people25 import encode, name
    raw=render_pdf(details)
    body=[details["intro"]]+[f"{i}. {title}\n{content}" for i,(title,content) in enumerate(details["terms"],1)]+[details["closing"]]
    return StaffDocument.objects.create(employee=employee,issuer=actor,kind="NDA",
        title="Non-disclosure agreement",month=month,requested=True,
        encrypted=encode(dict(employee=details["employee"],issued_by=name(actor),body="\n\n".join(body),
            nda=details,nda_pdf=base64.b64encode(raw).decode())) )
