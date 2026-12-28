"""Stable, non-personal employee numbers, also used when restoring old backups."""
from secrets import choice
from django.db import IntegrityError, transaction


def new_code():
    return "PC-" + "".join(choice("23456789ABCDEFGHJKMNPQRSTUVWXYZ") for _ in range(8))


def assign(identity, user_id, using="default"):
    rows = identity.objects.using(using)
    for _ in range(8):
        try:
            with transaction.atomic(using=using):
                return rows.get_or_create(user_id=user_id, defaults={"code": new_code})[0].code
        except IntegrityError:
            # Retry a collision on the database's unique code constraint.
            if not rows.filter(user_id=user_id).exists():
                continue
            return rows.get(user_id=user_id).code
    raise RuntimeError("Could not reserve a unique employee ID.")


def backfill(apps, schema_editor=None):
    db = schema_editor.connection.alias if schema_editor else "default"
    identity = apps.get_model("log", "EmployeeIdentity")
    users = apps.get_model("auth", "User").objects.using(db)
    missing = users.filter(is_staff=False).exclude(pk__in=identity.objects.using(db).values("user_id"))
    for pk in list(missing.values_list("pk", flat=True)):
        assign(identity, pk, db)


def assign_employee_id(sender, instance, created, raw, using, update_fields, **kwargs):
    if raw or instance.is_staff or not (created or update_fields is None or "is_staff" in update_fields):
        return
    from .models import EmployeeIdentity
    assign(EmployeeIdentity, instance.pk, using)
