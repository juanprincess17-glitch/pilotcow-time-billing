from django.db import models as m
from django.contrib.auth.models import User
from decimal import Decimal, ROUND_HALF_UP


from .currencies import CURRENCIES


def money(n, currency="USD"):
    places = 2
    if (
        currency
        in "BIF CLP DJF GNF ISK JPY KMF KRW PYG RWF UGX UYI VND VUV XAF XOF XPF".split()
    ):
        places = 0
    if currency in "BHD IQD JOD KWD LYD OMR TND".split():
        places = 3
    if currency in ("CLF", "UYW"):
        places = 4
    return Decimal(n).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def duration(n):
    return f"{n//60}h {n%60:02}m"


class Client(m.Model):
    monthly_flat_fee = m.DecimalField(max_digits=11, decimal_places=4, null=True, blank=True)

    @property
    def retainer(self):
        return money(self.monthly_flat_fee or 0, self.currency)

    hour_limit = m.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    limit_billable = m.BooleanField(default=True)
    whatsapp = m.CharField(max_length=20, blank=True)

    name = m.CharField(max_length=70, unique=True)
    members = m.ManyToManyField(User)
    currency = m.CharField(
        max_length=3,
        choices=CURRENCIES,
        default="USD",
    )
    method = m.CharField(
        max_length=10,
        choices=[(c, c) for c in ("Hourly", "Flat fee", "Internal")],
        default="Hourly",
    )
    rate = m.DecimalField(max_digits=11, decimal_places=4, default=0)
    increment = m.PositiveSmallIntegerField(default=0)
    address = m.CharField(max_length=160, blank=True)

    def __str__(self):
        return self.name

    @property
    def initials(self):
        return "".join(s[0] for s in self.name.split())[:2].upper()


class Sheet(m.Model):
    expected_salary = m.DateField(null=True, blank=True)
    paid_at = m.DateTimeField(null=True)
    paid_summary = m.JSONField(default=dict)

    @property
    def period(self):
        from datetime import datetime

        return datetime.strptime(self.month, "%Y-%m").strftime("%B %Y")

    owner = m.ForeignKey(User, on_delete=m.PROTECT)
    month = m.CharField(max_length=7)
    status = m.CharField(max_length=12, default="Draft")

    class Meta:
        unique_together = ("owner", "month")

    @property
    def total(self):
        return duration(sum(e.minutes for e in self.entry_set.all()))


class Event(m.Model):
    sheet = m.ForeignKey(Sheet, on_delete=m.PROTECT)
    actor = m.ForeignKey(User, on_delete=m.PROTECT)
    when = m.DateTimeField(auto_now_add=True)
    detail = m.TextField()


class Entry(m.Model):
    sheet = m.ForeignKey(Sheet, on_delete=m.PROTECT)
    date = m.DateField()
    client = m.ForeignKey(Client, on_delete=m.PROTECT)
    task = m.CharField(max_length=240)
    minutes = m.PositiveSmallIntegerField()
    billable = m.BooleanField(default=True)
    source_id = m.CharField(max_length=150, unique=True, null=True)
    link = m.URLField(blank=True, max_length=2048)

    class Meta:
        ordering = ["-date", "-pk"]

    @property
    def time(self):
        return duration(self.minutes)

    @property
    def state(self):
        return (
            "Invoiced"
            if hasattr(self, "line") and self.line.invoice.number
            else self.sheet.status
        )


class Invoice(m.Model):
    paid_at = m.DateTimeField(null=True)

    @property
    def state(self):
        return "Draft" if not self.number else "Paid" if self.paid_at else "Pending"

    @property
    def balance(self):
        return money(0, self.currency) if self.paid_at else self.total

    client = m.ForeignKey(Client, on_delete=m.PROTECT)
    month = m.CharField(max_length=7)
    currency = m.CharField(max_length=3)
    method = m.CharField(max_length=10)
    revision = m.PositiveIntegerField(default=0)
    number = m.CharField(max_length=30, unique=True, null=True)
    issued = m.DateField()
    sender = m.CharField(
        max_length=160, default="PilotCow Studio, Example Street, Demo City"
    )
    tax_id = m.CharField(max_length=60, blank=True)
    recipient = m.CharField(max_length=240)
    tax = m.DecimalField(max_digits=5, decimal_places=2, default=0)
    notes = m.CharField(max_length=300, blank=True)

    @property
    def subtotal(self):
        return money(sum(l.amount for l in self.line_set.all()), self.currency)

    @property
    def taxes(self):
        return money(self.subtotal * self.tax / 100, self.currency)

    @property
    def total(self):
        return self.subtotal + self.taxes


class Line(m.Model):
    invoice = m.ForeignKey(Invoice, on_delete=m.CASCADE)
    entry = m.OneToOneField(Entry, null=True, on_delete=m.PROTECT)
    description = m.CharField(max_length=400)
    minutes = m.PositiveIntegerField(default=0)
    rate = m.DecimalField(max_digits=11, decimal_places=4)

    @property
    def amount(self):
        return money(
            self.rate * self.minutes / 60 if self.entry_id else self.rate,
            self.invoice.currency,
        )

    @property
    def hours(self):
        return duration(self.minutes) if self.entry_id else "Flat fee"

    class Meta:
        ordering = ["pk"]


class Preferences(m.Model):
    recipient = m.EmailField(blank=True)


class Profile(m.Model):
    daily_hours = m.PositiveSmallIntegerField(null=True, blank=True)
    is_manager = m.BooleanField(default=False)
    user = m.OneToOneField(User, on_delete=m.CASCADE)
    photo = m.TextField(blank=True)
    title = m.CharField(max_length=80, blank=True)
    bio = m.TextField(max_length=500, blank=True)
    bank_data = m.TextField(blank=True)
    monthly_hours = m.PositiveSmallIntegerField(default=40)
    monthly_fee = m.DecimalField(max_digits=10, decimal_places=2, default=0)
    extra = m.DecimalField(max_digits=10, decimal_places=2, default=0)


class InvoiceEvent(m.Model):
    invoice = m.ForeignKey(Invoice, on_delete=m.PROTECT)
    actor = m.ForeignKey(User, on_delete=m.PROTECT)
    when = m.DateTimeField(auto_now_add=True)
    state = m.CharField(max_length=15)


class ExchangeRate(m.Model):
    month = m.CharField(max_length=7)
    currency = m.CharField(max_length=3)
    units = m.DecimalField(max_digits=20, decimal_places=8)

    class Meta:
        unique_together = ("month", "currency")


class RunningTimer(m.Model):
    owner = m.OneToOneField(User, on_delete=m.CASCADE)
    client = m.ForeignKey(Client, on_delete=m.PROTECT)
    task = m.CharField(max_length=240)
    billable = m.BooleanField(default=True)
    link = m.URLField(blank=True, max_length=2048)
    started = m.DateTimeField()
    work_date = m.DateField()


class Priority(m.Model):
    due_date = m.DateField(null=True, blank=True)
    due_time = m.TimeField(null=True, blank=True)

    @property
    def deadline_status(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        if not self.due_date:
            return ""
        now = datetime.now(ZoneInfo("Asia/Manila"))
        if now.date() > self.due_date or (now.date() == self.due_date and self.due_time and now.time().replace(second=0, microsecond=0) > self.due_time):
            return "Overdue"
        return "Due today" if now.date() == self.due_date else "Due"

    assigned_by = m.ForeignKey(User, null=True, on_delete=m.SET_NULL, related_name="assigned_tasks")
    position = m.PositiveIntegerField(default=2147483647)
    client = m.ForeignKey(Client, null=True, blank=True, on_delete=m.PROTECT)
    link = m.URLField(max_length=2048, blank=True)
    day = m.DateField(db_index=True)
    recipient = m.ForeignKey(User, null=True, on_delete=m.CASCADE)
    body = m.TextField(max_length=2000)


class PriorityDone(m.Model):
    marked_by = m.ForeignKey(User, null=True, blank=True, on_delete=m.SET_NULL, related_name="marked_completions")
    completed_at = m.DateTimeField(auto_now_add=True, null=True)
    employee = m.ForeignKey(User, on_delete=m.CASCADE)
    priority = m.ForeignKey(Priority, on_delete=m.CASCADE)
    task_key = m.CharField(max_length=64)

    class Meta:
        constraints = [
            m.UniqueConstraint(fields=["employee", "priority", "task_key"], name="one_priority_completion")
        ]


class EmployeeReminder(m.Model):
    author = m.ForeignKey(User, null=True, on_delete=m.SET_NULL, related_name="written_reminders")
    employee = m.OneToOneField(User, on_delete=m.CASCADE)
    body = m.TextField(max_length=2000)


class TeamReminder(m.Model):
    author = m.ForeignKey(User, null=True, on_delete=m.SET_NULL)
    body = m.TextField(max_length=2000)


class Presence(m.Model):
    employee = m.OneToOneField(User, on_delete=m.CASCADE)
    seen = m.DateTimeField()
