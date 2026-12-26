import base64
import json
import re
from datetime import datetime,date
from hashlib import sha256
from zoneinfo import ZoneInfo
from django.db import transaction
from django.core.exceptions import PermissionDenied
from django.contrib.auth.models import User
from django.contrib import messages
from django.utils import timezone
from django.http import HttpResponse
from django.shortcuts import get_object_or_404 as get, render, redirect
from . import finance, pdf, letters, payslips
from .business import owner
from .models import FileRequest
from .models import StaffTemplate,StaffDocument,LeaveRequest,Profile,Sheet

KINDS=("Contract","COE","Payslip","Tax document","Other")
MANILA=ZoneInfo("Asia/Manila")


def encode(payload):
    return finance.cipher().encrypt(json.dumps(payload).encode())


def read(doc):
    return json.loads(finance.cipher().decrypt(bytes(doc.encrypted)))


def name(user):
    return user.get_full_name().strip() or user.username


def check(ok,message):
    if not ok:
        raise ValueError(message)


@transaction.atomic
def issue(r, preview=False):
    p=r.POST
    employee=get(User,pk=int(p["employee"]),is_active=True,is_staff=False)
    month=datetime.strptime(p["month"],"%Y-%m").strftime("%Y-%m")
    template=get(StaffTemplate,pk=int(p["template"])) if p.get("template") else None
    kind=template.kind if template else p.get("kind")
    title=p.get("title","").strip() or (template.title if template else kind)
    check(kind in KINDS and 0<len(title)<=140,"Select a file type and a short title.")
    body=p.get("body","").strip() or (template.body if template else "")
    if preview and kind!="Payslip":
        raise PermissionDenied
    incoming=None
    if p.get("file_request"):
        incoming=get(FileRequest.objects.select_for_update(),pk=int(p["file_request"]),employee=employee,
                     kind=kind,month=month,document=None,declined=False)
    profile=Profile.objects.filter(user=employee).first() or Profile()
    sheet=Sheet.objects.filter(owner=employee,month=month,status="Approved").first()
    pay=finance.payroll(sheet) if sheet else {}
    if kind=="Payslip" or re.search(r"{(pay|hours|overtime|base)}",body):
        check(sheet and (sheet.paid_at or pay.get("ready")) and "total" in pay,
              "Select a month with an approved worksheet and configured pay.")
    if kind=="Payslip":
        slip=payslips.snapshot(employee,profile,sheet,pay,p)
        if preview:
            return payslips.response(slip,preview=True)
        if not p.get("title","").strip() and not template:
            title="Payslip · "+sheet.period
    tokens=dict(employee=name(employee),email=employee.email,role=profile.official_position or profile.title,month=month,
        start_date=profile.employment_start.strftime("%d %B %Y") if profile.employment_start else "",
        date=str(timezone.now().astimezone(MANILA).date()),pay=pay.get("total",""),
        base=pay.get("base",""),hours=pay.get("hours",""),overtime=pay.get("bonus",""))
    body=re.sub(r"{(\w+)}",lambda m:str(tokens.get(m[1],m[0])),body)
    payload=dict(body=body,employee=name(employee),issued_by=name(r.user))
    if kind=="Payslip":
        payload["payslip"]=slip
        payload["body"]=payslips.summary(slip)
        if body:
            payload["body"]+="\n\n"+body
    upload=r.FILES.get("pdf")
    if upload:
        check(upload.size<=8*1024**2,"PDFs must be 8 MB or smaller.")
        raw=upload.read()
        check(raw.startswith(b"%PDF-"),"Attach a PDF.")
        payload.update(file=base64.b64encode(raw).decode(),digest=sha256(raw).hexdigest())
    check((body or upload or kind=="Payslip") and len(body)<=50000,"Provide a template, document text or PDF.")
    doc=StaffDocument.objects.create(employee=employee,issuer=r.user,title=title,kind=kind,month=month,
        requested=kind=="Contract" or "request" in p, encrypted=encode(payload))
    if incoming:
        incoming.document=doc
        incoming.save(update_fields=["document"])
    return doc


@transaction.atomic
def sign(r):
    doc=get(StaffDocument.objects.select_for_update(),pk=int(r.POST["document"]),employee=r.user,
            requested=True,signed=None)
    signature=r.POST.get("signature","").strip()
    check(signature==name(r.user) and r.POST.get("accept")=="yes","Type your full displayed name and confirm consent.")
    from django.core.cache import cache
    key=f"sign25-{r.user.pk}"
    cache.add(key,0,60)
    check(cache.incr(key)<=8,"Wait one minute before trying to sign again.")
    check(r.user.check_password(r.POST.get("password","")),"Check your password.")
    payload=read(doc)
    doc.signed=timezone.now()
    payload.update(signature=signature,user_id=r.user.pk,stamp=doc.signed.isoformat(),
                   original=sha256(bytes(doc.encrypted)).hexdigest())
    doc.encrypted=encode(payload)
    doc.save(update_fields=["signed","encrypted"])


def download(doc,payload,original):
    if payload.get("letter_pdf"):
        filename="COE" if doc.kind=="COE" else "Approved-leave"
        return HttpResponse(base64.b64decode(payload["letter_pdf"]),content_type="application/pdf",
            headers={"Content-Disposition":f'attachment; filename="PilotCow-{filename}-{doc.pk}.pdf"',
                     "Cache-Control":"private, no-store"})
    if original and "file" in payload:
        return HttpResponse(base64.b64decode(payload["file"]),content_type="application/pdf",
                            headers={"Content-Disposition":f'attachment; filename="original-{doc.pk}.pdf"'})
    if payload.get("payslip"):
        ack=(payload["signature"],payload["stamp"]) if doc.signed else None
        return payslips.response(payload["payslip"],acknowledged=ack)
    story=[pdf.p("PilotCow",18,pdf.green),pdf.p(doc.title,16),
           pdf.p(f"{payload['employee']} · {doc.month} · Document {doc.pk}"),
           pdf.p(f"Issued by {payload['issued_by']} on {doc.created:%Y-%m-%d}"),pdf.Spacer(1,16)]
    story.extend(pdf.p(t,11,"#232133") for t in payload["body"].splitlines())
    if "digest" in payload:
        story.append(pdf.p("Attached original PDF · SHA-256 "+payload["digest"]))
    if doc.signed:
        story.extend([pdf.Spacer(1,20),pdf.p("Electronic signature",13),
                      pdf.p(f"I agree to this document and any attached PDF.\n{payload['signature']} · account {payload['user_id']} · {payload['stamp']}\nPassword confirmed")])
    return pdf.build(f"PilotCow-{doc.pk}",story)


@transaction.atomic
def leave(r,staff):
    p=r.POST
    if staff:
        item=get(LeaveRequest.objects.select_for_update(),pk=int(p["item"]),status="Pending")
        check(p["decision"] in ("Approved","Rejected"),"Choose a decision.")
        item.status=p["decision"]
        item.reviewer=r.user
        item.response=p.get("response","")[:500]
        item.decided=timezone.now()
        item.save()
        if item.status=="Approved":
            letters.approved_letter(item)
    else:
        start,end=date.fromisoformat(p["start"]),date.fromisoformat(p["end"])
        check(p["kind"] in letters.LEAVE_KINDS,"Choose a valid leave type.")
        check(start<=end,"End date must be on or after the start date.")
        User.objects.select_for_update().get(pk=r.user.pk)
        check(not LeaveRequest.objects.filter(employee=r.user,start__lte=end,end__gte=start)
            .exclude(status="Rejected").exists(),"These dates overlap another request.")
        LeaveRequest.objects.create(employee=r.user,start=start,end=end,kind=p["kind"][:40],reason=p.get("reason","")[:800])


def screen(r,page,nav,admin_groups):
    u=r.user
    staff=u.is_staff
    if "pay_data" in r.GET:
        if not staff or page!="Documents":
            raise PermissionDenied
        from django.http import JsonResponse
        employee=get(User,pk=r.GET["employee"] if re.fullmatch(r"[0-9]{1,18}",r.GET.get("employee","")) else 0,is_staff=False,is_active=True)
        payroll_sheet=Sheet.objects.filter(owner=employee,status="Approved",month=r.GET.get("month")).first()
        figures=finance.payroll(payroll_sheet) if payroll_sheet else {}
        if not payroll_sheet or not (payroll_sheet.paid_at or figures.get("ready")):
            return JsonResponse({"error":"Select a month with approved, configured payroll."})
        return JsonResponse({k:figures.get(k) for k in ("base","bonus","hours")})
    pay_fields=payslips.EXTRAS
    methods=payslips.METHODS
    can_configure=False
    profile=Profile.objects.filter(user=u).first()
    month=timezone.now().astimezone(MANILA).strftime("%Y-%m")
    page_title="Employee documents" if page=="Documents" else "Leave requests"
    people=User.objects.filter(is_staff=False,is_active=True).order_by("first_name","username")
    kinds=KINDS
    viewer=name(u)
    query={} if staff else dict(employee=u)
    docs=StaffDocument.objects.filter(**query).select_related("employee").order_by("-created")
    requests=LeaveRequest.objects.filter(**query).select_related("employee").order_by("-id")
    templates=StaffTemplate.objects.all() if staff else []
    purposes=letters.PURPOSES
    coe_ready=letters.ready(u,profile)
    request_kinds=letters.REQUEST_KINDS
    if page=="Documents":
        file_requests=FileRequest.objects.filter(**query,document=None).select_related("employee").order_by("-created")
        if staff:
            file_requests=file_requests.filter(declined=False)
            people=people.select_related("profile")
            ready_people=[person for person in people if letters.ready(person,getattr(person,"profile",None))]
            missing=[person for person in people if person not in ready_people]
            can_configure=owner(u)
            if can_configure:
                config=letters.defaults()
                settings_form=letters.SettingsForm(instance=config)
            if r.GET.get("prepare","").isdigit():
                incoming=get(file_requests,pk=r.GET["prepare"])
                templates=templates.filter(kind=incoming.kind)
                suggested=templates.first() if templates.count()==1 else None
                suggested_body=suggested.body if suggested else ""
            else:
                templates=templates.order_by("title")
        else:
            file_requests=file_requests.filter(declined=False)
    if r.method=="POST":
        p=r.POST
        action=p.get("action")
        try:
            target="/?page="+page
            if page=="Leave":
                if staff and action=="past_letter":
                    with transaction.atomic():
                        previous=get(LeaveRequest.objects.select_for_update(),pk=int(p["item"]),status="Approved",letter=None)
                        letters.approved_letter(previous)
                else:
                    leave(r,staff)
            elif action=="coe":
                generated=letters.coe(r)
                return download(generated,read(generated),False)
            elif action=="request_file":
                letters.request_file(r)
            elif action=="decline" and staff:
                with transaction.atomic():
                    pending=get(FileRequest.objects.select_for_update(),pk=int(p["file_request"]),document=None,declined=False)
                    pending.declined=True
                    pending.save(update_fields=["declined"])
            elif action=="configure" and can_configure:
                settings_form=letters.SettingsForm(r.POST,r.FILES,instance=config)
                if not settings_form.is_valid():
                    raise ValueError("Check your letter settings below.")
                settings_form.save()
            elif action=="sign":
                sign(r)
                target+="&doc="+str(int(p["document"]))
            elif action=="template" and staff:
                check(p["kind"] in KINDS and 0<len(p["title"].strip())<=140 and 0<len(p["body"].strip())<=50000,"Check template fields.")
                StaffTemplate.objects.create(title=p["title"].strip(),kind=p["kind"],body=p["body"])
            elif action=="preview_pay" and staff:
                return issue(r,preview=True)
            elif action=="issue" and staff:
                target+="&doc="+str(issue(r).pk)
            else:
                raise PermissionDenied
            messages.success(r,"Saved successfully.")
            return redirect(target)
        except (ValueError,KeyError) as exc:
            error=str(exc) if isinstance(exc,ValueError) else "Check the form fields."
    if r.GET.get("doc","").isdigit() and page=="Documents":
        doc=get(docs,pk=r.GET["doc"])
        payload=read(doc)
        if "download" in r.GET:
            return download(doc,payload,"original" in r.GET)
    return render(r,"people25.html",locals())
