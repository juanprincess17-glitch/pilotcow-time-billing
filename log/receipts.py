from decimal import Decimal
from django import forms
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from . import wallets
from .business import localday, audit, owner
from .models import BankAccount, CashEntry, Invoice, InvoiceEvent, money


class ReceiptForm(forms.Form):
    revision=forms.IntegerField(widget=forms.HiddenInput)
    day=forms.DateField(label="Payment date",widget=forms.DateInput(attrs={"type":"date"}))
    amount=forms.DecimalField(min_value=Decimal("0.0001"),decimal_places=4,max_digits=16)
    php=forms.DecimalField(label="Actual PHP deposited after all fees",min_value=Decimal("0.01"),decimal_places=2,max_digits=16)
    account=forms.ModelChoiceField(BankAccount.objects.filter(archived=False),required=False)

    def __init__(self,inv,data):
        self.inv=inv
        super().__init__(data,initial=dict(revision=inv.revision,day=localday(),amount=inv.balance))
        if inv.currency!="PHP":
            self.fields["php"].required=False
            wallets.fields(self,invoice=inv)
        self.fields["amount"].label=f"Client payment before fees ({inv.currency})"

    def clean(self):
        d=super().clean()
        if self.errors:
            return d
        inv=self.inv
        if d["revision"]!=inv.revision or inv.paid_at:
            raise forms.ValidationError("Payment history changed. Reload the invoice.")
        if d["day"]>localday():
            self.add_error("day","Choose today or an earlier payment date.")
        amount=d["amount"]
        if amount>inv.balance or amount!=money(amount,inv.currency):
            raise forms.ValidationError("Check the currency precision and remaining balance.")
        rows=inv.installments
        fraction=(inv.collected+amount)/inv.total
        fees={"Platform fees":inv.platform_fee}
        if inv.deductions:
            fees={label:Decimal(inv.deductions[k]["amount"]) for k,label in
                  (("platform","Platform fees"),("withdrawal","Withdrawal fees"),("other","Other deductions"))}
        self.parts={label:money(value*fraction,inv.currency)-sum(
            Decimal(row.allocated_fees.get(label,"0")) for row in rows) for label,value in fees.items()}
        self.bank=money(inv.bank_fee_php*fraction,"PHP")-sum(row.fee for row in rows)
        self.commission=sum(self.parts.values())
        if amount<=self.commission:
            raise forms.ValidationError("Payment must exceed its share of fees.")
        if d.get("account") and d["account"].wallet and self.bank:
            raise forms.ValidationError("Record the bank fee on withdrawal.")
        wallets.value(self,d,d["day"],inv.currency,amount-self.commission,inv)
        if d.get("php") is None:
            self.add_error("php","Enter the deposit or select a matching wallet.")
        if inv.currency=="PHP" and d["php"]!=amount-self.commission-self.bank:
            self.add_error("php",f"Expected PHP {amount-self.commission-self.bank}. Check the payment and fees.")
        return d


def payments(r,nav,admin_groups,month):
    u=r.user
    # Called within the owner-only, atomic finance workspace.
    finance_access=owner(r.user)
    page="Ledger"
    page_title="Record payment"
    inv=get_object_or_404(Invoice.objects.select_for_update(),pk=r.GET["receipt"],number__isnull=False)
    back=f"/?page=Invoices&month={inv.month}&invoice={inv.pk}"
    history=sorted(inv.installments,key=lambda e:e.pk)
    if inv.paid_at and not history:
        return redirect(back)
    form=ReceiptForm(inv,r.POST if r.method=="POST" else None)
    if r.method=="POST":
        if r.POST.get("undo"):
            if not history or str(history[-1].pk)!=r.POST["undo"]:
                raise ValueError("Reload the payment history.")
            row=history[-1]
            row.void=True
            row.save(update_fields=["void"])
            inv.paid_at=None
            action="Reversed"
        elif form.is_valid():
            d=form.cleaned_data
            row=CashEntry.objects.create(invoice=inv,installment=len(history)+1,
                category="Client payments",kind="Income",currency=inv.currency,
                title=f"{inv.client} · {inv.number} · Payment {len(history)+1}",
                amount=d["amount"],day=d["day"],account=d["account"],
                wallet_rate=d.get("wallet_rate"),in_snapshot=d.get("in_snapshot",False),
                php=d["php"]+form.bank,fee=form.bank,commission=form.commission,
                allocated_fees={k:str(v) for k,v in form.parts.items()})
            if sum(e.amount for e in history)+row.amount==inv.total:
                inv.paid_at=timezone.now()
            action="Recorded"
        else:
            return render(r,"receipt.html",locals())
        inv.revision+=1
        inv.save(update_fields=["revision","paid_at"])
        InvoiceEvent.objects.create(invoice=inv,actor=r.user,state=inv.state)
        audit(r.user,f"{action} payment #{row.pk} · {inv.number} · PHP {row.impact}")
        messages.success(r,f"{action} payment for {inv.number}.")
        return redirect(back)
    return render(r,"receipt.html",locals())
