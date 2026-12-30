from datetime import date
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase

from .business import next_unpaid, paid_cycles
from .installments import allocations
from .models import (BankAccount, CardPaymentDue, CardPlan, CashEntry, FinanceChange,
                     FinanceFile, PrepaidExpense, Subscription)


class PurchaseSchedules(TestCase):
    def setUp(self):
        self.owner = User.objects.create(username="admin", is_staff=True)
        self.client.force_login(self.owner)
        self.card = BankAccount.objects.create(provider="RCBC", name="Card")
        self.bank = BankAccount.objects.create(provider="Bank", name="Savings")
        self.expense = CashEntry.objects.create(kind="Expense", account=self.card,
            day=date(2023,12,15), title="Annual software", category="Software subscriptions",
            currency="USD", amount=2, php=100)
        self.url = f"/?page=Prepaids&month=2024-01&purchase={self.expense.pk}"
        self.terms = dict(action="plan", card="on", term=2, interest=9, fees=1,
                          quoted=55, total=110, first_due="2024-01-31")
        self.schedule = dict(action="schedule", revision=0, confirm="on")
        for i, values in enumerate([("2024-01-31", 48, 6, 1), ("2024-02-29", 52, 3, 0)], 1):
            for key, value in zip(("due", "principal", "interest", "fees"), values):
                self.schedule[f"{i}-{key}"] = value

    def post(self, **data):
        return self.client.post(self.url, data)

    def transfer(self, **kwargs):
        data = dict(kind="Transfer", day=date(2024,2,1), account=self.bank, destination=self.card,
                    amount=55, php=55, title="Posted payment", category="Bank transfer")
        return CashEntry.objects.create(**dict(data, **kwargs))

    def test_higgsfield_quote_only_never_plugs_discrepancy(self):
        CashEntry.objects.filter(pk=self.expense.pk).update(title="Higgsfield", php=D("36071.41"))
        self.post(action="invoice", files=SimpleUploadedFile("vendor.pdf", b"invoice"))
        data = dict(action="plan", card="on", term=12, interest="4330.27", fees="0",
                    quoted="3367.29", total="40401.68")
        self.post(**data, agreement=SimpleUploadedFile("agreement.pdf", b"private contract"))
        self.post(**data)
        plan = CardPlan.objects.get()
        self.assertEqual(plan.discrepancy, D("5.80"))
        self.assertFalse(plan.confirmed)
        self.assertIsNone(plan.first_due)
        self.assertFalse(plan.dues.exists())
        self.assertEqual(CashEntry.objects.count(), 1)
        self.assertEqual(self.expense.financefile_set.get().name, "vendor.pdf")
        self.assertIsNone(plan.agreement.entry)
        self.assertEqual(self.client.get(f"/?page=Ledger&file={plan.agreement_id}").content, b"private contract")
        self.assertContains(self.client.get(self.url), "₱5.80 schedule discrepancy")
        self.assertContains(self.client.get("/?page=Prepaids"), "Awaiting statement")
        self.assertContains(self.client.get(self.url+"&edit=1"), "12-principal")
        for doc in FinanceFile.objects.all():
            self.client.post("/?page=Ledger", dict(action="remove", document=doc.pk))
        self.assertEqual(FinanceFile.objects.count(), 2)
        self.assertEqual(self.client.get("/?page=Reports&month=2024-01").context["book"]["due_total"], 0)

    def test_new_prepaid_one_vendor_record_rounding_and_period(self):
        path = "/?page=Ledger&add=Expense"
        token = self.client.get(path).context["form"]["submission"].value()
        data = dict(action="save", revision=0, submission=token, day="2023-12-01", title="New subscription",
                    category="Software subscriptions", currency="USD", amount="2", php="100",
                    fee=0, prepay="on", start="2023-12-01", end="2024-02-29", account=self.bank.pk)
        self.client.post(path, dict(data, end="2023-11-02"))
        self.assertEqual(CashEntry.objects.count(), 1)
        response = self.client.post(path, dict(data, files=SimpleUploadedFile("receipt.pdf", b"paid")))
        self.assertEqual(response.status_code, 302)
        self.client.post(path, data)
        pre = PrepaidExpense.objects.get()
        self.assertEqual(pre.purchase.financefile_set.get().name, "receipt.pdf")
        self.assertEqual([v for _, v, _ in allocations(pre)], [D("33.33"), D("33.33"), D("33.34")])
        self.assertEqual(CashEntry.objects.count(), 2)
        self.assertEqual(self.client.get("/?page=Reports&month=2023-12").context["cash"]["spent"], 200)
        pre.start = date(2024,2,15)
        pre.end = date(2024,3,14)
        self.assertEqual(sum(v for _, v, _ in allocations(pre)), 100)
        self.assertEqual(list(allocations(pre))[-1][-1], 0)

    def test_actual_statement_cash_accrual_and_duplicate_protection(self):
        self.post(action="prepaid", start="2024-01-01", end="2024-02-29")
        self.post(action="prepaid", start="2024-01-01", end="2024-02-29")
        self.post(**self.terms)
        self.assertEqual(PrepaidExpense.objects.count(), 1)
        self.assertEqual(CashEntry.objects.count(), 1)
        self.assertEqual(list(CardPaymentDue.objects.values_list("due",flat=True)),
                         [date(2024,1,31), date(2024,2,29)])
        pay = self.transfer()
        match = dict(action="match", number=1, payment=pay.pk, revision=0)
        self.post(**match)
        self.assertFalse(CardPaymentDue.objects.filter(payment=pay).exists())
        self.post(**self.schedule)
        self.assertTrue(CardPlan.objects.get().confirmed)
        self.assertContains(self.client.get(self.url), "select transfer")
        self.post(**dict(match, revision=1))
        self.post(**dict(match, revision=2))
        self.post(**dict(match, revision=2, number=2))
        first, second = CardPaymentDue.objects.all()
        self.assertEqual(first.payment_id, pay.pk)
        self.assertIsNone(second.payment_id)
        with self.assertRaises(IntegrityError), transaction.atomic():
            CardPaymentDue.objects.filter(pk=second.pk).update(payment=pay)
        self.assertEqual(CashEntry.objects.count(), 2)
        self.assertEqual(FinanceChange.objects.filter(detail__startswith="Reconciled").count(), 1)
        self.assertEqual(CardPaymentDue.objects.count(), 2)
        self.post(**dict(self.schedule, revision=2, **{"1-interest": 5, "2-interest": 4}))
        first.refresh_from_db()
        self.assertEqual(first.interest, 6)
        for entry in (self.expense, pay):
            self.client.post("/?page=Ledger", {"action":"void", "entry":entry.pk})
            self.client.post(f"/?page=Ledger&add={entry.kind}&record={entry.pk}",
                    dict(action="save", title="edit", day=entry.day, currency="PHP", revision=0,
                         amount=1, php=1, fee=0, commission=0, account=self.bank.pk,
                         destination=self.card.pk, category=entry.category))
            entry.refresh_from_db()
            self.assertFalse(entry.void)
            self.assertNotEqual(entry.php, 1)
        def report(month):
            return self.client.get("/?page=Reports&month="+month).context
        dec, jan, feb = [report(month) for month in ("2023-12", "2024-01", "2024-02")]
        self.assertEqual(dec["summary"]["spent"], 100)
        self.assertEqual(dec["accrual"]["spent"], 0)
        self.assertEqual(dec["cash"]["spent"], 0)
        self.assertEqual(jan["accrual"]["spent"], 57)
        self.assertEqual({k:v for k, v, _ in jan["accrual"]["parts"]}, {
            "Prepaid software amortization":"50.00", "Installment interest":"6.00", "Installment fees":"1.00"})
        self.assertEqual(jan["book"]["due_total"], 55)
        self.assertEqual(jan["book"]["outstanding"], 100)
        self.assertEqual(jan["book"]["balance"], 50)
        self.assertEqual(jan["cash"]["spent"], 0)
        self.assertEqual(feb["book"]["balance"], 0)
        self.assertEqual(feb["book"]["outstanding"], 52)
        self.assertEqual(feb["book"]["unpaid"], 55)
        self.assertEqual(feb["cash"]["spent"], 55)
        self.assertEqual(jan["book"]["paid_total"], 0)
        self.assertEqual(feb["book"]["paid_total"], 55)
        self.assertContains(self.client.get("/?page=Reports&month=2024-02"), "₱55.00 included in cash paid")
        self.assertEqual(feb["accrual"]["spent"], 53)
        plan = feb["book"]["plans"][0]
        self.assertEqual((plan.next_due, plan.remaining), (date(2024,2,29), 1))
        self.post(**dict(match, revision=2, number=2, payment=self.transfer().pk))
        self.assertEqual(report("2024-02")["book"]["outstanding"], 0)
        self.assertEqual(report("2024-02")["accrual"]["spent"], 53)
        self.assertEqual(report("2024-02")["cash"]["spent"], 110)

    def test_invalid_transfer_and_csv_no_partial_updates(self):
        self.post(**dict(self.terms, total=111))
        self.assertFalse(CardPlan.objects.exists())
        self.post(**dict(self.terms, first_due=""))
        csv = b"due,principal,interest,fees\n2024-01-31,48,6,1\n2024-02-29,52,3,0"
        preview = self.post(action="import", revision=0, csv=SimpleUploadedFile("plan.csv", csv))
        self.assertContains(preview, 'value="48"')
        self.assertFalse(CardPaymentDue.objects.exists())
        self.post(**dict(self.schedule, **{"1-principal": 49}))
        self.post(**dict(self.schedule, **{"2-due":"2024-01-01"}))
        self.assertFalse(CardPaymentDue.objects.exists())
        self.post(**self.schedule)
        for bad in (dict(void=True), dict(php=54), dict(amount=54), dict(kind="Expense"),
                    dict(day=date(2022,1,1)), dict(destination=self.bank, account=self.card)):
            self.post(action="match", number=1, revision=1, payment=self.transfer(**bad).pk)
        self.assertFalse(CardPaymentDue.objects.filter(payment__isnull=False).exists())

    def test_subscription_independent_and_private(self):
        sub = Subscription.objects.create(vendor="Annual software", amount=2,
            starts=self.expense.day, frequency=12)
        self.expense.subscription = sub
        self.expense.renewal = sub.starts
        self.expense.save()
        self.post(**self.terms)
        self.post(**self.schedule)
        self.assertEqual(next_unpaid(sub, paid_cycles()), date(2024,12,15))
        self.assertEqual(CashEntry.objects.get().renewal, sub.starts)
        self.client.force_login(User.objects.create(username="other", is_staff=True))
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.post(**self.terms).status_code, 403)

    def test_financed_purchase_without_prepaid_and_quote_mismatch_with_date(self):
        self.post(**dict(self.terms, quoted=56))
        self.assertFalse(CardPaymentDue.objects.exists())
        self.post(**self.schedule)
        self.assertEqual(CardPaymentDue.objects.count(), 2)
        self.assertContains(self.client.get(self.url), "Using the confirmed statement")
        dec = self.client.get("/?page=Reports&month=2023-12").context
        self.assertEqual(dec["accrual"]["spent"], 100)
        self.assertEqual(dec["cash"]["spent"], 0)
        self.assertEqual(self.client.get("/?page=Reports&month=2024-01").context["accrual"]["spent"], 7)
        self.assertEqual(CashEntry.objects.count(), 1)

    def test_separate_agreement_and_receipt_survive_backup(self):
        from cryptography.fernet import Fernet
        from pilot.transfer import archive, recover
        from .finance import cipher
        self.post(action="invoice", files=SimpleUploadedFile("invoice.pdf", b"vendor"))
        self.post(**self.terms, agreement=SimpleUploadedFile("agreement.pdf", b"card"))
        self.post(**self.schedule)
        self.post(action="match", number=1, payment=self.transfer().pk, revision=1)
        key = Fernet.generate_key()
        with archive(key) as backup:
            for model in (CardPaymentDue, CardPlan, FinanceChange, FinanceFile, CashEntry, BankAccount, User):
                model.objects.all().delete()
            recover(key, backup)
        plan = CardPlan.objects.get()
        self.assertEqual(cipher().decrypt(bytes(plan.agreement.encrypted)), b"card")
        self.assertEqual(cipher().decrypt(bytes(plan.purchase.financefile_set.get().encrypted)), b"vendor")
        self.assertEqual(plan.dues.first().payment.php, 55)
        self.assertEqual(CashEntry.objects.count(), 2)

    def upload(self,raw,month="2024-01"):
        BankAccount.objects.filter(pk=self.card.pk).update(is_credit_card=True)
        return self.client.post(f"/?page=Prepaids&month={month}&statement=",dict(
            card=self.card.pk,csv=SimpleUploadedFile("bill.pdf" if raw.startswith(b"%PDF") else "bill.csv",raw))).url

    def review_data(self,url):
        response = self.client.get(url)
        fields = dict(response.context["header"].initial)
        entries = response.context["entries"]
        fields.update(count=len(entries),action="verify",version=response.context["bill"].version,confirm="on")
        for entry in entries:
            fields.update({k:v for k,v in entry.data.items() if v is not False})
        return fields

    def test_one_statement_transfer(self):
        self.post(**self.terms)
        self.post(**self.schedule)
        charge = CashEntry.objects.create(day=date(2024,1,5),account=self.card,title="Hosting",kind="Expense",php=10,amount=10)
        pay = self.transfer(php=65,amount=65)
        raw = b"date,description,amount,type\n2024-01-05,Hosting,10,purchase\n2024-01-31,Annual software,55,installment"
        preview = self.upload(raw)
        self.assertEqual(self.upload(raw),preview)
        data = dict(self.review_data(preview),start="2024-01-01",end="2024-01-31",due_date="2024-02-15",opening=0,closing=65)
        self.assertEqual(data["0-match"],f"e{charge.pk}")
        self.assertEqual(self.client.post(preview,dict(data,closing=66)).status_code,200)
        result=self.client.post(preview,data)
        self.assertEqual(result.status_code,302, [str(x) for x in result.context["messages"]] if result.status_code==200 else "")
        self.assertFalse(CardPaymentDue.objects.first().settlement)
        for _ in range(2):
            self.client.post(preview,dict(version=1,action="pay",cover=charge.bill_line.statement.statementline_set.get(due__isnull=False).pk,confirm="on",transfer=pay.pk))
        self.assertEqual(CardPaymentDue.objects.first().settlement, pay)
        self.assertEqual(CashEntry.objects.count(),3)
        self.assertEqual(self.client.get("/?page=Reports&month=2024-02").context["cash"]["spent"],65)
        self.assertEqual(self.client.get("/?page=Reports&month=2024-01").context["cash"]["spent"],0)

    def sample_pdf(self):
        from reportlab.pdfgen.canvas import Canvas
        from io import BytesIO
        buf = BytesIO()
        pdf = Canvas(buf)
        for n,text in enumerate(["RCBC   SAMPLE ONLY","Statement period: 01/01/2024 - 01/31/2024",
            "Payment due date: 02/20/2024","Previous balance: 500.00","Total amount due: 3,835.29",
            "01/03 01/04 PAYMENT RECEIVED 500.00 CR",
            "01/09 01/10 Cloud hosting 300.00",
            "01/15 01/16 Grocery 200.00",
            "01/16 01/16 Refund 50.00 CR",
            "01/18 01/18 Cashback 12.00 CR",
            "01/22 01/22 Card fee 20.00",
            "01/23 01/23 Finance charge 10.00",
            "01/31 01/31 Higgsfield installment 01/12 3,367.29"]):
            pdf.drawString(30,790-23*n,text)
        pdf.save()
        return buf.getvalue()

    def sample_records(self):
        # Artificial one-row schedule solely for exercising matching. No RCBC terms inferred.
        self.expense.title="Higgsfield"
        self.expense.php=D("3000")
        self.expense.save()
        self.post(action="prepaid",start="2024-01-01",end="2024-12-31")
        plan=CardPlan.objects.create(purchase=self.expense,confirmed=True,term=1,total=D("3367.29"),interest=D("367.29"),fees=0)
        CardPaymentDue.objects.create(plan=plan,number=1,due=date(2024,1,31),principal=3000,interest=D("367.29"),fees=0)
        sub=Subscription.objects.create(vendor="Cloud hosting",amount=300,starts=date(2024,1,9),currency="PHP")
        for name,amount,day in [("Cloud hosting",300,9),("Grocery",200,15)]:
            CashEntry.objects.create(kind="Expense",title=name,account=self.card,category="Other",day=date(2024,1,day),
                amount=amount,php=amount,subscription=sub if day==9 else None,renewal=sub.starts if day==9 else None)
        return self.upload(self.sample_pdf())

    def test_pdf_partial_credit_personal_and_audit(self):
        from .models import CardStatement,CardRemittance
        url=self.sample_records()
        data=self.review_data(url)
        self.assertEqual(data["due_date"],"2024-02-20")
        self.assertEqual(data["closing"],"3835.29")
        self.assertEqual(data["7-kind"],"installment")
        self.assertTrue(data["7-match"].startswith("d"))
        self.assertEqual(data["0-kind"],"payment")
        data["2-personal"]="on"
        self.assertEqual(self.client.post(url,data).status_code,302)
        bill=CardStatement.objects.get()
        report=self.client.get("/?page=Reports&month=2024-01").context
        self.assertEqual(report["accrual"]["spent"],D("885.29"))
        first=self.transfer(php=100,amount=100)
        self.client.post(url,dict(version=1,action="pay",transfer=first.pk,confirm="on"))
        self.assertEqual(self.client.get(url).context["bill"].balance,D("3735.29"))
        self.assertFalse(CardPaymentDue.objects.get().settlement)
        self.client.post(url,dict(version=2,action="pay",transfer=first.pk,confirm="on"))
        self.assertEqual(CardRemittance.objects.count(),1)
        edit=url+"&edit=1"
        correction=self.review_data(edit)
        correction["1-label"]="Corrected merchant"
        self.assertEqual(self.client.post(edit,correction).status_code,200)
        self.assertEqual(self.client.post(edit,dict(correction,reason="Corrected merchant")).status_code,302)
        second=self.transfer(php=D("3735.29"),amount=D("3735.29"))
        self.client.post(url,dict(version=3,action="pay",transfer=second.pk,confirm="on",cover=bill.statementline_set.get(due__isnull=False).pk))
        self.assertEqual(self.client.get(url).context["bill"].status,"Reconciled")
        self.assertEqual(bill.history.count(),4)
        self.assertEqual(CardPaymentDue.objects.get().settlement,second)
        self.assertEqual(self.client.get("/?page=Reports&month=2024-02").context["cash"]["spent"],D("3835.29"))

    def test_duplicates_and_unmatched(self):
        url=self.upload(b"date,description,amount\n2024-01-05,Shop,25\n2024-01-05,Shop,25")
        self.assertContains(self.client.get(url),"Duplicate")
        data=dict(self.review_data(url),start="2024-01-01",end="2024-01-31",due_date="2024-02-10",opening=0,closing=50)
        self.assertEqual(self.client.post(url,data).status_code,200)
        for i in range(2):
            data[f"{i}-duplicate"]="on"
        self.assertContains(self.client.post(url,data),"Link each business charge")

    def test_carry_forward_and_payment_correction(self):
        from .models import CardRemittance
        url=self.sample_records()
        data=self.review_data(url)
        data["2-personal"]="on"
        self.assertEqual(self.client.post(url,data).status_code,302)
        transfer=self.transfer(amount=100,php=100)
        self.client.post(url,dict(version=1,action="pay",transfer=transfer.pk,confirm="on"))
        link=CardRemittance.objects.get()
        self.client.post(url,dict(version=2,action="undo",link=link.pk,reason="Check bank reference"))
        self.assertFalse(CardRemittance.objects.exists())
        self.client.post(url,dict(version=3,action="pay",transfer=transfer.pk,confirm="on"))
        nxt=self.upload(b"date,description,amount,type\n2024-02-01,Payment,100,payment\n2024-02-21,Fee,20,fee","2024-02")
        next_data=dict(self.review_data(nxt),opening="3835.29",closing="3755.29",start="2024-02-01",end="2024-02-29",due_date="2024-03-18")
        self.assertEqual(self.client.post(nxt,dict(next_data,opening="20",closing="-60")).status_code,200)
        self.assertEqual(self.client.post(nxt,next_data).status_code,302)
        self.assertContains(self.client.get(url),"Balance carried")
        self.assertEqual(self.client.get(nxt).context["bill"].balance,D("3755.29"))
        self.assertEqual(self.client.get("/?page=Reports&month=2024-02").context["cash"]["spent"],100)
        self.assertEqual(self.client.get("/?page=Reports&month=2024-02").context["card_total"],100)
        self.assertEqual(self.client.get("/?page=Reports&month=2024-02").context["accrual"]["spent"],270)

    def test_password_or_broken_pdf_and_role(self):
        from .models import CardStatement
        BankAccount.objects.filter(pk=self.card.pk).update(is_credit_card=True)
        url="/?page=Prepaids&statement="
        response=self.client.post(url,dict(card=self.card.pk,csv=SimpleUploadedFile("scan.pdf",b"%PDF-invalid")))
        self.assertContains(response,"unlocked")
        self.assertFalse(CardStatement.objects.exists())
        self.client.force_login(User.objects.create(username="manager33",is_staff=True))
        self.assertEqual(self.client.get(url).status_code,403)

    def test_split_installment_across_cash_months(self):
        url=self.sample_records()
        data=self.review_data(url)
        self.client.post(url,data)
        first=self.transfer(amount=1000,php=1000)
        final=self.transfer(day=date(2024,3,2),amount=D("2835.29"),php=D("2835.29"))
        self.client.post(url,dict(action="pay",transfer=first.pk,confirm="on",version=1))
        line=CardPaymentDue.objects.get().bill_line
        self.client.post(url,dict(action="pay",transfer=final.pk,confirm="on",cover=line.pk,version=2))
        response=self.client.get("/?page=Reports&month=2024-03")
        self.assertContains(response,"₱2,835.29 included in cash paid")
        self.assertEqual(response.context["book"]["paid_total"],D("3367.29"))
        self.assertEqual(response.context["book"]["outstanding"],0)
        self.assertEqual(self.client.get("/?page=Reports&month=2024-02").context["card_total"],1000)
