"""Private, point-in-time salary increase notices. No payroll writes."""
import base64
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
from io import BytesIO
from xml.sax.saxutils import escape

from django import forms
from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponse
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

KIND = "Salary increase"


def long_date(day):
    return f"{day:%B} {day.day}, {day.year}"


def php(amount):
    return f"PHP {amount:,.2f}"


def compose(person, position, previous, new, effective, first_pay, note, config, issued):
    change = new - previous
    pct = (change * 100 / previous).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    percentage = f"{pct:,.2f}".rstrip("0").rstrip(".")+"%" if pct else "under 0.01%"
    intro = (f"We’re pleased to confirm your new monthly basic salary of {php(new)} "
             f"at {config.company}, effective {long_date(effective)}.")
    timing = (f"The first payday for this adjustment is {long_date(first_pay)}." if first_pay else "")
    closing = ("The figures above are before deductions. This letter confirms only the change "
               "to your basic salary. If you have questions about your pay, please contact me.")
    return dict(employee=person, position=position, issued=long_date(issued), effective=long_date(effective),
                previous=php(previous), new=php(new), change=php(change), percentage=percentage,
                intro=intro, timing=timing, note=note or "Thank you for your dedication and the contributions you make to our team. We appreciate your work and look forward to your continued growth with us.",
                closing=closing, company=config.company, location=config.location,
                signatory=config.signatory, designation=config.designation)


def render_pdf(d, *, preview=False, signature=None):
    buf=BytesIO()
    c=Canvas(buf,pagesize=(612,792))
    c.setTitle("Salary increase letter"+(" (preview)" if preview else ""))
    c.setAuthor(d["company"])
    purple,berry,ink,muted="#402054","#A61561","#2D293F","#665D74"

    def label(x,y,value,size=10,color=ink,bold=False,width=508,right=False):
        font="PCBold" if bold else "PCRegular"
        extent=pdfmetrics.stringWidth(value,font,1)
        c.setFont(font,min(size,width/max(extent,1)))
        c.setFillColor(HexColor(color))
        (c.drawRightString if right else c.drawString)(x,y,value)

    def rule(x,y,x2,y2,color="#DDD6E7",weight=.8):
        c.setStrokeColor(HexColor(color))
        c.setLineWidth(weight)
        c.line(x,y,x2,y2)

    def paragraph(text,y):
        style=ParagraphStyle("letter",fontName="PCRegular",fontSize=10.7,leading=16.2,
                             textColor=HexColor(ink))
        p=Paragraph(escape(text),style)
        y-=p.wrap(504,700)[1]
        p.drawOn(c,54,y)
        return y

    c.setFillColor(HexColor(purple))
    c.rect(0,785,612,7,stroke=0,fill=1)
    c.setFillColor(HexColor(berry))
    c.rect(452,785,160,7,stroke=0,fill=1)
    c.drawImage(str(settings.BASE_DIR/"static"/"invoice25.png"),50,702,140,49,
                preserveAspectRatio=True,mask="auto",anchor="w")
    label(558,731,"PRIVATE & CONFIDENTIAL",8.5,berry,True,210,True)
    label(558,712,d["issued"],10,muted,False,230,True)
    rule(54,685,558,685)
    label(54,640,"Salary increase letter",26,purple,True,385)
    if preview:
        c.setFillColor(HexColor("#FBEAF2"))
        c.roundRect(454,639,104,20,5,stroke=0,fill=1)
        label(468,645,"PREVIEW ONLY",8.5,berry,True,80)
    label(54,606,d["employee"],13,ink,True,503)
    label(54,588,d["position"],10,muted,False,504)
    label(54,550,"Dear "+d["employee"]+",",11,ink,True,504)
    y=paragraph(d["intro"],534)-20
    c.setFillColor(HexColor("#F6F2FA"))
    c.roundRect(54,y-101,504,101,9,stroke=0,fill=1)
    label(72,y-21,"NEW MONTHLY BASIC SALARY",8.2,purple,True)
    label(72,y-51,d["new"],22,purple,True,271)
    label(72,y-81,"Previously "+d["previous"]+" per month",9.3,muted,False,265)
    rule(355,y-16,355,y-85,"#DDCEE9")
    label(375,y-21,"MONTHLY INCREASE",8.2,berry,True)
    label(375,y-51,"+ "+d["change"],14.3,berry,True,166)
    label(375,y-81,d["percentage"]+" increase",10,berry,True,164)
    y-=122
    if d["timing"]:
        y=paragraph(d["timing"],y)-9
    y=paragraph(d["closing"],y)-12
    y=paragraph(d["note"],y)-24
    if y<185:
        raise ValueError("Please shorten the personal note so the letter fits on one page.")
    label(54,y,"Sincerely,",10.7)
    if signature:
        c.drawImage(ImageReader(BytesIO(signature)),54,y-55,152,49,mask="auto",
                    preserveAspectRatio=True,anchor="w")
    y-=68 if signature else 38
    label(54,y,d["signatory"],11.5,purple,True,350)
    label(54,y-16,d["designation"],9.6,muted,False,350)
    # A set of animation keyframes follows a rising path in the margin.
    for offset,color in [(0,"#E9E0F0"),(8,"#DFCDE8"),(16,"#C8AAD7")]:
        c.setStrokeColor(HexColor(color))
        c.setLineWidth(1)
        c.bezier(394,91+offset,465,91+offset,473,132+offset,558,132+offset)
    for x,y,color in [(394,107,purple),(474,127,berry),(558,148,purple)]:
        c.setFillColor(HexColor(color))
        c.circle(x,y,3,stroke=0,fill=1)
    rule(54,67,558,67)
    label(54,45,d["company"],9,purple,True,280)
    label(54,30,d["location"],8.5,muted,False,380)
    label(558,37,"01  /  01",8.5,muted,True,74,True)
    c.save()
    return buf.getvalue()


class EmployeeChoice(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return f"{obj.get_full_name() or obj.username} (@{obj.username})"


class IncreaseForm(forms.Form):
    employee = EmployeeChoice(queryset=User.objects.none(), empty_label="Select employee")
    previous = forms.DecimalField(label="Previous monthly salary (PHP)",max_digits=12,
                                  decimal_places=2,min_value=Decimal("0.01"))
    new = forms.DecimalField(label="New monthly salary (PHP)",max_digits=12,
                             decimal_places=2,min_value=Decimal("0.01"))
    effective = forms.DateField(label="Effective date",widget=forms.DateInput(attrs={"type":"date"}))
    first_pay = forms.DateField(label="First affected payday (optional)",required=False,
                                widget=forms.DateInput(attrs={"type":"date"}))
    note = forms.CharField(label="Personal note (optional)",max_length=240,required=False,
                           widget=forms.Textarea(attrs={"rows":3,"placeholder":"Recognize a specific contribution or explain the increase."}))
    use_signature = forms.BooleanField(required=False, label="Apply the saved signature to this letter")
    verified = forms.BooleanField(required=False, label="I confirm the employee, dates and approved salary increase.")

    def __init__(self,actor,config,data=None):
        super().__init__(data,prefix="increase",auto_id="raise_%s")
        self.fields["employee"].queryset=User.objects.filter(is_active=True,is_staff=False).order_by("first_name","last_name","username")
        if not owner(actor) or not config.encrypted:
            self.fields.pop("use_signature")

    def clean(self):
        data=super().clean()
        emp=data.get("employee")
        if emp and not emp.get_full_name().strip():
            self.add_error("employee","Add the employee’s full name to their profile first.")
        if data.get("new") and data.get("previous") and data["new"]<=data["previous"]:
            self.add_error("new","Enter a salary above the previous monthly amount.")
        if data.get("first_pay") and data.get("effective") and data["first_pay"]<data["effective"]:
            self.add_error("first_pay","Use a payday on or after the effective date.")
        return data


@transaction.atomic
def prepare(actor, form, config, *, preview):
    from .people25 import encode, name
    if not actor.is_staff:
        raise PermissionDenied
    values=form.cleaned_data
    if not preview and not values["verified"]:
        form.add_error("verified","Confirm the approved details before release.")
        return None
    person=User.objects.select_for_update().filter(pk=values["employee"].pk,is_active=True,is_staff=False).first()
    if person is None or person.get_full_name()!=values["employee"].get_full_name():
        form.add_error("employee","Employee details changed. Reload and check the recipient.")
        return None
    effective=values["effective"]
    key=sha256(f"salary-increase:{person.pk}:{effective.isoformat()}".encode()).hexdigest()
    if not preview and StaffDocument.objects.filter(generation_key=key).exists():
        form.add_error("effective","This employee already has a letter for this effective date.")
        return None
    profile=getattr(person,"profile",None)
    position=(profile.official_position or profile.title) if profile else ""
    d=compose(name(person),position,values["previous"],values["new"],effective,
              values.get("first_pay")," ".join(values["note"].split()),config,letters.today())
    signature=None
    if owner(actor) and values.get("use_signature") and config.encrypted:
        signature=cipher().decrypt(bytes(config.encrypted))
    raw=render_pdf(d,preview=preview,signature=signature)
    if preview:
        return HttpResponse(raw,content_type="application/pdf",headers={
            "Content-Disposition":'inline; filename="PilotCow-Salary-Increase-Preview.pdf"',
            "Cache-Control":"private, no-store"})
    body="\n\n".join(filter(None,[
        d["intro"],f'Previous monthly basic salary   {d["previous"]}\nMonthly increase   {d["change"]} ({d["percentage"]})',
        d["timing"],d["closing"],d["note"],d["signatory"]+"\n"+d["designation"]]))
    return StaffDocument.objects.create(employee=person,issuer=actor,kind=KIND,
        title="Salary increase letter · "+d["effective"],month=effective.strftime("%Y-%m"),
        generation_key=key,encrypted=encode(dict(employee=d["employee"],issued_by=name(actor),
            body=body,letter_pdf=base64.b64encode(raw).decode())))
