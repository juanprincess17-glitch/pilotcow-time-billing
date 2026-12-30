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

    def test_one_statement_transfer(self):
        self.post(**self.terms)
        self.post(**self.schedule)
        charge = CashEntry.objects.create(day=date(2024,1,5),account=self.card,title="Hosting",kind="Expense",php=10,amount=10)
        pay = self.transfer(php=65,amount=65)
        url = "/?page=Prepaids&month=2024-01&statement="
        preview = self.client.post(url,dict(card=self.card.pk,csv=SimpleUploadedFile("bill.csv",
            b"date,description,amount\n2024-01-05,Hosting,10\n2024-01-31,Annual software,55"))).url
        self.assertContains(self.client.get(preview),"Confirm reconciliation")
        self.client.post(preview,{"0":"","confirm":"on","transfer":pay.pk})
        self.assertFalse(CardPaymentDue.objects.first().settlement)
        for _ in range(2):
            self.client.post(preview,{"0":f"e{charge.pk}","1":f"d{CardPaymentDue.objects.first().pk}","confirm":"on","transfer":pay.pk})
        self.assertEqual(CardPaymentDue.objects.first().settlement, pay)
        self.assertEqual(CashEntry.objects.count(),3)
        self.assertEqual(self.client.get("/?page=Reports&month=2024-02").context["cash"]["spent"],65)
        self.assertEqual(self.client.get("/?page=Reports&month=2024-01").context["cash"]["spent"],0)
