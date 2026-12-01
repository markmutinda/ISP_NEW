from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0038_holiday_themes'),
    ]

    operations = [
        migrations.AddField(
            model_name='globalsystemsettings',
            name='wrapped_enabled',
            field=models.BooleanField(default=True),
        ),
    ]
