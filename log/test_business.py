from unittest.mock import patch
from datetime import date
from io import BytesIO
from cryptography.fernet import Fernet, InvalidToken
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from pilot.transfer import archive, recover
from .business import cash_summary, cipher, localday, linked_payment, import_paid
from .models import CashEntry, BankAccount, FinanceFile, Sheet, Profile, Subscription


class BusinessTests(TestCase):
    def setUp(self):
        self.admin=User.objects.create(username="admin",is_staff=True)
        self.client.force_login(self.admin)
        self.data=dict(action='save',revision=0,day=localday(),title='Adobe',category='Software subscriptions',
                       currency='USD',amount='60',php='3537',fee='5')

    def test_access(self):
        manager=User.objects.create(username='manager')
        Profile.objects.update_or_create(user=manager,defaults=dict(is_manager=True))
        for user in (manager, User.objects.create(username='staff',is_staff=True)):
            self.client.force_login(user)
            for path in ['Accounts','Finance','Ledger&file=1','Reports&csv=1','Banks','Renewals']:
                self.assertEqual(self.client.get('/?page='+path).status_code,403)

    def test_expense(self):
        path='/?page=Ledger&add=Expense'
        self.assertEqual(self.client.post(path,dict(self.data,files=SimpleUploadedFile('bill.txt',b'private'))).status_code,302)
        row=CashEntry.objects.get()
        self.assertEqual(row.impact,-3542)
        self.assertEqual(self.client.get('/?page=Ledger&file='+str(FinanceFile.objects.get().pk)).content,b'private')
        path+='&record='+str(row.pk)
        self.client.post(path,dict(self.data,php='3500',revision=1))
        self.client.post(path,dict(self.data,php='3600',revision=1))
        row.refresh_from_db()
        self.assertEqual(row.php,3500)

    def test_transfer(self):
        a=BankAccount.objects.create(name='Wise',provider='Wise',currency='USD')
        b=BankAccount.objects.create(name='Savings',provider='BDO')
        self.client.post('/?page=Ledger&add=Transfer',dict(self.data,amount='1000',php='59700',
                         commission='5',category='Bank transfer',account=a.pk,destination=b.pk))
        row=CashEntry.objects.get()
        self.assertEqual(row.impact,-305)
        self.assertEqual(cash_summary([row])['spent'],305)

    def test_pay(self):
        sheet=Sheet.objects.create(owner=self.admin,month='2026-01',paid_at=timezone.now(),paid_summary={'total':'20000'})
        import_paid()
        import_paid()
        row=CashEntry.objects.get()
        result=self.client.post('/?page=Ledger&add=Expense&record='+str(row.pk),self.data)
        self.assertEqual(result.status_code,302)
        row.refresh_from_db()
        self.assertEqual(row.impact,-20005)
        self.assertEqual(row.category,"Salaries Expense")
        self.assertEqual(cash_summary([row])["spent"],20005)
        sheet.paid_at=None
        linked_payment(sheet)
        self.assertFalse(CashEntry.objects.filter(void=False).exists())

    def test_renewal(self):
        plan=Subscription.objects.create(vendor='Adobe',amount=60,starts=localday())
        url=f'/?page=Ledger&add=Expense&plan={plan.pk}&due={localday()}'
        self.client.post(url,self.data)
        self.client.post(url,self.data)
        self.assertEqual(CashEntry.objects.count(),1)

    def test_backup(self):
        FinanceFile.objects.create(name='bill',month='2026-01',encrypted=cipher().encrypt(b'receipt'))
        key=Fernet.generate_key()
        with archive(key) as stream:
            data=stream.read()
        FinanceFile.objects.all().delete()
        User.objects.all().delete()
        with self.assertRaises(InvalidToken):
            recover(key,BytesIO(data[:-40]))
        self.assertFalse(User.objects.exists())
        with override_settings(SECRET_KEY='new-key'):
            recover(key,BytesIO(data))
            self.assertEqual(cipher().decrypt(bytes(FinanceFile.objects.get().encrypted)),b'receipt')

    def test_foreign_invoice(self):
        from .models import Invoice, Line, Client
        inv=Invoice.objects.create(client=Client.objects.create(name='Example'),month='2026-01',
            number='INV-1',issued=localday(),currency='USD',platform_fee=10,paid_at=timezone.now())
        Line.objects.create(invoice=inv,rate=100)
        import_paid()
        row=CashEntry.objects.get()
        self.assertEqual(cash_summary([row])['missing'],1)
        result=self.client.post('/?page=Ledger&add=Income&record='+str(row.pk),dict(self.data,php=5400,fee_rate=60))
        self.assertEqual(result.status_code,302)
        row.refresh_from_db()
        summary=cash_summary([row])
        self.assertEqual(summary['income'],6000)
        self.assertEqual(summary['net'],5395)

    def test_chart(self):
        from .models import ChartAccount
        CashEntry.objects.create(kind='Expense',category='Legacy',title='Old',amount=2,php=2,day=localday())
        url='/?page=Accounts&add=account'
        data=dict(code='5600',kind='Expense',name='Travel',action='save')
        self.assertEqual(self.client.post(url,data).status_code,302)
        account=ChartAccount.objects.get(code='5600')
        self.assertTrue(ChartAccount.objects.filter(name='Legacy').exists())
        expense='/?page=Ledger&add=Expense'
        self.assertContains(self.client.get(expense),'5600 · Travel')
        self.assertNotContains(self.client.get('/?page=Ledger&add=Income'),'5600 · Travel')
        self.client.post(expense,dict(self.data,category='Travel'))
        self.client.post(url+'&record='+str(account.pk),dict(data,name='Trips',archived='on'))
        self.assertTrue(CashEntry.objects.filter(category='Trips').exists())
        self.assertNotContains(self.client.get(expense),'5600 · Trips')
        self.client.post(expense,dict(self.data,category='Trips'))
        self.assertEqual(CashEntry.objects.count(),2)

    def test_payment_details(self):
        from .models import Invoice, Line, Client
        inv=Invoice.objects.create(client=Client.objects.create(name='Sample'),month='2026-01',
            number='100001',issued=localday(),currency='USD')
        Line.objects.create(invoice=inv,rate=100)
        url=f'/?page=Ledger&payout={inv.pk}'
        page=f'/?page=Invoices&month={inv.month}&invoice={inv.pk}'
        self.assertContains(self.client.get(page),'Edit payment details')
        data=dict(platform=20,platform_unit='percent',withdrawal=2,withdrawal_unit='fixed',
                  other=1,other_unit='fixed',version='0-0-0')
        self.assertEqual(self.client.post(url,data).status_code,302)
        self.assertFalse(CashEntry.objects.exists())
        inv.refresh_from_db()
        self.assertEqual(inv.net_receipt,77)
        inv.paid_at=timezone.now()
        inv.save()
        row=linked_payment(inv)
        data.update(version=f'1-{row.pk}-0',php=4620,fee=5,fee_rate=60)
        self.assertEqual(self.client.post(url,dict(data,platform=101)).status_code,200)
        self.assertEqual(self.client.post(url,data).status_code,302)
        row.refresh_from_db()
        self.assertEqual(row.fee_parts,{'Platform fees':1200,'Withdrawal fees':120,'Other deductions':60})
        self.assertEqual(cash_summary([row])['net'],4615)
        self.assertEqual(cash_summary([row])['income'],6000)
        self.assertEqual(CashEntry.objects.count(),1)
        inv.refresh_from_db()
        self.assertEqual(str(inv.net_receipt),"76.92")

    def test_receivable_to_cash(self):
        from .models import Invoice, Line, Client
        month=localday().strftime('%Y-%m')
        inv=Invoice.objects.create(client=Client.objects.create(name='Studio'),month=month,
            issued=localday(),currency='USD')
        Line.objects.create(invoice=inv,rate=100)
        def forecast():
            return self.client.get('/?page=Finance').context['receivables']
        self.assertFalse(forecast())
        inv.number="100001"
        inv.save()
        data=dict(platform=20,platform_unit='percent',withdrawal=0,withdrawal_unit='fixed',
                  other=0,other_unit='fixed',version="0-0-0",fee=50,fee_rate=50)
        self.client.post(f'/?page=Ledger&payout={inv.pk}',data)
        self.assertEqual(forecast()[0].expected,79)
        self.assertFalse(CashEntry.objects.exists())
        inv.refresh_from_db()
        inv.paid_at=timezone.now()
        inv.save()
        row=linked_payment(inv)
        self.assertFalse(forecast())
        self.assertEqual(row.invoice_fees["Platform fees"],20)
        self.assertEqual(cash_summary([row])['spent'],50)
        row.php=4800
        row.save()
        self.assertEqual(cash_summary([row])['spent'],1250)
        inv.paid_at=None
        inv.save()
        linked_payment(inv)
        self.assertEqual(forecast()[0].expected,79)
        self.assertFalse(CashEntry.objects.filter(void=False).exists())

    def test_peso_forecast(self):
        from .models import Invoice,Line,Client,ExchangeRate
        c=Client.objects.create(name="Design")
        for currency,number in [('USD','100001'),('INR',None),('PHP','100002'),('EUR',None)]:
            inv=Invoice.objects.create(client=c,month='2026-01',number=number,issued=localday(),
                currency=currency,platform_fee=10,bank_fee_php=5)
            Line.objects.create(invoice=inv,rate=100)
        for code,units in [('PHP',60),('INR',80)]:
            ExchangeRate.objects.create(month='2026-01',currency=code,units=units)
        response=self.client.get('/?page=Finance')
        self.assertEqual(response.context['peso'],dict(due=5480,missing=0,count=2))
        self.assertContains(response,'USD 90')
        self.assertContains(response,'₱5,480.00')

    @patch("log.business.localday",return_value=date(2026,12,10))
    def test_finance_sections(self,clock):
        from datetime import timedelta
        today=clock.return_value
        worker=User.objects.create(username="sample")
        Profile.objects.update_or_create(user=worker,defaults={"monthly_fee":20000})
        sheet=Sheet.objects.create(owner=worker,month=today.strftime("%Y-%m"),status="Approved")
        sub=Subscription.objects.create(vendor="Renewal",starts=today+timedelta(days=5),amount=500,currency="PHP")
        for kind,amount in [('Income',30000),('Expense',100)]:
            CashEntry.objects.create(title=kind+' record',day=today,kind=kind,category='Sample',amount=amount,php=amount)
        incoming=self.client.get('/?page=Income')
        self.assertContains(incoming,"Expected payout")
        self.assertNotContains(incoming,"Expense record")
        outgoing=self.client.get('/?page=Expenses')
        self.assertNotContains(outgoing,"Income record")
        self.assertEqual(outgoing.context["ap"]["total"],20500)
        self.assertEqual(outgoing.context["ap"]["future"],500)
        report=self.client.get('/?page=Reports')
        self.assertContains(report,"Income statement")
        self.assertContains(report,"₱29,900.00")
        sheet.paid_at=timezone.now().replace(year=2026,month=12,day=10)
        sheet.paid_summary={"total":"20000"}
        sheet.save()
        CashEntry.objects.create(kind='Expense',day=today,category='Software',title='Renewal',subscription=sub,renewal=sub.starts,amount=500,php=500)
        self.assertEqual(self.client.get('/?page=Expenses').context["ap"]["total"],0)
        self.assertEqual(self.client.get('/?page=Reports').context["summary"]["net"],9400)

    def test_expense_documents(self):
        from zipfile import ZipFile
        from datetime import date
        url='/?page=Expenses&documents=1&month=2026-12'
        def entry(title,month=12,kind='Expense',void=False):
            return CashEntry.objects.create(kind=kind,void=void,day=date(2026,month,1),
                title=title,category="Utilities",amount=100,php=100)
        def upload(e,data):
            return FinanceFile.objects.create(entry=e,month="2026-10",name="bill.pdf",
                encrypted=cipher().encrypt(data))
        a=entry('Vendor')
        doc=upload(a,b'%PDF-one')
        upload(a,b'%PDF-two')
        upload(entry('Earlier',11),b'other month')
        upload(entry('Void',void=True),b'void')
        upload(entry('Income',kind='Income'),b'income')
        bank=upload(None,b'statement')
        entry('Missing')
        self.assertContains(self.client.get(url),'bill.pdf',count=2)
        self.assertNotContains(self.client.get(url+'&status=missing'),'Vendor')
        self.assertContains(self.client.get(url+'&period=year&search=Utilities'),'Earlier')
        self.assertEqual(self.client.get(url+'&search=vendor').context['library']['files'],2)
        self.assertEqual(self.client.get(url+'&preview='+str(bank.pk)).status_code,404)
        preview=self.client.get(url+'&preview='+str(doc.pk))
        self.assertEqual(preview['Content-Type'],'application/pdf')
        self.assertEqual(preview.content,b'%PDF-one')
        archive=self.client.get(url+"&zip=all")
        with ZipFile(BytesIO(b"".join(archive.streaming_content))) as z:
            self.assertEqual([n[:7] for n in z.namelist()],["2026-11","2026-12","2026-12"])
            self.assertEqual([z.read(n) for n in z.namelist()],[b"other month",b"%PDF-one",b"%PDF-two"])
        archive=self.client.get(url+'&zip=1&status=missing')
        with ZipFile(BytesIO(b''.join(archive.streaming_content))) as z:
            self.assertEqual([z.read(n) for n in z.namelist()],[b'%PDF-one',b'%PDF-two'])
        self.client.force_login(User.objects.create(username='other',is_staff=True))
        for suffix in ('','&zip=1','&zip=all','&preview='+str(doc.pk)):
            self.assertEqual(self.client.get(url+suffix).status_code,403)

    @patch("log.business.localday",return_value=date(2026,12,18))
    def test_january_renewal(self,clock):
        sub=Subscription.objects.create(vendor='Adobe',starts=date(2027,1,17),amount=500,currency="PHP")
        for page in ('Expenses','Finance','Renewals'):
            url=f'/?page={page}&month='
            dec=self.client.get(url+'2026-12')
            jan=self.client.get(url+'2027-01')
            self.assertEqual(dec.context['upcoming'],[])
            self.assertEqual(jan.context['upcoming'],[(sub.starts,sub)])
            if page!='Renewals':
                self.assertEqual(dec.context['ap']['total'],0)
                self.assertEqual(jan.context['ap']['total'],500)
        url=f'/?page=Ledger&month=2027-01&add=Expense&plan={sub.pk}&due=2027-01-17'
        self.assertEqual(self.client.get(url).context['obj'].day,sub.starts)
        self.client.post(url,dict(self.data,day='2026-12-18'))
        self.assertFalse(CashEntry.objects.exists())

    def test_manual_no_time(self):
        from .models import Client,Invoice
        client=Client.objects.create(name="No logs",currency="USD")
        url='/?page=Invoices&month=2026-12'
        data=dict(action='manual_invoice',client=client.pk,description=['Artwork','Design'],amount=['25','70'])
        self.assertEqual(self.client.post(url,data).status_code,302)
        inv=Invoice.objects.get()
        self.assertEqual(inv.total,95)
        self.assertFalse(inv.line_set.filter(entry__isnull=False).exists())
        self.assertEqual(inv.state,'Draft')
        self.assertTrue(inv.reference.endswith('-10001'))
        self.client.post(url,dict(action='finalize',id=inv.pk,revision=0))
        inv.refresh_from_db()
        self.assertEqual(inv.number,inv.reference)
        self.client.post(url,data)
        self.assertTrue(Invoice.objects.get(number=None).reference.endswith('-10002'))
        client.method="Internal"
        client.save()
        self.client.post(url,data)
        self.assertEqual(Invoice.objects.count(),2)

    def test_receipt_scenarios(self):
        from .models import Invoice,Client,Line
        from .finance import totals
        for name,fee,steps in [('Direct',0,[(100,6000)]),('Fiverr',20,[(100,4800)]),
                                ('Partial',20,[(40,1920),(60,2880)])]:
            inv=Invoice.objects.create(client=Client.objects.create(name=name),number=name,
                currency='USD',issued=localday(),month=localday().strftime('%Y-%m'),platform_fee=fee)
            Line.objects.create(invoice=inv,description='Design',rate=100)
            url=f'/?page=Ledger&receipt={inv.pk}'
            self.assertContains(self.client.get('/?page=Dashboard'),f'USD {100-fee}.00')
            self.assertContains(self.client.get(url),'Actual PHP deposited')
            for revision,(amount,php) in enumerate(steps):
                data=dict(day=localday(),amount=amount,php=php,revision=revision)
                self.assertEqual(self.client.post(url,data).status_code,302)
                self.client.post(url,data)
                import_paid()
                inv.refresh_from_db()
                self.assertEqual(inv.total,100)
                rows=CashEntry.objects.filter(invoice=inv,void=False)
                self.assertEqual(rows.count(),revision+1)
                figures=cash_summary(rows)
                if amount==40:
                    self.assertEqual((inv.state,inv.balance,inv.expected),('Partial',60,48))
                    self.assertEqual((figures['income'],figures['spent'],figures['net']),(2400,480,1920))
                    self.assertEqual(totals([inv])['USD']['due'],60)
                    self.assertContains(self.client.get('/?page=Finance'),'USD 48.00')
            self.assertEqual((inv.state,inv.balance,inv.expected),('Paid',0,0))
            self.assertEqual((figures['income'],figures['spent'],figures['net']),(6000,fee*60,6000-fee*60))
            self.assertEqual(sum(r.impact for r in rows),figures['net'])


class AutomaticAccountTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create(username="admin", is_staff=True))

    def test_new_codes_and_existing_chart(self):
        from .models import ChartAccount
        old = ChartAccount.objects.create(kind="Expense", code="5550", name="Legal fees")
        url = "/?page=Accounts&add=account"
        self.assertContains(self.client.get(url), "next available code")
        accounting = ChartAccount.objects.get(name="Accounting fees")
        self.assertNotEqual(accounting.code, old.code)
        for kind, prefix in (("Asset","1"),("Liability","2"),("Equity","3"),
                             ("Expense","5"),("Income","4"),("Transfer","9")):
            for index in range(2):
                name = f"{kind} {index}"
                data = dict(kind=kind,name=name,action="save",code="")
                self.assertEqual(self.client.post(url,data).status_code,302)
                obj = ChartAccount.objects.get(name=name)
                self.assertTrue(obj.code.startswith(prefix))
                edit = url+f"&record={obj.pk}"
                self.assertEqual(self.client.post(edit,dict(data,archived="on")).status_code,302)
                self.assertEqual(ChartAccount.objects.get(pk=obj.pk).code,obj.code)
        old.refresh_from_db()
        self.assertEqual(old.code,"5550")
        self.assertEqual(ChartAccount.objects.filter(name="Accounting fees").count(),1)

    @patch("log.business.localday",return_value=date(2026,12,21))
    def test_reclassify_prior_payment(self,clock):
        paid = date(2026,12,8)
        due = date(2027,1,8)
        plan = Subscription.objects.create(vendor="Pilotcow Accountant",starts=due,amount=4000,currency="PHP")
        row = CashEntry.objects.create(kind="Expense",title=plan.vendor,day=paid,renewal=due,
             subscription=plan,amount=4000,php=4000,category="Other expenses",revision=1)
        url = f"/?page=Ledger&add=Expense&record={row.pk}"
        self.assertContains(self.client.get(url),"Accounting fees")
        data = dict(action="save",title=row.title,day=paid,category="Accounting fees",
                    revision=1,amount="4000.0000",php="4000",currency="PHP",fee="0")
        self.assertRedirects(self.client.post(url,data),"/?page=Ledger&month=2026-12",fetch_redirect_response=False)
        row.refresh_from_db()
        self.assertEqual((row.category,row.day,row.renewal,row.subscription_id,row.php),
                         ("Accounting fees",paid,due,plan.pk,4000))
        self.assertEqual(CashEntry.objects.count(),1)
        self.assertEqual(self.client.get("/?page=Renewals&month=2027-01").context["upcoming"],[(due,plan)])


class SubscriptionSummaryTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create(username='admin',is_staff=True))
        self.today = date(2026,12,18)
        self.url = '/?page=Renewals&month=2026-12'

    def plan(self, currency, amount, frequency, day, state='Active'):
        from datetime import timedelta
        return Subscription.objects.create(vendor='Subscription',currency=currency,amount=amount,
            starts=self.today+timedelta(days=day),frequency=frequency,state=state)

    @patch('log.business.localday',return_value=date(2026,12,18))
    def test_three_cards_mix_cycles_and_currencies(self, clock):
        from .models import ExchangeRate
        for code,units in [('PHP',60),('INR',90),('EUR',1)]:
            ExchangeRate.objects.create(currency=code,units=units,month='2026-12')
        self.plan('PHP',125,1,0)
        self.plan('USD',10,3,29)
        self.plan('EUR',20,12,30)
        paid=self.plan('INR',90,1,1)
        CashEntry.objects.create(kind='Expense',amount=90,currency='INR',php=59,
            day=self.today,subscription=paid,renewal=paid.starts)
        self.plan('PHP',500,1,4,'Paused')
        self.plan('PHP',900,1,5,'Cancelled')
        page=self.client.get(self.url)
        self.assertContains(page,'2 renewals')
        self.assertContains(page,'₱485.00')
        self.assertContains(page,'₱5,820.00')
        self.assertNotContains(page,'Monthly equivalent')
        self.assertContains(page,'Estimated annual commitment')
        self.assertContains(page,'USD Dec 2026')

    @patch('log.business.localday',return_value=date(2026,12,18))
    def test_rate_gap_and_recorded_expense(self,clock):
        self.plan('PHP',800,1,1)
        self.plan('EUR',15,1,2)
        page=self.client.get(self.url)
        self.assertContains(page,'Rate needed',count=2)
        self.assertContains(page,'Set exchange rates')
        for day,php,void in [(17,625,False),(18,750,True)]:
            CashEntry.objects.create(kind='Expense',day=date(2026,12,day),php=php,amount=10,
                currency='EUR',void=void)
        page=self.client.get(self.url)
        self.assertEqual(page.context['costs']['monthly'],1737.5)
        self.assertEqual(page.context['costs']['annual'],20850)
        self.assertNotContains(page,'Rate needed')
        self.assertContains(page,'EUR Dec 17, 2026')

    @patch('log.business.localday',return_value=date(2026,12,18))
    def test_empty_and_single_renewal(self,clock):
        page=self.client.get(self.url)
        self.assertContains(page,'0 renewals')
        self.assertContains(page,'₱0.00',count=2)
        self.plan('PHP',500,12,4)
        self.plan('EUR',30,12,45)
        page=self.client.get(self.url)
        self.assertContains(page,'1 renewal</b>')
        self.assertContains(page,'PHP 500')
        self.assertContains(page,'Rate needed',count=2)
