from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('subscriptions', '0021_short_single_sms_reminder_template')]
    operations = [
        migrations.AddField(
            model_name='subscriptionpayment',
            name='paystack_reference',
            field=models.CharField(max_length=120, blank=True, null=True, unique=True),
        ),
    ]
