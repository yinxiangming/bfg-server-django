from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('delivery', '0004_pickuppoint'),
    ]

    operations = [
        migrations.AddField(
            model_name='consignment',
            name='idempotency_key',
            field=models.CharField(blank=True, max_length=255, null=True),
        ),
        migrations.AddField(
            model_name='consignment',
            name='idempotency_fingerprint',
            field=models.CharField(blank=True, max_length=64),
        ),
        migrations.AddConstraint(
            model_name='consignment',
            constraint=models.UniqueConstraint(
                fields=('workspace', 'idempotency_key'),
                name='delivery_consignment_workspace_idempotency_uniq',
            ),
        ),
        migrations.AlterField(
            model_name='trackingevent',
            name='event_type',
            field=models.CharField(choices=[('created', 'Created'), ('status_change', 'Status Changed'), ('attribute_change', 'Attribute Changed'), ('picked_up', 'Picked Up'), ('staff_handoff', 'Staff Carrier Handoff'), ('in_transit', 'In Transit'), ('out_for_delivery', 'Out for Delivery'), ('delivered', 'Delivered'), ('exception', 'Exception'), ('returned', 'Returned'), ('note_added', 'Note Added'), ('customer_changed', 'Customer Changed')], max_length=50, verbose_name='Event Type'),
        ),
    ]
