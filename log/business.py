"""Owner-only cash reports in PHP. Transfers contribute only their fees."""
import calendar
import csv
import os
import uuid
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
from . import wallets
from .finance import cipher, payroll
from .models import (BankAccount, ChartAccount, CashEntry, FinanceChange, FinanceFile, Invoice,
                     Sheet, Subscription, money)

LINKS = [
    ("Finance","Overview","chart"), ("Income","Income","bill"), ("Expenses","Expenses","bill"), ("Ledger","All transactions","cal"),
    ("Renewals","Subscriptions","cal"), ("Prepaids","Prepaids & installments","bill"), ("Banks","Banks & transfers","Clients"),
    ("Accounts","Chart of accounts","bill"), ("Reports","Reports","Invoices"),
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
    if not salary and source.installments:
        return
    key = {"payroll" if salary else "invoice":source}
    if not source.paid_at:
        CashEntry.objects.filter(**key,void=False).update(void=True)
        return
    if salary:
        value = Decimal(source.paid_summary["total"])
        data = dict(kind="Expense", title=f"{source.owner.get_full_name()} · {source.month}",
                    category="Salaries Expense",currency="PHP",amount=value,php=value)
    else:
        data = dict(kind="Income",title=f"{source.client} · {source.number}",
                    category="Client payments",currency=source.currency,amount=source.gross_total,
                    commission=source.payout_fees,fee=source.bank_fee_php,
                    php=source.gross_total-source.payout_fees if source.currency=="PHP" else None)
    record, _ = CashEntry.objects.get_or_create(**key,void=False,defaults=dict(
        day=source.paid_at.astimezone(MANILA).date(), **data))
    return record


def import_paid():
    for model,field in [(Invoice,"invoice_id"),(Sheet,"payroll_id")]:
        ids = CashEntry.objects.filter(void=False, **{field+"__isnull":False}).values(field)
        for row in model.objects.filter(paid_at__isnull=False).exclude(pk__in=ids):
            linked_payment(row)


CODE_BASE = {"Asset":1000, "Liability":2000, "Equity":3000,
             "Income":4000, "Expense":5000, "Transfer":9000}


def next_account_code(kind):
    # Called inside the finance workspace's immediate transaction.
    # Reserve archived and custom codes too, including codes used by other types.
    used = set(ChartAccount.objects.values_list("code", flat=True))
    base = CODE_BASE[kind]
    for step in (100, 10, 1):
        for number in range(base, base+1000, step):
            if str(number) not in used:
                return str(number)
    suffix = 1
    while f"{base}-{suffix}" in used:
        suffix += 1
    return f"{base}-{suffix}"


def prepare_chart():
    # Initialize after restore too, including older backups with free-text categories.
    if ChartAccount.objects.exists():
        if not ChartAccount.objects.filter(kind="Expense",name__iexact="Accounting fees").exists():
            code = "5550" if not ChartAccount.objects.filter(code="5550").exists() else next_account_code("Expense")
            ChartAccount.objects.create(code=code,kind="Expense",name="Accounting fees")
        return
    CashEntry.objects.filter(payroll__isnull=False,category="Employee payroll").update(category="Salaries Expense")
    defaults = [
        ("1000","Asset","Cash and bank accounts"),
        ("2000","Liability","Credit cards payable"),
        ("3000","Equity","Owner capital"),
        ("4000","Income","Client payments"),
        ("4900","Income","Other income"),
        ("5000","Expense","Salaries Expense"),
        ("5100","Expense","Software subscriptions"),
        ("5200","Expense","Bank & transfer fees"),
        ("5300","Expense","Platform fees"),
        ("5400","Expense","Internet and utilities"),
        ("5500","Expense","Marketing"),
        ("5550","Expense","Accounting fees"),
        ("5900","Expense","Other expenses"),
        ("9000","Transfer","Bank transfer"),
    ]
    known = set()
    accounts = []
    for code,kind,name in defaults:
        known.add((kind,name))
        accounts.append(ChartAccount(code=code,name=name,kind=kind,
            automatic=code in {"4000","5000","5100","5200","5300","9000"}))
    for kind,name in CashEntry.objects.values_list("kind","category").distinct().order_by("kind","category"):
        if name and (kind,name) not in known:
            accounts.append(ChartAccount(code=f"L{len(accounts):04}",kind=kind,name=name))
    ChartAccount.objects.bulk_create(accounts)


class ChartForm(forms.ModelForm):
    class Meta:
        model=ChartAccount
        fields=["code","name","kind","archived"]
        labels={"code":"Account code","name":"Account name","kind":"Account type"}

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        obj=self.instance
        self.original=obj.name
        self.fields["code"].required=False
        self.fields["code"].widget.attrs["placeholder"]="Automatic on save"
        if not obj.pk:
            self.fields["code"].widget=forms.HiddenInput()

        if obj.pk and (obj.automatic or CashEntry.objects.filter(kind=obj.kind,category=obj.name).exists()):
            self.fields["kind"].disabled=True
        if obj.automatic:
            self.fields["name"].disabled=self.fields["archived"].disabled=True

    def clean_code(self):
        return self.cleaned_data["code"].upper() or self.instance.code

    def clean(self):
        data=super().clean()
        if data.get("kind") and "code" in data and not data["code"]:
            data["code"]=next_account_code(data["kind"])
        if ChartAccount.objects.exclude(pk=self.instance.pk).filter(
                kind=data.get("kind"),name__iexact=data.get("name")).exists():
            self.add_error("name","This account name is already in use for this type.")
        return data


class BankForm(forms.ModelForm):
    def clean(self):
        data=super().clean()
        if data.get("wallet"):
            if data.get("currency")=="PHP" or data.get("is_credit_card"):
                raise forms.ValidationError("Use a non-PHP wallet separate from credit cards.")
            if data.get("balance_date") and data["balance_date"]>localday():
                raise forms.ValidationError("Use a balance through today or earlier.")
            if self.instance.pk and self.instance.cashentry_set.filter(void=False).exclude(currency=data.get("currency")).exists():
                raise forms.ValidationError("Existing entries use another currency. Use a separate wallet.")
        if self.instance.pk and self.instance.wallet and self.instance.cashentry_set.exists():
            if not data.get("wallet") or data.get("currency")!=self.instance.currency:
                raise forms.ValidationError("Keep the wallet type and currency for its transaction history.")
            if self.instance.balance_date and (not data.get("balance_date") or data["balance_date"]<self.instance.balance_date):
                raise forms.ValidationError("Keep or advance the wallet snapshot date.")
        if self.instance.pk and self.instance.cashentry_set.filter(card_plan__isnull=False).exists():
            if not data.get("is_credit_card") or data.get("currency") != "PHP":
                raise forms.ValidationError("Keep this account as a PHP credit card while it has installment history.")
        if (data.get("statement_balance") is None) != (data.get("balance_date") is None):
            raise forms.ValidationError("Provide both a statement balance and its date, or leave both blank.")
        return data

    def clean_last_four(self):
        digits=self.cleaned_data["last_four"]
        if digits and (len(digits)!=4 or not digits.isdigit()):
            raise forms.ValidationError("Enter four digits.")
        return digits

    class Meta:
        model = BankAccount
        fields = ["provider","name","currency","last_four","is_credit_card","wallet","statement_balance","balance_date","archived"]
        widgets = {"balance_date":forms.DateInput(attrs={"type":"date"})}
        labels = {"name":"Account nickname","provider":"Bank or wallet","last_four":"Last four digits only"}


class PlanForm(forms.ModelForm):
    next_due = forms.DateField(label="Next due date", widget=forms.DateInput(attrs={"type":"date"}))
    expected_due = forms.DateField(widget=forms.HiddenInput)

    class Meta:
        model = Subscription
        fields = ["vendor","owner_name","account","currency","amount","frequency","starts","state"]
        widgets = {"starts":forms.DateInput(attrs={"type":"date"})}
        labels = {"starts":"First renewal","amount":"Usual charge"}

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        plan = self.instance
        if not plan.pk:
            self.fields.pop("next_due")
            self.fields.pop("expected_due")
            return
        self.fields["starts"].disabled = True
        self.fields["starts"].label = "Original first renewal"
        self.paid = paid_cycles(plan.pk)
        self.current_due = next_unpaid(plan, self.paid)
        self.initial.update(next_due=self.current_due, expected_due=self.current_due)

    def clean(self):
        data = super().clean()
        amount = data.get("amount")
        if amount is not None and (amount<=0 or amount!=money(amount,data.get("currency"))):
            self.add_error("amount","Use a positive amount in the selected currency.")
        if data.get("starts") and not 1900 <= data["starts"].year <= 9998:
            self.add_error("starts","Check the year.")
        plan = self.instance
        if not plan.pk or self.errors:
            return data
        if data["expected_due"] != self.current_due:
            raise forms.ValidationError("The next renewal changed. Reload this plan before saving.")
        new = data["next_due"]
        if new == self.current_due and data["frequency"] == plan.frequency:
            return data
        if not 1900 <= new.year <= 9998:
            self.add_error("next_due","Check the year.")
            return data
        # A schedule change never moves, relinks, or obscures a paid cycle.
        if any(period >= min(new, self.current_due).replace(day=1) for _,period in self.paid):
            self.add_error("next_due","Choose a date after the last paid billing month. Paid cycles cannot be moved.")
            return data
        # Close the previous schedule at the last paid date. Rescheduling
        # across several months must not create phantom charges in the gap.
        segments = plan.schedule or [[plan.starts.isoformat(), plan.frequency, None]]
        start, interval, _ = segments[-1]
        history = segments[:-1]
        if date.fromisoformat(start) < self.current_due:
            history.append([start, interval, self.current_due.isoformat()])
        # Even if the first payment is still outstanding, keep the original
        # start date on file and only change the schedule going forward.
        plan.schedule = [*history, [new.isoformat(), data["frequency"], None]]
        return data


def converted_fee(form,data,inv):
    fee=data.get("fee") or Decimal(0)
    if not fee or inv.currency=="PHP":
        return fee
    rate=data.get("fee_rate")
    if not rate:
        form.add_error("fee_rate","Enter the confirmed PHP rate to convert the bank fee.")
        return Decimal(0)
    return money(fee/rate,inv.currency)


class PayoutForm(forms.Form):
    version = forms.CharField(widget=forms.HiddenInput)
    labels = {"platform":"Platform fee", "withdrawal":"Withdrawal fee", "other":"Other deductions"}

    def __init__(self, invoice, entry, data):
        super().__init__(data)
        self.invoice, self.entry = invoice, entry
        self.gross = invoice.gross_total
        self.token = f"{invoice.revision}-{entry.pk if entry else 0}-{entry.revision if entry else 0}"
        self.initial["version"] = self.token
        for key,label in self.labels.items():
            old=invoice.deductions.get(key,{})
            self.fields[key]=forms.DecimalField(label=label,min_value=0,max_digits=16,decimal_places=4,
                initial=old.get("value",invoice.platform_fee if key=="platform" else 0))
            self.fields[key+"_unit"]=forms.ChoiceField(label=label+" type",
                choices=[("fixed","Fixed · "+invoice.currency),("percent","% of invoice total")],
                initial=old.get("unit","fixed"))
        if entry:
            self.fields["account"]=forms.ModelChoiceField(BankAccount.objects.filter(
                Q(archived=False)|Q(pk=entry.account_id)),required=False,initial=entry.account_id)

            if invoice.currency!="PHP":
                wallets.fields(self,entry,invoice)
                self.fields["php"]=forms.DecimalField(label="Actual PHP received after deductions, before bank fee",
                    min_value=0,decimal_places=2,max_digits=16,initial=entry.php,required=False)

        if invoice.currency!="PHP":
            self.fields["fee_rate"]=forms.DecimalField(label=f"Bank fee conversion · PHP per {invoice.currency}",
                initial=invoice.bank_fee_rate,required=False,min_value=Decimal("0.00000001"),max_digits=20,decimal_places=8)
        self.fields["fee"]=forms.DecimalField(label="Bank fee (PHP)",
            initial=entry.fee if entry else invoice.bank_fee_php,required=False,
            min_value=0,decimal_places=2,max_digits=16)

    def clean(self):
        d=super().clean()
        d["fee"]=d.get("fee") or Decimal(0)
        if d.get("version")!=self.token:
            raise forms.ValidationError("Payment changed. Reload before saving.")
        if self.errors:
            return d
        self.details={}
        self.total=Decimal(0)
        for key in self.labels:
            value,unit=d[key],d[key+"_unit"]
            amount=money(self.gross*value/100 if unit=="percent" else value,self.invoice.currency)
            if (unit=="fixed" and value!=amount) or (unit=="percent" and value>100):
                self.add_error(key,"Check the currency precision or percentage.")
            self.details[key]=dict(value=str(value),unit=unit,amount=str(amount))
            self.total+=amount
        bank=converted_fee(self,d,self.invoice)
        if self.total+bank>=self.gross:
            raise forms.ValidationError("Deductions must leave a positive payout.")
        if self.entry:
            wallets.value(self,d,self.entry.day,self.invoice.currency,self.gross-self.total,self.invoice,row=self.entry)
        if d.get("php")==0:
            self.add_error("php","Enter a positive payout or leave blank until confirmed.")
        return d

    def save(self):
        inv,row=self.invoice,self.entry
        inv.deductions=self.details
        inv.revision+=1
        inv.bank_fee_rate=self.cleaned_data.get("fee_rate")
        inv.bank_fee_php=self.cleaned_data["fee"]
        inv.save(update_fields=["deductions","revision","bank_fee_php","bank_fee_rate"])
        if row:
            row.wallet_rate=self.cleaned_data.get("wallet_rate")
            row.in_snapshot=self.cleaned_data.get("in_snapshot",False)
            row.commission=self.total
            row.php=inv.gross_total-inv.payout_fees if inv.currency=="PHP" else self.cleaned_data["php"]
            row.account=self.cleaned_data["account"]
            row.fee=self.cleaned_data["fee"]
            row.revision+=1
            row.save()


VAT_FIELDS = ("vat_mode","vat_override","supplier_tin","invoice_ref","vat_claimable")


class PaymentForm(forms.ModelForm):
    revision = forms.IntegerField(widget=forms.HiddenInput)
    class Meta:
        model = CashEntry
        fields = ["kind","day","title","category","account","destination",
                  "currency","amount","php","fee","reimbursable","notes",*VAT_FIELDS]
        widgets = {"day":forms.DateInput(attrs={"type":"date"}),
                   "notes":forms.Textarea(attrs={"rows":2})}
        labels = {"vat_mode":"VAT treatment","vat_override":"Exact VAT in invoice currency (optional)",
                  "vat_claimable":"Mark as claimable input VAT","supplier_tin":"Supplier TIN",
                  "invoice_ref":"Supplier invoice number","title":"Description","amount":"Original amount","day":"Payment date",
                  "php":"Actual PHP amount before separate fees","fee":"Separate bank fee (PHP)"}

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        row = self.instance
        options=ChartAccount.objects.filter(kind=row.kind).filter(Q(archived=False)|Q(name=row.category))
        self.fields["category"]=forms.ChoiceField(choices=[("","Select a category")]+[
            (item.name,f"{item.code} · {item.name}") for item in options])
        self.initial["revision"] = row.revision
        if not row.payroll_id:
            wallets.fields(self,row,row.invoice)
        if row.kind == "Expense" and not row.pk and not row.payroll_id:
            from .installments import date_input
            self.fields["submission"] = forms.UUIDField(widget=forms.HiddenInput, initial=uuid.uuid4, required=False)
            self.fields["prepay"] = forms.BooleanField(label="Prepaid expense", required=False)
            self.fields["start"] = date_input("Service starts", required=False)
            self.fields["end"] = date_input("Service ends (inclusive)", required=False)
        self.fields["kind"].disabled=True
        if row.kind!="Expense" or row.payroll_id:
            self.fields.pop("reimbursable")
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
            self.fields["php"].label="PHP received before bank fee"
            if row.currency!="PHP":
                self.fields["fee_rate"]=forms.DecimalField(label=f"Bank fee conversion · PHP per {row.currency}",
                    initial=row.invoice.bank_fee_rate,required=False,min_value=Decimal("0.00000001"),max_digits=20,decimal_places=8)
        if row.payroll_id or (row.invoice_id and row.currency=="PHP"):
            self.fields["php"].disabled=True
        self.fields["php"].required=False
        if row.kind!="Expense" or row.payroll_id or row.invoice_id:
            for name in VAT_FIELDS:
                self.fields.pop(name)
        elif row.vat_mode=="excluded":
            # Stored amounts include VAT. Restore the original net input on edits.
            self.initial["amount"]=row.amount-row.vat_amount

    def clean(self):
        d=super().clean()
        row=self.instance
        from .installments import locked, check_service
        if locked(row):
            raise forms.ValidationError("This ledger entry is locked by its purchase schedule.")
        if d.get("prepay"):
            if not d.get("submission"):
                raise forms.ValidationError("Reload the expense form before posting a prepaid purchase.")
            if not d.get("account"):
                self.add_error("account", "Choose the payment account.")
            try:
                check_service(d.get("start"), d.get("end"), d.get("day"))
            except ValueError as exc:
                raise forms.ValidationError(str(exc))
        if d.get("revision")!=row.revision:
            raise forms.ValidationError("Record changed. Reload before editing.")
        day=d.get("day")
        if day and not date(1900,1,1)<=day<=localday():
            self.add_error("day","Use a posted payment date, up to today in Manila.")
        amount=d.get("amount")
        if amount is None:
            return d
        if row.subscription_id and day:
            if row.pk and day != row.day:
                self.add_error("day","The original subscription payment date cannot be changed.")
            elif not row.pk and (not row.renewal or day.replace(day=1) != row.renewal.replace(day=1)):
                self.add_error("day","Use a payment date in the renewal month.")
        if amount<=0 or money(amount,d.get("currency"))!=amount:
            self.add_error("amount","Use a positive amount with valid currency precision.")
        if row.invoice_id and converted_fee(self,d,row.invoice)+row.commission>=amount:
            self.add_error("fee","Deductions must leave a positive payout.")
        if d.get("fee",0)<0:
            self.add_error("fee","Enter zero or a positive fee.")
        if "vat_mode" in self.fields and amount>0 and d.get("currency"):
            mode=d.get("vat_mode")
            cur=d["currency"]
            tax=d.get("vat_override")
            if row.pk and row.vat_mode and "vat_mode" not in self.data:
                raise forms.ValidationError("Reload this payment before changing its VAT details.")
            if mode in ("included","excluded"):
                if tax is None:
                    tax=money(amount*12/(112 if mode=="included" else 100),cur)
                gross=amount+tax if mode=="excluded" else amount
                if tax<=0 or tax>=gross or money(tax,cur)!=tax:
                    self.add_error("vat_override","Use the positive VAT shown on the invoice, below the total.")
                    return d
                d["amount"]=amount=gross
            else:
                tax=Decimal(0)
                d["vat_override"]=None
                d["vat_claimable"]=False
            row.vat_amount=tax
            row.vat_php=tax if cur=="PHP" else money((d.get("php") or 0)*tax/amount,"PHP")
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
        if not self.errors:
            wallets.value(self,d,day,d.get("currency"),amount-row.commission,row.invoice,row.kind=="Transfer",row)
            row.wallet_rate=d.get("wallet_rate")
            row.in_snapshot=d.get("in_snapshot",False)
            if row.wallet_rate and row.vat_amount:
                row.vat_php=money(row.vat_amount*row.wallet_rate,"PHP")
        if d.get("php") is None or d["php"]<0 or (not d["php"] and amount!=row.commission):
            self.add_error("php","Enter the posted peso value.")
        if row.pk and row.subscription_id:
            # Allow receipt, category and note updates without changing the
            # booked charge. A missing PHP conversion can still be supplied.
            for field in ("currency", "amount", "fee", "php"):
                original = getattr(row, field)
                if field=="php" and row.wallet_rate and d.get("account")==row.account:
                    continue
                if original is not None and field in d and d[field] != original:
                    self.add_error(field, "The posted subscription payment cannot be changed.")
        return d


def paid_cycles(plan_id=None):
    # Older entries may point at a later renewal. Trust the posted expense
    # month, scoped to its subscription, without rewriting the stored link.
    rows = CashEntry.objects.filter(kind="Expense", void=False, subscription__isnull=False)
    if plan_id is not None:
        rows = rows.filter(subscription_id=plan_id)
    return {(pk, day.replace(day=1)) for pk,day in rows.values_list("subscription_id","day")}


def occurrences(plan, through, *, include_inactive=False):
    if plan.state != "Active" and not include_inactive:
        return
    segments = plan.schedule or [[plan.starts.isoformat(), plan.frequency, None]]
    for start, interval, stop in segments:
        anchor = date.fromisoformat(start)
        end = min(through,date.fromisoformat(stop)-timedelta(days=1)) if stop else through
        months = (end.year-anchor.year)*12 + end.month-anchor.month
        for offset in range(0, months+1, interval):
            due = month_shift(anchor, offset)
            if due <= end:
                yield due


def next_unpaid(plan, posted):
    return next((d for d in occurrences(plan,date.max,include_inactive=True)
                 if (plan.pk,d.replace(day=1)) not in posted), None)


def fmt(value):
    return f"{value:,.2f}" if value is not None else "Pending"


def cash_summary(rows, *, basis="posted", book=None):
    income=Decimal(0)
    exchange=Decimal(0)
    revenue=defaultdict(Decimal)
    costs=defaultdict(Decimal)
    missing=0
    for row in rows:
        if row.php is None:
            costs["Bank & transfer fees"]+=row.bank_fee
            missing+=1
            continue
        if row.kind=="Income":
            revenue[row.category]+=row.php
            for label,value in row.fee_parts.items():
                revenue[row.category]+=value
                costs[label]+=value
        elif row.kind=="Expense":
            if not ((basis == "accrual" and hasattr(row, "prepaid")) or
                    (basis == "cash" and (hasattr(row, "card_plan") or hasattr(row, "bill_line")))):
                costs[row.category]+=row.php
        elif basis == "cash" and (hasattr(row, "settles_due") or hasattr(row, "card_bill") or hasattr(row,"remittance")):
            costs["Card payments"] += row.php
        exchange+=row.wallet_fx
        costs["Bank & transfer fees"]+=row.bank_fee
    if basis == "accrual":
        for label, value in book["adjustments"].items():
            costs[label] += value
        for label, value in book["allocations"].items():
            costs[label] += value
        costs["Installment interest"] += book["interest"]
        costs["Installment fees"] += book["fees"]
    income=sum(revenue.values(),Decimal(0))
    spent=sum(costs.values(),Decimal(0))
    parts=[(k,fmt(v),round(100*v/spent,2) if spent else 0) for k,v in sorted(
        costs.items(),key=lambda pair:-pair[1]) if v]
    return dict(income=income,spent=spent,net=income-spent+exchange,exchange=exchange,revenue=sorted(revenue.items()),parts=parts,missing=missing)


def vat_summary(entries):
    rows=[e for e in entries if e.kind=="Expense" and not e.payroll_id and not e.void]
    paid=sum((e.vat_php for e in rows),Decimal(0))
    claimable=sum((e.vat_php for e in rows if e.vat_claimable),Decimal(0))
    return dict(paid=paid,claimable=claimable,other=paid-claimable,
                missing=sum(not e.vat_mode for e in rows),
                entries=[e for e in rows if e.vat_mode in ("included","excluded")])


def download_csv(rows,month):
    response=HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"]=f'attachment; filename="Business-{month}.csv"'
    response.write("\ufeff")
    writer=csv.writer(response)
    writer.writerow(["Date","Type","Description","Category","Account","Currency","Amount",
                     "PHP amount","Bank fee PHP","Platform fee PHP","Withdrawal fee PHP","Other deductions PHP","Net impact PHP","Wallet accounting rate","PHP transfer deposit","Realized FX gain or loss",
                     "Supplier TIN","Supplier invoice number","VAT treatment","VAT in original currency",
                     "VAT paid PHP","Marked claimable PHP"])
    def safe(value):
        text=str(value or "")
        return "'"+text if text.lstrip().startswith(("=","+","-","@")) else text
    for e in rows:
        writer.writerow([e.day,e.kind,safe(e.title),safe(e.category),safe(e.account),e.currency,
                         e.amount,e.php,e.bank_fee,*(e.fee_parts.get(label,0) if e.php is not None else "" for label in ("Platform fees","Withdrawal fees","Other deductions")),e.impact,e.wallet_rate,e.php if e.kind=="Transfer" else "",e.wallet_fx,
                         safe(e.supplier_tin),safe(e.invoice_ref),e.get_vat_mode_display() if e.kind=="Expense" else "",
                         e.vat_amount,e.vat_php,e.vat_php if e.vat_claimable else 0])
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
    if kind=="account":
        return ChartForm(data,instance=get(ChartAccount,pk=pk) if pk else ChartAccount())
    if kind=="bank":
        obj=get(BankAccount,pk=pk) if pk else BankAccount()
        return BankForm(data,instance=obj)
    if kind=="plan":
        obj=get(Subscription.objects.select_for_update(),pk=pk) if pk else Subscription(starts=today)
        form=PlanForm(data,instance=obj)
    else:
        if pk:
            obj=get(CashEntry.objects.select_for_update(),pk=pk,void=False,installment=0)
        else:
            obj=CashEntry(kind=kind,day=min(today,first.replace(day=calendar.monthrange(first.year,first.month)[1])),
                          category="Bank transfer" if kind=="Transfer" else "",fee=0)
            if kind=="Transfer":
                obj.title="Wise withdrawal"
                obj.currency="USD"
            if "plan" in r.GET:
                sub=get(Subscription.objects.select_for_update(),pk=r.GET["plan"],state="Active")
                due=date.fromisoformat(r.GET["due"])
                if due not in occurrences(sub,today+timedelta(days=366)):
                    raise Http404
                obj=CashEntry(kind="Expense",title=sub.vendor,category="Software subscriptions",
                              amount=sub.amount,currency=sub.currency,account=sub.account if sub.account and not sub.account.archived else None,
                              subscription=sub,renewal=due,day=due)
        form=PaymentForm(data,instance=obj)
        if "prepay" in form.fields and "prepay" in r.GET:
            form.initial["prepay"] = True
        if "destination" in form.fields:
            form.fields["destination"].queryset=BankAccount.objects.filter(Q(archived=False)|Q(pk=obj.destination_id))
    form.fields["account"].queryset=BankAccount.objects.filter(Q(archived=False)|Q(pk=obj.account_id))
    return form


def subscription_costs(active, today):
    """Annualize each recurring price at its original frequency before rounding."""
    from .models import ExchangeRate

    period = today.strftime("%Y-%m")
    foreign = {p.currency for p in active if p.amount} - {"PHP"}
    rates = {"PHP": Decimal(1)}
    rate_dates = {}
    if foreign:
        # Reporting rates are units per USD. Use pairs from the same month.
        saved = defaultdict(dict)
        for month, code, units in ExchangeRate.objects.filter(
                month__lte=period, currency__in=foreign | {"PHP"}, units__gt=0
        ).values_list("month","currency","units"):
            saved[month][code] = units
        for month in sorted(saved, reverse=True):
            units = saved[month]
            if "PHP" in units:
                units["USD"] = Decimal(1)
                for code in foreign.intersection(units).difference(rates):
                    rates[code] = units["PHP"] / units[code]
                    rate_dates[code] = date.fromisoformat(month+"-01").strftime("%b %Y")
        # A recorded expense supplies a direct PHP rate if no reporting pair exists.
        for code in foreign.difference(rates):
            payment = CashEntry.objects.filter(kind="Expense", currency=code, void=False,
                day__lte=today, php__gt=0, amount__gt=0, commission=0
            ).order_by("-day","-pk").values_list("php","amount","day").first()
            if payment:
                rates[code] = payment[0] / payment[1]
                rate_dates[code] = payment[2].strftime("%b %d, %Y")

    missing = sorted(foreign.difference(rates))
    annual = monthly = None
    if not missing:
        total = sum((plan.amount * rates[plan.currency] * (12 // plan.frequency)
                     for plan in active if plan.amount), Decimal(0))
        annual, monthly = money(total,"PHP"), money(total/12,"PHP")
    return dict(monthly=monthly, annual=annual, missing=missing, period=period,
                rate_dates=sorted(rate_dates.items()))


def pending_renewals(plans, posted, start, end):
    return sorted(((due,plan) for plan in plans for due in occurrences(plan,end)
                   if start <= due and (plan.pk,due.replace(day=1)) not in posted),
                  key=lambda item:item[0])


def renewal_status(plan, today, horizon):
    if plan.state != "Active":
        return plan.state
    if not plan.next_due:
        return "Active"
    if plan.next_due < today:
        return "Overdue"
    if plan.next_due == today:
        return "Due today"
    if plan.next_due <= horizon:
        return "Upcoming"
    first = date.fromisoformat(plan.schedule[0][0]) if plan.schedule else plan.starts
    return "Scheduled" if first > today else "Active"


def payables(upcoming, first, today):
    from .overview import SAMPLES, ExchangeRate
    current = first == today.replace(day=1)
    sheets = Sheet.objects.filter(status="Approved", paid_at=None, owner__is_staff=False)
    if not current:
        sheets = sheets.filter(month=first.strftime("%Y-%m"))
    salaries = []
    salary_total = Decimal(0)
    missing = 0
    for sheet in sheets.select_related("owner").prefetch_related("entry_set").order_by("month","owner__first_name"):
        pay = payroll(sheet)
        salaries.append((sheet,pay))
        if pay["ready"]:
            salary_total += Decimal(pay["total"])
        else:
            missing += 1
    rates = {(r.month,r.currency):r.units for r in ExchangeRate.objects.all()}
    samples = False
    due_total = future_total = Decimal(0)
    renewals = []
    for due,plan in upcoming:
        period = due.strftime("%Y-%m")
        amount = plan.amount
        if plan.currency != "PHP":
            def units(currency):
                nonlocal samples
                if currency == "USD":
                    return Decimal(1)
                if (period,currency) not in rates and currency in SAMPLES:
                    samples = True
                return rates.get((period,currency),SAMPLES.get(currency))
            src = units(plan.currency)
            amount = money(plan.amount*units("PHP")/src,"PHP") if src else None
        renewals.append((due,plan,amount))
        if amount is None:
            missing += 1
        elif due <= today:
            due_total += amount
        else:
            future_total += amount
    return dict(current=current,salaries=salaries,salary_total=salary_total,renewals=renewals,
                due=due_total,future=future_total,total=salary_total+due_total+future_total,
                missing=missing,samples=samples)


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
    from . import installments
    base=f"/?page={page}&month={month}"
    if page == "Prepaids":
        return installments.workspace(r, locals())
    if page != "Renewals":
        import_paid()
        prepare_chart()
    if page=="Expenses" and "documents" in q and r.method=="GET":
        from . import expense_docs
        if "preview" in q:
            return expense_docs.preview(q["preview"], q)
        if "zip" in q:
            return expense_docs.expense_zip(first, all_months=q["zip"]=="all")
        library=expense_docs.library(q,first)
        any_files=FinanceFile.objects.filter(entry__kind="Expense", entry__void=False).exists()
        month_has_files=FinanceFile.objects.filter(entry__kind="Expense",entry__void=False,entry__day__gte=first,entry__day__lt=nxt).exists()
        page_title="Expense documents"
        return render(r,"expense_documents.html",locals())
    if "receipt" in q:
        from .receipts import payments
        return payments(r,nav,admin_groups,month)
    if "payout" in q:
        inv=get(Invoice,pk=q["payout"],number__isnull=False)
        if inv.installments:
            return redirect(f"/?page=Ledger&receipt={inv.pk}")
        entry=get(CashEntry,invoice=inv,void=False) if inv.paid_at else None
        form=PayoutForm(inv,entry,r.POST if r.method=="POST" else None)
        back=f"/?page=Invoices&month={inv.month}&invoice={inv.pk}"
        places=max(0,-money(0,inv.currency).as_tuple().exponent)
        if r.method=="POST" and form.is_valid():
            form.save()
            audit(u,f"Edited payment details for invoice {inv.number}")
            messages.success(r,"Payment details saved.")
            return redirect(back)
        return render(r,"payout.html",locals())
    kind=q.get("add")
    if kind and kind not in ("account","bank","plan","Income","Expense","Transfer"):
        raise Http404
    pk=q.get("record")
    if pk and not pk.isdecimal():
        raise Http404
    action=r.POST.get("action")
    if r.method=="POST" and action!="save":
        if action in ("close_account","restore_account") and page=="Banks":
            closing = action=="close_account"
            bank=get(BankAccount.objects.select_for_update(),pk=r.POST["account"],archived=not closing)
            if r.POST.get("confirm")!="yes":
                raise ValueError("Confirm the account change first.")
            bank.archived=closing
            bank.save(update_fields=["archived"])
            label="Closed" if closing else "Restored"
            audit(u,f"{label} account #{bank.pk} · {bank}")
            messages.success(r,f"{label} {bank}. Transaction history and statements are preserved.")
            if closing and Subscription.objects.filter(account=bank,state="Active").exists():
                messages.warning(r,"Review subscriptions using this account and choose a new payment method.")
        elif action=="statement":
            account=get(BankAccount,pk=r.POST["account"])
            attach(r,month,account=account)
        elif action=="remove":
            doc=get(FinanceFile,pk=r.POST["document"])
            if hasattr(doc, "cardstatement") or hasattr(doc, "agreement_for") or (doc.entry_id and installments.locked(doc.entry)):
                raise ValueError("Schedule documents are protected.")
            audit(u,"Removed file "+doc.name)
            doc.delete()
            return redirect(r.get_full_path())
        elif action=="void":
            obj=get(CashEntry.objects.select_for_update(),pk=r.POST["entry"],void=False,invoice=None,payroll=None)
            if installments.locked(obj):
                raise ValueError("Cannot void a purchase or payment linked to a schedule.")
            obj.void=True
            obj.save(update_fields=["void"])
            audit(u,f"Voided #{obj.pk} {obj.title}")
        else:
            raise Http404
        return redirect(base)
    if kind:
        form=forms_for(r,kind,pk,first,today)
        obj=form.instance
        if isinstance(obj, CashEntry) and installments.locked(obj) and r.method == "GET":
            if hasattr(obj,"remittance"):
                bill = obj.remittance.statement
                return redirect(f"/?page=Prepaids&statement={bill.pk}&month={bill.month}")
            if hasattr(obj,"card_bill"):
                return redirect(f"/?page=Prepaids&statement={obj.card_bill.pk}&month={obj.card_bill.month}")
            source = obj.settles_due.plan.purchase_id if hasattr(obj, "settles_due") else obj.pk
            return redirect(f"/?page=Prepaids&month={month}&purchase={source}")
        if r.method=="POST" and form.is_valid():
            if isinstance(obj,CashEntry):
                if form.cleaned_data.get("prepay"):
                    previous = installments.PrepaidExpense.objects.filter(submission=form.cleaned_data["submission"]).first()
                    if previous:
                        messages.info(r, "This expense was already posted.")
                        return redirect(f"/?page=Prepaids&month={month}&purchase={previous.purchase_id}")
                if obj.subscription_id and not obj.pk and (
                        obj.subscription_id, obj.day.replace(day=1)) in paid_cycles(obj.subscription_id):
                    form.add_error(None, "This billing cycle already has a recorded payment.")
                    return render(r,"business.html",locals())
                obj.revision+=1
                month=obj.day.strftime("%Y-%m")
                base=f"/?page=Ledger&month={month}"
            if isinstance(form,ChartForm) and pk and form.original!=obj.name:
                from django.db.models import F
                CashEntry.objects.filter(kind=obj.kind,category=form.original).update(
                    category=obj.name,revision=F("revision")+1)
            obj.save()
            if isinstance(obj,CashEntry):
                if obj.invoice_id:
                    Invoice.objects.filter(pk=obj.invoice_id).update(bank_fee_php=obj.fee,bank_fee_rate=form.cleaned_data.get("fee_rate"))
                attach(r,month,entry=obj)
                if form.cleaned_data.get("prepay"):
                    installments.add_prepaid(u, obj, form.cleaned_data["start"], form.cleaned_data["end"],
                                             submission=form.cleaned_data["submission"])
                    base=f"/?page=Prepaids&month={month}&purchase={obj.pk}"
            audit(u,f"{'Edited' if pk else 'Added'} {kind} #{obj.pk} · {getattr(obj,'title',obj)} · {', '.join(form.changed_data)}")
            if isinstance(obj, ChartAccount):
                messages.success(r,f"Account saved with code {obj.code}.")
            else:
                messages.success(r,"Saved.")
            return redirect(base)
        return render(r,"business.html",locals())

    if page=="Renewals":
        plans=list(Subscription.objects.order_by("vendor","pk"))
        active=[p for p in plans if p.state=="Active"]
        posted=paid_cycles()
        horizon=today+timedelta(days=29)
        for plan in plans:
            plan.next_due=next_unpaid(plan,posted) if plan.state=="Active" else None
            plan.renewal_status=renewal_status(plan,today,horizon)
        upcoming=pending_renewals(active,posted,first,nxt-timedelta(days=1))
        next_30=pending_renewals(active,posted,today,horizon)
        costs=subscription_costs(active,today)
        return render(r,"business.html",locals())

    if page=="Accounts":
        chart=ChartAccount.objects.order_by("kind","code")
        account_form=ChartForm()
        by_category=defaultdict(list)
        for movement in CashEntry.objects.filter(void=False).order_by("-day","-pk"):
            by_category[(movement.kind,movement.category)].append(movement)
        for a in chart:
            a.history=by_category[(a.kind,a.name)]
            a.posted_total=sum((m.php for m in a.history if m.php is not None),Decimal(0))
        return render(r,"business.html",locals())
    periods=int(q.get("range","6")) if q.get("range") in ("3","6","12") else 6
    start=month_shift(first,1-periods)
    ledger=CashEntry.objects.filter(void=False).select_related("account","destination","invoice","payroll","prepaid","card_plan","settles_due__plan","card_bill","bill_line").prefetch_related(Prefetch("financefile_set",queryset=FinanceFile.objects.defer("encrypted"))).order_by("-day","-pk")
    if page in ("Finance","Reports","Expenses"):
        ledger = ledger.exclude(bill_line__personal=True)
    months=defaultdict(list)
    for item in ledger.filter(day__gte=start,day__lt=nxt):
        months[item.day.replace(day=1)].append(item)
    rows=months[first]
    if "csv" in q:
        return download_csv(rows,month)
    summary=cash_summary(rows)
    wallet_balances=wallets.balances(today) if page in ("Finance","Income","Expenses","Banks","Reports") else []
    wallet_moves=[e for e in rows if e.wallet_rate]
    if page in ("Finance","Reports","Expenses"):
        book=installments.month_book(first,nxt,today)
        cash=cash_summary(rows,basis="cash")
        if page=="Reports":
            accrual=cash_summary(rows,basis="accrual",book=book)
            actual_cards = [e for e in rows if e.kind=="Transfer" and
                            any(hasattr(e,key) for key in ("card_bill","remittance","settles_due"))]
            card_total = sum(e.php for e in actual_cards)
    if page in ("Reports","Expenses"):
        vat_month=vat_summary(rows)
        quarter=(first.month-1)//3+1
        qstart=first.replace(month=3*quarter-2)
        qend=month_shift(qstart,3)
        quarter_rows=ledger.filter(kind="Expense",day__gte=qstart,day__lt=qend)
        vat_quarter=vat_summary(quarter_rows)
        if "vatcsv" in q:
            return download_csv(vat_quarter["entries"],f"{first.year}-Q{quarter}-VAT")
    if page in ("Finance","Income"):
        # A dated snapshot controls holdings only. It must never suppress earnings.
        credits = list(ledger.filter(kind="Income",account__wallet=True,day__lte=today)
                       .prefetch_related(None))
        month_credits = [e for e in credits if first <= e.day < nxt]
        wallet_received = sum((e.php for e in month_credits if e.php is not None),Decimal(0))
        lifetime_received = sum((e.php for e in credits if e.php is not None),Decimal(0))
        pending_credits = [e for e in credits if e.php is None]
    missed=ledger.filter(php=None)
    if q.get("pending"):
        rows=list(missed)
    search=q.get("search","").strip()
    if search:
        rows=ledger.filter(Q(title__icontains=search)|Q(category__icontains=search)|
            Q(invoice_ref__icontains=search)|Q(supplier_tin__icontains=search)|Q(notes__icontains=search)|Q(account__name__icontains=search)|Q(account__provider__icontains=search)|
            Q(financefile__name__icontains=search)).distinct()
    for item in rows:
        item.files=list(item.financefile_set.all())
    if page=="Finance":
        rows=rows[:6]
    charts=[]
    for n in range(periods):
        day=month_shift(start,n)
        charts.append(dict(label=day.strftime("%b"),month=day.strftime("%Y-%m"),
                           cash=cash_summary(months[day],basis="cash"), **cash_summary(months[day])))
    peak=max([max(c["income"],c["spent"]) for c in charts]+[1])
    for c in charts:
        c.update(ih=round(c["income"]*170/peak),eh=round(c["spent"]*170/peak))
    accounts=BankAccount.objects.order_by("archived","name")
    for bank in accounts:
        bank.files=bank.financefile_set.defer("encrypted").filter(month=month)
    if page in ("Finance","Expenses"):
        plans=Subscription.objects.filter(state="Active").select_related("account")
        upcoming=pending_renewals(plans,paid_cycles(),first,nxt-timedelta(days=1))
        ap=payables(upcoming,first,today)
    if page=="Banks":
        active_accounts=[b for b in accounts if not b.archived]
        closed_accounts=[b for b in accounts if b.archived]
        for bank in accounts:
            bank.transactions=[e for e in rows if bank.pk in (e.account_id,e.destination_id)]
        rows=[e for e in rows if e.kind=="Transfer"]
    if page=="Expenses":
        fees=[(e,e.bank_fee+sum(e.fee_parts.values())) for e in rows
              if e.kind!="Expense" and (e.bank_fee or e.commission)]
        rows=[e for e in rows if e.kind=="Expense"]
        reimbursable=sum(e.php for e in rows if e.reimbursable and e.php is not None)
        no_receipt=sum(not e.files and not e.payroll_id for e in rows)
    if page=="Income":
        rows=[e for e in rows if e.kind=="Income"]
    if page in ("Finance","Reports","Income"):
        receivables=Invoice.objects.filter(paid_at=None,number__isnull=False).exclude(number="").select_related("client").prefetch_related("line_set").order_by("currency","-issued","-pk")
        if q.get("scope")=="month":
            receivables=receivables.filter(month=month)
        from .overview import SAMPLES, ExchangeRate
        rates={(r.month,r.currency):r.units for r in ExchangeRate.objects.all()}
        rate_notes={}
        peso=dict(due=Decimal(0),missing=0,count=0)
        receivables=[invoice for invoice in receivables if invoice.total>0]
        outstanding_by_currency=defaultdict(Decimal)
        for invoice in receivables:
            outstanding_by_currency[invoice.currency]+=invoice.expected
            factor=Decimal(1)
            if invoice.currency!="PHP":
                units={}
                for currency in ("PHP",invoice.currency):
                    if currency=="USD":
                        units[currency]=Decimal(1)
                        continue
                    key=(invoice.month,currency)
                    units[currency]=rates.get(key,SAMPLES.get(currency))
                    rate_notes[key]=(units[currency],key not in rates)
                factor=units["PHP"]/units[invoice.currency] if units[invoice.currency] else None
            if factor is None:
                peso["missing"]+=1
                continue
            invoice.peso_amount=money(invoice.expected*factor,"PHP")
            if invoice.bank_fee_php and invoice.currency!="PHP" and not invoice.bank_fee_rate:
                invoice.peso_amount-=invoice.bank_fee_php-sum(e.fee for e in invoice.installments)
                invoice.needs_fee_rate=True
            peso["count"]+=1
            peso["due"]+=invoice.peso_amount
        outstanding_by_currency=dict(outstanding_by_currency)
    changes=FinanceChange.objects.select_related("actor").order_by("-pk")[:50]
    statements=FinanceFile.objects.defer("encrypted").filter(account__isnull=False,name__icontains=search).select_related("account") if search else []
    return render(r,"business.html",locals())
