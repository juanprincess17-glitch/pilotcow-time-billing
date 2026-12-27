from datetime import date
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from .business import next_unpaid, occurrences, paid_cycles
from .models import CashEntry, Subscription


class SubscriptionCycles(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create(username="admin", is_staff=True))
        self.url = "/?page=Renewals&month="

    def plan(self, start, frequency=1):
        return Subscription.objects.create(vendor="Service", amount=100, currency="PHP",
                                           starts=start, frequency=frequency)

    def charge(self, plan, day, due):
        return CashEntry.objects.create(subscription=plan, renewal=due, day=day,
            kind="Expense", title=plan.vendor, amount=100, php=100, currency="PHP")

    @patch("log.business.localday", return_value=date(2026,12,27))
    def test_reporting_month_only_filters_events(self, clock):
        for i in range(10):
            plan = self.plan(date(2027,1,i+1))
            if i < 8:
                self.charge(plan, date(2026,12,i+1), plan.starts)
        before = list(CashEntry.objects.order_by("pk").values())
        for month, count in [("2026-12",0), ("2027-01",10), ("2027-02",10)]:
            page = self.client.get(self.url + month)
            plans = page.context["plans"]
            self.assertEqual(len(plans),10)
            self.assertTrue(all(p.next_due == p.starts and p.renewal_status == "Upcoming" for p in plans))
            self.assertEqual(len(page.context["next_30"]),10)
            events = page.context["upcoming"]
            self.assertEqual(len(events),count)
            self.assertTrue(all(d.strftime("%Y-%m") == month for d, p in events))
        self.assertEqual(list(CashEntry.objects.order_by("pk").values()),before)

    @patch("log.business.localday", return_value=date(2027,1,22))
    def test_mislinked_december_then_real_january_payment(self, clock):
        plan = self.plan(date(2027,1,8))
        old = self.charge(plan,date(2026,12,8),plan.starts)
        before = CashEntry.objects.values().get(pk=old.pk)
        url = f"/?page=Ledger&add=Expense&plan={plan.pk}&due={plan.starts}"
        data = dict(action="save", revision=0, day="2027-01-09", title=plan.vendor,
                    category="Software subscriptions", currency="PHP", amount="100", php="100", fee="0")
        self.assertContains(self.client.post(url,dict(data,day="2026-12-09")), "in the renewal month")
        self.assertEqual(self.client.post(url,data).status_code,302)
        self.assertEqual(next_unpaid(plan,paid_cycles()),date(2027,2,8))
        self.assertEqual(self.client.post(url,dict(data,day="2027-01-12")).status_code,200)
        self.assertEqual(CashEntry.objects.count(),2)
        self.assertEqual(CashEntry.objects.values().get(pk=old.pk),before)
        CashEntry.objects.exclude(pk=old.pk).update(void=True)
        self.assertEqual(next_unpaid(plan,paid_cycles()),plan.starts)

    @patch("log.business.localday", return_value=date(2026,12,27))
    def test_schedule_change_preserves_paid_cycle_and_blocks_stale_edits(self, clock):
        plan = self.plan(date(2026,12,8))
        self.charge(plan,plan.starts,plan.starts)
        before = CashEntry.objects.values().get()
        url = self.url + f"2026-12&add=plan&record={plan.pk}"
        data = dict(action="save",vendor=plan.vendor, currency="PHP", amount="99",frequency="1",
                    state="Active",next_due="2027-03-20",expected_due="2027-01-08")
        self.assertContains(self.client.post(url,dict(data,next_due="2026-12-25")), "Paid cycles cannot be moved")
        self.assertEqual(self.client.post(url,data).status_code,302)
        self.assertContains(self.client.post(url,data),"Reload this plan")
        plan.refresh_from_db()
        self.assertEqual(list(occurrences(plan,date(2027,4,30))),
                         [date(2026,12,8),date(2027,3,20),date(2027,4,20)])
        self.assertEqual(CashEntry.objects.values().get(),before)
        self.assertEqual(next_unpaid(plan,paid_cycles()),date(2027,3,20))
        CashEntry.objects.update(void=True)
        self.assertEqual(next_unpaid(plan,paid_cycles()),date(2026,12,8))

    def test_short_months_keep_anchor(self):
        plan = self.plan(date(2027,1,31))
        self.assertEqual(list(occurrences(plan,date(2027,3,31))),
            [plan.starts,date(2027,2,28),date(2027,3,31)])
        yearly = self.plan(date(2024,2,29),12)
        self.assertEqual(list(occurrences(yearly,date(2028,3,1)))[-1],date(2028,2,29))

    @patch("log.business.localday", return_value=date(2026,12,27))
    def test_edit_first_due_keeps_original_start_and_old_expense(self, clock):
        plan = self.plan(date(2027,1,8))
        row = self.charge(plan,date(2026,12,8),plan.starts)
        before = CashEntry.objects.values().get()
        url = self.url + f"2026-12&add=plan&record={plan.pk}"
        data = dict(action="save",vendor=plan.vendor,currency="PHP",amount="100",frequency="1",
                    state="Active",next_due="2027-01-10",expected_due="2027-01-08")
        self.assertEqual(self.client.post(url,data).status_code,302)
        plan.refresh_from_db()
        self.assertEqual(plan.starts,date(2027,1,8))
        self.assertEqual(next_unpaid(plan,paid_cycles()),date(2027,1,10))
        for section in ("Expenses","Finance","Renewals"):
            page = self.client.get(f"/?page={section}&month=2027-01")
            self.assertEqual(page.context["upcoming"],[(date(2027,1,10),plan)])
        url = f"/?page=Ledger&add=Expense&record={row.pk}"
        charge = dict(action="save",revision=row.revision,day="2026-12-08",title=plan.vendor,
                      category="Software subscriptions",currency="PHP",amount="102",php="102",fee="0")
        self.assertContains(self.client.post(url,charge),"posted subscription payment cannot be changed")
        self.assertEqual(CashEntry.objects.values().get(),before)
