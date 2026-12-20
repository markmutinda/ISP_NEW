# Generated for extra images in no-reward hotspot banner ads.

import decimal
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('billing', '0028_mpesaconfiguration_store_shortcode_and_more'),
    ]

    operations = [
        migrations.CreateModel(
            name='HotspotAdSlide',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('schema_name', models.SlugField(default='default_schema', editable=False, max_length=63)),
                ('media_file', models.FileField(upload_to='hotspot/ads/slides/')),
                ('file_size_mb', models.DecimalField(decimal_places=2, default=decimal.Decimal('0'), max_digits=6)),
                ('sort_order', models.PositiveIntegerField(default=0)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('ad', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='slides', to='billing.hotspotad')),
            ],
            options={
                'ordering': ['sort_order', 'id'],
                'indexes': [models.Index(fields=['schema_name'], name='billing_hot_schema__164698_idx')],
            },
        ),
    ]
