"""Itemized PHP payslips. Everything that can change is captured at issuance."""
import base64
import calendar
from datetime import date
from decimal import Decimal
from io import BytesIO
from zoneinfo import ZoneInfo

from django import forms
from django.conf import settings
from django.db.models import Exists, OuterRef, Q
from django.http import HttpResponse
from reportlab.lib.colors import HexColor
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen.canvas import Canvas

from . import letters
from .finance import cipher
from .models import LeaveRequest, Sheet, StaffDocument


def employee_documents(user):
    """Only the release linked to the employee's paid worksheet is current."""
    return released_documents().filter(employee=user)


def released_documents():
    paid = Sheet.objects.filter(owner_id=OuterRef("employee_id"), month=OuterRef("month"), status="Approved",
                                paid_at__isnull=False, payslip_id=OuterRef("pk"))
    return StaffDocument.objects.filter(replaced_by__isnull=True).filter(~Q(kind="Payslip") | Q(historical_paid_on__isnull=False) | Exists(paid))


def payment_date(sheet):
    if sheet.paid_at:
        return sheet.paid_at.astimezone(ZoneInfo("Asia/Manila")).date()
    return payday(sheet.month)


DEDUCTIONS = (
    ("income_tax", "Income Tax"),
    ("pag_ibig", "Pag-IBIG Fund"),
    ("sss", "Social Security System"),
    ("tax", "Tax"),
    ("others", "Others"),
)
EARNINGS = (("base", "Basic Salary"), ("allowance", "Misc. Allowance"), ("bonus", "Overtime Pay"),
            ("extra_pay", "Extra Pay"), ("incentive", "Bonuses"))
ADDITIONS = (EARNINGS[1], EARNINGS[3], EARNINGS[4])
EXTRAS = ADDITIONS + DEDUCTIONS
DETAIL_KEYS = [k for k,_ in EXTRAS] + ["department","payment_method","pay_days"]


def payday(month):
    start=date.fromisoformat(month+"-01")
    return date(start.year+int(start.month==12),start.month%12+1,8)


def adjusted(pay, details):
    basic=Decimal(pay["base"])+Decimal(pay["bonus"])
    additions=sum(Decimal(details.get(k) or "0") for k,_ in ADDITIONS)
    deductions=sum(Decimal(details.get(k) or "0") for k,_ in DEDUCTIONS)
    gross=basic+additions
    return dict(pay,subtotal=str(basic),gross=str(gross),additions=str(additions),
                deductions=str(deductions),total=str(gross-deductions))

METHODS = ("Bank transfer", "Wise", "GCash", "Cash", "Check", "Other")
CENT = Decimal("0.01")


def amount(value, label):
    try:
        field = forms.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal(0))
        return field.clean(value).quantize(CENT)
    except forms.ValidationError:
        raise ValueError(f"Enter a nonnegative PHP amount with up to two decimals for {label}.")


def snapshot(employee, profile, sheet, pay, data, *, historical_date=None):
    if sheet.paid_at:
        data=sheet.pay_details
    amounts = {name: amount(data.get(name) or "0", label) for name, label in EXTRAS}
    amounts["base"] = amount(pay.get("base"), "Basic Salary")
    amounts["bonus"] = amount(pay.get("bonus"), "Overtime Pay")
    if amounts["base"] + amounts["bonus"] != amount(pay.get("subtotal",pay["total"]), "Worksheet total"):
        raise ValueError("The payroll breakdown does not match the worksheet total. Review pay before issuing.")
    gross = sum(amounts[k] for k, _ in EARNINGS)
    deductions = sum(amounts[k] for k, _ in DEDUCTIONS)
    if deductions > gross:
        raise ValueError("Total deductions exceed earnings. Check the amounts before issuing.")
    if sheet.paid_at and gross - deductions != amount(pay["total"], "Paid amount"):
        raise ValueError("The payslip must match the recorded net payment.")
    start = date.fromisoformat(sheet.month + "-01")
    last = start.replace(day=calendar.monthrange(start.year, start.month)[1])
    if historical_date:
        worked = leave_days = "—"
    else:
        worked = sheet.entry_set.filter(minutes__gt=0).order_by().values("date").distinct().count()
        leave_days = sum(0.5 if half else (min(b,last)-max(a,start)).days+1 for a,b,half in
            LeaveRequest.objects.filter(employee=employee,status="Approved",start__lte=last,end__gte=start)
            .values_list("start","end","half_day"))
    method = data.get("payment_method","")
    if method and method not in METHODS:
        raise ValueError("Select a payment method.")
    days = data.get("pay_days","")
    if days and (not days.isascii() or not days.isdigit() or len(days)>2 or not 0<=int(days)<=last.day):
        raise ValueError("Check the number of paid days in this month.")
    config = letters.defaults()
    ink = (base64.b64encode(cipher().decrypt(bytes(config.encrypted))).decode("ascii")
           if config.encrypted else "")
    return dict(
        employee=employee.get_full_name().strip() or employee.username, employee_id=employee.employee_identity.code,
        position=profile.official_position or profile.title or "—",
        department=data.get("department","").strip()[:60] or "—",
        joined=profile.employment_start.strftime("%b %d, %Y") if profile.employment_start else "—",
        payday=(historical_date or payment_date(sheet)).strftime("%B %d, %Y"),period=sheet.period, issued=letters.today().strftime("%b %d, %Y"), month=sheet.month,
        hours=pay.get("hours") or "—", extra=pay.get("extra") or "", days=days or "—",
        worked=worked, leave_days=leave_days, method=method or "—",
        amounts={k: str(v) for k,v in amounts.items()}, gross=str(gross), deductions=str(deductions),
        net=str(gross-deductions), company=config.company, location=config.location,
        signatory=config.signatory, designation=config.designation, ink=ink,
    )


def cash(value):
    return f"{Decimal(value):,.2f}"


def summary(slip):
    lines = [("Payment date · "+slip["payday"]) if slip.get("payday") else "",slip["period"]+" · "+slip["employee"], slip["position"]+" · "+slip["hours"]+" billable"]
    for rows,label,key in ((EARNINGS,"Total earnings","gross"),(DEDUCTIONS,"Total deductions","deductions")):
        lines.extend(f"{title} · PHP {slip['amounts'][k]}" for k,title in rows)
        lines.append(f"{label} · PHP {slip[key]}")
    return "\n".join(lines + ["Net pay · PHP "+slip["net"]])


def render(s, *, preview=False, acknowledged=None):
    buf=BytesIO()
    c=Canvas(buf,pagesize=(612,792))
    c.setTitle("Payslip · "+s["period"]+(" · Preview" if preview else ""))
    c.setAuthor(s["company"])
    purple="#4c246d"
    plum="#342047"
    pink="#b71e62"
    gray="#685f78"
    muted="#f6f3fa"
    white="#ffffff"

    def box(x,y,w,h,color,r=0):
        c.setFillColor(HexColor(color))
        c.roundRect(x,y,w,h,r,stroke=0,fill=1)

    def text(x,y,value,size=10,bold=False,color=plum,width=250,align="left"):
        font="PCBold" if bold else "PCRegular"
        value=" ".join(str(value).split())
        size=min(size, width / max(pdfmetrics.stringWidth(value,font,1),1))
        c.setFillColor(HexColor(color))
        c.setFont(font,size)
        {"left":c.drawString,"right":c.drawRightString,"center":c.drawCentredString}[align](x,y,value)

    def rule(y,x=36,w=540):
        box(x,y,w,.7,"#e6e0ed")

    box(0,785,612,7,purple)
    box(466,785,146,7,pink)
    c.drawImage(str(settings.BASE_DIR/"static"/"invoice25.png"),36,707,130,46,
                preserveAspectRatio=True,mask="auto",anchor="w")
    text(36,688,s["company"],10,True,width=308)
    text(36,673,s["location"],9,color=gray,width=310)
    text(576,727,"PAYSLIP",25,True,purple,200,"right")
    text(576,704,s["period"],13,True,pink,200,"right")
    text(576,684,"Issued "+s["issued"],9,False,gray,215,"right")
    if s.get("revision"):
        text(576,669,"Reissued "+s["reissued"]+" · v"+str(s["revision"]),8,True,purple,208,"right")
    if s.get("historical"):
        text(305,714,"HISTORICAL PAYROLL",9,True,gray,155,"center")
    if preview:
        text(305,733,"PREVIEW ONLY",10,True,pink,125,"center")
    rule(653)
    text(36,631,"EMPLOYEE",8.5,True,gray)
    text(36,608,s["employee"],15,True,plum,396)
    text(576,631,"EMPLOYEE ID",8.5,True,gray,120,"right")
    text(576,608,s["employee_id"],12,True,purple,120,"right")
    for i,(label,key) in enumerate((("Designation","position"),("Department","department"),
                                    ("Date of joining","joined"),("Payment method","method"))):
        x=36+276*(i%2)
        y=583-20*(i//2)
        text(x,y,label,9,False,gray,91)
        text(x+99,y,s[key],9,True,plum,163)
    box(36,493,540,52,muted,7)
    for i,(label,key) in enumerate((("Pay days","days"),("Days worked","worked"),
                                     ("Leave days","leave_days"),("Billable hours","hours"))):
        x=36+135*i
        if i:box(x,502,.7,34,"#ddd3ea")
        text(x+14,526,label,8.5,False,gray)
        text(x+14,506,s[key],11,True,purple,109)
    for i,(label,rows,total,key) in enumerate((("Earnings",EARNINGS,"Total earnings","gross"),
                                             ("Deductions",DEDUCTIONS,"Total deductions","deductions"))):
        x=36+276*i
        box(x,445,264,30,purple)
        text(x+11,456,label,10,True,white,128)
        text(x+253,456,"Amount (PHP)",8.5,True,white,104,"right")
        for n,(k,title) in enumerate(rows):
            if k not in s["amounts"]:
                continue
            y=426-26*n
            text(x+11,y,title,9.4,False,plum,131)
            text(x+253,y,cash(s["amounts"][k]),9.4,False,plum,104,"right")
            rule(y-8,x,264)
        box(x,280,264,32,muted)
        text(x+11,292,total,9.5,True,purple,129)
        text(x+253,292,cash(s[key]),10,True,purple,106,"right")
    box(36,210,540,53,purple,8)
    text(52,232,"NET PAY",12,True,white,160)
    text(558,229,"PHP "+cash(s["net"]),18,True,white,318,"right")
    if s.get("payday"):
        text(46,163,"PAYMENT DATE",8.5,True,gray)
        text(46,145,s["payday"],12,True,purple)
    if s["ink"]:
        c.drawImage(ImageReader(BytesIO(base64.b64decode(s["ink"]))),375,128,158,63,
                    preserveAspectRatio=True,mask="auto")
    rule(123,343,222)
    text(454,107,s["signatory"],10.5,True,plum,222,"center")
    text(454,92,s["designation"],9,False,gray,222,"center")
    text(454,76,"CEO SIGNATURE",8,True,purple,222,"center")
    if acknowledged:
        text(45,126,acknowledged[0],10,True,plum,241)
        rule(123,45,235)
        text(45,107,"Employee acknowledgment",9,True,purple)
        text(45,92,acknowledged[1],8,False,gray)
    rule(51)
    text(36,32,"CONFIDENTIAL   /   Employee copy",8,True,gray)
    text(576,32,"All amounts in Philippine pesos",8,False,gray,252,"right")
    c.save()
    return buf.getvalue()


def response(slip, preview=False, acknowledged=None):
    mode="inline" if preview else "attachment"
    filename=f"PilotCow-Payslip-{slip['month']}-{slip['employee_id']}.pdf"
    return HttpResponse(render(slip,preview=preview,acknowledged=acknowledged),
        content_type="application/pdf",headers={"Cache-Control":"private, no-store",
        "Content-Disposition":f'{mode}; filename="{filename}"'})
