"""Owner-only statement review, inside the finance workspace transaction."""
import hashlib
import json
import re
from collections import Counter
from datetime import timedelta
from decimal import Decimal

from django import forms
from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render

from .business import audit
from .card_import import extract, KINDS
from .finance import cipher
from .models import (BankAccount, CardStatement, StatementLine, CardPaymentDue, CashEntry,
                     FinanceFile, CardRemittance, StatementRevision)


class Header(forms.Form):
    start = forms.DateField(widget=forms.DateInput(attrs={"type":"date"}))
    end = forms.DateField(widget=forms.DateInput(attrs={"type":"date"}))
    due_date = forms.DateField(widget=forms.DateInput(attrs={"type":"date"}))
    opening = forms.DecimalField(max_digits=16,decimal_places=2)
    closing = forms.DecimalField(max_digits=16,decimal_places=2)


class Item(forms.Form):
    day = forms.DateField(widget=forms.DateInput(attrs={"type":"date"}))
    label = forms.CharField(max_length=250)
    currency = forms.RegexField(r"^[A-Z]{3}$")
    amount = forms.DecimalField(min_value=Decimal(".01"),max_digits=16,decimal_places=2)
    kind = forms.ChoiceField(choices=[(k,k.title()) for k in KINDS])
    personal = forms.BooleanField(required=False)
    match = forms.CharField(required=False,widget=forms.Select)
    duplicate = forms.BooleanField(required=False)


def snapshot(bill,user,reason,meta,rows):
    record = dict(meta=meta,rows=rows,transfers=list(bill.payments.values_list("transfer_id",flat=True)))
    bill.history.create(actor=user,reason=reason,encrypted=cipher().encrypt(json.dumps(record,default=str).encode()))
    bill.version += 1
    bill.save()
    audit(user,f"Card statement #{bill.pk} v{bill.version} · {reason} · transfers {record['transfers']}")


def totals(bill):
    bill.paid = bill.transfer.php if bill.transfer_id else sum(p.transfer.php for p in bill.payments.all())
    bill.balance = 0 if bill.transfer_id else bill.closing-bill.paid
    bill.status = ("Reconciled" if bill.transfer_id else "Review" if not bill.reviewed else
                   "Credit" if bill.balance<0 else "Reconciled" if not bill.balance else
                   "Part paid" if bill.paid else "Unpaid")
    return bill


def norm(label):
    return " ".join(re.findall(r"[a-z0-9]+",label.lower()))


def candidates(bill):
    choices = {}
    charges = CashEntry.objects.filter(account=bill.card,kind="Expense",void=False,php__gt=0,
        payroll=None,invoice=None,card_plan=None).filter(Q(bill_line=None)|Q(bill_line__statement=bill))
    for e in charges.select_related("subscription"):
        choices[f"e{e.pk}"] = (e.day,e.title,e.php,e.currency,e)
    dues = CardPaymentDue.objects.filter(plan__purchase__account=bill.card,plan__confirmed=True,
        payment=None).filter(Q(bill_line=None)|Q(bill_line__statement=bill))
    for d in dues.select_related("plan__purchase"):
        choices[f"d{d.pk}"] = (d.due,d.plan.purchase.title,d.amount,"PHP",d)
    return choices


def options(row,items):
    result, likely = [], []
    for key,(when,label,amount,cur,obj) in items.items():
        if amount != row["amount"] or row["currency"] not in ("PHP",cur):
            continue
        if row["kind"] in ("payment","credit","refund"):
            continue
        if key.startswith("d") != (row["kind"]=="installment"):
            continue
        name = norm(row["label"])
        names = [norm(label)]
        tag = ""
        if key.startswith("d"):
            tag = f" · installment {obj.number}"
        elif obj.subscription_id:
            names.append(norm(obj.subscription.vendor))
            tag = " · subscription"
        gap = abs((when-row["day"]).days)
        if gap <= (35 if key.startswith("d") else 5) and any(n and (n==name or len(n)>=4 and n in name) for n in names):
            likely.append((gap,key))
        result.append((key,f"{label}{tag} · {when} · {cur} · {key}"))
    likely.sort()
    return result, likely[0][1] if likely and (len(likely)==1 or likely[0][0]<likely[1][0]) else ""


def persist(bill,user,meta,rows,items,reason):
    if bill.reviewed and not reason:
        raise ValueError("Enter a reason for the correction.")
    if not meta["start"]<=meta["end"]<=meta["due_date"] or meta["end"].strftime("%Y-%m")!=bill.month:
        raise ValueError("Check the dates. The statement must end in the selected month.")
    other = CardStatement.objects.filter(card=bill.card).exclude(pk=bill.pk)
    if other.filter(month=bill.month).filter(Q(reviewed=True)|Q(transfer__isnull=False)).exists():
        raise ValueError("This month already has a statement. Correct the existing record.")
    prior = other.filter(reviewed=True,month__lt=bill.month).order_by("-month").first()
    following = other.filter(reviewed=True,month__gt=bill.month).order_by("month").first()
    if prior and (prior.end>=meta["start"] or prior.closing!=meta["opening"]):
        raise ValueError("Check the period and opening balance against the preceding closing balance.")
    if following and (following.start<=meta["end"] or following.opening!=meta["closing"]):
        raise ValueError("The next statement must carry this closing balance.")
    if prior:
        # Transfers already linked to the preceding bill reappear as payment lines.
        # Compare the amounts without posting them to cash a second time.
        paid = [p.transfer for p in prior.payments.select_related("transfer")]
        credits = Counter(r["amount"] for r in rows if r["kind"]=="payment")
        if any(p.day>meta["end"] for p in paid) or Counter(p.php for p in paid)-credits:
            raise ValueError("Check payment rows against the previous statement’s linked transfers.")
    seen = set()
    for row in rows:
        key = row["match"]
        if not meta["start"]-timedelta(days=7)<=row["day"]<=meta["end"]:
            raise ValueError("A transaction falls outside the period. Check its date.")
        if key:
            if key not in dict(options(row,items)[0]) or key in seen:
                raise ValueError("Resolve duplicate or outdated matches.")
            seen.add(key)
            if row["personal"] and (key.startswith("d") or hasattr(items[key][-1],"prepaid")):
                raise ValueError("A business plan or prepaid asset cannot be marked personal here.")
        elif row["kind"] in ("purchase","installment") and not row["personal"]:
            raise ValueError("Link each business charge to an existing expense or confirmed installment.")
    if not rows or meta["opening"]+sum(r["signed"] for r in rows)!=meta["closing"]:
        raise ValueError("The calculated balance must equal the statement closing balance.")
    if bill.paid>max(meta["closing"],0) or any(p.transfer.day<meta["end"] for p in bill.payments.all()):
        raise ValueError("Correct the linked payments first.")
    if bill.transfer_id:
        if not reason or bill.transfer.php!=meta["closing"] or bill.transfer.day<meta["end"]:
            raise ValueError("Keep the linked transfer total and enter a correction reason.")
        before = list(bill.statementline_set.values("charge_id","due_id"))
        snapshot(bill,user,"Original reconciliation before correction",{"transfer":bill.transfer_id},before)
        bill.payments.create(transfer=bill.transfer)
        bill.transfer=None
    if bill.reviewed and set(bill.statementline_set.filter(due__isnull=False,settled__isnull=False)
            .values_list("due_id",flat=True)) - {int(k[1:]) for k in seen if k.startswith("d")}:
        raise ValueError("Remove the payment allocation before changing a paid installment.")
    settled = dict(bill.statementline_set.filter(due__isnull=False).values_list("due_id","settled_id"))
    bill.statementline_set.all().delete()
    for row in rows:
        key = row["match"]
        due = items[key][-1] if key.startswith("d") else None
        StatementLine.objects.create(statement=bill,charge=items[key][-1] if key.startswith("e") else None,
            due=due,amount=row["signed"],personal=row["personal"],day=row["day"],kind=row["kind"],
            settled_id=settled.get(due.pk) if due else None)
    for key,value in meta.items():
        setattr(bill,key,value)
    if bill.paid and meta["closing"]==bill.paid:
        bill.statementline_set.filter(due__isnull=False,settled=None).update(
            settled=bill.payments.order_by("transfer__day").last().transfer)
    bill.reviewed=True
    snapshot(bill,user,reason or "Statement verified",meta,rows)


def payment_options(bill,today):
    entries = CashEntry.objects.filter(kind="Transfer",void=False,currency="PHP",destination=bill.card,
        account__currency="PHP",account__is_credit_card=False,card_bill=None,remittance=None,
        settles_due=None,day__range=(bill.end,today),php__gt=0,php__lte=bill.balance)
    return [p for p in entries if p.amount-p.commission==p.php]


def payment(bill,request,today,meta,rows,reason):
    data = request.POST
    if data.get("action")=="undo":
        if not reason:
            raise ValueError("Enter a reason to unlink a payment.")
        link = get_object_or_404(bill.payments,pk=data["link"])
        StatementLine.objects.filter(settled=link.transfer).update(settled=None)
        link.delete()
        # Re-review any allocations supported by the removed partial payment.
        StatementLine.objects.filter(settled__remittance__statement=bill).update(settled=None)
        snapshot(bill,request.user,"Unlinked payment · "+reason,meta,rows)
        return
    if CardStatement.objects.filter(card=bill.card,reviewed=True,month__gt=bill.month).exists():
        raise ValueError("Apply payments to the current statement after a balance is carried forward.")
    pay = next((p for p in payment_options(bill,today) if str(p.pk)==data.get("transfer")),None)
    if not pay or not data.get("confirm"):
        raise ValueError("Choose an unused transfer up to the remaining balance and confirm.")
    pending = open_dues(bill)
    chosen = [line for line in pending if str(line.pk) in data.getlist("cover")]
    if pay.php == bill.balance and len(chosen)!=len(pending):
        raise ValueError("Verify all outstanding installments for a final payment.")
    # Earlier partial payments can cover carried installments, but never count
    # payments from a previously settled billing cycle toward a fresh charge.
    available = pay.php + bill.paid - sum(line.amount for line in
        StatementLine.objects.filter(settled__remittance__statement=bill))
    if chosen:
        oldest = min(line.statement.month for line in chosen)
        prior = CardRemittance.objects.filter(statement__card=bill.card,
            statement__month__gte=oldest,statement__month__lt=bill.month)
        available += sum(p.transfer.php for p in prior.select_related("transfer"))
        available -= sum(line.amount for line in StatementLine.objects.filter(settled__remittance__in=prior))
    if sum(line.amount for line in chosen)>available:
        raise ValueError("The payments do not cover those installments.")
    bill.payments.create(transfer=pay)
    for line in chosen:
        line.settled=pay
        line.save(update_fields=["settled"])
    snapshot(bill,request.user,f"Confirmed payment #{pay.pk} · PHP {pay.php} · dues {[x.due_id for x in chosen]}",meta,rows)


def open_dues(bill):
    return list(StatementLine.objects.filter(statement__card=bill.card,statement__reviewed=True,
        statement__month__lte=bill.month,due__isnull=False,settled=None).select_related("due__plan__purchase"))


def review(request,context):
    month,first = context["month"],context["first"]
    data = request.POST
    post = request.method=="POST"
    url = f"/?page=Prepaids&month={month}&statement="
    cards = BankAccount.objects.filter(currency="PHP",is_credit_card=True,archived=False)
    history = [totals(b) for b in CardStatement.objects.select_related("card","transfer").prefetch_related(
        "payments__transfer").order_by("-month","-pk")]
    latest = {}
    for entry in history:
        if entry.reviewed:
            if entry.card_id in latest and entry.balance>0:
                entry.status="Carried forward"
            latest.setdefault(entry.card_id,entry.month)
    ctx = dict(context,cards=cards,history=history,reviewing=True,url=url,page_title="Card reconciliation")
    key = request.GET["statement"]
    if not key:
        if post:
            try:
                card = get_object_or_404(cards,pk=data["card"])
                upload = request.FILES.get("csv")
                if not upload or upload.size>5*1024*1024:
                    raise ValueError("Select a PDF or CSV up to 5 MB.")
                raw = upload.read()
                digest = hashlib.sha256(str(card.pk).encode()+b":"+raw).hexdigest()
                for old in history:
                    if old.card_id!=card.pk:
                        continue
                    if old.digest==digest or (not old.digest and cipher().decrypt(bytes(old.file.encrypted))==raw):
                        messages.info(request,"Already imported. Opened the existing statement.")
                        return redirect(f"/?page=Prepaids&month={old.month}&statement={old.pk}")
                extract(raw,first)
                doc = FinanceFile.objects.create(account=card,month=month,name=upload.name,encrypted=cipher().encrypt(raw))
                bill = CardStatement.objects.create(card=card,file=doc,month=month,digest=digest)
                audit(request.user,f"Uploaded statement #{bill.pk} · {card} · {month}")
                return redirect(url+str(bill.pk))
            except ValueError as exc:
                messages.error(request,str(exc))
        return render(request,"business.html",ctx)
    bill = totals(get_object_or_404(CardStatement.objects.select_for_update(),pk=key,month=month))
    ctx.update(bill=bill,link=url+key)
    if bill.transfer_id and "edit" not in request.GET:
        ctx.update(legacy=True)
        return render(request,"business.html",ctx)
    if bill.reviewed:
        saved = json.loads(cipher().decrypt(bytes(bill.history.latest("pk").encrypted)))
        meta,rows,warnings = saved["meta"],saved["rows"],[]
    else:
        meta,rows,warnings = extract(cipher().decrypt(bytes(bill.file.encrypted)),first)
    if bill.transfer_id:
        meta.update(opening="0",closing=str(bill.transfer.php))
        for record,link in zip(rows,bill.statementline_set.order_by("pk")):
            record["match"]=f"d{link.due_id}" if link.due_id else f"e{link.charge_id}"
            if link.due_id:
                record["kind"]="installment"
    if post and data.get("version")!=str(bill.version):
        messages.error(request,"This statement changed. Review the latest version.")
        return redirect(url+key)
    reason = data.get("reason","").strip()[:250]
    if bill.reviewed and "edit" not in request.GET:
        if post:
            try:
                with transaction.atomic():
                    payment(bill,request,context["today"],meta,rows,reason)
                return redirect(url+key)
            except ValueError as exc:
                messages.error(request,str(exc))
        ctx.update(payment_step=True,forwarded=latest.get(bill.card_id,bill.month)>bill.month,rows=rows,dues=open_dues(bill),options=payment_options(bill,context["today"]))
        return render(request,"business.html",ctx)
    header = Header(data if post else None,initial=meta)
    items = candidates(bill)
    count = min(100,max(1,int(data["count"]))) if post else len(rows)
    forms_list,cleaned = [],[]
    for i in range(count):
        if post and data.get(f"{i}-remove"):
            continue
        initial = rows[i] if i<len(rows) else {"currency":"PHP","kind":"purchase"}
        values = ({k:v for k,v in data.items() if k.startswith(f"{i}-")}) if post else {f"{i}-{k}":v for k,v in initial.items()}
        form = Item(values,prefix=str(i))
        forms_list.append(form)
        if form.is_valid():
            row = form.cleaned_data
            choices,suggested = options(row,items)
            if post and data.get("action")=="refresh" and row["match"] not in dict(choices):
                form.data[f"{i}-match"]=row["match"]=""
            if (not post or data.get("action")=="refresh") and not row["match"] and suggested:
                form.data[f"{i}-match"]=row["match"]=suggested
            form.fields["match"].widget.choices=[("","No ledger link")]+choices
            row["signed"] = row["amount"]*(-1 if row["kind"] in ("credit","refund","payment") else 1)
            form.fields["match"].widget.attrs["aria-label"]="Ledger match for "+row["label"]
            form.key=(row["day"],norm(row["label"]),row["signed"])
            form.flag = "Personal" if row["personal"] else "Matched" if row["match"] else "Unmatched" if row["kind"] in ("purchase","installment") else "Statement"
            cleaned.append(row)
    counts = Counter(getattr(f,"key",None) for f in forms_list)
    duplicates = False
    for f in forms_list:
        if hasattr(f,"key") and counts[f.key]>1:
            f.flag="Duplicate"
            duplicates |= not f.cleaned_data["duplicate"]
    difference = None
    if header.is_valid():
        difference = header.cleaned_data["opening"]+sum(r["signed"] for r in cleaned)-header.cleaned_data["closing"]
    if post and data.get("action")=="verify":
        try:
            if not header.is_valid() or len(cleaned)!=len(forms_list) or duplicates or not data.get("confirm"):
                raise ValueError("Check required fields, acknowledge genuine duplicates and verify the statement.")
            with transaction.atomic():
                persist(bill,request.user,header.cleaned_data,cleaned,items,reason)
            return redirect(url+key)
        except ValueError as exc:
            messages.error(request,str(exc))
    ctx.update(header=header,entries=forms_list,count=count,warnings=warnings,difference=difference)
    return render(request,"business.html",ctx)
