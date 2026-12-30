"""One statement and one exact posted transfer per card and billing month."""
import csv
import io
import re
from datetime import date
from decimal import Decimal

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render

from .business import audit, month_shift
from .finance import cipher
from .models import BankAccount, CardStatement, StatementLine, CardPaymentDue, CashEntry, FinanceFile


def parse(raw, first):
    try:
        reader = csv.reader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
        if next(reader, None) != ["date", "description", "amount"]:
            raise ValueError
        lines = []
        for day, label, amount in reader:
            when = date.fromisoformat(day)
            if (not label.strip() or len(lines) >= 300 or not re.fullmatch(r'\d{1,14}(\.\d{1,2})?',amount)
                    or Decimal(amount) <= 0 or not month_shift(first,-1) <= when < month_shift(first,1)):
                raise ValueError
            lines.append((when, label.strip(), Decimal(amount)))
        if not lines:
            raise ValueError
        return lines
    except (ValueError, csv.Error):
        raise ValueError("Use date,description,amount and 1–300 positive PHP charges from the selected or preceding month. Check dates and decimal places.") from None


def review(request, context):
    month, first = context["month"], context["first"]
    data = request.POST
    cards = BankAccount.objects.filter(currency="PHP", is_credit_card=True)
    history = CardStatement.objects.filter(transfer__isnull=False).select_related("card","transfer").order_by("-month")
    url = f"/?page=Prepaids&month={month}&statement="
    key = request.GET["statement"]
    ctx = dict(context, cards=cards, history=history, reviewing=True, url=url)
    if not key:
        if request.method == "POST":
            card = get_object_or_404(cards, pk=data["card"])
            upload = request.FILES.get("csv")
            if not upload or upload.size > 256*1024:
                raise ValueError("Choose a CSV up to 256 KB.")
            raw = upload.read()
            parse(raw, first)
            doc = FinanceFile.objects.create(account=card, month=month, name=upload.name,
                                             encrypted=cipher().encrypt(raw))
            bill = CardStatement.objects.create(card=card, file=doc, month=month)
            audit(request.user, f"Uploaded card statement #{bill.pk} for {card} · {month}")
            return redirect(url+str(bill.pk))
        return render(request,"business.html",ctx)
    bill = get_object_or_404(CardStatement.objects.select_for_update(), pk=key, month=month)
    ctx.update(bill=bill)
    if bill.transfer_id:
        return render(request,"business.html",ctx)
    lines = parse(cipher().decrypt(bytes(bill.file.encrypted)),first)
    total = sum(line[2] for line in lines)
    card = bill.card
    span = (month_shift(first,-1), month_shift(first,2))
    items = {}
    charges = CashEntry.objects.filter(account=card, kind="Expense", void=False, php__gt=0,
        payroll=None, invoice=None, card_plan=None, bill_line=None, day__range=span)
    for e in charges:
        items[f"e{e.pk}"] = (e.day, e.title, e.php, e.day, e)
    dues = CardPaymentDue.objects.filter(plan__purchase__account=card, plan__confirmed=True,
        payment=None, bill_line=None, due__range=span).select_related("plan__purchase")
    for d in dues:
        e = d.plan.purchase
        items[f"d{d.pk}"] = (d.due, f"{e.title} · installment {d.number}", d.amount, e.day, d)
    rows, chosen = [], []
    for n,(when,label,amount) in enumerate(lines):
        options = [(k,v) for k,v in items.items() if v[2] == amount]
        exact = [k for k,v in options if v[0]==when and v[1].split(" · installment")[0].casefold()==label.casefold()]
        selected = data.get(str(n), "") if request.method == "POST" else (exact[0] if len(exact)==1 else "")
        if selected not in dict(options):
            selected = ""
        rows.append((when,label,amount,options,selected))
        chosen.append(selected)
    payments = CashEntry.objects.filter(kind="Transfer", void=False, currency="PHP", destination=card,
        account__currency="PHP", account__is_credit_card=False, php=total, card_bill=None,
        settles_due=None, day__range=(max(x[0] for x in lines),context["today"]))
    payments = [p for p in payments if p.amount-p.commission == total]
    if request.method == "POST":
        pay = next((p for p in payments if str(p.pk)==data.get("transfer")),None)
        if not pay or not data.get("confirm") or not all(chosen) or len(set(chosen))!=len(lines):
            messages.error(request,"Match every charge once and confirm an exact transfer.")
        elif history.filter(card=card,month=month).exists() or any(items[k][3]>pay.day for k in chosen):
            messages.error(request,"Check the payment date or an already confirmed billing month.")
        else:
            bill.transfer = pay
            bill.save(update_fields=["transfer"])
            for k in chosen:
                obj = items[k][-1]
                if isinstance(obj, CashEntry):
                    StatementLine.objects.create(statement=bill,charge=obj)
                else:
                    StatementLine.objects.create(statement=bill,due=obj)
                    obj.plan.revision += 1
                    obj.plan.save(update_fields=["revision"])
            audit(request.user,f"Confirmed statement #{bill.pk} · transfer #{pay.pk} PHP {total} · {chosen}")
            return redirect(url+key)
    return render(request,"business.html",dict(ctx,review_rows=rows, payments=payments, total=total))
