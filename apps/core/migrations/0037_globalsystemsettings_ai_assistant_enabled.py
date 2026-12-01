from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0036_globalsystemsettings_customer_portal_theme"),
    ]

    operations = [
        migrations.AddField(
            model_name="globalsystemsettings",
            name="ai_assistant_enabled",
            field=models.BooleanField(default=True),
        ),
    ]
