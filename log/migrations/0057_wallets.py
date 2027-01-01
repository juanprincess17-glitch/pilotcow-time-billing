from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("log", "0056_card_review")]
    operations = [
        migrations.AddField("bankaccount", "wallet", models.BooleanField(default=False, verbose_name="Foreign currency wallet")),
        migrations.AddField("cashentry", "wallet_rate", models.DecimalField(max_digits=20, decimal_places=8, null=True, blank=True)),
        migrations.AddField("cashentry", "in_snapshot", models.BooleanField(default=False)),
    ]
