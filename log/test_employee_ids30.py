from unittest.mock import patch
from django.apps import apps
from django.contrib.auth.models import User
from django.test import TestCase
from .employee_ids import backfill
from .models import EmployeeIdentity


class EmployeeNumbers(TestCase):
    def test_unique_stable_codes_and_directory(self):
        admin = User.objects.create_user("admin", is_staff=True)
        user = User.objects.create_user("first")
        code = user.employee_identity.code
        self.assertRegex(code, r"^PC-[2-9A-HJKMNP-Z]{8}$")
        with patch("log.employee_ids.new_code",side_effect=[code,"PC-23456789"]):
            second = User.objects.create_user("second",is_active=False)
        self.assertEqual(second.employee_identity.code,"PC-23456789")
        self.assertFalse(EmployeeIdentity.objects.filter(user=admin).exists())
        user.username = "renamed"
        user.save()
        self.client.force_login(admin)
        self.assertContains(self.client.get("/?page=Employees"),code)
        self.client.force_login(user)
        response = self.client.get("/?page=Profile")
        self.assertContains(response,code)
        self.assertNotContains(response,second.employee_identity.code)

    def test_existing_users_including_inactive_accounts(self):
        users = User.objects.bulk_create([User(username="old"),User(username="inactive",is_active=False)])
        backfill(apps)
        before = dict(EmployeeIdentity.objects.values_list("user_id","code"))
        self.assertEqual(set(before),{u.pk for u in users})
        self.assertEqual(len(set(before.values())),2)
        backfill(apps)
        self.assertEqual(before,dict(EmployeeIdentity.objects.values_list("user_id","code")))
