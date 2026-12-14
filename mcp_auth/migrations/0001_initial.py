import uuid
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = [migrations.swappable_dependency(settings.AUTH_USER_MODEL),
                    ('clinics', '0003_audit_ownership')]
    operations = [migrations.CreateModel(name='ClinicAction', fields=[
        ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
        ('application_id', models.PositiveBigIntegerField()),
        ('grant_id', models.PositiveBigIntegerField()),
        ('request_id', models.UUIDField()),
        ('operation', models.CharField(max_length=40)),
        ('payload', models.JSONField()),
        ('target_version', models.CharField(blank=True, max_length=64)),
        ('status', models.CharField(choices=[('pending', 'pending'), ('applied', 'applied'),
            ('rejected', 'rejected'), ('failed', 'failed')], default='pending', max_length=10)),
        ('result', models.JSONField(default=dict)),
        ('created_at', models.DateTimeField(auto_now_add=True)),
        ('expires_at', models.DateTimeField()),
        ('decided_at', models.DateTimeField(blank=True, null=True)),
        ('clinic', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='clinics.clinic')),
        ('user', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
    ], options={'constraints': [models.UniqueConstraint(fields=('user', 'clinic', 'request_id'),
        name='unique_mcp_user_clinic_request')]})]
