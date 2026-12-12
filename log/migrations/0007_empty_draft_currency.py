from django.db import migrations
from django.db.models import F


def align_empty_drafts(apps, schema_editor):
    Client = apps.get_model("log", "Client")
    Invoice = apps.get_model("log", "Invoice")
    db = schema_editor.connection.alias
    for client in Client.objects.using(db).all():
        Invoice.objects.using(db).filter(
            client_id=client.pk, number__isnull=True
        ).exclude(currency=client.currency).exclude(line__rate__gt=0).update(
            currency=client.currency, revision=F("revision") + 1
        )


class Migration(migrations.Migration):
    dependencies = [("log", "0006_exchangerate")]
    operations = [migrations.RunPython(align_empty_drafts, migrations.RunPython.noop)]
