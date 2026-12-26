import json
from django.conf import settings
from django.http import HttpResponse
from django import forms
from django.contrib.auth.password_validation import validate_password
from .models import Client, User, Preferences, duration


from .models import Profile


class EmployeeForm(forms.ModelForm):
    honorific = forms.ChoiceField(required=False,choices=[(s,s or "None") for s in ("","Ms.","Mr.","Mrs.","Mx.","Dr.")])
    official_position = forms.CharField(required=False,max_length=100)
    employment_start = forms.DateField(required=False,widget=forms.DateInput(format="%Y-%m-%d",attrs={"type":"date"}))
    is_manager = forms.BooleanField(required=False)
    daily_hours = forms.IntegerField(required=False, min_value=1, max_value=24)
    monthly_hours = forms.IntegerField(label="Monthly billable hours", initial=40, min_value=1, max_value=744)
    monthly_fee = forms.DecimalField(
        label="Monthly fee (PHP)",
        required=False,
        min_value=0,
        max_digits=10,
        decimal_places=2,
    )
    extra = forms.DecimalField(
        label="Overtime (PHP/hour)",
        required=False,
        min_value=0,
        max_digits=10,
        decimal_places=2,
    )

    clients = forms.ModelMultipleChoiceField(
        queryset=Client.objects.all(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    password = forms.CharField(
        widget=forms.PasswordInput,
        required=False,
        label="Set password to enable sign-in",
    )

    class Meta:
        model = User
        fields = ["first_name", "last_name", "username", "clients", "password"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for key in ["first_name", "last_name"]:
            self.fields[key].required = True
        self.fields["username"].help_text = ""
        if self.instance.pk:
            profile = Profile.objects.filter(user=self.instance).first()
            if profile:
                self.initial["is_manager"] = profile.is_manager
                for key in ("official_position","employment_start","honorific","daily_hours", "monthly_fee", "extra", "monthly_hours"):
                    self.initial[key] = getattr(profile, key)
            self.fields["clients"].initial = self.instance.client_set.all()
        if self.is_bound and "monthly_hours" not in self.data:
            self.data = self.data.copy()
            self.data["monthly_hours"] = self.initial.get("monthly_hours", 40)

    def clean_password(self):
        value = self.cleaned_data.get("password")
        if value:
            validate_password(value, self.instance)
        return value


def save_employee(form,actor):
    # Password is excluded from the model update until it has been hashed.
    old = User.objects.get(pk=form.instance.pk) if form.instance.pk else None
    user = form.save(commit=False)
    if form.cleaned_data["password"]:
        user.set_password(form.cleaned_data["password"])
        user.is_active = True
    elif old:
        user.password = old.password
    else:
        user.is_active = False
        user.set_unusable_password()
    user.save()
    official={key:form.cleaned_data[key] for key in ("official_position","employment_start","honorific") if key in form.data}
    if official:
        official["verified_by"]=actor
    Profile.objects.update_or_create(
        user=user,
        defaults={**official,"daily_hours": form.cleaned_data["daily_hours"] if "daily_hours" in form.data else form.initial.get("daily_hours"), **{k: form.cleaned_data.get(k) or 0 for k in ("monthly_fee", "extra", "monthly_hours")}, "is_manager": form.cleaned_data["is_manager"]},
    )
    user.client_set.set(form.cleaned_data["clients"])


RecipientForm = forms.modelform_factory(
    Preferences, fields=["recipient"], labels={"recipient": "Worksheet email recipient"}
)


def rollup(entries):
    data = {}
    for e in entries:
        data[e.client.name] = data.get(e.client.name, 0) + e.minutes
    peak = max(data.values(), default=1)
    return [
        (k, duration(n), round(100 * n / peak))
        for k, n in sorted(data.items(), key=lambda x: -x[1])
    ]


def sample_sheets():
    f = settings.BASE_DIR / ".sheet-preview.json"
    samples = json.loads(f.read_text()) if f.exists() else []
    names = ["Kristeen Custodio", "Erika Crisologo", "Kriszel Otoman"]
    for sample in samples:
        totals = dict.fromkeys(names, 0)
        for index, row in enumerate(sample["rows"]):
            name = names[index % 3]
            totals[name] += row[3]
            row.append(name)
        sample["mapping"] = [(name, duration(value)) for name, value in totals.items()]
    return samples


def send_worksheet(user, month, recipient, response):
    from django.core.mail import EmailMessage as Mail

    message = Mail(
        f"{user.get_full_name()} — {month} worksheet",
        f"Attached is my worksheet for {month}.\n{user.get_full_name()}",
        to=[recipient],
    )
    message.attach(f"Worksheet-{month}.pdf", response.content, "application/pdf")
    return message.send()


def send_invoice(invoice, recipient):
    from django.core.mail import EmailMessage
    from . import pdf

    message = EmailMessage(
        f"PilotCow invoice {invoice.number}",
        f"Attached is invoice {invoice.number} for {invoice.currency} {invoice.total}.",
        to=[recipient],
    )
    message.attach(
        invoice.number + ".pdf", pdf.invoice(invoice, False).content, "application/pdf"
    )
    return message.send()
