from django.test import TestCase
from django.contrib.auth.models import User
from .models import BankAccount,CashEntry,FinanceChange,Subscription
from .business import localday


class Closure(TestCase):
    def test_close_and_restore(self):
        card=BankAccount.objects.create(provider="UnionBank",name="UB Credit Card",last_four="8968",is_credit_card=True)
        debit=BankAccount.objects.create(provider="UnionBank",name="UB Debit Card",last_four="0731")
        day=localday()
        sub=Subscription.objects.create(account=card,vendor="Sample",starts=day,amount=10)
        entry=CashEntry.objects.create(account=card,day=day,title="Prior charge",amount=10,php=10,kind="Expense")
        url="/?page=Banks"
        data=dict(action="close_account",account=card.pk,confirm="yes")
        self.client.force_login(User.objects.create(username="other",is_staff=True))
        self.assertEqual(self.client.post(url,data).status_code,403)
        self.client.force_login(User.objects.create(username="admin",is_staff=True))
        self.assertContains(self.client.get(url),"Close account in PilotCow?")
        self.client.post(url,dict(data,confirm=""))
        self.assertFalse(BankAccount.objects.filter(archived=True).exists())
        result=self.client.post(url,data,follow=True)
        self.assertContains(result,"Closed accounts (1)")
        self.assertEqual(result.context["active_accounts"],[debit])
        self.assertEqual(result.context["closed_accounts"],[card])
        self.assertContains(result,"Prior charge")
        self.assertEqual(CashEntry.objects.get().pk,entry.pk)
        self.assertEqual(self.client.get("/?page=Reports").context["summary"]["spent"],10)
        for path in ["Ledger&add=Expense",f"Ledger&add=Expense&plan={sub.pk}&due={day}","Banks&add=Transfer"]:
            form=self.client.get("/?page="+path).context["form"]
            self.assertNotIn(card,form.fields["account"].queryset)
        self.client.post(url,dict(data,action="restore_account"))
        self.assertFalse(BankAccount.objects.filter(archived=True).exists())
        self.assertTrue(FinanceChange.objects.filter(detail__startswith="Restored account").exists())
