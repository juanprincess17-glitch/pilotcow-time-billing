from datetime import date, datetime, timedelta
from collections import defaultdict
from hashlib import sha256

from django import forms
from django.db import transaction
from django.views.decorators.cache import never_cache
from django.db.models import Exists, OuterRef, F, Q, Sum
from django.core.exceptions import PermissionDenied
from django.shortcuts import render, redirect, get_object_or_404 as get
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.forms import modelform_factory
from .models import *
from . import timer
from . import pdf, team, clickup, finance, overview

def entry_version(e):
    fields = (e.pk, e.sheet_id, e.sheet.status, e.client_id, e.date, e.task,
              e.minutes, e.billable, e.link, e.source_id)
    return sha256(repr(fields).encode()).hexdigest()


@transaction.atomic
def adjust_daily_entry(request, day):
    if not request.user.is_staff:
        raise PermissionDenied
    data = request.POST
    action = data.get("action")
    reason = data.get("reason", "").strip()
    if not data.get("id", "").isdigit() or len(data["id"]) > 18:
        raise Http404
    entry = get(Entry.objects.select_related("sheet", "client"), pk=int(data["id"]),
                date=day, sheet__owner__is_staff=False)
    sheet = entry.sheet
    if sheet.status == "Approved" or sheet.paid_at or hasattr(entry, "line"):
        messages.error(request, "This entry is locked. Review the employee worksheet first.")
    elif data.get("version") != entry_version(entry):
        messages.error(request, "The entry changed. Check the current details and try again.")
    elif not reason or len(reason) > 500:
        messages.error(request, "Enter a reason of up to 500 characters.")
    elif action not in ("delete_entry", "nonbillable") or (action == "nonbillable" and not entry.billable):
        raise Http404
    else:
        before = f"#{entry.pk} {day} · {entry.client} · {entry.task} · {entry.time} · billable={entry.billable} {entry.link}"
        if action == "delete_entry":
            entry.delete()
            change = "Deleted entry"
        else:
            entry.billable = False
            entry.save(update_fields=["billable"])
            change = "Marked non-billable"
        if sheet.status == "Submitted":
            sheet.status = "Returned"
            sheet.save(update_fields=["status"])
            change = "Returned for resubmission · " + change
        Event.objects.create(sheet=sheet, actor=request.user, detail=f"{change} · {before} · Reason: {reason}")
        messages.success(request, change + ".")
    return redirect(f"/?page=Daily&day={day}&show={sheet.owner_id}")


def priority_lines(note):
    repeats = defaultdict(int)
    for line in note.body.splitlines():
        line = line.strip()
        if line:
            repeats[line] += 1
            identity = (note.pk, note.client_id, note.link, line, repeats[line])
            yield sha256(repr(identity).encode()).hexdigest(), line


class CompletionSearch(forms.Form):
    search = forms.CharField(label="Task", required=False, max_length=240,
                             widget=forms.TextInput(attrs={"placeholder":"Search tasks"}))
    employee = forms.ModelChoiceField(User.objects.none(), required=False, empty_label="All employees")
    customer = forms.ModelChoiceField(Client.objects.none(), label="Client", required=False, empty_label="All clients")
    finished = forms.DateField(label="Completed on", required=False, widget=forms.DateInput(attrs={"type":"date"}))

    def __init__(self, data):
        super().__init__(data)
        self.fields["employee"].queryset = User.objects.filter(prioritydone__isnull=False).distinct().order_by("first_name")
        self.fields["employee"].label_from_instance = lambda u: u.get_full_name() or u.username
        self.fields["customer"].queryset = Client.objects.filter(priority__prioritydone__isnull=False).distinct().order_by("name")


def daily_completions(now):
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    records = PriorityDone.objects.filter(
        completed_at__gte=start, completed_at__lt=start + timedelta(days=1)
    ).order_by("-completed_at", "-pk")
    latest = list(records.select_related("employee", "priority__client")[:5])
    for item in latest:
        item.label = dict(priority_lines(item.priority)).get(item.task_key, "Original task text unavailable")
    return {"total": records.count() if len(latest) == 5 else len(latest), "latest": latest}


def task_progress(day, today, recipients, assignments):
    from zoneinfo import ZoneInfo
    zone = ZoneInfo("Asia/Manila")
    people = {p.pk: p for p in recipients}
    memberships = defaultdict(set)
    for cid, uid in Client.members.through.objects.values_list("client_id", "user_id"):
        memberships[cid].add(uid)
    tasks = assignments.filter(day__lte=day).select_related("client").order_by("position", "day", "pk")
    if day != today:
        tasks = tasks.filter(day=day)
    completions = {(key, uid): stamp.astimezone(zone) if stamp else None
                   for key, uid, stamp in PriorityDone.objects.filter(priority__in=tasks)
                   .values_list("task_key", "employee_id", "completed_at")}
    progress = []
    for note in tasks:
        audience = [note.recipient_id] if note.recipient_id else people
        for key, line in priority_lines(note):
            for uid in audience:
                if uid not in people or (note.client_id and uid not in memberships[note.client_id]):
                    continue
                done = (key, uid) in completions
                stamp = completions.get((key, uid))
                if note.day < day and done and (not stamp or stamp.date() != day):
                    continue
                choices = []
                if note.recipient_id and not done:
                    choices = [person for other, person in people.items() if other != uid
                               and (not note.client_id or other in memberships[note.client_id])]
                progress.append(dict(key=key, choices=choices, employee=people[uid], note=note, line=line, done=done, stamp=stamp))
    progress.sort(key=lambda item: not item["done"])
    grouped = defaultdict(list)
    for item in progress:
        grouped[item["employee"].pk].append(item)
    groups = []
    for uid, person in people.items():
        if uid in grouped:
            items = grouped[uid]
            done = sum(item["done"] for item in items)
            groups.append(dict(person=person, items=items, done=done, pending=len(items)-done))
    return {"groups": groups, "progress": progress, "completed": sum(item["done"] for item in progress),
            "note_day": day, "local_day": today}


def occurrence_days(start,mode,end):
    import calendar
    yield start
    if not mode:
        return
    day=start
    while day<end:
        if mode=="monthly":
            year=day.year+(day.month==12)
            month=day.month%12+1
            if year>9999:
                return
            day=date(year,month,min(start.day,calendar.monthrange(year,month)[1]))
        else:
            step=7 if mode=="weekly" else 1
            if (end-day).days<step:
                return
            day+=timedelta(days=step)
        if day<=end and (mode!="weekdays" or day.weekday()<5):
            yield day


class PriorityForm(forms.Form):
    importance = forms.ChoiceField(choices=[(s,s) for s in ("Normal","High","Low")], required=False)

    def clean_importance(self):
        return self.cleaned_data["importance"] or "Normal"

    repeat=forms.ChoiceField(required=False,choices=[("","Once"),("daily","Daily"),("weekdays","Weekdays"),("weekly","Weekly"),("monthly","Monthly")])
    until=forms.DateField(required=False,widget=forms.DateInput(attrs={"type":"date"}))
    due_date = forms.DateField(required=False, widget=forms.DateInput(format="%Y-%m-%d", attrs={"type":"date"}))
    due_time = forms.TimeField(required=False, widget=forms.TimeInput(format="%H:%M", attrs={"type":"time"}))

    def clean(self):
        data = super().clean()
        if data.get("repeat"):
            end=data.get("until")
            if not end or not 1<=(end-self.start_day).days<=366:
                self.add_error("until","Choose an end within one year after the first assignment.")
            elif (data.get("due_date") or self.start_day).toordinal()+(end-self.start_day).days>date.max.toordinal():
                self.add_error("until","Select an earlier end date.")
            elif len(data.get("body","").splitlines())>20:
                self.add_error("body","Schedule up to 20 recurring tasks at a time.")
        if data.get("due_time") and not data.get("due_date"):
            self.add_error("due_date", "Choose a date for the deadline.")
        if data.get("due_date") and data["due_date"] < self.start_day:
            self.add_error("due_date", "The deadline must be on or after the assignment date.")
        return data

    client = forms.ModelChoiceField(queryset=Client.objects.all(), required=False, empty_label="No client")
    link = forms.URLField(required=False, assume_scheme="https", max_length=2048,
                          widget=forms.URLInput(attrs={"placeholder": "https://…"}))
    body = forms.CharField(max_length=2000, widget=forms.Textarea(attrs={
        "rows": 4, "style": "width:100%;font:inherit;resize:vertical",
        "placeholder": "What should come first?",
    }))

    def __init__(self, employee, *args, actor, start_day, **kwargs):
        self.start_day = start_day
        super().__init__(*args, **kwargs)
        if employee:
            self.fields["client"].queryset = employee.client_set.all()
        if not actor.is_staff:
            self.fields["client"].queryset = self.fields["client"].queryset.filter(members=actor)

    def clean_link(self):
        link = self.cleaned_data["link"]
        if link and not link.lower().startswith(("https://", "http://")):
            raise forms.ValidationError("Use an HTTP or HTTPS link.")
        return link


ClientForm = modelform_factory(
    Client,
    fields="__all__",
    widgets={"members": forms.CheckboxSelectMultiple},
    labels={
        "increment": "Round up per entry (minutes, 0 = exact)",
        "rate": "Hourly rate",
        "hour_limit": "Monthly hour limit (blank for none)",
        "limit_billable": "Count only billable time toward limit",
        "whatsapp": "WhatsApp number with country code",
        "address": "Billing address",
    },
)
SenderForm = modelform_factory(
    InvoiceSender, fields=["sender", "tax_id"],
    widgets={"sender": forms.Textarea(attrs={"rows": 3, "placeholder": "PilotCow Animation Studio, street, city and country"})},
    labels={"sender": "Business name and address", "tax_id": "Tax ID"},
)
InvoiceForm = modelform_factory(
    Invoice,
    fields=["issued", "due_date", "sender", "tax_id", "recipient", "billing_address", "company_owner", "tax", "notes"],
    widgets={"issued": forms.DateInput(attrs={"type": "date"}),"due_date": forms.DateInput(attrs={"type": "date"}), "sender": forms.Textarea(attrs={"rows": 3}), "billing_address": forms.Textarea(attrs={"rows": 3})},
    labels={"tax": "Tax %", "issued": "Issue date", "recipient": "Bill to"},
)
class EntryForm(forms.ModelForm):
    class Meta:
        model = Entry
        fields = ["date", "client", "task", "billable", "link"]

    def clean_link(self):
        link = self.cleaned_data["link"]
        if link and not link.lower().startswith(("https://", "http://")):
            raise forms.ValidationError("Enter an HTTP or HTTPS work link.")
        return link


LineForm = modelform_factory(Line, fields=["description", "rate"])


def check(ok, error):
    if not ok:
        raise ValueError(error)


def validate(form):
    if not form.is_valid():
        raise ValueError(" ".join(f"{k}: {v[0]}" for k, v in form.errors.items()))
    return form.save(commit=False)


def retainer_month():
    return Exists(Invoice.objects.filter(client_id=OuterRef("client_id"),
                                         month=OuterRef("sheet__month"), method="Flat fee"))


def eligible(c, month):
    return Entry.objects.filter(
        Q(sheet__status="Approved") | Q(sheet__owner__is_staff=True), sheet__month=month, client=c, billable=True, line=None
    ).filter(~retainer_month()).order_by("date", "pk")


def outstanding_employees(month):
    submitted = Sheet.objects.filter(month=month, status__in=["Submitted", "Approved"])
    return User.objects.filter(is_active=True, is_staff=False).exclude(
        pk__in=submitted.values("owner_id")).order_by("first_name", "username")


def recent_clients(owner, current):
    if owner.is_staff:
        return Client.objects.all()
    return Client.objects.filter(Q(members=owner) | Q(pk=current)).distinct()


def change(r, month, clients):
    p = r.POST
    action = p["action"]
    u = r.user
    if action == "edit_recent":
        if not u.is_staff:
            raise PermissionDenied
        e = get(Entry.objects.select_related("sheet__owner", "client"),
                pk=int(p["id"]), sheet__month=month)
        s = e.sheet
        check(s.status in ("Draft", "Returned", "Submitted") and not s.paid_at and not hasattr(e, "line"),
              "This entry is locked. Review the worksheet first.")
        version = entry_version(e)
        check(p.get("version") == version, "Entry changed. Review the latest version and try again.")
        reason = p.get("reason", "").strip()
        check(0 < len(reason) <= 500, "Enter a reason for the change.")
        before = f"{e.date} {e.client} {e.task} {e.time} billable={e.billable} {e.link}"
        form = EntryForm(p, instance=e)
        form.fields["client"].queryset = recent_clients(s.owner, e.client_id)
        e = validate(form)
        check(e.date.strftime("%Y-%m") == month, "Keep edits in the same worksheet month.")
        hours, minutes = int(p["hours"] or 0), int(p["minutes"] or 0)
        check(0 <= hours <= 24 and 0 <= minutes < 60 and 0 < hours*60+minutes <= 1440,
              "Enter between 1 minute and 24 hours.")
        e.minutes = hours*60 + minutes
        if e.client.method == "Internal":
            e.billable = False
        if version != entry_version(e):
            e.save()
            if s.status == "Submitted":
                s.status = "Returned"
                s.save(update_fields=["status"])
                messages.info(r, "Worksheet returned for resubmission.")
            Event.objects.create(sheet=s, actor=u, detail=f"#{e.pk} {before} → {e.date} {e.client} {e.task} {e.time} billable={e.billable} {e.link} · Reason: {reason}")
            messages.success(r, "Time entry updated.")
        return r.get_full_path() + "#recent"
    if action in ("stop_timer", "cancel_timer"):
        return timer.finish(r, clients)
    if action == "start_timer":
        data = p.copy()
        data["date"] = date.today()
        if r.path=="/quick-timer/":
            data["task"] = data.get("task","").strip() or "Timed work"
            data["link"] = data.get("link","").strip()
        form = EntryForm(data)
        form.fields["client"].queryset = clients
        entry = validate(form)
        if r.path=="/quick-timer/":
            entry.billable = entry.client.method != "Internal"
        return timer.start(r, entry)
    if action == "log":
        old = get(Entry, pk=int(p["id"]), sheet__owner=u) if p.get("id") else None
        check(not old or not hasattr(old,"line"),"This entry is reserved by an invoice.")
        before = (
            f"{old.date} {old.client} {old.task} {old.time} billable={old.billable} {old.link}"
            if old
            else ""
        )
        f = EntryForm(p, instance=old)
        f.fields["client"].queryset = clients
        e = validate(f)
        if not old and p.get("timer"):
            e.source_id = clickup.verified(u, e.link, p["timer"])
            check(
                not Entry.objects.filter(source_id=e.source_id).exists(),
                "This timer has already been imported.",
            )
        elif not old and e.link.rstrip("/") == "https://app.clickup.com/t/pc-demo-01":
            e.source_id = f"sample:{u.pk}:pc-demo-01"
            check(
                not Entry.objects.filter(source_id=e.source_id).exists(),
                "This sample ClickUp timer was already added.",
            )
        day = e.date
        month = day.strftime("%Y-%m")
        check(1900 <= day.year <= 9998, "Choose a valid year.")
        check(not old or old.sheet.month == month, "Keep edits in the same month.")
        h, mins = int(p["hours"] or 0), int(p["minutes"] or 0)
        check(
            0 <= h <= 24 and 0 <= mins < 60 and 0 < h * 60 + mins <= 1440,
            "Enter between 1 minute and 24 hours.",
        )
        e.minutes = h * 60 + mins
        s, _ = Sheet.objects.get_or_create(owner=u, month=month)
        check(s.status != "Approved", "Approved months are locked.")
        why = p.get("reason", "").strip()
        check(not old or why, "Include an edit reason.")
        if s.status == "Submitted":
            s.status = "Draft"
            s.save()
            messages.info(r, "Month changed. Submit again for review.")
        e.sheet = s
        if e.client.method == "Internal":
            e.billable = False
        e.save()
        Event.objects.create(
            sheet=s,
            actor=u,
            detail=f"#{e.pk} {before} → {day} {e.client} {e.task} {e.time} billable={e.billable} {e.link} {why}",
        )
        if e.client.method == "Internal":
            messages.success(r, f"Saved as non-billable because {e.client} is internal.")
        else:
            messages.success(r, "Saved as billable." if e.billable else "Saved as non-billable.")
        return f"/?page=Time&month={month}&day={day}"
    if action == "submit":
        timer.check_month(u, month)
        s = get(Sheet, owner=u, month=month)
        check(
            s.status in ("Draft", "Returned") and s.entry_set.exists(),
            "Month cannot be submitted.",
        )
        WorksheetRequest.objects.filter(employee=u, month=month).delete()
        status = "Submitted"
        why = ""
    else:
        if not u.is_staff:
            raise PermissionDenied
        if action == "cancel_request":
            WorksheetRequest.objects.filter(pk=int(p["request_id"]), month=month).delete()
            messages.success(r, "Worksheet reminder removed.")
            return r.get_full_path()
        if action == "request_sheet":
            from .activity import MANILA
            try:
                due = date.fromisoformat(p.get("due", ""))
            except ValueError:
                raise ValueError("Choose a valid due date.")
            check(due >= datetime.now(MANILA).date(), "Choose today or a later date.")
            targets = outstanding_employees(month)
            if p["employee"] != "all":
                targets = targets.filter(pk=int(p["employee"]))
            check(targets, "No outstanding worksheets for this selection.")
            for person in targets:
                WorksheetRequest.objects.update_or_create(
                    employee=person, month=month, defaults={"due": due})
            messages.success(r, f"Dashboard reminders updated for {len(targets)} employee(s).")
            return r.get_full_path()
        if action == "save_sender":
            defaults = validate(SenderForm(p, instance=InvoiceSender(pk=1)))
            defaults.save()
            messages.success(r, "PilotCow sender details saved for new invoices.")
            return r.get_full_path()
        if action == "exchange":
            rate_form = overview.RateForm(p)
            check(
                rate_form.is_valid(),
                "Enter a valid currency and positive units per US dollar.",
            )
            ExchangeRate.objects.update_or_create(
                month=month,
                currency=rate_form.cleaned_data["currency"],
                defaults={"units": rate_form.cleaned_data["units"]},
            )
            messages.success(
                r, "Reporting rate updated. Invoice amounts are unchanged."
            )
            return f"/?page=Clients&month={month}"
        if action == "salary_date":
            s = get(Sheet, pk=int(p["id"]), month=month)
            check(s.status == "Approved" and not s.paid_at, "Select an approved, unpaid worksheet.")
            value = p["expected_salary"]
            s.expected_salary = date.fromisoformat(value) if value else None
            s.save(update_fields=["expected_salary"])
            Event.objects.create(sheet=s, actor=u, detail=f"Expected salary arrival {value or 'cleared'}")
            messages.success(r, "Salary date saved." if value else "Salary date cleared.")
            return f"/?page=Review&month={month}&show_sheet={s.pk}#salary-{s.pk}"
        if action in ("pay_sheet", "pay_invoice"):
            source = finance.payment(u, p, month)
            from .business import linked_payment, owner
            if source:
                record = linked_payment(source)
                if record and owner(u) and p.get("record_details"):
                    return f"/?page=Ledger&month={month}&add={record.kind}&record={record.pk}"
                if action=="pay_sheet" and source.paid_at:
                    messages.success(r,"Payment recorded. Review and release the payslip when ready.")
                    return f"/?page=Review&month={month}&show_sheet={source.pk}#sheet-{source.pk}"
            return r.get_full_path()
        if action in ("approve", "return", "reopen"):
            s = get(Sheet, pk=int(p["id"]), month=month)
            if action == "approve":
                timer.check_month(s.owner, month)
            check(
                s.status == ("Approved" if action == "reopen" else "Submitted"),
                "Review status changed.",
            )
            check(
                not s.paid_at,
                "Mark the payment pending before reopening this worksheet.",
            )
            why = p.get("reason", "").strip()
            check(action == "approve" or why, "A reason is required.")
            check(
                not s.entry_set.filter(line__isnull=False).exists(),
                "This month has reserved or issued lines. Discard pending drafts first. Issued time stays locked.",
            )
            status = "Approved" if action == "approve" else "Returned"
        elif action == "client":
            c = get(Client, pk=int(p["id"])) if p.get("id") else None
            old = c.method if c else None
            fields = p.copy()
            if p.get("method") != "Hourly":
                fields["rate"] = str(c.rate if c else 0)
                fields["increment"] = str(c.increment if c else 0)
            if p.get("method") != "Flat fee":
                fields["monthly_flat_fee"] = ""
            for field in ("default_tax", "default_discount", "default_client_fee", "default_platform_fee"):
                fields[field] = fields.get(field, getattr(c, field, 0)) or 0
            c = validate(f := ClientForm(fields, instance=c))
            check(0 <= c.default_tax <= 100, "Tax must be between 0 and 100%.")
            for amount in (c.default_discount, c.default_client_fee, c.default_platform_fee):
                check(amount >= 0 and money(amount,c.currency) == amount, "Check default amounts and currency precision.")
            if c.monthly_flat_fee is not None:
                check(c.retainer > 0 and c.retainer == c.monthly_flat_fee,
                      f"Enter a positive monthly flat fee in {c.currency} using its currency precision, or leave it blank.")
            check(
                c.rate >= 0 and (c.method != "Hourly" or c.rate > 0),
                "Set a positive hourly rate.",
            )
            check(
                not old or old == c.method or (old=="Hourly" and c.method=="Internal") or {old, c.method} == {"Hourly", "Flat fee"}
                or not c.entry_set.exists(),
                "Only hourly clients with logged time can switch to Internal.",
            )
            check(
                c.hour_limit is None or c.hour_limit > 0,
                "Enter a positive limit or leave it blank.",
            )
            c.whatsapp = c.whatsapp.replace(" ", "").lstrip("+").replace("-", "")
            check(
                not c.whatsapp
                or (
                    c.whatsapp.isascii()
                    and c.whatsapp.isdigit()
                    and 7 <= len(c.whatsapp) <= 15
                ),
                "Use a WhatsApp number including country code.",
            )
            c.name = c.name.strip()
            check(c.name, "Enter a client name.")
            c.save()
            f.save_m2m()
            # Preserve priced lines until the admin explicitly accepts repricing.
            mismatched = Invoice.objects.filter(client=c, number__isnull=True).exclude(
                currency=c.currency
            )
            mismatched.filter(discount=0, client_fee=0, platform_fee=0).exclude(line__rate__gt=0).update(
                currency=c.currency, revision=F("revision") + 1
            )
            if mismatched.exists():
                messages.info(
                    r,
                    f"Open each priced draft to review its rates before switching to {c.currency}.",
                )
            if r.GET.get("page") == "ClientInfo":
                messages.success(r, "Client information saved.")
                return f"/?page=ClientInfo&month={month}"
            return f"/?page=Clients&month={month}&client={c.pk}"
        elif action in ("create","manual_invoice"):
            c = get(Client, pk=int(p["client"]))
            manual = action=="manual_invoice"
            check(c.method!="Internal","Internal clients cannot be invoiced.")
            entries = list(eligible(c, month)) if not manual and c.method == "Hourly" else []
            check(
                manual or c.method == "Flat fee" or (c.method == "Hourly" and entries),
                "No approved, unreserved billable time.",
            )
            defaults = InvoiceSender.objects.filter(pk=1).first()
            inv = Invoice.objects.create(
                sender=defaults.sender if defaults else "PilotCow Animation Studio",
                tax_id=defaults.tax_id if defaults else "",
                client=c,
                month=month,
                method="Manual" if manual else c.method,
                currency=c.currency,
                issued=date.today(),
                recipient=c.bill_to or c.name, billing_address=c.address, company_owner=c.company_owner,
                tax=c.default_tax, notes=c.default_notes, client_fee=c.default_client_fee,
            )
            if manual:
                descriptions=p.getlist("description")
                amounts=p.getlist("amount")
                check(0<len(amounts)==len(descriptions)<=100,"Enter 1 to 100 items.")
                for description,amount in zip(descriptions,amounts):
                    line=validate(LineForm({"description":description,"rate":amount}))
                    check(line.rate>=0 and line.rate==money(line.rate,c.currency),"Check the amount and currency precision.")
                    line.invoice=inv
                    line.save()
            elif c.method == "Hourly":
                for e in entries:
                    step = c.increment or 1
                    Line.objects.create(
                        invoice=inv,
                        entry=e,
                        minutes=((e.minutes + step - 1) // step) * step,
                        rate=c.rate,
                        description=f"{e.date} · {e.task}",
                    )
            else:
                check(
                    not Invoice.objects.filter(client=c, month=month)
                    .exclude(method="Manual").exclude(pk=inv.pk)
                    .exists(),
                    "A draft or invoice already exists for this client and month. Review it before billing again.",
                )
                Line.objects.create(
                    invoice=inv, description=f"{month} · Monthly retainer", rate=c.retainer
                )
            if c.default_discount <= inv.subtotal:
                inv.discount = c.default_discount
            else:
                messages.warning(r, "Default discount exceeds the subtotal. Set it manually on this draft.")
            if c.default_platform_fee <= inv.gross_total:
                inv.platform_fee = c.default_platform_fee
            else:
                messages.warning(r, "Default platform fee exceeds the total. Set it manually on this draft.")
            inv.save(update_fields=["discount", "platform_fee"])
            return f"/?page=Invoices&month={month}&invoice={inv.pk}"
        elif action=="invoice_sent":
            invoice=get(Invoice.objects.select_for_update(),pk=int(p["id"]),number__isnull=False,paid_at=None)
            if not invoice.sent_at:
                invoice.sent_at=timer.timezone.now()
                invoice.save(update_fields=["sent_at"])
                InvoiceEvent.objects.create(invoice=invoice,actor=u,state="Sent")
            return r.get_full_path()
        elif action in ("save", "discard", "finalize", "refresh_currency"):
            inv = get(Invoice, pk=int(p["id"]), number=None)
            if action == "discard":
                inv.delete()
                return f"/?page=Invoices&month={month}"
            if p.get("revision") != str(inv.revision):
                raise ValueError(
                    "Draft updated in another tab. Review the latest saved version."
                )
            if action == "refresh_currency":
                check(
                    inv.currency != inv.client.currency, "The currency already matches."
                )
                check(not (inv.discount or inv.client_fee or inv.platform_fee),
                      "Clear the discount and fees before changing currency, then enter them in the new currency.")
                inv.currency = inv.client.currency
                inv.line_set.update(
                    rate=inv.client.rate if inv.method == "Hourly" else 0
                )
                inv.revision += 1
            elif action == "save":
                inv.revision += 1
                inv = validate(InvoiceForm(p, instance=inv))
                check(not inv.due_date or inv.due_date>=inv.issued, "Due date must be on or after the issue date.")
                for field in ("discount", "client_fee", "platform_fee"):
                    if field in p:
                        value = forms.DecimalField(min_value=0, decimal_places=4, max_digits=14)
                        try:
                            amount = value.clean(p[field] or "0")
                        except forms.ValidationError:
                            raise ValueError("Enter valid nonnegative amounts for discounts and fees.")
                        check(amount == money(amount, inv.currency), f"Check decimal places for {inv.currency}.")
                        setattr(inv, field, amount)
                check(0 <= inv.tax <= 100, "Enter a tax percentage between 0 and 100.")
                for l in inv.line_set.all():
                    l.excluded = bool(p.get(f"exclude{l.pk}"))
                    line = validate(LineForm(p, prefix=str(l.pk), instance=l))
                    check(line.rate >= 0, "Rates must be nonnegative.")
                    line.save()
                check(
                    inv.line_set.exists(),
                    "Keep at least one line or discard this draft.",
                )
                check(inv.discount <= inv.subtotal, "Discount cannot exceed the subtotal.")
                check(inv.platform_fee <= inv.gross_total, "Platform fee cannot exceed the invoice total.")
            else:
                check(
                    inv.currency == inv.client.currency,
                    "Update the draft currency before finalizing.",
                )
                check(inv.net_receipt >= 0, "Fees cannot exceed the invoice total.")
                inv.line_set.filter(excluded=True).delete()
                inv.number = inv.reference
            inv.save()
            return f"/?page=Invoices&month={inv.month}&invoice={inv.pk}"
        else:
            raise Http404
    from .payslips import payday
    s.expected_salary = payday(s.month) if action=="approve" else None
    s.status = status
    s.save()
    Event.objects.create(sheet=s, actor=u, detail=f"{action} {why}")
    if action == "approve":
        return f"/?page=Review&month={month}&show_sheet={s.pk}#salary-{s.pk}"
    return f'/?page={"Worksheets" if action=="submit" else "Review"}&month={month}'


def total(entries):
    return duration(sum(e.minutes for e in entries))


@never_cache
@login_required
def home(r):
    q = r.GET
    u = r.user
    if r.method == "GET" and "my_presence" in q:
        from django.http import JsonResponse
        from django.utils import timezone
        from .activity import presence_state
        seen = Presence.objects.filter(employee=u).values_list("seen", flat=True).first()
        minutes = int((timezone.now()-seen).total_seconds() // 60) if seen else None
        return JsonResponse({"state": presence_state(minutes)})
    if r.method == "POST" and r.POST.get("action") == "presence":
        from django.http import HttpResponse
        from django.utils import timezone
        if u.is_staff:
            raise PermissionDenied
        Presence.objects.update_or_create(employee=u, defaults={"seen": timezone.now()})
        return HttpResponse(status=204)
    today = date.today()
    page = q.get("page", "Time" if "edit" in q else "Dashboard")
    nav = ["Dashboard", "Time", "Worksheets", "Clients"] + (
        ["History", "Activity", "Daily", "Priorities", "Employees", "Review", "Invoices", "ClientInfo", "Billing"] if u.is_staff else []
    )
    manager = not u.is_staff and Profile.objects.filter(user=u, is_manager=True).exists()
    if manager:
        nav.append("Priorities")
    from . import business
    finance_access = business.owner(u)
    if finance_access:
        nav.extend(business.PAGES)
        if q.get("page") in business.PAGES:
            today = business.localday()
    from . import trainings
    nav.extend(trainings.ADMIN if u.is_staff else ["Trainings"])
    nav.extend(["Documents","Leave","Profile"])
    if page not in nav:
        raise PermissionDenied
    if u.is_staff:
        admin_groups = [
            ("", [("Dashboard","Dashboard","Dashboard")]),
            ("Work", [("Priorities","Priorities","Priorities"),("Time","My time","Time"),
                      ("Worksheets","My worksheets","Worksheets"),("Profile","My profile","Profile"),("History","History","cal")]),
            ("Clients", [("ClientInfo", "Client info", "Clients"), ("Clients", "Client reports", "chart"),
                         ("Billing", "Client billing", "bill"), ("Invoices", "Invoices", "Invoices")]),
            ("People", [("Employees", "Team directory", "Employees"), ("Activity", "Team activity", "Time"), ("Review", "Employee worksheets", "Review"),
                           ("Daily", "Daily log", "cal"),
                           ("Documents","Employee documents","Worksheets"),("Leave","Leave requests","cal")]),
        ]
        admin_groups.append(("Learning", [(k,v,"Trainings") for k,v in trainings.ADMIN.items()]))
        if finance_access:
            admin_groups.append(("Finance", business.LINKS))
        page_title = next(label for _, links in admin_groups for route, label, icon in links if route == page)
    if page in ("Documents","Leave"):
        from . import people25
        return people25.screen(r,page,nav,admin_groups if u.is_staff else None)
    if page in trainings.ADMIN:
        return trainings.screen(r, page, nav, admin_groups if u.is_staff else None)
    if page == "Dashboard" and not u.is_staff:
        from .payslips import employee_documents
        recent_docs=employee_documents(u).defer("encrypted").order_by("-created")[:3]
        learning = trainings.pending(u)
    if u.is_staff and page in ("Dashboard", "Activity"):
        from .activity import snapshot, MANILA
        period = None
        if q.get("span") == "month":
            try:
                period = datetime.strptime(q.get("month") or datetime.now(MANILA).strftime("%Y-%m"), "%Y-%m").date()
                if not 1900 <= period.year <= 9998:
                    raise Http404
            except ValueError:
                raise Http404
        activity = snapshot(period)
        if page == "Dashboard":
            activity["finished"] = daily_completions(activity["now"])
        if q.get("activity_only"):
            return render(r, "activity_rows.html", {"activity": activity, "page": page})
    if page == "History":
        from .history import search_history
        month = today.strftime("%Y-%m")
        history = search_history(q, priority_lines)
        return render(r, "home.html", locals())
    if page == "Daily":
        from zoneinfo import ZoneInfo
        today = datetime.now(ZoneInfo("Asia/Manila")).date()
        try:
            day = date.fromisoformat(q["day"]) if "day" in q else today
        except ValueError:
            raise Http404
        if not 1900 <= day.year <= 9998:
            raise Http404
        month = day.strftime("%Y-%m")
        if r.method == "POST":
            return adjust_daily_entry(r, day)
        previous_day = day - timedelta(days=1)
        next_day = day + timedelta(days=1)
        logs = list(Entry.objects.filter(date=day, sheet__owner__is_staff=False)
                    .select_related("sheet", "client").order_by("client__name", "pk"))
        grouped = {}
        for entry in logs:
            entry.version = entry_version(entry)
            grouped.setdefault(entry.sheet.owner_id, []).append(entry)

        def split_time(rows):
            minutes = sum(e.minutes for e in rows)
            billed = sum(e.minutes for e in rows if e.billable)
            return duration(minutes), duration(billed), duration(minutes - billed)

        by_client = defaultdict(list)
        for entry in logs:
            by_client[entry.client].append(entry)
        client_rows = [(client, *split_time(rows)) for client, rows in by_client.items()]
        from .activity import presence_state
        from django.utils import timezone as clock
        active_timers = list(RunningTimer.objects.filter(owner__is_staff=False,work_date=day).select_related("owner","client"))
        working = {t.owner_id for t in active_timers}
        on_leave = dict(LeaveRequest.objects.filter(status="Approved",start__lte=day,end__gte=day).values_list("employee_id","half_day"))
        presence = dict(Presence.objects.values_list("employee_id","seen"))
        daily_rows = []
        for employee in User.objects.filter(is_staff=False).select_related("profile").order_by("first_name", "username"):
            rows = grouped.get(employee.pk, [])
            if employee.is_active or rows:
                goal = getattr(getattr(employee,"profile",None),"daily_hours",None)
                if employee.pk in on_leave:
                    employee.day_status = "Half-day leave" if on_leave[employee.pk] else "On leave"
                    goal = goal/2 if goal and on_leave[employee.pk] else None
                elif employee.pk in working:
                    employee.day_status = "Timer running"
                elif day==today:
                    seen = presence.get(employee.pk)
                    employee.day_status = presence_state((clock.now()-seen).total_seconds()/60 if seen else None)
                else:
                    employee.day_status = "Logged" if rows else "No time"
                employee.target = goal
                employee.progress = round(100*sum(e.minutes for e in rows)/(60*goal)) if goal else 0
                daily_rows.append((employee, rows, *split_time(rows)))
        team_total, team_billable, team_internal = split_time(logs)
        total_minutes=sum(e.minutes for e in logs)
        share=round(100*sum(e.minutes for e in logs if e.billable)/total_minutes) if total_minutes else 0
        logged = len(grouped)
        average=duration(round(total_minutes/logged)) if logged else "—"
        breakdown=[(client,round(100*sum(e.minutes for e in rows)/total_minutes) if total_minutes else 0,split_time(rows)[0]) for client,rows in by_client.items()]
        breakdown.sort(key=lambda item:-item[1])
        return render(r, "home.html", locals())
    try:
        first = datetime.strptime(
            q.get("month", today.strftime("%Y-%m")), "%Y-%m"
        ).date()
        if not 1900 <= first.year <= 9998:
            raise Http404
        day = (
            date.fromisoformat(q["day"])
            if "day" in q
            else today if today.replace(day=1) == first else first
        )
        if day.replace(day=1) != first:
            day = first
        cid = int(q.get("client", 0))
        iid = int(q.get("invoice", 0))
        edit = int(q.get("edit", 0))
    except ValueError:
        raise Http404
    month = first.strftime("%Y-%m")
    prev = first - timedelta(days=1)
    nxt = (first + timedelta(days=32)).replace(day=1)
    if page in business.PAGES:
        try:
            return business.workspace(r,page,month,first,prev,nxt,nav,admin_groups,page_title)
        except (ValueError, KeyError) as ex:
            messages.error(r, str(ex))
            return redirect(f"/?page={page}&month={month}")
    if page == "Priorities" or (not u.is_staff and page in ("Dashboard", "Time")):
        from zoneinfo import ZoneInfo
        local_day = datetime.now(ZoneInfo("Asia/Manila")).date()
        if page == "Dashboard" and not u.is_staff:
            saved = Entry.objects.filter(sheet__owner=u, date=local_day).aggregate(n=Sum("minutes"))["n"] or 0
            target = Profile.objects.filter(user=u).values_list("daily_hours", flat=True).first()
            daily_summary = dict(day=local_day, logged=duration(saved), goal=target,
                                 percent=min(100, saved * 100 // (target * 60)) if target else 0,
                                 left=duration(target * 60 - saved) if target and saved < target * 60 else "")
            daily_summary["requests"] = WorksheetRequest.objects.filter(employee=u).order_by("due","month")
            for reminder in daily_summary["requests"]:
                reminder.period = datetime.strptime(reminder.month, "%Y-%m").strftime("%B %Y")
                reminder.days_left = (reminder.due - local_day).days
            if r.method == "GET" and "daily_only" in q:
                return render(r, "my_daily.html", {"daily_summary": daily_summary})
        if page == "Priorities" and (u.is_staff or manager):
            try:
                note_day = date.fromisoformat(q.get("priorities", local_day.isoformat()))
            except ValueError:
                raise Http404
            recipients = User.objects.filter(is_staff=False, is_active=True).order_by("first_name")
            assignments = Priority.objects.all()
            if manager:
                assignments = assignments.filter(assigned_by=u).filter(Q(client=None) | Q(client__members=u)).distinct()
            if r.method == "GET" and q.get("tab") == "completed":
                if not u.is_staff:
                    raise PermissionDenied
                from django.core.paginator import Paginator
                from django.db.models.functions import TruncDate
                history_form = CompletionSearch(q)
                results = []
                if history_form.is_valid():
                    filters = history_form.cleaned_data
                    records = PriorityDone.objects.select_related("employee", "marked_by", "priority__client")
                    if filters["employee"]:
                        records = records.filter(employee=filters["employee"])
                    if filters["customer"]:
                        records = records.filter(priority__client=filters["customer"])
                    if filters["finished"]:
                        records = records.annotate(local_date=TruncDate("completed_at", tzinfo=ZoneInfo("Asia/Manila"))).filter(local_date=filters["finished"])
                    for record in records.order_by(F("completed_at").desc(nulls_last=True), "-pk").iterator():
                        record.label = dict(priority_lines(record.priority)).get(record.task_key, "Original task text unavailable")
                        if filters["search"].casefold() in record.label.casefold():
                            results.append(record)
                history = Paginator(results, 25).get_page(q.get("index"))
                params = q.copy()
                params.pop("index", None)
                history_query = params.urlencode()
                return render(r, "home.html", locals())
            if r.method == "POST" and r.POST.get("action") in ("reassign", "mark_done"):
                keys = ["priority_id","recipient"]
                if r.POST["action"] == "reassign":
                    keys.append("destination")
                if any(not r.POST.get(k,"").isdecimal() or len(r.POST[k])>18 for k in keys):
                    raise Http404
                with transaction.atomic():
                    eligible_tasks = assignments.filter(day__lte=local_day)
                    if note_day != local_day:
                        eligible_tasks = eligible_tasks.filter(day=note_day)
                    note = get(eligible_tasks, pk=r.POST.get("priority_id"))
                    source = get(recipients, pk=r.POST.get("recipient"))
                    key = r.POST.get("task_key")
                    if note.recipient_id and note.recipient_id != source.pk:
                        raise Http404
                    if key not in dict(priority_lines(note)):
                        raise Http404
                    if note.client_id:
                        recipients = recipients.filter(client=note.client)
                        if not recipients.filter(pk=source.pk).exists():
                            raise PermissionDenied
                    if r.POST["action"] == "mark_done":
                        PriorityDone.objects.get_or_create(priority=note, employee=source, task_key=key,
                                                           defaults={"marked_by":u})
                        target = source
                        messages.success(r, f"Marked complete for {source.get_full_name() or source.username}.")
                    else:
                        if not note.recipient_id or PriorityDone.objects.filter(priority=note).exists():
                            raise PermissionDenied
                        target = get(recipients.exclude(pk=source.pk), pk=r.POST.get("destination"))
                        note.recipient = target
                        note.position = 2147483647
                        note.notified_at = datetime.now(ZoneInfo("Asia/Manila"))
                        note.save(update_fields=["recipient","position","notified_at"])
                        messages.success(r, f"Reassigned to {target.get_full_name() or target.username}.")
                return redirect(f"/?page=Priorities&month={month}&priorities={note_day}&progress={target.pk}#progress-{target.pk}")
            status_data = task_progress(note_day, local_day, recipients, assignments)
            if r.method == "GET" and "progress_only" in q:
                return render(r, "progress.html", status_data)
            if note_day == local_day:
                scheduled_tasks = assignments.filter(day__gt=local_day).select_related(
                    "recipient","client").order_by("day","position","pk")
            editable = Q(day=note_day)
            pending_ids = {row["note"].pk for row in status_data["progress"] if not row["done"]}
            if note_day == local_day:
                editable |= Q(pk__in=pending_ids)
            daily_tasks = assignments.filter(editable).select_related("client", "assigned_by").order_by("position", "day", "pk")
            expanded = q.get("show", "")
            invalid = None
            if r.method == "POST":
                target = r.POST.get("recipient", "")
                if target == "team":
                    recipient = None
                elif target.isdecimal() and len(target) < 19:
                    recipient = get(recipients, pk=int(target))
                else:
                    raise Http404
                if r.POST.get("action") in ("save_reminder", "remove_reminder"):
                    if not u.is_staff:
                        raise PermissionDenied
                    model = EmployeeReminder if recipient else TeamReminder
                    scope = {"employee": recipient} if recipient else {"pk": 1}
                    body = r.POST.get("reminder", "").strip()
                    if r.POST["action"] == "remove_reminder":
                        model.objects.filter(**scope).delete()
                        messages.success(r, "Reminder removed.")
                    elif body and len(body) <= 2000:
                        defaults = {"body":body, "author":u}
                        if not model.objects.filter(**scope,body=body).exists():
                            defaults["notified_at"] = datetime.now(ZoneInfo("Asia/Manila"))
                        model.objects.update_or_create(**scope, defaults=defaults)
                        messages.success(r, "Reminder saved.")
                    else:
                        messages.error(r, "Enter a reminder of up to 2,000 characters.")
                    return redirect(f"/?page=Priorities&month={month}&priorities={note_day}&show={target}#group-{target}")
                task_id = r.POST.get("priority_id", "")
                if task_id and (not task_id.isdecimal() or len(task_id) > 18):
                    raise Http404
                task = get(daily_tasks, recipient=recipient, pk=int(task_id)) if task_id else None
                action = r.POST.get("action")
                if action in ("move_up", "move_down", "move_first") and task:
                    with transaction.atomic():
                        # Only reorder tasks in this recipient's active list. Managers
                        # can move their own tasks within their existing slots.
                        scope = Q(day__lte=note_day) if note_day == local_day else Q(day=note_day)
                        ordered = list(Priority.objects.filter(scope, recipient=recipient)
                                       .order_by("position", "day", "pk"))
                        visible = set(daily_tasks.filter(recipient=recipient, pk__in=pending_ids)
                                      .values_list("pk", flat=True))
                        if task.pk not in visible:
                            raise Http404
                        slots = [i for i, row in enumerate(ordered) if row.pk in visible]
                        movable = [ordered[i] for i in slots]
                        index = movable.index(task)
                        dest = 0 if action == "move_first" else index + (1 if action == "move_down" else -1)
                        if 0 <= dest < len(slots) and index != dest:
                            movable.insert(dest, movable.pop(index))
                            for slot, item in zip(slots, movable):
                                ordered[slot] = item
                            changed = []
                            for rank, item in enumerate(ordered):
                                if item.position != rank:
                                    item.position = rank
                                    changed.append(item)
                            Priority.objects.bulk_update(changed, ["position"])
                    return redirect(f"/?page=Priorities&month={month}&priorities={note_day}&show={target}#group-{target}")
                submitted = PriorityForm(recipient, r.POST, actor=u, start_day=task.day if task else note_day, auto_id=f"task_{target}_{task_id}_%s")
                if action=="stop_series" and task and task.series_key:
                    Priority.objects.filter(series_key=task.series_key,assigned_by=task.assigned_by,
                        recipient=recipient,day__gt=max(task.day,local_day),prioritydone__isnull=True).delete()
                    messages.success(r,"Future uncompleted occurrences removed.")
                elif action == "clear_priority" and task:
                    task.delete()
                    messages.success(r, "Task removed.")
                elif action != "priority":
                    raise Http404
                elif submitted.is_valid():
                    values = submitted.cleaned_data
                    mode=values.pop("repeat")
                    until=values.pop("until")
                    lines = [v.strip() for v in values.pop("body").splitlines() if v.strip()]
                    with transaction.atomic():
                        if task:
                            original_key = next(priority_lines(task))[0]
                            task.body = lines.pop(0)
                            for field, value in values.items():
                                setattr(task, field, value)
                            task.save(update_fields=["body", *values])
                            new_key = next(priority_lines(task))[0]
                            if original_key != new_key:
                                # Keep existing shared-task checkmarks when revising the original.
                                marked = PriorityDone.objects.filter(priority=task)
                                marked.filter(task_key=original_key).exclude(
                                    employee_id__in=marked.filter(task_key=new_key).values("employee_id")
                                ).update(task_key=new_key)
                        for line in lines:
                            from uuid import uuid4
                            key=str(uuid4()) if mode else ""
                            for scheduled in occurrence_days(note_day,mode,until):
                                copy=dict(values)
                                if copy.get("due_date"):
                                    copy["due_date"]+=scheduled-note_day
                                Priority.objects.create(day=scheduled,recipient=recipient,body=line,assigned_by=u,series_key=key,**copy)
                    messages.success(r, "Priorities saved.")
                else:
                    invalid = (recipient, task)
                if not invalid:
                    return redirect(f"/?page=Priorities&month={month}&priorities={note_day}&show={target}#group-{target}")
                expanded = target
            grouped_tasks = defaultdict(list)
            for task in daily_tasks:
                grouped_tasks[task.recipient_id].append(task)
            reminders = dict(EmployeeReminder.objects.values_list("employee_id", "body")) if u.is_staff else {}
            team_body = (TeamReminder.objects.filter(pk=1).values_list("body", flat=True).first() or "") if u.is_staff else ""
            editors = []
            for person in [None, *recipients]:
                key = str(person.pk) if person else "team"
                name = (person.get_full_name() or person.username) if person else "Team"
                tasks = grouped_tasks[person.pk if person else None]
                tasks.sort(key=lambda t: t.pk not in pending_ids)
                dated = [t for t in tasks if t.pk in pending_ids]
                for index, row in enumerate(dated, 1):
                    row.rank = index
                    row.day_count = len(dated)
                rows = []
                for note in [*tasks, None]:
                    initial = dict(importance=note.importance,client=note.client_id, link=note.link, body=note.body, due_date=note.due_date, due_time=note.due_time) if note else {}
                    form = submitted if invalid == (person, note) else PriorityForm(
                        person, actor=u, start_day=note_day, initial=initial, auto_id=f"task_{key}_{note.pk if note else 'new'}_%s")
                    rows.append((note, form))
                editors.append((key, name, rows, len(tasks), reminders.get(person.pk, "") if person else team_body))
            return render(r, "home.html", locals())
        elif not u.is_staff:
            if r.POST.get("action") in ("priority", "clear_priority", "save_reminder", "remove_reminder"):
                raise PermissionDenied
            notes = Priority.objects.filter(day__lte=local_day).filter(
                Q(recipient=None) | Q(recipient=u)
            ).filter(Q(client=None) | Q(client__members=u)).select_related("client").distinct().order_by("recipient_id", "position", "day", "pk")
            done = set(PriorityDone.objects.filter(employee=u, priority__day__lte=local_day)
                       .values_list("task_key", flat=True))
            task = r.POST.get("task_key") if r.POST.get("action") == "complete_priority" else None
            pending = []
            matched = False
            for note in notes:
                note.tasks = []
                for key, line in priority_lines(note):
                    if task == key:
                        with transaction.atomic():
                            if not Priority.objects.filter(pk=note.pk, recipient_id=note.recipient_id).exists():
                                raise PermissionDenied
                            PriorityDone.objects.get_or_create(employee=u, priority=note, task_key=key)
                        done.add(key)
                        matched = True
                    if key not in done:
                        note.tasks.append((key, line))
                if note.tasks:
                    pending.append(note)
            reminder = EmployeeReminder.objects.select_related("author__profile").filter(employee=u).first()
            if reminder and not reminder.author_id:
                reminder.author = User.objects.filter(is_staff=True, is_active=True).order_by("pk").first()
            team_reminder = TeamReminder.objects.select_related("author__profile").filter(pk=1).first()
            visible_reminders = [item for item in (team_reminder, reminder) if item]
            milestone = None
            if page == "Dashboard":
                zone = ZoneInfo("Asia/Manila")
                checks = PriorityDone.objects.filter(employee=u)
                count = checks.filter(
                    completed_at__gte=datetime.combine(first, datetime.min.time(), tzinfo=zone),
                    completed_at__lt=datetime.combine(nxt, datetime.min.time(), tzinfo=zone),
                ).count()
                cleared = not pending and (matched or checks.filter(
                    completed_at__gte=datetime.combine(local_day, datetime.min.time(), tzinfo=zone)
                ).exists())
                milestone = {"count": count, "cleared": cleared, "month": first}
            notes = pending
            tomorrow = local_day + timedelta(days=1)
            due_tomorrow = [note for note in pending if note.due_date == tomorrow]
            if r.POST.get("action") == "complete_priority" and not matched:
                raise PermissionDenied
            if matched or ("notes_only" in q and r.method == "GET"):
                return render(r, "notes.html", {"milestone": milestone, "notes": notes, "local_day": local_day, "visible_reminders": visible_reminders, "due_tomorrow": due_tomorrow, "tomorrow": tomorrow})
    clients = Client.objects.order_by("pk")
    if not u.is_staff:
        clients = clients.filter(members=u)
    running = timer.active(u)
    if running:
        elapsed = int((timer.timezone.now() - running.started).total_seconds())
    profile = Profile.objects.filter(user=u).first() or Profile(user=u)
    if page == "Profile":
        bank = finance.bank(profile)
        editing = (
            r.method == "POST"
            or "edit_profile" in q
            or not (profile.title or profile.bio or profile.photo or bank)
        )
        profile_form = finance.ProfileForm(
            r.POST if r.method == "POST" else None,
            r.FILES if r.method == "POST" else None,
            instance=profile,
            initial=bank,
        )
        if r.method == "POST" and profile_form.is_valid():
            profile_form.save()
            messages.success(r, "Profile saved.")
            return redirect(f"/?page=Profile&month={month}")
        return render(r, "home.html", locals())
    if page == "Employees":
        people = User.objects.filter(is_staff=False).select_related("profile", "employee_identity").order_by("first_name")
        person = (
            get(people, pk=int(q["person"])) if q.get("person", "").isdigit() else None
        )
        pref = Preferences.objects.filter(pk=1).first() or Preferences(pk=1)
        if person and "bank" in q:
            if not u.is_staff:
                raise PermissionDenied
            bank = finance.bank(Profile.objects.filter(user=person).first())
            revealed = r.method == "POST" and r.POST.get("action") == "reveal"
            return render(r, "bank.html", locals())
        employee_form = team.EmployeeForm(instance=person)
        recipient_form = team.RecipientForm(instance=pref)
        if r.method == "POST":
            if r.POST.get("action") == "recipient":
                recipient_form = team.RecipientForm(r.POST, instance=pref)
                if recipient_form.is_valid():
                    recipient_form.save()
                    messages.success(r, "Worksheet recipient saved.")
                    return redirect(r.get_full_path())
            elif r.POST.get("action") == "employee":
                employee_form = team.EmployeeForm(r.POST, instance=person)
                if employee_form.is_valid():
                    with transaction.atomic():
                        team.save_employee(employee_form,u)
                    messages.success(r, "Employee saved.")
                    return redirect(f"/?page=Employees&month={month}")
        return render(r, "home.html", locals())
    mail_enabled = team.settings.WORKSHEET_SMTP_ENABLED
    if page in ("Worksheets", "Review"):
        recipient = Preferences.objects.values_list("recipient", flat=True).first()
    if r.method == "POST" and r.POST.get("action") == "send":
        if not mail_enabled or page not in ("Worksheets", "Invoices"):
            raise PermissionDenied
        try:
            if page == "Invoices":
                invoice = get(Invoice, pk=iid, number__isnull=False)
                field = forms.EmailField(max_length=254)
                try:
                    recipient = field.clean(r.POST.get("to"))
                except forms.ValidationError:
                    messages.error(r, "Enter a valid recipient email address.")
                    return redirect(r.get_full_path())
                sent = team.send_invoice(invoice, recipient)
            else:
                if not recipient:
                    raise PermissionDenied
                owner_id = (
                    u.pk if page == "Worksheets" else int(r.POST.get("owner") or 0)
                )
                owned = get(Sheet, owner_id=owner_id, month=month)
                response = pdf.worksheet(
                    owned.owner, first, owned, owned.entry_set.all()
                )
                sent = team.send_worksheet(owned.owner, month, recipient, response)
        except OSError:
            sent = False
        if sent:
            messages.success(r, "Email sent to " + recipient)
        else:
            messages.error(r, "Delivery failed. Check the mail settings and try again.")
        return redirect(r.get_full_path())
    if r.method == "POST":
        try:
            with transaction.atomic():
                destination = change(r, month, clients)
                if page == "Dashboard" and not u.is_staff and r.POST.get("action") in ("log","start_timer","stop_timer","cancel_timer"):
                    destination = destination.replace("?page=Time", "?page=Dashboard")
            if r.POST.get("action") == "submit":
                r.session["worksheet_submitted"] = month
            return redirect(destination)
        except (ValueError, KeyError) as ex:
            messages.error(r, str(ex))
            return redirect(r.get_full_path())
    just_submitted = page == "Worksheets" and r.session.pop("worksheet_submitted", None) == month
    sheets = Sheet.objects.filter(month=month)
    sheet = sheets.filter(owner=u).first()
    entries = Entry.objects.filter(sheet__month=month).select_related(
        "sheet__owner", "client", "line__invoice"
    )
    if page == "Dashboard":
        if finance_access:
            open_payouts=Invoice.objects.filter(number__isnull=False,paid_at=None).select_related("client").prefetch_related("line_set","cashentry_set").order_by("-issued","-pk")
            open_payouts=[bill for bill in open_payouts if bill.total>0]
        if not u.is_staff:
            entries = entries.filter(sheet__owner=u)
            by_day = {}
            salary_notice = sheet
            if first == local_day.replace(day=1) and (not sheet or sheet.status == "Draft"):
                salary_notice = Sheet.objects.filter(
                    owner=u, month=prev.strftime("%Y-%m"), paid_at__isnull=True,
                    status__in=["Submitted", "Approved"]
                ).first()
        bars = team.rollup(entries)
        stats = [
            ("Total time", total(entries)),
            ("Billable", total(e for e in entries if e.billable)),
            (
                "Awaiting approval",
                total(e for e in entries if e.sheet.status == "Submitted"),
            ),
        ]
        if u.is_staff:
            limits = [finance.usage(c, entries) for c in clients if c.hour_limit]
            samples = team.sample_sheets()
            team_rows = []
            for person in User.objects.filter(is_staff=False).order_by("first_name"):
                subset = [e for e in entries if e.sheet.owner_id == person.pk]
                team_rows.append(
                    (
                        person,
                        total(subset),
                        total(e for e in subset if e.billable),
                        subset[0].sheet.status if subset else "No time",
                    )
                )
        entries = list(entries[:12])
        if u.is_staff:
            for e in entries:
                if e.sheet.status in ("Draft", "Returned", "Submitted") and not e.sheet.paid_at and not hasattr(e, "line"):
                    e.version = entry_version(e)
                    e.edit_hours, e.edit_minutes = divmod(e.minutes, 60)
                    e.choices = recent_clients(e.sheet.owner, e.client_id).order_by("name")
    elif page == "Review":
        from .activity import MANILA
        request_today = datetime.now(MANILA).date()
        outstanding = outstanding_employees(month)
        requests = WorksheetRequest.objects.filter(month=month, employee__in=outstanding).select_related("employee").order_by("due","employee__first_name")
        sheets = sheets.filter(owner__is_staff=False).select_related("owner").order_by("-status", "owner__first_name")
        if q.get("person", "").isdigit():
            sheets = sheets.filter(owner_id=q["person"])
            if "pdf" in q:
                selected = get(sheets)
                return pdf.document(
                    pdf.worksheet(
                        selected.owner, first, selected, selected.entry_set.all()
                    ),
                    q,
                )
        previous = Sheet.objects.filter(month__lt=month)
        if q.get("person", "").isdigit():
            previous = previous.filter(owner_id=q["person"])
        older_months = (
            previous.order_by("-month").values_list("month", flat=True).distinct()
        )
        paid_total = due_total = Decimal("0.00")
        from django.db.models import Max
        stamps=dict(Event.objects.filter(sheet__in=sheets,detail__startswith="submit").values("sheet_id").annotate(last=Max("when")).values_list("sheet_id","last"))
        for record in sheets:
            record.submitted_on=stamps.get(record.pk)
            record.grouped = pdf.worksheet_groups(record.entry_set.select_related("client"))
            record.pay = finance.payroll(record)
            if record.paid_at:
                paid_total += Decimal(record.pay["total"])
            elif record.status == "Approved":
                due_total += Decimal(record.pay["total"])
    elif page in ("Time", "Worksheets"):
        if page == "Worksheets" and "pdf" not in q:
            history = list(Sheet.objects.filter(owner=u, month__lt=month).order_by("-month"))
            subtotals = defaultdict(list)
            summary = (Entry.objects.filter(sheet__owner=u, sheet__month__lt=month)
                       .values("sheet_id", "client_id", "client__name")
                       .annotate(minutes_total=Sum("minutes")).order_by("client__name"))
            for row in summary:
                subtotals[row["sheet_id"]].append((row["client__name"], row["minutes_total"]))
            for old in history:
                parts = subtotals[old.pk]
                old.client_times = [(name, duration(n)) for name, n in parts]
                old.month_total = duration(sum(n for _, n in parts))
        entries = entries.filter(sheet__owner=u)
        if "pdf" in q:
            return pdf.document(pdf.worksheet(u, first, sheet, entries), q)
        if page == "Worksheets":
            grouped = pdf.worksheet_groups(entries)
        if edit:
            entry = get(entries, pk=edit)
            day = entry.date
            hours, minutes = divmod(entry.minutes, 60)
        day_minutes = defaultdict(int)
        for item in entries:
            day_minutes[item.date.isoformat()] += item.minutes
        by_day = {k: duration(v) for k, v in day_minutes.items()}
        if page == "Time" and not u.is_staff:
            from .activity import month_points
            days = [first + timedelta(days=i) for i in range((nxt-first).days)]
            values = [day_minutes.get(d.isoformat(), 0) for d in days]
            count = sum(v > 0 for v in values)
            personal_stats = dict(person=u, count=count,
                trend=month_points(days, values, max(480, max(values)), local_day),
                average=duration(round(sum(values)/count)) if count else "—",
                other=total(e for e in entries if not e.billable))
        correction = None
        if sheet and sheet.status == "Returned":
            correction = (
                sheet.event_set.filter(detail__startswith="return ")
                | sheet.event_set.filter(detail__startswith="reopen ")
            ).last()
        daily = total(e for e in entries if e.date == day)
        monthly = total(entries)
        bill = total(e for e in entries if e.billable)
        if page=="Worksheets":
            internal_total = total(e for e in entries if not e.billable)
            workdays = len({e.date for e in entries})
            missing_links = sum(not e.link for e in entries)
        groups = [
            (c, total(entries.filter(client=c)))
            for c in Client.objects.filter(entry__in=entries).distinct()
        ]
    elif page == "ClientInfo":
        client = get(clients, pk=cid) if cid else None
        if client or "new" in q:
            form = ClientForm(instance=client)
            if client and client.monthly_flat_fee is not None:
                form.initial["monthly_flat_fee"] = client.retainer
            form.fields["members"].label_from_instance = lambda member: member.get_full_name() or member.username
        else:
            clients = clients.order_by("name").prefetch_related("members")
    elif page in ("Clients", "Billing"):
        if page == "Billing":
            clients = clients.exclude(method="Internal")
        if u.is_staff and "new" in q:
            return redirect(f"/?page=ClientInfo&new&month={month}")
        if page == "Clients" and u.is_staff:
            monthly_time = overview.monthly_time(first, clients.filter(pk=cid) if cid else clients)
        if page == "Clients" and u.is_staff and not cid:
            all_time = q.get("scope") == "all"
            report = overview.report(clients, None if all_time else month)
            rate_table = overview.rate_table(month)
            rate_form = overview.RateForm()
            return render(r, "home.html", locals())
        client = get(clients, pk=cid) if cid else clients.first()
        if not u.is_staff:
            entries = entries.filter(sheet__owner=u)
        entries = entries.filter(client=client)
        if u.is_staff and client:
            limit = finance.usage(client, entries)
            archive = Invoice.objects.filter(client=client).order_by("-issued", "-pk")
            summary = finance.totals(archive, client.currency)
        if u.is_staff and client and client.method != "Internal":
            client_invoices = Invoice.objects.filter(
                client=client, month=month
            ).order_by("-pk")
            if client.method == "Hourly":
                has_retainer = client_invoices.filter(method="Flat fee").exists()
                ready = list(eligible(client, month))
                ready_time = total(ready)
                step = client.increment or 1
                estimate = money(
                    sum(
                        money(
                            client.rate * ((e.minutes + step - 1) // step) * step / 60,
                            client.currency,
                        )
                        for e in ready
                    ),
                    client.currency,
                )
                waiting_sheets = (
                    sheets.filter(entry__client=client, entry__billable=True,owner__is_staff=False)
                    .exclude(status="Approved")
                    .select_related("owner")
                    .distinct()
                )
                create_available = bool(ready)
            else:
                has_hourly = client_invoices.filter(method="Hourly").exists()
                create_available = not client_invoices.exclude(method="Manual").exists()
        stats = [
            ("All time", total(entries)),
            ("Billable", total(e for e in entries if e.billable)),
        ] + [
            (s, total(e for e in entries if e.state == s))
            for s in ["Submitted", "Approved", "Invoiced"]
        ]
        data = defaultdict(int)
        for e in entries:
            data[e.sheet.owner.get_full_name(), e.task] += e.minutes
        breakdown = [(a, b, duration(n)) for (a, b), n in data.items()]
    elif page == "Invoices":
        manual_clients=clients.exclude(method="Internal").order_by("name")
        sender_defaults = InvoiceSender.objects.filter(pk=1).first()
        sender_form = SenderForm(instance=sender_defaults, prefix=None, auto_id="default_%s")
        invoices = Invoice.objects.filter(month=month).order_by("-pk")
        lookup=q.get("reference","").strip()
        if lookup:
            invoices=Invoice.objects.filter(Q(reference__icontains=lookup)|Q(number__icontains=lookup)|Q(previous_number__icontains=lookup)).order_by("-issued","-pk")
        invoices=invoices.select_related("client").prefetch_related("line_set","cashentry_set")
        summary = finance.totals(invoices)
        if q.get("filter") == "pending":
            invoices = invoices.filter(number__isnull=False, paid_at=None)
        elif q.get("filter") == "paid":
            invoices = invoices.filter(paid_at__isnull=False)
        options = []
        pending = []
        for c in clients.exclude(method="Internal"):
            available = list(eligible(c, month))
            if c.method == "Flat fee":
                if not Invoice.objects.filter(
                    month=month, client=c
                ).exclude(method="Manual").exists():
                    options.append((c, f"{c.retainer} monthly flat fee" if c.retainer else "Manual retainer"))
            elif available:
                options.append((c, total(available)))
            waiting = [
                e
                for e in entries
                if e.client_id == c.pk and e.billable and not e.sheet.owner.is_staff and e.sheet.status != "Approved"
            ]
            if c.method == "Hourly" and waiting and not Invoice.objects.filter(client=c, month=month, method="Flat fee").exists():
                pending.append((c, total(waiting)))
        previous_ready = (
            Entry.objects.filter(
                Q(sheet__status="Approved") | Q(sheet__owner__is_staff=True),
                client__method="Hourly",
                billable=True,
                line=None,
            )
            .filter(~retainer_month())
            .exclude(sheet__month=month)
            .order_by("-sheet__month")
            .values_list("sheet__month", flat=True)
            .first()
        )
        if iid:
            inv = get(Invoice, pk=iid)
            month = inv.month
            if "pdf" in q:
                return pdf.document(pdf.invoice(inv, "preview" in q), q)
            digits = -money(0,inv.currency).as_tuple().exponent
            form = InvoiceForm(instance=inv)
    return render(r, "home.html", locals())


def csrf_failure(request, reason=""):
    from django.views.csrf import csrf_failure as default_failure

    # Never retry a rejected POST. A second submit can arrive after login
    # rotates the CSRF token and the browser has accepted the new session.
    if request.path == "/login/" and request.method == "POST":
        if request.user.is_authenticated:
            return redirect("/")
        messages.info(request, "Your sign-in page expired. Please sign in again.")
        return redirect("/login/")
    return default_failure(request, reason=reason)
