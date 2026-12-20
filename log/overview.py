from datetime import timedelta
from django.db.models import Q, Sum
from collections import defaultdict
from decimal import Decimal
from django import forms
from .models import ExchangeRate, Invoice, Entry, Client, money, duration
from .currencies import CURRENCIES

SAMPLES = {"INR": Decimal("85"), "PHP": Decimal("58")}


class RateForm(forms.Form):
    currency = forms.ChoiceField(
        choices=[item for item in CURRENCIES if item[0] != "USD"]
    )
    units = forms.DecimalField(
        label="Units per USD 1",
        max_digits=20,
        decimal_places=8,
        min_value=Decimal("0.00000001"),
    )


def report(clients, month):
    invoices = Invoice.objects.prefetch_related("line_set").order_by("month")
    entries = Entry.objects.select_related("line__invoice")
    if month:
        invoices = invoices.filter(month=month)
        entries = entries.filter(sheet__month=month)
    rates = {(x.month, x.currency): x.units for x in ExchangeRate.objects.all()}
    missing = set()
    examples = set()
    data = defaultdict(
        lambda: dict(
            minutes=0,
            billable=0,
            billed=0,
            paid=Decimal("0.00"),
            due=Decimal("0.00"),
            draft=Decimal("0.00"),
        )
    )
    for entry in entries:
        row = data[entry.client_id]
        row["minutes"] += entry.minutes
        if entry.billable:
            row["billable"] += entry.minutes
        if hasattr(entry, "line") and entry.line.invoice.number:
            row["billed"] += entry.minutes
    for invoice in invoices:
        code = invoice.currency
        key = (invoice.month, code)
        rate = Decimal(1) if code == "USD" else rates.get(key)
        if rate is None:
            if code not in SAMPLES:
                missing.add(key)
                continue
            examples.add(key)
            rate = SAMPLES[code]
        field = "draft" if not invoice.number else "paid" if invoice.paid_at else "due"
        if field=="due":
            data[invoice.client_id]["paid"] += money(invoice.collected / rate)
            data[invoice.client_id]["due"] += money(invoice.balance / rate)
        else:
            data[invoice.client_id][field] += money(invoice.total / rate)
    rows = []
    total = data[0]
    for client in clients:
        row = data[client.pk]
        for key in total:
            total[key] += row[key]
        rows.append((client, row))
    for row in data.values():
        row["invoiced"] = row["paid"] + row["due"]
        for key in ("minutes", "billable", "billed"):
            row[key] = duration(row[key])
    return dict(
        rows=rows, total=total, missing=sorted(missing), examples=sorted(examples)
    )


def rate_table(month):
    saved = {r.currency: r.units for r in ExchangeRate.objects.filter(month=month)}
    codes = (
        set(saved)
        | set(SAMPLES)
        | set(Client.objects.values_list("currency", flat=True))
        | set(Invoice.objects.filter(month=month).values_list("currency", flat=True))
    )
    return [
        (code, saved.get(code, SAMPLES.get(code)), code in saved)
        for code in sorted(codes - {"USD"})
    ]


def monthly_time(first, clients):
    months = []
    for _ in range(6):
        months.append(first)
        first = (first - timedelta(days=1)).replace(day=1)
    sums = Entry.objects.filter(
        client__in=clients, sheet__month__in=[m.isoformat()[:7] for m in months]
    ).values("sheet__month").annotate(
        total_minutes=Sum("minutes"),
        billable=Sum("minutes", filter=Q(billable=True)),
    )
    by_month = {row["sheet__month"]: row for row in sums}
    peak = max((row["total_minutes"] for row in by_month.values()), default=0) or 1
    rows = []
    for i, month in enumerate(months):
        row = by_month.get(month.isoformat()[:7], {})
        total = row.get("total_minutes", 0)
        billable = row.get("billable") or 0
        rows.append(dict(month=month, total=duration(total), billable=duration(billable),
                         other=duration(total - billable), short_hours=round(total / 60, 1), x=700 - i * 128,
                         y=230 - round(175 * total / peak),
                         label=duration(total).replace(" 00m", "")))
    return rows
