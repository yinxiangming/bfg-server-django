"""Install dedicated workflow tables directly when upgrading from the released schema."""
import django.db.models.deletion
import django.db.models.manager
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    replaces = [('delivery', '0005_consignment_idempotency_key'), ('delivery', '0006_shipmentbookingrequest_and_more')]

    dependencies = [
        ('common', '0019_emailoutbox_emailoutboxattachment_emailoutboxattempt_and_more'),
        ('delivery', '0004_pickuppoint'),
    ]

    operations = [
        migrations.AlterField(
            model_name='trackingevent',
            name='event_type',
            field=models.CharField(choices=[('created', 'Created'), ('status_change', 'Status Changed'), ('attribute_change', 'Attribute Changed'), ('picked_up', 'Picked Up'), ('staff_handoff', 'Staff Carrier Handoff'), ('in_transit', 'In Transit'), ('out_for_delivery', 'Out for Delivery'), ('delivered', 'Delivered'), ('exception', 'Exception'), ('returned', 'Returned'), ('note_added', 'Note Added'), ('customer_changed', 'Customer Changed')], max_length=50, verbose_name='Event Type'),
        ),
        migrations.CreateModel(
            name='ShipmentBookingRequest',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('idempotency_key', models.CharField(blank=True, max_length=255, null=True)),
                ('idempotency_fingerprint', models.CharField(blank=True, max_length=64)),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('consignment', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='booking_request', to='delivery.consignment')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='shipment_booking_requests', to='common.workspace')),
            ],
            options={
                'ordering': ['-created_at'],
                'base_manager_name': 'all_objects',
                'indexes': [models.Index(fields=['workspace', '-created_at'], name='delivery_sh_workspa_f60d69_idx')],
                'constraints': [models.UniqueConstraint(fields=('workspace', 'idempotency_key'), name='delivery_booking_request_workspace_key_uniq')],
            },
            managers=[
                ('objects', django.db.models.manager.Manager()),
                ('all_objects', django.db.models.manager.Manager()),
            ],
        ),
    ]
