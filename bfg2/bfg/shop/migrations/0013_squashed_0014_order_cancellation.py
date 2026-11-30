"""Install dedicated workflow tables directly when upgrading from the released schema."""
import django.db.models.deletion
import django.db.models.manager
from django.db import migrations, models


class Migration(migrations.Migration):

    replaces = [('shop', '0013_order_cancellation_reason_and_more'), ('shop', '0014_order_cancellation_workflow')]

    dependencies = [
        ('common', '0019_emailoutbox_emailoutboxattachment_emailoutboxattempt_and_more'),
        ('shop', '0012_content_and_order_inventory'),
    ]

    operations = [
        migrations.CreateModel(
            name='OrderCancellation',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('reason', models.TextField(blank=True, verbose_name='Cancellation Reason')),
                ('state', models.CharField(choices=[('none', 'Not cancelled'), ('cancelled_before_fulfillment', 'Cancelled before fulfillment'), ('warehouse_stop_requested', 'Waiting for warehouse stop confirmation'), ('warehouse_stopped', 'Stopped by warehouse'), ('carrier_intercept_required', 'Carrier intercept required'), ('carrier_intercepted', 'Carrier interception confirmed')], max_length=40, verbose_name='Cancellation Fulfillment State')),
                ('carrier_intercept_reference', models.CharField(blank=True, max_length=160)),
                ('order', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='cancellation', to='shop.order')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='order_cancellations', to='common.workspace')),
            ],
            options={
                'base_manager_name': 'all_objects',
                'indexes': [models.Index(fields=['workspace', 'state'], name='shop_orderc_workspa_6d31f6_idx')],
            },
            managers=[
                ('objects', django.db.models.manager.Manager()),
                ('all_objects', django.db.models.manager.Manager()),
            ],
        ),
    ]
