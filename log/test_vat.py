from datetime import date
from decimal import Decimal
from django.test import TestCase
from django.contrib.auth.models import User
from .models import CashEntry
from .business import cash_summary


class VATTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user("admin",is_staff=True))
        self.path="/?page=Ledger&add=Expense"
        self.data=dict(action="save",day="2025-02-12",category="Software subscriptions",
            title="Subscription",amount="1120",fee="10",currency="PHP",revision=0,
            vat_mode="included",invoice_ref="INV-001",supplier_tin="123456789")

    def save(self,**fields):
        r=self.client.post(self.path,dict(self.data,**fields))
        self.assertEqual(r.status_code,302)
        return CashEntry.objects.latest("id")

    def test_inclusive(self):
        row=self.save()
        self.assertEqual((row.php,row.vat_php,row.before_vat_php,row.impact),(1120,120,1000,-1130))
        self.assertFalse(row.vat_claimable)
        self.assertEqual(cash_summary([row])['spent'],1130)

    def test_exclusive_edit(self):
        row=self.save(amount=1000,vat_mode="excluded",vat_claimable="on")
        self.assertEqual((row.amount,row.php,row.vat_amount,row.vat_php),(1120,1120,120,120))
        self.path+=f"&record={row.pk}"
        self.assertEqual(self.client.get(self.path).context['form'].initial['amount'],1000)
        row=self.save(amount=1000,vat_mode="excluded",vat_claimable="on",revision=1)
        self.assertEqual((row.amount,row.php,row.vat_php),(1120,1120,120))
        row=self.save(amount=1000,vat_mode="none",revision=2)
        self.assertEqual((row.php,row.vat_php,row.vat_claimable),(1000,0,False))

    def test_currency_and_quarter(self):
        row=self.save(currency='USD',amount="11.20",php=672,vat_claimable="on")
        self.assertEqual((row.vat_php,row.vat_amount),(72,Decimal("1.20")))
        self.save(day="2025-03-01",vat_override=100)
        self.save(day="2025-04-01")
        void=self.save()
        void.void=True
        void.save()
        url="/?page=Reports&month=2025-02"
        r=self.client.get(url)
        self.assertEqual(r.context["vat_month"]["paid"],72)
        self.assertEqual(r.context["vat_quarter"]["paid"],172)
        self.assertEqual(r.context["vat_quarter"]["claimable"],72)
        self.assertContains(r,"VAT on expenses")
        self.assertEqual(self.client.get(url+"&vatcsv=1").content.count(b"INV-001"),2)

    def test_invalid(self):
        self.client.post(self.path,dict(self.data,vat_override="1120"))
        self.assertFalse(CashEntry.objects.exists())
        self.assertNotContains(self.client.get("/?page=Ledger&add=Income"),'id_vat_mode')
        self.client.force_login(User.objects.create_user("employee"))
        self.assertEqual(self.client.get("/?page=Reports&vatcsv=1").status_code,403)
