import base64
import json
import re
from datetime import datetime,date
from hashlib import sha256
from zoneinfo import ZoneInfo
from django.db import transaction
from django.views.decorators.cache import never_cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.contrib.auth.models import User
from django.contrib import messages
from django.utils import timezone
from django.http import HttpResponse
from django.shortcuts import get_object_or_404 as get, render, redirect
from . import finance, pdf, letters, payslips, nda, salary_letters
from .business import owner
from .models import Event, FileRequest, StaffTemplate, StaffDocument, LeaveRequest, Profile, Sheet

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
def issue(r, preview=False, save_only=False):
    if not r.user.is_staff:
        raise PermissionDenied
    p=r.POST
    employee=get(User,pk=int(p["employee"]),is_active=True,is_staff=False)
    month=datetime.strptime(p["month"],"%Y-%m").strftime("%Y-%m")
    template=get(StaffTemplate,pk=int(p["template"])) if p.get("template") else None
    kind=template.kind if template else p.get("kind")
    title=p.get("title","").strip() or (template.title if template else kind)
    check(kind in KINDS and 0<len(title)<=140,"Select a file type and a short title.")
    body=p.get("body","").strip() or (template.body if template else "")
    if (preview or save_only) and kind!="Payslip":
        raise PermissionDenied
    incoming=None
    if p.get("file_request"):
        incoming=get(FileRequest.objects.select_for_update(),pk=int(p["file_request"]),employee=employee,
                     kind=kind,month=month,document=None,declined=False)
    profile=Profile.objects.filter(user=employee).first() or Profile()
    sheet=Sheet.objects.select_for_update().filter(owner=employee,month=month,status="Approved").first()
    pay=finance.payroll(sheet) if sheet else {}
    if kind=="Payslip" or re.search(r"{(pay|hours|overtime|base)}",body):
        check(sheet and (sheet.paid_at or pay.get("ready")) and "total" in pay,
              "Select a month with an approved worksheet and configured pay.")
    if kind=="Payslip":
        if not preview and not save_only:
            check(sheet.paid_at, "Mark the worksheet paid before releasing a payslip.")
            if "payment_stamp" in p:
                check(p["payment_stamp"]==sheet.paid_at.isoformat(), "Payment changed. Review the current payroll before releasing.")
            check(not sheet.payslip_id, "A payslip has already been released for this month.")
        details={key:p.get(key,sheet.pay_details.get(key,"")) for key in payslips.DETAIL_KEYS}
        slip=payslips.snapshot(employee,profile,sheet,pay,details)
        pay=dict(pay,total=slip["net"])
        if preview:
            return payslips.response(slip,preview=True)
        if not sheet.paid_at:
            sheet.pay_details={k:slip["amounts"][k] for k,_ in payslips.EXTRAS}
            sheet.pay_details.update({k:details[k].strip() for k in ("payment_method","pay_days","department")})
            sheet.save(update_fields=["pay_details"])
        if save_only:
            check(not sheet.paid_at,"Pay is already finalized.")
            return sheet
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
    if kind=="Payslip":
        sheet.payslip=doc
        sheet.save(update_fields=["payslip"])
        Event.objects.create(actor=r.user, sheet=sheet, detail=f"Released payslip #{doc.pk} for {month}")
        if not incoming:
            incoming=FileRequest.objects.select_for_update().filter(employee=employee, kind=kind,
                month=month, document=None, declined=False).first()
    if incoming:
        incoming.document=doc
        incoming.save(update_fields=["document"])
    return doc


def pending_document(r, *, lock=False):
    docs = payslips.employee_documents(r.user)
    if lock:
        docs = docs.select_for_update()
    if r.GET.get("doc") and r.GET["doc"] != r.POST.get("document"):
        raise PermissionDenied
    return get(docs,pk=int(r.POST["document"]),requested=True,signed=None)


def signature_image(r, doc, payload):
    if doc.kind != "NDA" or "nda" not in payload or r.user.is_staff:
        raise PermissionDenied
    check(payload["employee"]==name(r.user), "Your name has changed. Contact an admin to review the request.")
    uploads = r.FILES.getlist("employee_signature")
    check(len(uploads)==1, "Choose one signature image or select Typed name.")
    try:
        return letters.signature_png(uploads[0])
    except ValidationError as exc:
        raise ValueError(exc.messages[0]) from exc


def preview_employee_signature(r):
    try:
        doc = pending_document(r)
        payload = read(doc)
        image = signature_image(r,doc,payload)
        raw = nda.render_pdf(payload["nda"],preview=True,employee_ink=image)
        return pdf.document(nda.response(raw,"NDA-preview",True),{"render":"3"})
    except (KeyError, ValueError) as exc:
        message = str(exc) if isinstance(exc,ValueError) else "Reopen the NDA and try again."
        return HttpResponse(message,content_type="text/plain",status=400)


@transaction.atomic
def sign(r):
    doc=pending_document(r,lock=True)
    signature=r.POST.get("signature","").strip()
    check(signature==name(r.user) and r.POST.get("accept")=="yes","Type your full displayed name and confirm consent.")
    from django.core.cache import cache
    key=f"sign25-{r.user.pk}"
    cache.add(key,0,60)
    check(cache.incr(key)<=8,"Wait one minute before trying to sign again.")
    check(r.user.check_password(r.POST.get("password","")),"Check your password.")
    payload=read(doc)
    method=r.POST.get("signature_method","typed")
    check(method in ("typed","upload"),"Choose a signature method.")
    check(method=="upload" or "employee_signature" not in r.FILES,
          "Select Upload signature to use the image.")
    image=signature_image(r,doc,payload) if method=="upload" else None
    if doc.kind=="Payslip" and payload.get("payslip",{}).get("revision"):
        check(r.POST.get("revision")==str(payload["payslip"]["revision"]),
              "The payslip has changed. Open the current PDF before signing.")
    doc.signed=timezone.now()
    payload.update(signature=signature,user_id=r.user.pk,stamp=doc.signed.isoformat(),
                   original=sha256(bytes(doc.encrypted)).hexdigest())
    if doc.kind=="NDA":
        check(payload["employee"]==name(r.user), "Your name has changed. Contact an admin to review the request.")
        signed_pdf=nda.render_pdf(payload["nda"], signature=signature, stamp=payload["stamp"],
                                  employee_ink=image)
        payload["signature_method"]=method
        payload["signed_pdf"]=base64.b64encode(signed_pdf).decode()
    doc.encrypted=encode(payload)
    doc.save(update_fields=["signed","encrypted"])


def download(doc,payload,original):
    if doc.kind=="NDA":
        data=payload["nda_pdf"] if original else payload.get("signed_pdf",payload["nda_pdf"])
        return nda.response(base64.b64decode(data),f"PilotCow-NDA-{doc.pk}")
    if payload.get("letter_pdf"):
        filename={salary_letters.KIND:"Salary-Increase","COE":"COE"}.get(doc.kind,"Approved-leave")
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
        half = bool(p.get("half_day"))
        check(not half or start==end,"Select a single date for a half-day request.")
        data,filename = None,""
        upload=r.FILES.get("attachment")
        if upload:
            check(upload.size<=5*1024*1024,"Choose a file up to 5 MB.")
            raw=upload.read()
            check(raw.startswith((b"%PDF-",b"\x89PNG\r\n\x1a\n",b"\xff\xd8\xff")),"Attach a PDF, PNG or JPEG.")
            data=finance.cipher().encrypt(raw)
            filename=upload.name[:150]
        LeaveRequest.objects.create(employee=r.user,half_day=half,attachment=data,attachment_name=filename,start=start,end=end,kind=p["kind"][:40],reason=p.get("reason","")[:800])


@never_cache
def screen(r,page,nav,admin_groups):
    u=r.user
    staff=u.is_staff
    if "nda_template" in r.GET:
        if not staff or page!="Documents":
            raise PermissionDenied
        sample=r.GET["nda_template"]=="sample"
        config=None if sample else letters.defaults()
        data=nda.template(sample,config=config)
        if "with_signature" in r.GET:
            if sample or "download" in r.GET:
                raise PermissionDenied
            try:
                nda.add_company_signature(data,u,config)
            except ValueError as exc:
                messages.error(r,str(exc))
                return redirect("/?page=Documents&tab=templates#settings26")
        return nda.response(nda.render_pdf(data,preview=True),
                            "NDA-reference" if sample else "PilotCow-NDA-template", "download" not in r.GET)
    if "pay_data" in r.GET:
        if not staff or page!="Documents":
            raise PermissionDenied
        from django.http import JsonResponse
        employee=get(User,pk=r.GET["employee"] if re.fullmatch(r"[0-9]{1,18}",r.GET.get("employee","")) else 0,is_staff=False,is_active=True)
        payroll_sheet=Sheet.objects.filter(owner=employee,status="Approved",month=r.GET.get("month")).first()
        figures=finance.payroll(payroll_sheet) if payroll_sheet else {}
        if not payroll_sheet or not (payroll_sheet.paid_at or figures.get("ready")):
            return JsonResponse({"error":"Select a month with approved, configured payroll."})
        return JsonResponse(dict(base=figures["base"],bonus=figures["bonus"],hours=figures["hours"],
            details=payroll_sheet.pay_details,finalized=bool(payroll_sheet.paid_at),
            released=bool(payroll_sheet.paid_at and payroll_sheet.payslip_id),
            payment_stamp=payroll_sheet.paid_at.isoformat() if payroll_sheet.paid_at else "",
            payday=payslips.payment_date(payroll_sheet).strftime("%B %d, %Y")))
    addition_fields=payslips.ADDITIONS
    deduction_fields=payslips.DEDUCTIONS
    month=timezone.now().astimezone(MANILA).strftime("%Y-%m")
    pay_for=r.GET.get("pay_for","") if staff else ""
    if pay_for.isdigit() and len(pay_for)<18 and re.fullmatch(r"[0-9]{4}-[0-9]{2}",r.GET.get("month","")):
        month=r.GET["month"]
    methods=payslips.METHODS
    can_configure=False
    profile=Profile.objects.filter(user=u).first()
    page_title=("Employee documents" if staff else "My documents") if page=="Documents" else "Leave requests"
    people=User.objects.filter(is_staff=False,is_active=True).order_by("first_name","username")
    kinds=KINDS
    viewer=name(u)
    query={} if staff else dict(employee=u)
    docs=StaffDocument.objects.all() if staff else payslips.employee_documents(u)
    docs=docs.select_related("employee", "issuer").order_by("-created")
    if page=="Documents" and "refresh" in r.GET:
        from . import document_updates
        return document_updates.review(r,locals())
    if page=="Documents" and "edit_slip" in r.GET:
        from . import payslip_edits
        return payslip_edits.edit(r,locals())
    requests=LeaveRequest.objects.filter(**query).select_related("employee","reviewer").defer("attachment").order_by("-id")
    if page=="Leave":
        from calendar import Calendar
        from datetime import timedelta
        if r.GET.get("attachment","").isdigit():
            item=get(requests,pk=r.GET["attachment"],attachment__isnull=False)
            from django.utils.http import content_disposition_header
            return HttpResponse(finance.cipher().decrypt(bytes(item.attachment)),content_type="application/octet-stream",
                headers={"Content-Disposition":content_disposition_header(True,item.attachment_name),
                         "Cache-Control":"private, no-store","X-Content-Type-Options":"nosniff"})
        try:
            selected=date.fromisoformat(r.GET.get("month",month)+"-01")
            if not 1900<=selected.year<=9998:
                raise ValueError
        except ValueError:
            selected=date.fromisoformat(month+"-01")
        calendar_month=selected.strftime("%Y-%m")
        weeks=Calendar().monthdayscalendar(selected.year,selected.month)
        if "month" in r.GET:
            requests=requests.filter(start__lte=selected.replace(day=max(weeks[-1])),end__gte=selected)
        requests=list(requests)
        dates={}
        for item in requests:
            weeks_full,tail=divmod((item.end-item.start).days+1,7)
            item.workdays=0.5 if item.half_day else weeks_full*5+sum((item.start.weekday()+d)%7<5 for d in range(tail))
            if item.status=="Approved" and item.start<=selected.replace(day=max(weeks[-1])) and item.end>=selected:
                for d in range(1,max(weeks[-1])+1):
                    if item.start<=selected.replace(day=d)<=item.end:
                        dates.setdefault(d,[]).append(name(item.employee))
        grid=[[(d,dates.get(d,[])) for d in week] for week in weeks]
    if page=="Documents" and not r.GET.get("doc"):
        counts={}
        from django.db.models import Count
        docs=list(docs.filter(replaced_by__isnull=True).defer("encrypted").annotate(corrections=Count("revisions")).order_by("created","pk"))
        for file in docs:
            key=(file.employee_id,file.month,file.kind)
            counts[key]=counts.get(key,0)+1
            file.version=counts[key]
        docs.reverse()
        paid_sheets=Sheet.objects.filter(status="Approved", paid_at__isnull=False, owner__is_staff=False)
        if not staff:
            paid_sheets=paid_sheets.filter(owner=u, payslip__isnull=False)
        paid_sheets=list(paid_sheets.select_related("owner").only(
            "owner__username","owner__first_name","owner__last_name","owner__is_active",
            "month","paid_at","payslip_id").order_by("-month","owner__first_name","pk"))
        released={row.payslip_id:row for row in paid_sheets if row.payslip_id}
        ready=[row for row in paid_sheets if not row.payslip_id and row.owner.is_active] if staff else []
        review_pay=next((row for row in ready if str(row.owner_id)==pay_for and row.month==month),None)
        slips=[]
        for doc_item in docs:
            if doc_item.kind=="Payslip":
                if doc_item.corrections:
                    doc_item.version=doc_item.corrections+1
                doc_item.payment=released.get(doc_item.pk)
                slips.append(doc_item)
                if doc_item.historical_paid_on:
                    doc_item.period=datetime.strptime(doc_item.month,"%Y-%m").strftime("%B %Y")
        slips.sort(key=lambda d:d.month, reverse=True)
        agreements=[d for d in docs if d.kind=="NDA"]
        docs=[d for d in docs if d.kind not in ("Payslip","NDA")]
        show_slips=r.GET.get("tab")=="payslips" or pay_for
    templates=StaffTemplate.objects.all() if staff else []
    purposes=letters.PURPOSES
    coe_ready=letters.ready(u,profile)
    request_kinds=letters.REQUEST_KINDS
    if page=="Documents":
        file_requests=FileRequest.objects.filter(**query,document=None).select_related("employee").order_by("-created")
        if staff:
            file_requests=file_requests.filter(declined=False)
            people=people.select_related("profile")
            config=letters.defaults()
            if not r.GET.get("doc"):
                increase_form=salary_letters.IncreaseForm(u,config)
                on_file={d.employee_id for d in agreements}
                missing_nda=[person for person in people if person.pk not in on_file]
                effective_today=letters.today()
            ready_people=[person for person in people if letters.ready(person,getattr(person,"profile",None))]
            missing=[person for person in people if person not in ready_people]
            can_configure=owner(u)
            show_templates=r.GET.get("tab")=="templates"
            if can_configure:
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
            elif action in ("preview_increase","release_increase") and staff and not r.GET.get("doc"):
                increase_form=salary_letters.IncreaseForm(u,config,p)
                show_slips=False
                if increase_form.is_valid():
                    result=salary_letters.prepare(u,increase_form,config,preview=action=="preview_increase")
                    if result is not None:
                        if action=="preview_increase":
                            return result
                        messages.success(r,"Salary increase letter released to "+name(result.employee)+".")
                        return redirect(target+"&doc="+str(result.pk))
                return render(r,"people25.html",locals())
            elif action in ("preview_nda","request_nda","file_nda") and staff:
                prepared=nda.prepare(r)
                if action=="preview_nda":
                    return prepared
                target+="&doc="+str(prepared.pk)
            elif action in ("preview_history","issue_history") and staff:
                show_slips=True
                prepared=historical(r)
                if action=="preview_history":
                    return prepared
                target+="&doc="+str(prepared.pk)
            elif action=="preview_coe":
                with transaction.atomic():
                    generated=letters.coe(r)
                    response=pdf.document(download(generated,read(generated),False),{"preview":"1"})
                    transaction.set_rollback(True)
                    return response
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
                show_templates=True
                if not settings_form.is_valid():
                    raise ValueError("Settings weren’t saved. Check the highlighted fields and select your file again.")
                had_signature=bool(config.encrypted)
                settings_form.save()
                if settings_form.cleaned_data["signature"]:
                    messages.success(r,"Signature uploaded and saved.")
                elif had_signature and not config.encrypted:
                    messages.success(r,"Signature removed. New letters will use the printed name.")
                else:
                    messages.success(r,"Letter settings saved.")
                return redirect("/?page=Documents&tab=templates#settings26")
            elif action=="preview_employee_signature":
                return preview_employee_signature(r)
            elif action=="sign":
                sign(r)
                target+="&doc="+str(int(p["document"]))
            elif action=="template" and staff:
                check(p["kind"] in KINDS and 0<len(p["title"].strip())<=140 and 0<len(p["body"].strip())<=50000,"Check template fields.")
                StaffTemplate.objects.create(title=p["title"].strip(),kind=p["kind"],body=p["body"])
            elif action=="save_pay" and staff:
                sheet=issue(r,save_only=True)
                target=f"/?page=Review&month={sheet.month}&show_sheet={sheet.pk}#sheet-{sheet.pk}"
            elif action=="preview_pay" and staff:
                return issue(r,preview=True)
            elif action=="issue" and staff:
                issued=issue(r)
                target+="&doc="+str(issued.pk)
                if issued.kind=="Payslip":
                    messages.success(r, f"Payslip released to {name(issued.employee)} for {issued.month}.")
                    return redirect(target)
            else:
                raise PermissionDenied
            messages.success(r,"Saved successfully.")
            return redirect(target)
        except (ValueError,KeyError) as exc:
            error=str(exc) if isinstance(exc,ValueError) else "Check the form fields."
    if r.GET.get("doc","").isdigit() and page=="Documents":
        doc=get(docs,pk=r.GET["doc"])
        payload=read(doc)
        if staff and doc.kind=="NDA":
            replacement=getattr(doc,"replaced_by",None)
            previous_request=getattr(doc,"replaces",None)
        if "revision" in r.GET:
            if not staff or doc.kind!="Payslip" or not r.GET["revision"].isdigit():
                raise PermissionDenied
            prior=get(doc.revisions,version=int(r.GET["revision"]))
            doc.signed=prior.signed
            return pdf.document(download(doc,read(prior),False),{"preview":"1"})
        if staff and payload.get("payslip"):
            can_edit_slip=payslips.employee_documents(doc.employee).filter(pk=doc.pk).exists()
            revisions=doc.revisions.defer("encrypted").select_related("changed_by").order_by("-version")
        if "preview" in r.GET and ("letter_pdf" in payload or "payslip" in payload or "nda_pdf" in payload):
            try:
                return pdf.document(download(doc,payload,False),r.GET)
            except pdf.pdfium.PdfiumError:
                return HttpResponse("Unable to preview this PDF. Download the original to open it.",status=422)
        if "download" in r.GET:
            return download(doc,payload,"original" in r.GET)
    return render(r,"people25.html",locals())


@transaction.atomic
def historical(r):
    """Document an earlier payment without creating a worksheet or ledger entry."""
    if not r.user.is_staff:
        raise PermissionDenied
    p=r.POST
    employee=get(User.objects.select_for_update(),pk=int(p["employee"]),is_active=True,is_staff=False)
    month=datetime.strptime(p["month"],"%Y-%m").strftime("%Y-%m")
    paid_on=date.fromisoformat(p["paid_on"])
    today=letters.today()
    start=date.fromisoformat(month+"-01")
    check(1900<=start.year and start<today.replace(day=1) and start<=paid_on<=today,
          "Choose a prior payroll month and a payment date from that month through today.")
    prior=Sheet.objects.select_for_update().filter(owner=employee,month=month).first()
    check(not prior or (prior.status=="Draft" and not prior.entry_set.exists() and not prior.paid_at),
          "There is an existing worksheet for this month. Review payment and release the payslip there.")
    check(not StaffDocument.objects.filter(employee=employee,kind="Payslip",month=month).exists(),
          "A payslip already exists for this employee and month.")
    base=payslips.amount(p.get("base"),"Basic Salary")
    bonus=payslips.amount(p.get("bonus") or "0","Overtime Pay")
    pay=dict(base=base,bonus=bonus,total=base+bonus)
    details={key:p.get(key,"") for key in payslips.DETAIL_KEYS}
    profile=Profile(official_position=p.get("position","").strip()[:100])
    slip=payslips.snapshot(employee,profile,Sheet(owner=employee,month=month),pay,details,historical_date=paid_on)
    slip["historical"]=True
    check(payslips.amount(slip["net"],"Net pay")>0,"Enter a positive payment amount.")
    if p["action"]=="preview_history":
        return payslips.response(slip,preview=True)
    check(p.get("verified") and payslips.amount(p.get("verified_amount"),"Amount actually paid")==payslips.amount(slip["net"],"Net pay"),
          "Confirm payment and enter the exact net amount paid from the original record.")
    doc=StaffDocument.objects.create(employee=employee,issuer=r.user,kind="Payslip",month=month,
        historical_paid_on=paid_on, title="Payslip · "+slip["period"],
        generation_key=sha256(f"historic-pay:{employee.pk}:{month}".encode()).hexdigest(),
        encrypted=encode(dict(payslip=slip,body=payslips.summary(slip),employee=name(employee),issued_by=name(r.user))))
    pending=FileRequest.objects.select_for_update().filter(employee=employee,kind="Payslip",
        month=month,declined=False,document=None).first()
    if pending:
        pending.document=doc
        pending.save(update_fields=["document"])
    return doc
