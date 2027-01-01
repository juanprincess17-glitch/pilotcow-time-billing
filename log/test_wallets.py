from datetime import timedelta
from decimal import Decimal
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from .business import localday, linked_payment, cash_summary
from .models import BankAccount, CashEntry, ExchangeRate, Invoice, Line, Client, Subscription
from .wallets import balances


class WalletTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create(username="admin",is_staff=True))
        self.day=localday()
        self.month=self.day.strftime("%Y-%m")
        self.wallet=BankAccount.objects.create(provider="Fiverr",name="Earnings",currency="USD",
            wallet=True,statement_balance=56,balance_date=self.day-timedelta(days=1))
        self.bank=BankAccount.objects.create(provider="Bank",name="Savings")
        ExchangeRate.objects.update_or_create(month=self.month,currency="PHP",defaults={"units":60})
        self.inv=Invoice.objects.create(client=Client.objects.create(name="Sample"),month=self.month,
            currency="USD",issued=self.day,number="PC-2026-10001",platform_fee=20)
        Line.objects.create(invoice=self.inv,rate=100)
        self.inv.refresh_from_db()

    def credit(self):
        self.inv.paid_at=timezone.now()
        self.inv.save()
        row=linked_payment(self.inv)
        data=dict(platform=20,platform_unit="fixed",withdrawal=0,withdrawal_unit="fixed",
                  other=0,other_unit="fixed",account=self.wallet.pk,version=f"{self.inv.revision}-{row.pk}-{row.revision}")
        url=f"/?page=Ledger&payout={self.inv.pk}"
        self.assertEqual(self.client.post(url,data).status_code,302)
        self.client.post(url,data)
        row.refresh_from_db()
        self.assertEqual((row.amount,row.commission,row.php),(100,20,4800))
        self.assertEqual(CashEntry.objects.count(),1)

    def test_snapshot_is_not_income_and_already_includes_credit(self):
        self.wallet.statement_balance=111
        self.wallet.balance_date=self.day
        self.wallet.save()
        self.credit()
        self.assertEqual(balances(self.day)[0].units_held,111)
        summary=self.client.get("/?page=Reports&month="+self.month).context["summary"]
        self.assertEqual((summary["income"],summary["spent"],summary["net"]),(6000,1200,4800))
        self.assertFalse(CashEntry.objects.filter(kind="Transfer").exists())
        self.assertNotIn(self.inv,self.client.get("/?page=Income").context["receivables"])

    def test_wallet_subscription_and_withdrawal(self):
        self.assertEqual(balances(self.day)[0].units_held,56)
        self.assertEqual(cash_summary([])["income"],0)
        self.credit()
        sub=Subscription.objects.create(account=self.wallet,currency="USD",amount=25,
            vendor="Sample subscription",starts=self.day)
        data=dict(day=self.day,revision=0,action="save",currency="USD",account=self.wallet.pk,
                  title=sub.vendor,category="Software subscriptions",amount=25,fee=0)
        self.assertEqual(self.client.post(f"/?page=Ledger&add=Expense&plan={sub.pk}&due={self.day}",data).status_code,302)
        w=balances(self.day)[0]
        self.assertEqual((w.units_held,w.estimate),(111,6660))
        self.assertEqual(cash_summary(CashEntry.objects.all())["net"],3300)
        transfer=dict(data,title="Withdrawal",category="Bank transfer",amount=50,commission=2,
                      destination=self.bank.pk,php=2928,wallet_rate=60)
        self.assertEqual(self.client.post("/?page=Banks&add=Transfer",transfer).status_code,302)
        self.assertEqual(balances(self.day)[0].units_held,61)
        row=CashEntry.objects.get(kind="Transfer")
        self.assertEqual((row.bank_fee,row.wallet_fx),(120,48))
        summary=cash_summary(CashEntry.objects.all())
        self.assertEqual((summary["income"],summary["net"]),(6000,3228))
        for page in ("Finance","Income","Expenses","Banks","Reports"):
            self.assertContains(self.client.get("/?page="+page),"Wallet balances")

    def test_receipt_override_and_missing_rate(self):
        ExchangeRate.objects.filter(currency="PHP").delete()
        url=f"/?page=Ledger&receipt={self.inv.pk}"
        data=dict(day=self.day,revision=self.inv.revision,account=self.wallet.pk,amount=100)
        self.client.post(url,data)
        self.assertFalse(CashEntry.objects.exists())
        self.assertEqual(self.client.post(url,dict(data,wallet_rate=59)).status_code,302)
        self.assertEqual(CashEntry.objects.get().php,4720)
        self.assertEqual(balances(self.day)[0].units_held,136)

    def test_late_link_to_existing_balance_and_service_month(self):
        self.wallet.statement_balance=111
        self.wallet.save()
        self.inv.month="2020-01"
        self.inv.save(update_fields=["month"])
        ExchangeRate.objects.filter(month=self.month,currency="PHP").delete()
        ExchangeRate.objects.update_or_create(month=self.inv.month,currency="PHP",defaults={"units":58})
        data=dict(day=self.day,revision=self.inv.revision,account=self.wallet.pk,amount=100,in_snapshot="on")
        self.assertEqual(self.client.post(f"/?page=Ledger&receipt={self.inv.pk}",data).status_code,302)
        self.assertEqual(CashEntry.objects.get().php,4640)
        self.assertEqual(balances(self.day)[0].units_held,111)

    def test_wallet_income_visible_across_months_without_reposting(self):
        self.credit()
        following=(self.day.replace(day=1)+timedelta(days=32)).strftime("%Y-%m")
        for page in ("Finance","Income"):
            response=self.client.get(f"/?page={page}&month={self.month}")
            self.assertEqual(response.context["summary"]["income"],6000)
            self.assertEqual(response.context["wallet_received"],4800)
            self.assertContains(response,"USD 80.00")
            later=self.client.get(f"/?page={page}&month={following}")
            for view in (response, later):
                tile = view.content.decode().split("<section>Income received",1)[1].split("</section>",1)[0]
                self.assertNotIn("wallet",tile.lower())
                self.assertContains(view,"Net wallet credits")
            self.assertEqual(later.context["summary"]["income"],0)
            self.assertEqual(later.context["wallet_received"],0)
            self.assertEqual(later.context["lifetime_received"],4800)
            self.assertContains(later,"PC-2026-10001")
            self.assertContains(later,"USD 80.00")
        self.assertEqual(CashEntry.objects.count(),1)
