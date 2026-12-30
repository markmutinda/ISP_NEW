from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('billing', '0029_hotspotadslide'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name='AzamPayConfiguration',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('schema_name', models.SlugField(editable=False, max_length=63)),
                ('app_name', models.CharField(max_length=255)),
                ('client_id', models.CharField(max_length=255)),
                ('client_secret_encrypted', models.TextField()),
                ('api_key_encrypted', models.TextField(blank=True)),
                ('is_sandbox', models.BooleanField(default=True)),
                ('is_active', models.BooleanField(default=False)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='created_%(class)s', to=settings.AUTH_USER_MODEL)),
                ('updated_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='updated_%(class)s', to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.AddField(
            model_name='invoiceitempayment', name='azampay_configuration',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='payment_methods', to='billing.azampayconfiguration'),
        ),
        migrations.AddIndex(
            model_name='azampayconfiguration',
            index=models.Index(fields=['schema_name', 'is_active'], name='billing_aza_schema_84b82c_idx'),
        ),
    ]
