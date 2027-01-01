from django.utils import timezone as notice_time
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
    bill_to = m.CharField(max_length=240, blank=True)
    default_notes = m.CharField(max_length=300, blank=True)
    default_discount = m.DecimalField(max_digits=14, decimal_places=4, default=0)
    default_client_fee = m.DecimalField(max_digits=14, decimal_places=4, default=0)
    default_platform_fee = m.DecimalField(max_digits=14, decimal_places=4, default=0)
    default_tax = m.DecimalField(max_digits=14, decimal_places=2, default=0)

    company_owner = m.CharField(max_length=120, blank=True)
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
    pay_details = m.JSONField(default=dict, blank=True)
    payslip = m.ForeignKey("StaffDocument",null=True,on_delete=m.SET_NULL,related_name="+")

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


class InvoiceSequence(m.Model):
    year = m.PositiveIntegerField(primary_key=True)
    last = m.PositiveIntegerField(default=10000)


class Invoice(m.Model):
    due_date = m.DateField(null=True,blank=True)
    sent_at = m.DateTimeField(null=True,blank=True)

    @property
    def overdue(self):
        from .business import localday
        return self.number and not self.paid_at and self.due_date and self.due_date<localday() and self.balance>0

    previous_number = m.CharField(max_length=30, blank=True, default="")
    reference = m.CharField(max_length=30, unique=True, null=True)

    @property
    def display_number(self):
        return self.number or self.reference or "Draft"

    def save(self, *args, **kwargs):
        from .numbering import reserve
        if not self.number and self.issued and not (self.reference or "").startswith(f"PC-{self.issued.year:04}-"):
            self.reference=reserve(self.issued.year)
        super().save(*args, **kwargs)

    billing_address = m.CharField(max_length=240, blank=True)
    company_owner = m.CharField(max_length=120, blank=True)
    discount = m.DecimalField(max_digits=14, decimal_places=4, default=0)
    client_fee = m.DecimalField(max_digits=14, decimal_places=4, default=0)
    platform_fee = m.DecimalField(max_digits=14, decimal_places=4, default=0)

    bank_fee_rate = m.DecimalField(max_digits=20, decimal_places=8, null=True, blank=True)
    bank_fee_php = m.DecimalField(max_digits=16, decimal_places=2, default=0)
    deductions = m.JSONField(default=dict, blank=True)

    @property
    def payout_fees(self):
        if self.deductions:
            return sum(Decimal(item["amount"]) for item in self.deductions.values())
        return self.platform_fee

    @property
    def converted_bank_fee(self):
        if self.currency=="PHP":
            return self.bank_fee_php
        return money(self.bank_fee_php/self.bank_fee_rate,self.currency) if self.bank_fee_rate else Decimal(0)

    @property
    def total_deductions(self):
        return self.payout_fees+self.converted_bank_fee

    @property
    def net_receipt(self):
        return money(self.total-self.total_deductions,self.currency)

    @property
    def installments(self):
        return [e for e in self.cashentry_set.all() if e.installment and not e.void] if self.pk else []

    @property
    def collected(self):
        if self.paid_at:
            return self.total
        return sum((e.amount for e in self.installments),money(0,self.currency))

    @property
    def expected(self):
        if self.paid_at:
            return money(0,self.currency)
        rows=self.installments
        bank=self.bank_fee_php-sum(e.fee for e in rows)
        bank_fx=bank if self.currency=="PHP" else bank/self.bank_fee_rate if self.bank_fee_rate else Decimal(0)
        return money(self.total-self.payout_fees-sum(e.amount-e.commission for e in rows)-bank_fx,self.currency)


    @property
    def taxable(self):
        return money(self.subtotal - self.discount + self.client_fee, self.currency)

    paid_at = m.DateTimeField(null=True)

    @property
    def state(self):
        return "Draft" if not self.number else "No balance" if self.total==0 else "Paid" if self.paid_at else "Partial" if self.installments else "Pending"

    @property
    def balance(self):
        return self.total-self.collected

    client = m.ForeignKey(Client, on_delete=m.PROTECT)
    month = m.CharField(max_length=7)
    currency = m.CharField(max_length=3)
    method = m.CharField(max_length=10)
    revision = m.PositiveIntegerField(default=0)
    number = m.CharField(max_length=30, unique=True, null=True)
    issued = m.DateField()
    sender = m.CharField(
        max_length=160, default="PilotCow Animation Studio"
    )
    tax_id = m.CharField(max_length=60, blank=True)
    recipient = m.CharField(max_length=240)
    tax = m.DecimalField(max_digits=5, decimal_places=2, default=0)
    notes = m.CharField(max_length=300, blank=True)

    @property
    def subtotal(self):
        return money(sum(l.amount for l in self.line_set.all() if not l.excluded), self.currency)

    @property
    def taxes(self):
        return money(self.taxable * self.tax / 100, self.currency)

    @property
    def gross_total(self):
        return self.taxable + self.taxes

    @property
    def total(self):
        return self.gross_total


class Line(m.Model):
    excluded = m.BooleanField(default=False)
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
    official_position = m.CharField(max_length=100,blank=True)
    employment_start = m.DateField(null=True,blank=True)
    honorific = m.CharField(max_length=8,blank=True)
    verified_by = m.ForeignKey(User,on_delete=m.SET_NULL,null=True,related_name="verified_records")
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
    importance = m.CharField(max_length=8,default="Normal")
    series_key = m.CharField(max_length=36,blank=True,default="")
    notified_at = m.DateTimeField(null=True, default=notice_time.now)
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
    notified_at = m.DateTimeField(null=True, default=notice_time.now)
    author = m.ForeignKey(User, null=True, on_delete=m.SET_NULL, related_name="written_reminders")
    employee = m.OneToOneField(User, on_delete=m.CASCADE)
    body = m.TextField(max_length=2000)


class TeamReminder(m.Model):
    notified_at = m.DateTimeField(null=True, default=notice_time.now)
    author = m.ForeignKey(User, null=True, on_delete=m.SET_NULL)
    body = m.TextField(max_length=2000)


class Presence(m.Model):
    employee = m.OneToOneField(User, on_delete=m.CASCADE)
    seen = m.DateTimeField()


class InvoiceSender(m.Model):
    sender = m.CharField(max_length=160)
    tax_id = m.CharField(max_length=60, blank=True)


class WorksheetRequest(m.Model):
    employee = m.ForeignKey(User, on_delete=m.CASCADE)
    month = m.CharField(max_length=7)
    due = m.DateField()

    class Meta:
        constraints = [m.UniqueConstraint(fields=["employee", "month"], name="one_request_per_employee_month")]


class BankAccount(m.Model):
    wallet = m.BooleanField(default=False, verbose_name="Foreign currency wallet")
    is_credit_card = m.BooleanField(default=False, verbose_name="Credit card")
    statement_balance = m.DecimalField(max_digits=16,decimal_places=2,null=True,blank=True)
    balance_date = m.DateField(null=True,blank=True)
    name = m.CharField(max_length=100, unique=True)
    provider = m.CharField(max_length=80)
    currency = m.CharField(max_length=3, choices=CURRENCIES, default="PHP")
    last_four = m.CharField(max_length=4, blank=True)
    archived = m.BooleanField(default=False)

    def __str__(self):
        return f"{self.provider} · {self.name} ({self.currency})"


class Subscription(m.Model):
    # Earlier schedule segments preserve the original dates if a charge is voided.
    schedule = m.JSONField(default=list, blank=True, editable=False)
    owner_name = m.CharField(max_length=90,blank=True)
    vendor = m.CharField(max_length=120)
    currency = m.CharField(max_length=3, choices=CURRENCIES, default="USD")
    amount = m.DecimalField(max_digits=16, decimal_places=4)
    starts = m.DateField()
    frequency = m.IntegerField(choices=[(1,"Monthly"),(3,"Quarterly"),(12,"Yearly")], default=1)
    account = m.ForeignKey(BankAccount, null=True, blank=True, on_delete=m.PROTECT)
    state = m.CharField(max_length=10, choices=[(v,v) for v in ("Active","Paused","Cancelled")], default="Active")

    def __str__(self):
        return self.vendor


class CashEntry(m.Model):
    wallet_rate = m.DecimalField(max_digits=20, decimal_places=8, null=True, blank=True)
    in_snapshot = m.BooleanField(default=False)

    @property
    def wallet_units(self):
        return self.amount-self.commission if self.kind=="Income" else self.amount

    @property
    def wallet_value(self):
        return money(self.wallet_units*self.wallet_rate,"PHP") if self.wallet_rate else None

    @property
    def wallet_fx(self):
        if self.kind == "Transfer" and self.wallet_rate and self.php is not None:
            return self.php - money(self.amount*self.wallet_rate,"PHP") + money(self.commission*self.wallet_rate,"PHP")
        return Decimal(0)

    reimbursable = m.BooleanField(default=False)
    vat_mode = m.CharField(max_length=10, blank=True, choices=[
        ("","Not recorded"),("none","No VAT"),("included","VAT inclusive"),
        ("excluded","VAT exclusive")])
    vat_override = m.DecimalField(max_digits=16,decimal_places=4,null=True,blank=True)
    vat_amount = m.DecimalField(max_digits=16,decimal_places=4,default=0)
    vat_php = m.DecimalField(max_digits=16,decimal_places=2,default=0)
    vat_claimable = m.BooleanField(default=False)
    supplier_tin = m.CharField(max_length=48,blank=True)
    invoice_ref = m.CharField(max_length=100,blank=True)

    @property
    def before_vat_php(self):
        return self.php-self.vat_php if self.php is not None else None


    installment = m.PositiveIntegerField(default=0)
    allocated_fees = m.JSONField(default=dict,blank=True)
    kind = m.CharField(max_length=10, choices=[(v,v) for v in ("Income","Expense","Transfer")])
    title = m.CharField(max_length=200)
    category = m.CharField(max_length=80)
    day = m.DateField()
    currency = m.CharField(max_length=3, choices=CURRENCIES, default="PHP")
    amount = m.DecimalField(max_digits=16, decimal_places=4)
    php = m.DecimalField(max_digits=16, decimal_places=2, null=True)
    fee = m.DecimalField(max_digits=16, decimal_places=2, default=0)
    commission = m.DecimalField(max_digits=16, decimal_places=4, default=0)
    account = m.ForeignKey(BankAccount, null=True, blank=True, on_delete=m.PROTECT)
    destination = m.ForeignKey(BankAccount, related_name="incoming", null=True, blank=True, on_delete=m.PROTECT)
    notes = m.TextField(max_length=600, blank=True)
    invoice = m.ForeignKey(Invoice, null=True, on_delete=m.PROTECT)
    payroll = m.ForeignKey(Sheet, null=True, on_delete=m.PROTECT)
    subscription = m.ForeignKey(Subscription, null=True, on_delete=m.PROTECT)
    renewal = m.DateField(null=True)
    void = m.BooleanField(default=False)
    revision = m.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            m.UniqueConstraint(fields=[field], condition=m.Q(void=False), name="active_cash_"+field)
            for field in ("payroll",)
        ] + [m.UniqueConstraint(fields=["invoice","installment"],condition=m.Q(void=False),name="unique_receipt"),m.UniqueConstraint(
            fields=["subscription", "renewal"],
            condition=m.Q(void=False, day__year=m.F("renewal__year"), day__month=m.F("renewal__month")),
            name="active_renewal_in_cycle",
        )]

    @property
    def rate(self):
        if self.wallet_rate:
            return self.wallet_rate
        if self.php is None or self.amount <= self.commission:
            return None
        return self.php/(self.amount-self.commission)

    @property
    def bank_fee(self):
        if self.kind=="Transfer" and self.rate:
            return self.fee+money(self.commission*self.rate,"PHP")
        return self.fee

    @property
    def platform_php(self):
        if self.kind=="Transfer":
            return Decimal(0)
        return money(self.commission*self.rate,"PHP") if self.rate else Decimal(0)

    @property
    def fee_parts(self):
        if self.installment:
            return {label:money(Decimal(v)*self.rate,"PHP") for label,v in self.allocated_fees.items()} if self.rate else {}
        if self.invoice_id and self.invoice.deductions and self.rate:
            return {label:money(Decimal(self.invoice.deductions[key]["amount"])*self.rate,"PHP")
                    for key,label in [("platform","Platform fees"),("withdrawal","Withdrawal fees"),("other","Other deductions")]}
        return {"Platform fees":self.platform_php}

    @property
    def invoice_fees(self):
        if not self.invoice_id:
            return {}
        if self.php is not None:
            return self.fee_parts
        if self.invoice.deductions:
            return {label:Decimal(self.invoice.deductions[key]["amount"])
                    for key,label in [("platform","Platform fees"),("withdrawal","Withdrawal fees"),("other","Other deductions")]}
        return {"Platform fees":self.commission}

    @property
    def impact(self):
        if self.php is None:
            return None
        if self.kind == "Transfer":
            return -self.bank_fee
        return (self.php if self.kind == "Income" else -self.php)-self.fee


class FinanceFile(m.Model):
    entry = m.ForeignKey(CashEntry, null=True, on_delete=m.PROTECT)
    account = m.ForeignKey(BankAccount, null=True, on_delete=m.PROTECT)
    month = m.CharField(max_length=7)
    name = m.CharField(max_length=255)
    encrypted = m.BinaryField()


class FinanceChange(m.Model):
    actor = m.ForeignKey(User, on_delete=m.PROTECT)
    time = m.DateTimeField(auto_now_add=True)
    detail = m.TextField()


class ChartAccount(m.Model):
    TYPES = [(v,v) for v in ("Asset","Liability","Equity","Income","Expense","Transfer")]
    code = m.CharField(max_length=16, unique=True)
    name = m.CharField(max_length=80)
    kind = m.CharField(max_length=10, choices=TYPES)
    archived = m.BooleanField(default=False)
    automatic = m.BooleanField(default=False)

    class Meta:
        ordering = ["code"]
        constraints = [m.UniqueConstraint(fields=["kind","name"],name="unique_chart_category")]


class TrainingCategory(m.Model):
    name = m.CharField(max_length=90, unique=True)
    color = m.CharField(max_length=7, default="#632780")
    icon = m.CharField(max_length=5)
    archived = m.BooleanField(default=False)

    def __str__(self):
        return self.name

    class Meta:
        ordering = ["name"]


class SoftwareLogo(m.Model):
    name=m.CharField(max_length=55,unique=True)
    image=m.BinaryField()


class Training(m.Model):
    gradient=m.CharField(max_length=20,blank=True)
    logos=m.JSONField(default=list,blank=True)

    rank = m.PositiveIntegerField(default=2147483647)
    cover = m.BinaryField(blank=True,default=bytes)

    title = m.CharField(max_length=180)
    description = m.TextField(blank=True)
    category = m.ForeignKey(TrainingCategory, on_delete=m.PROTECT)
    status = m.CharField(max_length=12, default="Draft")

    def __str__(self):
        return self.title

    class Meta:
        ordering = ["title", "id"]


class Lesson(m.Model):
    project_due = m.DateField(null=True, blank=True)
    optional = m.BooleanField(default=False)
    gate = m.BooleanField(default=False)
    revisions = m.BooleanField(default=True)
    restricted = m.BooleanField(default=False)
    audience = m.ManyToManyField(User,blank=True,related_name="selected_lessons")

    training = m.ForeignKey(Training, on_delete=m.CASCADE, related_name="lessons")
    position = m.PositiveIntegerField(default=0)
    title = m.CharField(max_length=180)
    kind = m.CharField(max_length=12, choices=[(i,i) for i in ("Reading","MP4","YouTube","ClickUp")] + [("Series","Video series"),("Project","Project")])
    practice = m.TextField(blank=True)
    series_seconds = m.PositiveIntegerField(null=True, blank=True)

    @property
    def duration_seconds(self):
        return self.series_seconds if self.kind=="Series" else (self.minutes or 0)*60

    content = m.TextField(blank=True)
    url = m.URLField(blank=True, max_length=2000)
    minutes = m.PositiveIntegerField(null=True, blank=True)
    links = m.TextField(blank=True)

    class Meta:
        ordering = ["position", "id"]


class Submission(m.Model):
    lesson = m.ForeignKey(Lesson,on_delete=m.CASCADE,related_name="submissions")
    user = m.ForeignKey(User,on_delete=m.CASCADE)
    version = m.PositiveIntegerField()
    state = m.CharField(max_length=18,default="Draft")
    notes = m.TextField(blank=True)
    links = m.TextField(blank=True)
    feedback = m.TextField(blank=True)
    submitted = m.DateTimeField(null=True)
    reviewed = m.DateTimeField(null=True)
    reviewer = m.ForeignKey(User,null=True,on_delete=m.SET_NULL,related_name="project_reviews")

    class Meta:
        unique_together = ("lesson","user","version")
        ordering = ["-version"]


class LessonFile(m.Model):
    submission = m.ForeignKey(Submission,null=True,on_delete=m.CASCADE,related_name="uploads")
    lesson = m.ForeignKey(Lesson, on_delete=m.CASCADE, related_name="files")
    role = m.CharField(max_length=12)
    name = m.CharField(max_length=255)
    size = m.PositiveIntegerField()


class Enrollment(m.Model):
    deadline_history = m.JSONField(default=list,blank=True)
    notified_at = m.DateTimeField(null=True, default=notice_time.now)
    training = m.ForeignKey(Training, on_delete=m.CASCADE, related_name="enrollments")
    user = m.ForeignKey(User, on_delete=m.CASCADE)
    instructions = m.TextField(blank=True)
    due = m.DateField(null=True, blank=True)

    class Meta:
        unique_together = ("training", "user")


class LessonDone(m.Model):
    lesson = m.ForeignKey(Lesson, on_delete=m.CASCADE)
    user = m.ForeignKey(User, on_delete=m.CASCADE)
    finished = m.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("lesson", "user")


class LessonChunk(m.Model):
    asset = m.ForeignKey(LessonFile, on_delete=m.CASCADE)
    encrypted = m.BinaryField()


class LessonVideo(m.Model):
    lesson = m.ForeignKey(Lesson, on_delete=m.CASCADE, related_name="videos")
    position = m.PositiveIntegerField()
    title = m.CharField(max_length=180)
    source = m.CharField(max_length=10, choices=[(i,i) for i in ("YouTube","MP4","ClickUp")])
    url = m.URLField(max_length=2000, blank=True)
    description = m.TextField(blank=True)
    seconds = m.PositiveIntegerField()
    asset = m.OneToOneField(LessonFile, null=True, on_delete=m.SET_NULL)

    class Meta:
        ordering = ["position","id"]


class VideoDone(m.Model):
    video = m.ForeignKey(LessonVideo, on_delete=m.CASCADE, related_name="checks")
    user = m.ForeignKey(User, on_delete=m.CASCADE)
    finished = m.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("video","user")


class LearningPresence(m.Model):
    clip = m.PositiveIntegerField(default=0)
    user = m.OneToOneField(User, on_delete=m.CASCADE)
    lesson = m.ForeignKey(Lesson, on_delete=m.CASCADE)
    tab = m.CharField(max_length=48)
    state = m.CharField(max_length=12)
    seen = m.DateTimeField()


class LearningDay(m.Model):
    user = m.ForeignKey(User, on_delete=m.CASCADE)
    lesson = m.ForeignKey(Lesson, on_delete=m.CASCADE)
    day = m.DateField()
    seconds = m.PositiveIntegerField(default=0)

    class Meta:
        unique_together = ("user", "lesson", "day")


class NotificationRead(m.Model):
    user = m.ForeignKey(User, on_delete=m.CASCADE)
    token = m.CharField(max_length=64)

    class Meta:
        unique_together = ("user", "token")


class Quiz(m.Model):
    lesson=m.OneToOneField(Lesson,on_delete=m.CASCADE)
    title=m.CharField(max_length=160)
    passing=m.PositiveSmallIntegerField(default=80)
    questions=m.JSONField()


class Attempt(m.Model):
    quiz=m.ForeignKey(Quiz,on_delete=m.CASCADE)
    user=m.ForeignKey(User,on_delete=m.CASCADE)
    number=m.PositiveSmallIntegerField()
    started=m.DateTimeField(auto_now_add=True)
    submitted=m.DateTimeField(null=True)
    answers=m.JSONField(default=list)
    score=m.PositiveSmallIntegerField(null=True)

    class Meta:
        unique_together=("quiz","user","number")


class WatchDay(m.Model):
    user=m.ForeignKey(User,on_delete=m.CASCADE)
    lesson=m.ForeignKey(Lesson,on_delete=m.CASCADE)
    clip=m.PositiveIntegerField(default=0)
    title=m.CharField(max_length=180)
    day=m.DateField()
    seconds=m.PositiveIntegerField(default=0)
    duration=m.PositiveIntegerField(default=0)
    ended=m.BooleanField(default=False)

    class Meta:
        unique_together=("user","lesson","clip","day")


class StaffTemplate(m.Model):
    kind=m.CharField(max_length=30)
    title=m.CharField(max_length=140)
    body=m.TextField()


class StaffDocument(m.Model):
    historical_paid_on = m.DateField(null=True, blank=True, editable=False)
    generation_key = m.CharField(max_length=64, null=True, unique=True)
    employee=m.ForeignKey(User,on_delete=m.PROTECT,related_name="staff_docs")
    issuer=m.ForeignKey(User,on_delete=m.PROTECT)
    kind=m.CharField(max_length=30)
    title=m.CharField(max_length=140)
    month=m.CharField(max_length=7)
    encrypted=m.BinaryField()
    created=m.DateTimeField(auto_now_add=True)
    requested=m.BooleanField(default=False)
    signed=m.DateTimeField(null=True)


class LeaveRequest(m.Model):
    half_day = m.BooleanField(default=False)
    attachment = m.BinaryField(null=True)
    attachment_name = m.CharField(max_length=150,blank=True)
    letter = m.OneToOneField(StaffDocument,null=True,on_delete=m.PROTECT)
    employee=m.ForeignKey(User,on_delete=m.PROTECT)
    start=m.DateField()
    end=m.DateField()
    kind=m.CharField(max_length=40)
    reason=m.CharField(max_length=800,blank=True)
    status=m.CharField(max_length=12,default="Pending")
    response=m.CharField(max_length=500,blank=True)
    reviewer=m.ForeignKey(User,on_delete=m.PROTECT,null=True,related_name="leave_decisions")
    decided=m.DateTimeField(null=True)


class LetterSettings(m.Model):
    company = m.CharField(max_length=120, default="PilotCow Animation Studio")
    location = m.CharField(max_length=120, default="Cabatuan, Isabela, Philippines")
    signatory = m.CharField(max_length=100, default="Princess Marie Juan")
    designation = m.CharField(max_length=80, default="Founder/CEO")
    encrypted = m.BinaryField(default=bytes, blank=True)


class FileRequest(m.Model):
    employee = m.ForeignKey(User, on_delete=m.PROTECT)
    kind = m.CharField(max_length=30)
    month = m.CharField(max_length=7)
    created = m.DateTimeField(auto_now_add=True)
    note = m.CharField(max_length=300, blank=True)
    document = m.OneToOneField(StaffDocument, null=True, on_delete=m.PROTECT)
    declined = m.BooleanField(default=False)


class EmployeeIdentity(m.Model):
    user = m.OneToOneField(User, primary_key=True, on_delete=m.CASCADE, related_name="employee_identity")
    code = m.CharField(max_length=11, unique=True, editable=False)


class PayslipRevision(m.Model):
    """Encrypted copy of a superseded release, including its own acknowledgment."""
    document = m.ForeignKey(StaffDocument, on_delete=m.PROTECT, related_name="revisions")
    version = m.PositiveIntegerField()
    encrypted = m.BinaryField()
    signed = m.DateTimeField(null=True)
    changed_by = m.ForeignKey(User, on_delete=m.PROTECT)
    changed_at = m.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [m.UniqueConstraint(fields=["document", "version"], name="unique_payslip_revision")]


class NDAReplacement(m.Model):
    """Keep the original request for admin history, but retire its signing link."""
    original = m.OneToOneField(StaffDocument, on_delete=m.PROTECT, related_name="replaced_by")
    current = m.OneToOneField(StaffDocument, on_delete=m.PROTECT, related_name="replaces")


class PrepaidExpense(m.Model):
    submission = m.UUIDField(null=True, unique=True, editable=False)
    purchase = m.OneToOneField(CashEntry, on_delete=m.PROTECT, related_name="prepaid")
    start = m.DateField()
    end = m.DateField()

    class Meta:
        constraints = [
            m.CheckConstraint(condition=m.Q(end__gte=m.F("start")), name="valid_service_period"),
        ]


class CardPlan(m.Model):
    purchase = m.OneToOneField(CashEntry, on_delete=m.PROTECT, related_name="card_plan")
    term = m.PositiveSmallIntegerField()
    interest = m.DecimalField(max_digits=16, decimal_places=2)
    fees = m.DecimalField(max_digits=16, decimal_places=2)
    quoted = m.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True)
    total = m.DecimalField(max_digits=16, decimal_places=2)
    first_due = m.DateField(null=True, blank=True)
    agreement = m.OneToOneField(FinanceFile, null=True, on_delete=m.PROTECT, related_name="agreement_for")
    confirmed = m.BooleanField(default=False)
    revision = m.PositiveIntegerField(default=0)

    @property
    def principal(self):
        return self.purchase.php

    @property
    def discrepancy(self):
        return self.quoted * self.term - self.total if self.quoted else Decimal(0)


class CardPaymentDue(m.Model):
    plan = m.ForeignKey(CardPlan, on_delete=m.PROTECT, related_name="dues")
    number = m.PositiveSmallIntegerField()
    due = m.DateField()
    principal = m.DecimalField(max_digits=16, decimal_places=2)
    interest = m.DecimalField(max_digits=16, decimal_places=2)
    fees = m.DecimalField(max_digits=16, decimal_places=2)
    payment = m.OneToOneField(CashEntry, null=True, on_delete=m.PROTECT, related_name="settles_due")

    @property
    def settlement(self):
        if self.payment_id:
            return self.payment
        if hasattr(self, "bill_line"):
            return self.bill_line.settled or self.bill_line.statement.transfer

    @property
    def amount(self):
        return self.principal + self.interest + self.fees

    class Meta:
        ordering = ["number"]
        constraints = [
            m.UniqueConstraint(fields=["plan", "number"], name="unique_card_payment_number"),
            m.CheckConstraint(condition=m.Q(principal__gte=0, interest__gte=0, fees__gte=0),
                              name="nonnegative_card_payment"),
        ]


class CardStatement(m.Model):
    digest = m.CharField(max_length=64, null=True, unique=True)
    reviewed = m.BooleanField(default=False)
    start = m.DateField(null=True)
    end = m.DateField(null=True)
    due_date = m.DateField(null=True)
    opening = m.DecimalField(max_digits=16, decimal_places=2, default=0)
    closing = m.DecimalField(max_digits=16, decimal_places=2, default=0)
    version = m.PositiveIntegerField(default=0)

    card = m.ForeignKey(BankAccount, on_delete=m.PROTECT)
    month = m.CharField(max_length=7)
    file = m.OneToOneField(FinanceFile, on_delete=m.PROTECT)
    transfer = m.OneToOneField(CashEntry, null=True, on_delete=m.PROTECT, related_name="card_bill")

    class Meta:
        constraints = [m.UniqueConstraint(fields=["card","month"], condition=m.Q(transfer__isnull=False),
                                          name="one_confirmed_card_statement"),
                       m.UniqueConstraint(fields=["card","month"], condition=m.Q(reviewed=True),
                                          name="one_reviewed_bill")]


class StatementLine(m.Model):
    personal = m.BooleanField(default=False)
    settled = m.ForeignKey(CashEntry, null=True, related_name="settled_lines", on_delete=m.PROTECT)
    kind = m.CharField(max_length=20, default="purchase")
    day = m.DateField(null=True)
    amount = m.DecimalField(max_digits=16,decimal_places=2,default=0)

    statement = m.ForeignKey(CardStatement, on_delete=m.PROTECT)
    charge = m.OneToOneField(CashEntry, null=True, related_name="bill_line", on_delete=m.PROTECT)
    due = m.OneToOneField(CardPaymentDue, null=True, related_name="bill_line", on_delete=m.PROTECT)


class CardRemittance(m.Model):
    statement = m.ForeignKey(CardStatement, related_name="payments", on_delete=m.PROTECT)
    transfer = m.OneToOneField(CashEntry, related_name="remittance", on_delete=m.PROTECT)


class StatementRevision(m.Model):
    statement = m.ForeignKey(CardStatement, related_name="history", on_delete=m.PROTECT)
    actor = m.ForeignKey(User, on_delete=m.PROTECT)
    time = m.DateTimeField(auto_now_add=True)
    reason = m.CharField(max_length=300)
    encrypted = m.BinaryField()
