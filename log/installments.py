"""Owner-only purchase schedules. No operation here creates ledger movements."""
import calendar
import csv
import io
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from django import forms
from django.contrib import messages
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from .business import attach, audit, month_shift
from .finance import cipher
from .models import BankAccount, CardPaymentDue, CardPlan, CashEntry, FinanceFile, PrepaidExpense

CENT = Decimal(".01")
ZERO = Decimal("0.00")
MAX_MONTHS = 120
COLUMNS = ("due", "principal", "interest", "fees")


def months_between(start, end):
    return (end.year - start.year) * 12 + end.month - start.month


def check_service(start, end, purchased):
    if not start or not end or not purchased:
        raise ValueError("Choose both service dates and a purchase date.")
    if start < purchased or end < start or months_between(start, end) >= MAX_MONTHS:
        raise ValueError("Start on or after the purchase and cover up to 120 consecutive calendar months.")


def allocations(prepaid):
    """Equal full calendar months, prorated partial months, exact final residual."""
    weights = []
    for n in range(months_between(prepaid.start, prepaid.end) + 1):
        first = month_shift(prepaid.start.replace(day=1), n)
        days = calendar.monthrange(first.year, first.month)[1]
        covered = (min(prepaid.end, first.replace(day=days)) - max(prepaid.start, first)).days + 1
        weights.append((first, Decimal(covered) / days))
    basis = prepaid.purchase.php
    unit = basis / sum(weight for _, weight in weights)
    remaining = basis
    for index, (first, weight) in enumerate(weights):
        amount = remaining if index == len(weights)-1 else min(
            remaining, (unit * weight).quantize(CENT, rounding=ROUND_HALF_UP))
        remaining -= amount
        yield first, amount, remaining


def locked(entry):
    return entry.pk and any(hasattr(entry, key) for key in ("prepaid", "card_plan", "settles_due", "card_bill", "bill_line", "remittance"))


def add_prepaid(user, purchase, start, end, submission=None):
    check_service(start, end, purchase.day)
    if hasattr(purchase, "prepaid"):
        raise ValueError("This purchase is already prepaid.")
    PrepaidExpense.objects.create(purchase=purchase, start=start, end=end, submission=submission)
    audit(user, f"Prepaid expense #{purchase.pk} · PHP {purchase.php} · {start} to {end}")


def pesos(label, **kwargs):
    return forms.DecimalField(label=label, min_value=0, max_digits=16, decimal_places=2, **kwargs)


def date_input(label, **kwargs):
    return forms.DateField(label=label, widget=forms.DateInput(attrs={"type": "date"}), **kwargs)


class ServiceForm(forms.Form):
    start = date_input("Service starts")
    end = date_input("Service ends (inclusive)")


class TermsForm(forms.Form):
    term = forms.IntegerField(label="Months", min_value=1, max_value=MAX_MONTHS)
    quoted = pesos("Quoted monthly payment (optional)", required=False)
    interest = pesos("Total interest")
    fees = pesos("Total fees", initial=0)
    total = pesos("Total payable")
    first_due = date_input("First due date (when known)", required=False)
    card = forms.BooleanField(label="I confirm this account is a credit card.")

    def __init__(self, purchase, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.purchase = purchase

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        if self.purchase.account.currency != "PHP":
            raise forms.ValidationError("Choose a purchase on a PHP credit card.")
        if data["total"] != self.purchase.php + data["interest"] + data["fees"]:
            self.add_error("total", "Total must equal the posted principal plus interest and fees.")
        if data["quoted"] == 0:
            self.add_error("quoted", "Enter a positive quote or leave it blank.")
        if data["first_due"] and not self.purchase.day <= data["first_due"] <= date(9989, 12, 31):
            self.add_error("first_due", "Check the first due date against the purchase.")
        return data


class DueForm(forms.Form):
    due = date_input("Due date")
    principal = pesos("Principal")
    interest = pesos("Interest")
    fees = pesos("Fees")


def estimates(plan):
    # Never fill in a missing statement by plugging a discrepancy into the last row.
    if plan.discrepancy or not plan.first_due:
        return []
    def cumulative(value, n):
        return (value * n / plan.term).quantize(CENT, rounding=ROUND_HALF_UP)
    rows = []
    for n in range(1, plan.term + 1):
        def part(value):
            return cumulative(value, n) - cumulative(value, n-1)
        interest, fees = part(plan.interest), part(plan.fees)
        total = part(plan.total)
        if not total or interest + fees > total:
            return []
        rows.append(CardPaymentDue(plan=plan, number=n, due=month_shift(plan.first_due, n-1),
                                   principal=total-interest-fees, interest=interest, fees=fees))
    return rows


def read_csv(upload, term):
    if upload.size > 128 * 1024:
        raise ValueError("Upload a statement CSV up to 128 KB.")
    try:
        rows = csv.reader(io.StringIO(upload.read().decode("utf-8-sig")), strict=True)
        if next(rows, None) != list(COLUMNS):
            raise ValueError("Use the CSV header due,principal,interest,fees.")
        data = {}
        count = 0
        for count, row in enumerate(rows, 1):
            if len(row) != len(COLUMNS) or count > term:
                raise ValueError("Use four columns and one row per installment.")
            data.update({f"{count}-{key}": val for key, val in zip(COLUMNS, row)})
        if count != term:
            raise ValueError(f"Expected {term} statement rows.")
        return data
    except (csv.Error, UnicodeError):
        raise ValueError("Use a UTF-8 CSV with one row per installment.") from None


def schedule_forms(plan, data=None):
    existing = {row.number: row for row in plan.dues.all()}
    forms_list = []
    for n in range(1, plan.term+1):
        row = existing.get(n)
        initial = {key: getattr(row, key) for key in COLUMNS} if row else {"fees": 0}
        if not row and plan.first_due:
            initial["due"] = month_shift(plan.first_due, n-1) if not plan.discrepancy or n == 1 else None
        form = DueForm(data, prefix=str(n), initial=initial)
        if row and row.settlement:
            for field in form.fields.values():
                field.widget.attrs["readonly"] = True
        forms_list.append((row, form))
    return forms_list


def confirm_schedule(user, plan, forms_list):
    if any([not form.is_valid() for _, form in forms_list]):
        raise ValueError("Check the highlighted dates and amounts.")
    rows = []
    previous = None
    for n, (old, form) in enumerate(forms_list, 1):
        row = CardPaymentDue(plan=plan, number=n, **form.cleaned_data)
        if row.due < plan.purchase.day or (previous and row.due <= previous) or not row.amount:
            raise ValueError(f"Check installment {n}. Dates must increase from purchase and payments must be positive.")
        if old and (old.settlement or hasattr(old,"bill_line")) and any(getattr(old, k) != getattr(row, k) for k in COLUMNS):
            raise ValueError(f"Installment {n} has a reconciled payment and is locked.")
        previous = row.due
        rows.append(row)
    for field in ("principal", "interest", "fees"):
        actual = sum(getattr(row, field) for row in rows)
        expected = getattr(plan, field)
        if actual != expected:
            raise ValueError(f"Statement {field} totals ₱{actual:,.2f}. Expected ₱{expected:,.2f}.")
    for row, (old, _) in zip(rows, forms_list):
        if old and (old.settlement or hasattr(old,"bill_line")):
            continue
        row.pk = old.pk if old else None
        row.save()
    plan.first_due = rows[0].due
    plan.confirmed = True
    plan.revision += 1
    plan.save(update_fields=["first_due", "confirmed", "revision"])
    detail = " | ".join(f"{r.due} {r.principal}/{r.interest}/{r.fees}" for r in rows)
    audit(user, f"Confirmed card plan #{plan.pk} v{plan.revision} · principal/interest/fees · {detail}")


def transfers(purchase, today):
    return CashEntry.objects.filter(
        kind="Transfer", void=False, destination_id=purchase.account_id,
        account__isnull=False, card_bill__isnull=True, remittance=None, settles_due__isnull=True, day__range=(purchase.day, today),
        currency="PHP", account__currency="PHP", account__is_credit_card=False,
    ).exclude(account_id=purchase.account_id).select_related("account").order_by("-day", "-pk")


def reconcile(user, plan, data, today):
    if not plan.confirmed:
        raise ValueError("Confirm the bank schedule before reconciling.")
    due = get_object_or_404(plan.dues.select_for_update(), number=data["number"])
    if due.settlement or hasattr(due,"bill_line"):
        raise ValueError("This installment is already paid.")
    payment = transfers(plan.purchase, today).select_for_update().filter(pk=data["payment"], php=due.amount).first()
    if not payment or payment.amount - payment.commission != payment.php:
        raise ValueError("Select an unused posted PHP transfer for the exact amount to this card.")
    due.payment = payment
    due.save(update_fields=["payment"])
    plan.revision += 1
    plan.save(update_fields=["revision"])
    audit(user, f"Reconciled plan #{plan.pk} installment {due.number} · transfer #{payment.pk} · PHP {due.amount}")


def agreement(user, plan, upload):
    if plan.agreement_id or not upload or not 0 < upload.size <= 5*1024*1024:
        raise ValueError("Attach one installment agreement up to 5 MB.")
    plan.agreement = FinanceFile.objects.create(name=Path(upload.name).name,
        month=plan.purchase.day.strftime("%Y-%m"), encrypted=cipher().encrypt(upload.read()))
    plan.save(update_fields=["agreement"])
    audit(user, f"Attached agreement #{plan.agreement_id} to card plan #{plan.pk}")


@transaction.atomic
def create_plan(user, purchase, terms, upload):
    if hasattr(purchase, "card_plan"):
        raise ValueError("This purchase already has a plan.")
    terms = terms.copy()
    terms.pop("card")
    BankAccount.objects.filter(pk=purchase.account_id).update(is_credit_card=True)
    plan = CardPlan.objects.create(purchase=purchase, **terms)
    CardPaymentDue.objects.bulk_create(estimates(plan))
    if upload:
        agreement(user, plan, upload)
    audit(user, f"Created plan #{plan.pk} on purchase #{purchase.pk} · PHP {purchase.php} · {terms}")


def summarize(plan, today):
    rows = plan.rows = list(plan.dues.all())
    unpaid = [row for row in rows if not row.settlement]
    plan.remaining = plan.term - len(rows) + len(unpaid)
    plan.outstanding = plan.principal - sum(row.principal for row in rows if row.settlement)
    plan.next_due = unpaid[0].due if unpaid else None
    plan.gap = abs(plan.discrepancy)
    if not plan.confirmed:
        plan.status = "Awaiting statement"
    elif not unpaid:
        plan.status = "Paid"
    else:
        plan.status = "Overdue" if plan.next_due < today else "Unpaid"


def month_book(first, nxt, today):
    prepaids = list(PrepaidExpense.objects.select_related("purchase__account")
                    .filter(purchase__void=False).order_by("-start"))
    plans = list(CardPlan.objects.select_related("purchase__account").filter(purchase__void=False)
                 .prefetch_related("dues__payment","dues__bill_line__statement__transfer").order_by("-pk"))
    forecast, estimates_due, paid = [], [], []
    balance = amortization = outstanding = ZERO
    recognized = {}
    for prepaid in prepaids:
        prepaid.balance = prepaid.purchase.php if prepaid.purchase.day < nxt else ZERO
        prepaid.monthly = ZERO
        for month, amount, remaining in allocations(prepaid):
            if month >= nxt:
                break
            prepaid.balance = remaining
            if month == first:
                prepaid.monthly = amount
        balance += prepaid.balance
        amortization += prepaid.monthly
        label = ("Prepaid software amortization" if "software" in prepaid.purchase.category.lower()
                 else "Prepaid amortization · " + prepaid.purchase.category)
        recognized[label] = recognized.get(label, ZERO) + prepaid.monthly
    for plan in plans:
        summarize(plan, today)
        if plan.purchase.day < nxt:
            outstanding += plan.principal
        for row in plan.rows:
            if row.settlement and row.settlement.day < nxt:
                outstanding -= row.principal
                if row.settlement.day >= first:
                    paid.append(row)
            if first <= row.due < nxt:
                (forecast if plan.confirmed else estimates_due).append(row)
    forecast.sort(key=lambda row: row.due)
    from .models import StatementLine
    adjustments = {}
    for item in StatementLine.objects.filter(statement__reviewed=True, personal=False,
            day__gte=first, day__lt=nxt, charge=None, due=None, kind__in=["fee","interest","refund","credit"]):
        label = "Card " + item.kind
        adjustments[label] = adjustments.get(label, ZERO) + item.amount
    paid.sort(key=lambda row: row.settlement.day)
    return dict(adjustments=adjustments, paid=paid, paid_total=sum((row.amount for row in paid), ZERO),
                prepaids=prepaids, plans=plans, forecast=forecast, estimates_due=estimates_due,
                balance=balance, amortization=amortization, allocations=recognized, outstanding=outstanding,
                pending=sum(not plan.confirmed for plan in plans),
                interest=sum((row.interest for row in forecast), ZERO),
                fees=sum((row.fees for row in forecast), ZERO),
                due_total=sum((row.amount for row in forecast), ZERO),
                unpaid=sum((row.amount for row in forecast if not row.settlement), ZERO))


def workspace(request, context):
    """Dispatched after the finance owner check, inside business.workspace's transaction."""
    q, today, user = request.GET, context["today"], request.user
    context["page_title"] = "Prepaid Expenses & Installments"
    if "statement" in q:
        from .card_review import review
        return review(request, context)
    purchases = CashEntry.objects.filter(kind="Expense", void=False, php__gt=0,
        day__lte=today, invoice=None, payroll=None, account__isnull=False).select_related("account")
    if "purchase" not in q:
        if request.method == "POST":
            raise Http404
        book = month_book(context["first"], context["nxt"], today)
        candidates = purchases.order_by("-day", "-pk")
        if q.get("subscription"):
            candidates = candidates.filter(subscription_id=q["subscription"])
        if q.get("card"):
            candidates = candidates.filter(account_id=q["card"])
        return render(request, "business.html", dict(context, book=book, candidates=candidates))

    purchase = get_object_or_404(purchases.select_for_update(), pk=q["purchase"])
    if hasattr(purchase, "bill_line") and (request.POST.get("action") == "plan" or purchase.bill_line.personal):
        raise ValueError("A settled statement charge cannot be converted.")
    plan = CardPlan.objects.select_for_update().filter(purchase=purchase).first()
    prepaid = getattr(purchase, "prepaid", None)
    link = context["base"] + f"&purchase={purchase.pk}"
    data = request.POST
    action = data.get("action")
    service = ServiceForm(data if action == "prepaid" else None, initial={"start": purchase.day})
    terms = TermsForm(purchase, data if action == "plan" else None)
    editor = "edit" in q or action in ("schedule", "import")
    fields = schedule_forms(plan) if plan and editor else None
    if request.method == "POST":
        try:
            with transaction.atomic():
                if action == "prepaid" and service.is_valid():
                    add_prepaid(user, purchase, **service.cleaned_data)
                elif action == "invoice" and request.FILES.getlist("files"):
                    attach(request, purchase.day.strftime("%Y-%m"), entry=purchase)
                    audit(user, f"Added invoice to expense #{purchase.pk}")
                elif action == "plan" and terms.is_valid():
                    create_plan(user, purchase, terms.cleaned_data, request.FILES.get("agreement"))
                elif plan and action == "agreement":
                    agreement(user, plan, request.FILES.get("agreement"))
                elif plan and action in ("schedule", "import", "match"):
                    if str(plan.revision) != data.get("revision"):
                        raise ValueError("This plan changed. Reload before continuing.")
                    if action == "match":
                        reconcile(user, plan, data, today)
                    elif action == "import":
                        fields = schedule_forms(plan, read_csv(request.FILES["csv"], plan.term))
                        messages.info(request, "Review the imported rows below before confirming.")
                    else:
                        fields = schedule_forms(plan, data)
                        if not data.get("confirm"):
                            raise ValueError("Confirm the schedule against your statement.")
                        confirm_schedule(user, plan, fields)
                else:
                    raise ValueError("Check the form and complete the required fields.")
            if action != "import":
                messages.success(request, "Saved. The original ledger entries are unchanged.")
                return redirect(link)
        except (KeyError, ValueError) as exc:
            messages.error(request, str(exc) if isinstance(exc, ValueError) else "Complete the required fields.")
    if plan:
        summarize(plan, today)
        if plan.confirmed:
            choices = [p for p in transfers(purchase, today) if p.php == p.amount - p.commission]
            for row in plan.rows:
                row.matches = [] if hasattr(row,"bill_line") else [p for p in choices if p.php == row.amount]
    return render(request, "business.html", dict(context, purchase=purchase, plan=plan, service=service,
        prepaid=prepaid, terms=terms, link=link, fields=fields, editor=editor,
        allocation=list(allocations(prepaid)) if prepaid else [],
        invoices=purchase.financefile_set.defer("encrypted")))
