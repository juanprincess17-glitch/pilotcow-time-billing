"""Owner-only cash reports in PHP. Transfers contribute only their fees."""
import calendar
import csv
import os
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q, Prefetch
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404 as get, redirect, render
from django.utils import timezone

from .activity import MANILA
from .finance import cipher, payroll
from .models import (BankAccount, CashEntry, FinanceChange, FinanceFile, Invoice,
                     Sheet, Subscription, money)

LINKS = [
    ("Finance","Overview","chart"), ("Ledger","Income & expenses","bill"),
    ("Renewals","Subscriptions","cal"), ("Banks","Banks & transfers","Clients"),
    ("Reports","Reports","Invoices"),
]
PAGES = {v[0] for v in LINKS}


def owner(user):
    return user.is_staff and user.username == os.getenv("PILOTCOW_OWNER","admin")


def localday():
    return timezone.now().astimezone(MANILA).date()


def month_shift(day, n):
    year, index = divmod(day.year*12+day.month-1+n,12)
    return date(year,index+1,min(day.day,calendar.monthrange(year,index+1)[1]))


def linked_payment(source):
    salary = isinstance(source, Sheet)
    key = {"payroll" if salary else "invoice":source}
    if not source.paid_at:
        CashEntry.objects.filter(**key,void=False).update(void=True)
        return
    if salary:
        value = Decimal(source.paid_summary["total"])
        data = dict(kind="Expense", title=f"{source.owner.get_full_name()} · {source.month}",
                    category="Employee payroll",currency="PHP",amount=value,php=value)
    else:
        data = dict(kind="Income",title=f"{source.client} · {source.number}",
                    category="Client payments",currency=source.currency,amount=source.total,
                    commission=source.platform_fee,
                    php=source.net_receipt if source.currency=="PHP" else None)
    record, _ = CashEntry.objects.get_or_create(**key,void=False,defaults=dict(
        day=source.paid_at.astimezone(MANILA).date(), **data))
    return record


def import_paid():
    for model,field in [(Invoice,"invoice_id"),(Sheet,"payroll_id")]:
        ids = CashEntry.objects.filter(void=False, **{field+"__isnull":False}).values(field)
        for row in model.objects.filter(paid_at__isnull=False).exclude(pk__in=ids):
            linked_payment(row)


class BankForm(forms.ModelForm):
    def clean_last_four(self):
        digits=self.cleaned_data["last_four"]
        if digits and (len(digits)!=4 or not digits.isdigit()):
            raise forms.ValidationError("Enter four digits.")
        return digits

    class Meta:
        model = BankAccount
        fields = ["provider","name","currency","last_four","archived"]
        labels = {"name":"Account nickname","provider":"Bank or wallet","last_four":"Last four digits only"}


class PlanForm(forms.ModelForm):
    class Meta:
        model = Subscription
        fields = ["vendor","account","currency","amount","frequency","starts","state"]
        widgets = {"starts":forms.DateInput(attrs={"type":"date"})}
        labels = {"starts":"First renewal","amount":"Usual charge"}

    def clean(self):
        data = super().clean()
        amount = data.get("amount")
        if amount is not None and (amount<=0 or amount!=money(amount,data.get("currency"))):
            self.add_error("amount","Use a positive amount in the selected currency.")
        if data.get("starts") and not 1900 <= data["starts"].year <= 9998:
            self.add_error("starts","Check the year.")
        return data


class PaymentForm(forms.ModelForm):
    revision = forms.IntegerField(widget=forms.HiddenInput)
    class Meta:
        model = CashEntry
        fields = ["kind","day","title","category","account","destination",
                  "currency","amount","php","fee","notes"]
        widgets = {"day":forms.DateInput(attrs={"type":"date"}),
                   "notes":forms.Textarea(attrs={"rows":2})}
        labels = {"title":"Description","amount":"Original amount","day":"Payment date",
                  "php":"Actual PHP amount before separate fees","fee":"Separate bank fee (PHP)"}

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        row = self.instance
        self.initial["revision"] = row.revision
        self.fields["kind"].disabled=True
        if row.kind!="Transfer":
            self.fields.pop("destination")
        else:
            self.fields["account"].required=self.fields["destination"].required=True
            self.fields["amount"].label="Total sent including deducted fee"
            self.fields["php"].label="PHP received"
            self.fields["commission"]=forms.DecimalField(label="Fee deducted from amount sent (original currency)",min_value=0,decimal_places=4,max_digits=16,initial=row.commission)

        if row.invoice_id or row.payroll_id:
            for name in ("title","category","currency","amount"):
                self.fields[name].disabled=True
        if row.invoice_id:
            self.fields["php"].label="PHP received after platform fee"
        if row.payroll_id or (row.invoice_id and row.currency=="PHP"):
            self.fields["php"].disabled=True
        self.fields["php"].required=False

    def clean(self):
        d=super().clean()
        row=self.instance
        if d.get("revision")!=row.revision:
            raise forms.ValidationError("Record changed. Reload before editing.")
        day=d.get("day")
        if day and not date(1900,1,1)<=day<=localday():
            self.add_error("day","Use a posted payment date, up to today in Manila.")
        amount=d.get("amount")
        if amount is None:
            return d
        if amount<=0 or money(amount,d.get("currency"))!=amount:
            self.add_error("amount","Use a positive amount with valid currency precision.")
        if d.get("fee",0)<0:
            self.add_error("fee","Enter zero or a positive fee.")
        if row.kind=="Transfer":
            deducted=d.get("commission",0)
            if deducted>=amount or money(deducted,d.get("currency"))!=deducted:
                self.add_error("commission","Check the fee deducted from the amount sent.")
            row.commission=deducted
            if d.get("account") and d["account"].currency!=d.get("currency"):
                self.add_error("currency","Use the sending account currency.")
            if d.get("account")==d.get("destination"):
                self.add_error("destination","Choose a different account.")
            if d.get("destination") and d["destination"].currency!="PHP":
                self.add_error("destination","Choose a PHP destination for this withdrawal.")
        elif d.get("currency")=="PHP":
            d["php"]=money(amount-row.commission,"PHP")
        if d.get("php") is None or d["php"]<0 or (not d["php"] and amount!=row.commission):
            self.add_error("php","Enter the posted peso value.")
        return d


def occurrences(plan, through):
    if plan.state!="Active":
        return
    step=0
    while True:
        due=month_shift(plan.starts,step)
        if due>through:
            break
        yield due
        step+=plan.frequency


def fmt(value):
    return f"{value:,.2f}" if value is not None else "Pending"


def cash_summary(rows):
    income=Decimal(0)
    costs=defaultdict(Decimal)
    missing=0
    for row in rows:
        if row.php is None:
            missing+=1
            continue
        if row.kind=="Income":
            income+=row.php+row.platform_php
            costs["Platform fees"]+=row.platform_php
        elif row.kind=="Expense":
            costs[row.category]+=row.php
        costs["Bank & transfer fees"]+=row.bank_fee
    spent=sum(costs.values(),Decimal(0))
    parts=[(k,fmt(v),round(100*v/spent,2)) for k,v in sorted(
        costs.items(),key=lambda pair:-pair[1]) if v]
    return dict(income=income,spent=spent,net=income-spent,parts=parts,missing=missing)


def download_csv(rows,month):
    response=HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"]=f'attachment; filename="Business-{month}.csv"'
    response.write("\ufeff")
    writer=csv.writer(response)
    writer.writerow(["Date","Type","Description","Category","Account","Currency","Amount",
                     "PHP amount","Bank fee PHP","Platform fee PHP","Net impact PHP"])
    def safe(value):
        text=str(value or "")
        return "'"+text if text.lstrip().startswith(("=","+","-","@")) else text
    for e in rows:
        writer.writerow([e.day,e.kind,safe(e.title),safe(e.category),safe(e.account),e.currency,
                         e.amount,e.php,e.bank_fee,e.platform_php if e.php is not None else "",e.impact])
    return response


def audit(user,detail):
    FinanceChange.objects.create(actor=user,detail=detail)


def attach(r,month,entry=None,account=None):
    for f in r.FILES.getlist("files"):
        if not 0<f.size<=5*1024*1024:
            raise ValueError("Each attachment must be between 1 byte and 5 MB.")
        FinanceFile.objects.create(month=month,entry=entry,account=account,
            name=Path(f.name).name,encrypted=cipher().encrypt(f.read()))
        audit(r.user,"Attached "+f.name)


def forms_for(r,kind,pk,first,today):
    data=r.POST if r.method=="POST" else None
    if kind=="bank":
        obj=get(BankAccount,pk=pk) if pk else BankAccount()
        return BankForm(data,instance=obj)
    if kind=="plan":
        obj=get(Subscription,pk=pk) if pk else Subscription(starts=today)
        form=PlanForm(data,instance=obj)
    else:
        if pk:
            obj=get(CashEntry,pk=pk,void=False)
        else:
            obj=CashEntry(kind=kind,day=min(today,first.replace(day=calendar.monthrange(first.year,first.month)[1])),
                          category="Bank transfer" if kind=="Transfer" else "",fee=0)
            if kind=="Transfer":
                obj.title="Wise withdrawal"
                obj.currency="USD"
            if "plan" in r.GET:
                sub=get(Subscription,pk=r.GET["plan"],state="Active")
                due=date.fromisoformat(r.GET["due"])
                if due not in occurrences(sub,today+timedelta(days=366)):
                    raise Http404
                obj=CashEntry(kind="Expense",title=sub.vendor,category="Software subscriptions",
                              amount=sub.amount,currency=sub.currency,account=sub.account,
                              subscription=sub,renewal=due,day=min(due,today))
        form=PaymentForm(data,instance=obj)
        if "destination" in form.fields:
            form.fields["destination"].queryset=BankAccount.objects.filter(Q(archived=False)|Q(pk=obj.destination_id))
    form.fields["account"].queryset=BankAccount.objects.filter(Q(archived=False)|Q(pk=obj.account_id))
    return form


@transaction.atomic
def workspace(r,page,month,first,prev,nxt,nav,admin_groups,page_title):
    u=r.user
    if not owner(u):
        raise PermissionDenied
    finance_access=True
    q=r.GET
    today=localday()
    if "file" in q:
        doc=get(FinanceFile,pk=q["file"])
        from django.utils.http import content_disposition_header
        response=HttpResponse(cipher().decrypt(bytes(doc.encrypted)),content_type="application/octet-stream")
        response["Content-Disposition"]=content_disposition_header(True,doc.name)
        response["X-Content-Type-Options"]="nosniff"
        return response
    import_paid()
    base=f"/?page={page}&month={month}"
    kind=q.get("add")
    if kind and kind not in ("bank","plan","Income","Expense","Transfer"):
        raise Http404
    pk=q.get("record")
    if pk and not pk.isdecimal():
        raise Http404
    action=r.POST.get("action")
    if r.method=="POST" and action!="save":
        if action=="statement":
            account=get(BankAccount,pk=r.POST["account"])
            attach(r,month,account=account)
        elif action=="remove":
            doc=get(FinanceFile,pk=r.POST["document"])
            audit(u,"Removed file "+doc.name)
            doc.delete()
            return redirect(r.get_full_path())
        elif action=="void":
            obj=get(CashEntry,pk=r.POST["entry"],void=False,invoice=None,payroll=None)
            obj.void=True
            obj.save(update_fields=["void"])
            audit(u,f"Voided #{obj.pk} {obj.title}")
        else:
            raise Http404
        return redirect(base)
    if kind:
        form=forms_for(r,kind,pk,first,today)
        obj=form.instance
        if r.method=="POST" and form.is_valid():
            if isinstance(obj,CashEntry):
                if obj.subscription_id and CashEntry.objects.filter(
                        subscription=obj.subscription,renewal=obj.renewal,void=False).exclude(pk=obj.pk).exists():
                    raise ValueError("This renewal was already recorded.")
                obj.revision+=1
                month=obj.day.strftime("%Y-%m")
                base=f"/?page=Ledger&month={month}"
            obj.save()
            if isinstance(obj,CashEntry):
                attach(r,month,entry=obj)
            audit(u,f"{'Edited' if pk else 'Added'} {kind} #{obj.pk} · {getattr(obj,'title',obj)} · {', '.join(form.changed_data)}")
            messages.success(r,"Saved.")
            return redirect(base)
        return render(r,"business.html",locals())

    periods=int(q.get("range","6")) if q.get("range") in ("3","6","12") else 6
    start=month_shift(first,1-periods)
    ledger=CashEntry.objects.filter(void=False).select_related("account","destination","invoice","payroll").prefetch_related(Prefetch("financefile_set",queryset=FinanceFile.objects.defer("encrypted"))).order_by("-day","-pk")
    months=defaultdict(list)
    for item in ledger.filter(day__gte=start,day__lt=nxt):
        months[item.day.replace(day=1)].append(item)
    rows=months[first]
    if "csv" in q:
        return download_csv(rows,month)
    summary=cash_summary(rows)
    missed=ledger.filter(php=None)
    if q.get("pending"):
        rows=list(missed)
    search=q.get("search","").strip()
    if search:
        rows=ledger.filter(Q(title__icontains=search)|Q(category__icontains=search)|
            Q(notes__icontains=search)|Q(account__name__icontains=search)|Q(account__provider__icontains=search)|
            Q(financefile__name__icontains=search)).distinct()
    for item in rows:
        item.files=list(item.financefile_set.all())
    if page=="Finance":
        rows=rows[:6]
    charts=[]
    for n in range(periods):
        day=month_shift(start,n)
        charts.append(dict(label=day.strftime("%b"),month=day.strftime("%Y-%m"),**cash_summary(months[day])))
    peak=max([max(c["income"],c["spent"]) for c in charts]+[1])
    for c in charts:
        c.update(ih=round(c["income"]*170/peak),eh=round(c["spent"]*170/peak))
    accounts=BankAccount.objects.order_by("archived","name")
    for bank in accounts:
        bank.files=bank.financefile_set.defer("encrypted").filter(month=month)
    plans=Subscription.objects.select_related("account").order_by("vendor")
    posted=set(CashEntry.objects.filter(void=False,subscription__isnull=False).values_list("subscription_id","renewal"))
    upcoming=[]
    for plan in plans:
        for due in occurrences(plan,max(nxt-timedelta(days=1),today+timedelta(days=30))):
            if (plan.pk,due) not in posted and (first<=due<nxt or first==today.replace(day=1) and due<=today+timedelta(days=30)):
                upcoming.append((due,plan))
    upcoming.sort(key=lambda pair:pair[0])
    invoices=Invoice.objects.filter(month=month,paid_at=None,number__isnull=False)
    unpaid=[(s,payroll(s)) for s in Sheet.objects.filter(month=month,status="Approved",paid_at=None).select_related("owner")]
    changes=FinanceChange.objects.select_related("actor").order_by("-pk")[:50]
    statements=FinanceFile.objects.defer("encrypted").filter(account__isnull=False,name__icontains=search).select_related("account") if search else []
    return render(r,"business.html",locals())
