from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('shop', '0014_order_carrier_interception'),
    ]

    operations = [
        migrations.AddField(
            model_name='order',
            name='carrier_intercept_reference',
            field=models.CharField(blank=True, max_length=160),
        ),
    ]
