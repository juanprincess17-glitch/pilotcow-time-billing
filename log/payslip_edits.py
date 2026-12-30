"""Version released payslips without changing the payment or worksheet."""
import base64
import calendar
from datetime import datetime
from hashlib import sha256

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from . import letters, payslips
from .business import owner
from .finance import cipher
from .models import PayslipRevision, StaffDocument


class Correction(forms.Form):
    stamp = forms.CharField(widget=forms.HiddenInput)
    position = forms.CharField(label="Position at the time", max_length=100, required=False)
    department = forms.CharField(max_length=60, required=False)
    joined = forms.DateField(label="Date of joining", required=False,
                             widget=forms.DateInput(format="%Y-%m-%d", attrs={"type":"date"}))
    method = forms.ChoiceField(label="Payment method", required=False,
                               choices=[("", "Unspecified")] + [(m,m) for m in payslips.METHODS])
    days = forms.IntegerField(label="Days paid", min_value=0, required=False)
    worked = forms.IntegerField(label="Days worked", min_value=0, required=False)
    leave_days = forms.DecimalField(label="Leave days", min_value=0, decimal_places=1, required=False,
                                    widget=forms.NumberInput(attrs={"step":"0.5"}))
    hours = forms.CharField(label="Billable hours", max_length=25, required=False)
    use_signature = forms.BooleanField(label="Include my current saved signature", required=False)
    reason = forms.CharField(label="Reason for correction", max_length=300, required=False)
    confirm = forms.BooleanField(label="I checked this correction against the original payroll record.", required=False)

    def __init__(self, request, document, slip, config):
        self.release = request.POST.get("action") == "release_revision"
        self.stamp = sha256(bytes(document.encrypted) + bytes(config.encrypted) +
            repr((config.company,config.location,config.signatory,config.designation)).encode()).hexdigest()
        values = {k:v for k,v in slip.items() if v != "—"}
        if values.get("joined"):
            values["joined"] = datetime.strptime(values["joined"], "%b %d, %Y").date()
        values.update(stamp=self.stamp, use_signature=bool(config.encrypted))
        super().__init__(request.POST if request.method=="POST" else None, initial=values)
        if not owner(request.user) or not config.encrypted:
            self.fields.pop("use_signature")
        if not document.historical_paid_on:
            for key in ("worked","leave_days","hours"):
                self.fields.pop(key)
        self.limit = calendar.monthrange(*map(int, document.month.split("-")))[1]

    def clean(self):
        data = super().clean()
        if self.stamp != data.get("stamp"):
            raise forms.ValidationError("The payslip or letter settings changed. Reopen the editor and review the latest version.")
        for k in ("days","worked","leave_days"):
            if (data.get(k) or 0) > self.limit:
                self.add_error(k, "This exceeds the number of days in the payroll month.")
        if (data.get("leave_days") or 0) * 2 % 1:
            self.add_error("leave_days", "Enter whole or half days.")
        if self.release and not data.get("reason"):
            self.add_error("reason","Enter a reason to release a correction.")
        if self.release and not data.get("confirm"):
            self.add_error("confirm","Confirm the correction before release.")
        return data

    def corrected(self, slip, config, code):
        fields = self.cleaned_data
        updated = dict(slip, company=config.company, location=config.location, employee_id=code,
                       signatory=config.signatory, designation=config.designation, ink="",
                       revision=slip.get("revision",1)+1, reissued=letters.today().strftime("%b %d, %Y"))
        if fields.get("use_signature"):
            updated["ink"] = base64.b64encode(cipher().decrypt(bytes(config.encrypted))).decode("ascii")
        for key in ("position","department","method","days","worked","leave_days","hours"):
            if key in fields:
                updated[key] = "—" if fields[key] in (None,"") else str(fields[key])
        updated["joined"] = fields["joined"].strftime("%b %d, %Y") if fields["joined"] else "—"
        return updated


@transaction.atomic
def edit(request, context):
    from .people25 import read
    if not request.user.is_staff:
        raise PermissionDenied
    key = request.GET.get("doc", "")
    if not key.isdigit():
        raise Http404
    document = get_object_or_404(StaffDocument.objects.select_for_update(),pk=key,kind="Payslip")
    if not payslips.employee_documents(document.employee).filter(pk=document.pk).exists():
        raise Http404
    payload = read(document)
    slip = payload.get("payslip")
    if not slip:
        raise Http404
    config = letters.defaults()
    code = document.employee.employee_identity.code
    form = Correction(request, document, slip, config)
    if request.method=="POST":
        if request.POST.get("action") not in ("preview_revision","release_revision"):
            raise PermissionDenied
        if form.is_valid():
            updated = form.corrected(slip, config, code)
            if not form.release:
                return payslips.response(updated,preview=True)
            release_correction(document, payload, updated, request.user, form.cleaned_data["reason"])
            messages.success(request,"Corrected payslip released. The previous version is in the version history.")
            return redirect(f"/?page=Documents&doc={document.pk}")
    context.update(can_configure=owner(request.user),editing_slip=document,original_slip=slip,edit_form=form,employee_code=code,config=config)
    return render(request,"people25.html",context)


def release_correction(document, payload, updated, actor, reason):
    """The caller holds the current document lock for the whole transaction."""
    from .people25 import encode
    slip = payload["payslip"]
    PayslipRevision.objects.create(document=document, version=updated["revision"]-1,
        encrypted=document.encrypted, signed=document.signed, changed_by=actor)
    # Employee acknowledgments belong only to the version actually reviewed.
    for key in ("stamp","signature","user_id","original"):
        payload.pop(key,None)
    old_summary = payslips.summary(slip)
    note = payload.get("body","").removeprefix(old_summary)
    payload.update(payslip=updated, body=payslips.summary(updated)+note,
                   revision_reason=reason)
    document.encrypted = encode(payload)
    document.signed = None
    document.save(update_fields=["encrypted","signed"])
