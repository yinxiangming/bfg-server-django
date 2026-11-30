"""Install refund handling directly. Databases on the earlier PR use the 0012 data migration."""
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    replaces = [
        ('finance', '0011_refund_forwarded_at_refund_forwarded_to_and_more'),
        ('finance', '0012_refund_handling'),
    ]
    dependencies = [('finance', '0010_exchangerate_source_and_entered_by'), ('common', '0001_initial')]
    operations = [
        migrations.CreateModel(
            name='RefundHandling',
            fields=[
                ('refund', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, primary_key=True, related_name='handling', serialize=False, to='finance.refund')),
                ('method', models.CharField(choices=[('original_gateway', 'Original payment method'), ('manual', 'Manual processing')], max_length=24, verbose_name='Processing Method')),
                ('forwarded_to', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='manual_refund_assignments', to='common.staffmember', verbose_name='Forwarded To')),
            ],
        ),
    ]
