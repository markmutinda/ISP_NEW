from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("shop", "0006_shop_banner"),
    ]

    operations = [
        migrations.AddField(
            model_name="order",
            name="paystack_reference",
            field=models.CharField(blank=True, max_length=120, null=True, unique=True),
        ),
    ]
