"""Original-unit wallet balances and explicit PHP accounting valuations."""
from decimal import Decimal, ROUND_HALF_UP

from django import forms

from .models import BankAccount, CashEntry, ExchangeRate, money


def monthly_rate(currency, month):
    rates = dict(ExchangeRate.objects.filter(month=month, currency__in=["PHP",currency])
                 .values_list("currency","units"))
    source = Decimal(1) if currency=="USD" else rates.get(currency)
    if source and source>0 and rates.get("PHP",0)>0:
        return (rates["PHP"]/source).quantize(Decimal(".00000001"),rounding=ROUND_HALF_UP)


def fields(form, row=None, invoice=None):
    form.fields["wallet_rate"] = forms.DecimalField(
        label="Wallet only · PHP per unit (book rate for withdrawals)",
        min_value=Decimal("0.00000001"),max_digits=20,decimal_places=8,required=False,
        initial=row.wallet_rate if row else None,
        help_text="Leave blank to use the saved transaction month rate, then service month. Enter a confirmed rate to override.")
    form.fields["in_snapshot"] = forms.BooleanField(required=False,
        label="Already included in the wallet balance on file",initial=bool(row and row.in_snapshot))
    if invoice:
        rate = monthly_rate(invoice.currency,invoice.month)
        if rate:
            form.fields["wallet_rate"].help_text += f" Service month {invoice.month} · {rate:f} PHP/{invoice.currency}."


def value(form, data, day, currency, net, invoice=None, transfer=False, row=None):
    account = data.get("account")
    if not account or not account.wallet:
        if data.get("wallet_rate") or data.get("in_snapshot"):
            raise forms.ValidationError("Select a foreign wallet or clear the wallet fields.")
        return
    if account.currency != currency:
        raise forms.ValidationError("Use a wallet in the transaction currency.")
    if data.get("in_snapshot") and account.statement_balance is None:
        raise forms.ValidationError("Record a dated wallet balance before marking a payment included.")
    if not day or not net or net<=0:
        raise forms.ValidationError("Check the wallet credit date and net amount.")
    if not transfer and data.get("fee"):
        raise forms.ValidationError("Record withdrawal fees on the transfer. Deduct platform fees on the invoice.")
    rate = data.get("wallet_rate")
    if not rate and not transfer:
        rate = monthly_rate(currency, day.strftime("%Y-%m"))
        if not rate and invoice:
            rate = monthly_rate(currency,invoice.month)
    if not rate:
        raise forms.ValidationError("Enter the confirmed PHP book rate for this withdrawal." if transfer else
                                    "Enter the PHP accounting rate or save the monthly exchange rate first.")
    data["wallet_rate"] = rate
    if not transfer:
        php = money(net*rate,"PHP")
        if php<=0 or php>=10**14:
            raise forms.ValidationError("Check the wallet rate and amount.")
        if data.get("php") not in (None,php,getattr(row,"php",None)):
            raise forms.ValidationError("Leave the bank deposit blank for a wallet credit or expense.")
        data["php"] = php


def balances(today):
    result = list(BankAccount.objects.filter(wallet=True,archived=False).order_by("name"))
    for account in result:
        balance = account.statement_balance or Decimal(0)
        entries = CashEntry.objects.filter(account=account, void=False,day__lte=today,
                                            currency=account.currency,in_snapshot=False)
        if account.balance_date:
            entries = entries.filter(day__gt=account.balance_date)
        for row in entries:
            balance += row.amount-row.commission if row.kind=="Income" else -row.amount
        account.units_held = balance
        account.fx = monthly_rate(account.currency,today.strftime("%Y-%m"))
        account.fx_date = today.strftime("%Y-%m")
        if not account.fx:
            last = CashEntry.objects.filter(account=account,void=False,wallet_rate__gt=0,
                currency=account.currency,day__lte=today).exclude(kind="Transfer").order_by("-day","-pk").first()
            if last:
                account.fx, account.fx_date = last.wallet_rate,last.day.isoformat()
        account.estimate = money(balance*account.fx,"PHP") if account.fx else None
    return result
