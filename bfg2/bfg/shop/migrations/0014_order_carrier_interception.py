from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('shop', '0013_order_cancellation_reason_and_more'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='order',
            name='carrier_intercepted_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='order',
            name='carrier_intercepted_by',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='orders_carrier_intercepted',
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name='order',
            name='cancellation_state',
            field=models.CharField(
                choices=[
                    ('none', 'Not cancelled'),
                    ('cancelled_before_fulfillment', 'Cancelled before fulfillment'),
                    ('warehouse_stop_requested', 'Waiting for warehouse stop confirmation'),
                    ('warehouse_stopped', 'Stopped by warehouse'),
                    ('carrier_intercept_required', 'Carrier intercept required'),
                    ('carrier_intercepted', 'Carrier interception confirmed'),
                ],
                default='none',
                max_length=40,
                verbose_name='Cancellation Fulfillment State',
            ),
        ),
    ]
