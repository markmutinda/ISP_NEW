from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    initial = True
    dependencies = [migrations.swappable_dependency(settings.AUTH_USER_MODEL), ('customers', '0001_initial')]
    operations = [
        migrations.CreateModel(name='ChaseItem', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('status', models.CharField(choices=[('todo','Todo'),('contacted','Contacted'),('promised','Promised'),('won','Won'),('lost','Lost')], db_index=True, default='todo', max_length=12)),
            ('goal', models.CharField(blank=True, max_length=80)), ('due', models.DateField(blank=True, db_index=True, null=True)),
            ('note', models.TextField(blank=True)), ('value', models.DecimalField(decimal_places=2, default=0, max_digits=12)),
            ('last_touch_at', models.DateTimeField(blank=True, null=True)), ('log', models.JSONField(blank=True, default=list)),
            ('created_at', models.DateTimeField(auto_now_add=True)), ('updated_at', models.DateTimeField(auto_now=True)),
            ('customer', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='retention_chases', to='customers.customer')),
            ('owner', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
        ], options={'indexes':[models.Index(fields=['status','due'],name='retention_c_status_46a3a3_idx'),models.Index(fields=['customer','status'],name='retention_c_custome_0e90f1_idx')],'constraints':[models.UniqueConstraint(condition=models.Q(status__in=['todo','contacted','promised']),fields=('customer',),name='uniq_open_retention_chase')]}),
        migrations.CreateModel(name='RetentionActivity', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('kind', models.CharField(choices=[('gift','Gift'),('sms','Sms'),('email','Email'),('chase','Chase'),('note','Note'),('campaign','Campaign')], db_index=True, max_length=12)),
            ('text', models.CharField(max_length=500)), ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
            ('actor', models.ForeignKey(blank=True,null=True,on_delete=django.db.models.deletion.SET_NULL,to=settings.AUTH_USER_MODEL)),
            ('customer', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,related_name='retention_activity',to='customers.customer')),
        ], options={'ordering':['-created_at'],'indexes':[models.Index(fields=['customer','-created_at'],name='retention_r_custome_319372_idx')]}),
        migrations.CreateModel(name='RetentionCampaign', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('name', models.CharField(max_length=160)), ('segment_id', models.CharField(max_length=40)),
            ('channel', models.CharField(choices=[('sms','SMS'),('email','Email'),('sms+email','SMS and email')],max_length=12)),
            ('offer', models.CharField(blank=True,max_length=160)), ('body', models.TextField(blank=True)),
            ('status', models.CharField(choices=[('running','Running'),('completed','Completed'),('scheduled','Scheduled')],db_index=True,default='running',max_length=12)),
            ('scheduled_at', models.DateTimeField(blank=True,db_index=True,null=True)), ('audience', models.PositiveIntegerField(default=0)),
            ('sent', models.PositiveIntegerField(default=0)), ('responded', models.PositiveIntegerField(default=0)),
            ('renewed', models.PositiveIntegerField(default=0)), ('recovered', models.PositiveIntegerField(default=0)),
            ('cost', models.DecimalField(decimal_places=2,default=0,max_digits=12)), ('created_at', models.DateTimeField(auto_now_add=True,db_index=True)),
            ('created_by', models.ForeignKey(blank=True,null=True,on_delete=django.db.models.deletion.SET_NULL,to=settings.AUTH_USER_MODEL)),
        ]),
        migrations.CreateModel(name='RetentionPlaybook', fields=[
            ('id', models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name='ID')),
            ('key', models.CharField(max_length=48,unique=True)), ('enabled', models.BooleanField(default=True)),
            ('last_run_at', models.DateTimeField(blank=True,null=True)), ('updated_at', models.DateTimeField(auto_now=True)),
        ]),
    ]
