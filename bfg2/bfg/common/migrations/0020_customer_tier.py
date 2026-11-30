from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('common', '0019_emailoutbox_emailoutboxattachment_emailoutboxattempt_and_more')]
    operations = [
        migrations.AddField(
            model_name='customer', name='tier',
            field=models.CharField(max_length=16, default='standard', choices=[
                ('standard', 'Standard'), ('silver', 'Silver'), ('gold', 'Gold'), ('vip', 'VIP'),
            ]),
        ),
    ]
