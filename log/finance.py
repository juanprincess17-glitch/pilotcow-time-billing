from decimal import Decimal
import base64, hashlib, json, io
from cryptography.fernet import Fernet
from PIL import Image, ImageOps
from django.conf import settings
from django import forms
from django.utils import timezone
from .models import Profile, Invoice, InvoiceEvent, Sheet, Event, duration, money
from django.shortcuts import get_object_or_404 as get


def cipher():
    return Fernet(
        base64.urlsafe_b64encode(
            hashlib.sha256(("profile-bank-v1" + settings.SECRET_KEY).encode()).digest()
        )
    )


def bank(profile):
    if not profile or not profile.bank_data:
        return {}
    return json.loads(cipher().decrypt(profile.bank_data.encode()))


class ProfileForm(forms.ModelForm):
    picture = forms.ImageField(required=False, label="Photo (up to 3 MB)")
    remove = forms.BooleanField(required=False, label="Remove photo")
    bank = forms.CharField(max_length=80, required=False, label="Bank name")
    holder = forms.CharField(max_length=100, required=False, label="Account holder")
    account = forms.CharField(max_length=40, required=False, label="Account number")
    branch = forms.CharField(
        max_length=50, required=False, label="Branch or routing code"
    )

    class Meta:
        model = Profile
        fields = ["title", "bio"]
        labels = {
            "title": "Job title",
            "bio": "About me",
        }
        widgets = {"bio": forms.Textarea(attrs={"rows": 3})}

    def clean_picture(self):
        photo = self.cleaned_data.get("picture")
        if photo:
            if (
                photo.size > 3 * 1024**2
                or photo.image.width * photo.image.height > 16000000
            ):
                raise forms.ValidationError("Use a smaller photo.")
            try:
                image = ImageOps.fit(
                    ImageOps.exif_transpose(Image.open(photo)).convert("RGB"),
                    (240, 240),
                )
                buf = io.BytesIO()
                image.save(buf, "JPEG", quality=88)
                return base64.b64encode(buf.getvalue()).decode()
            except (ValueError, OSError):
                raise forms.ValidationError("Choose a valid photo.")

    def save(self):
        obj = super().save(commit=False)
        data = self.cleaned_data
        if data["remove"]:
            obj.photo = ""
        elif data["picture"]:
            obj.photo = data["picture"]
        values = {k: data[k] for k in ("bank", "holder", "account", "branch")}
        obj.bank_data = (
            cipher().encrypt(json.dumps(values).encode()).decode()
            if any(values.values())
            else ""
        )
        obj.save()


def payroll(sheet):
    if sheet.paid_at:
        return sheet.paid_summary
    profile = Profile.objects.filter(user=sheet.owner).first() or Profile()
    minutes = sum(e.minutes for e in sheet.entry_set.all() if e.billable)
    normal = min(minutes, profile.monthly_hours * 60)
    extra = minutes - normal
    a = money(profile.monthly_fee)
    b = money(profile.extra * extra / 60)
    from .payslips import adjusted
    return adjusted(dict(
        regular=duration(normal),
        extra=duration(extra),
        hours=duration(minutes),
        monthly=True,
        monthly_hours=profile.monthly_hours,
        extra_rate=str(profile.extra),
        base=str(a),
        bonus=str(b),
        total=str(a + b),
        ready=bool(profile.monthly_fee and (not extra or profile.extra)),
    ),sheet.pay_details)


def payment(actor, p, month):
    paid = p["state"] == "paid"
    if p["state"] not in ("paid", "pending"):
        raise ValueError("Invalid payment status.")
    now = timezone.now() if paid else None
    if p["action"] == "pay_sheet":
        sheet = get(Sheet.objects.select_for_update(), pk=int(p["id"]), month=month, status="Approved")
        if bool(sheet.paid_at) == paid:
            return
        if paid:
            from .models import StaffDocument
            if StaffDocument.objects.filter(employee=sheet.owner,month=month,kind="Payslip",historical_paid_on__isnull=False).exists():
                raise ValueError("A historical payment is already documented for this employee and month. Check the payslip before recording another payment.")
        summary = payroll(sheet)
        if paid and (Decimal(summary["total"]) < 0 or not summary["ready"] or summary["total"] != p.get("amount")):
            raise ValueError(
                "Set the PHP rates in Employees and review the current amount."
            )
        sheet.paid_summary = summary if paid else {}
        sheet.paid_at = now
        # Payment and publication are separate decisions. A reversal (or a
        # legacy unpaid slip) must never publish a document on the next payment.
        if sheet.payslip_id:
            Event.objects.create(actor=actor, sheet=sheet,
                detail=f"Archived payslip #{sheet.payslip_id} after payment status changed")
        sheet.payslip = None
        sheet.save(update_fields=["paid_summary","paid_at","payslip"])
        Event.objects.create(
            actor=actor,
            sheet=sheet,
            detail=f'Payment {p["state"]} · PHP {summary["total"]}',
        )
        return sheet
    else:
        inv = get(Invoice, pk=int(p["id"]), month=month, number__isnull=False)
        if inv.installments:
            raise ValueError("Use the invoice payment history to record or undo installments.")
        if bool(inv.paid_at) == paid:
            return
        inv.paid_at = now
        inv.save(update_fields=["paid_at"])
        InvoiceEvent.objects.create(invoice=inv, actor=actor, state=inv.state)
        return inv


def usage(client, entries):
    if not client.hour_limit:
        return None
    minutes = sum(
        e.minutes
        for e in entries
        if e.client_id == client.pk and (e.billable or not client.limit_billable)
    )
    limit = max(1, round(client.hour_limit * 60))
    state = (
        "Exceeded"
        if minutes > limit
        else (
            "Reached"
            if minutes == limit
            else "Near limit" if minutes * 5 >= limit * 4 else "On track"
        )
    )
    return dict(
        client=client,
        used=duration(minutes),
        limit=duration(limit),
        pct=min(100, minutes * 100 // limit),
        state=state,
        difference=duration(abs(minutes - limit)),
        over=minutes > limit,
    )


def totals(invoices, current=None):
    def empty(code):
        zero = money(0, code)
        return dict(
            count=0, payments=0, total=zero, paid=zero, due=zero, drafts=0, draft=zero
        )

    result = {current: empty(current)} if current else {}
    for i in invoices:
        row = result.setdefault(i.currency, empty(i.currency))
        amount = i.total
        if not i.number:
            row["drafts"] += 1
            row["draft"] += amount
            continue
        row["count"] += 1
        row["total"] += amount
        row["payments"] += len(i.installments) or int(bool(i.paid_at))
        row["paid"] += i.collected
        row["due"] += i.balance
    return result
