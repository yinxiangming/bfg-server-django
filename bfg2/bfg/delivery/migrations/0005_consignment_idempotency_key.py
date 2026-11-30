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
    ]
