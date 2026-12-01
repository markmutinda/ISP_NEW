from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("shop", "0004_category_merchandising_product_brand"),
    ]

    operations = [
        migrations.AddField(
            model_name="product",
            name="summary",
            field=models.CharField(blank=True, default="", max_length=200),
        ),
    ]
