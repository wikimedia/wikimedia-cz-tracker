from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0094_expediture_cofinancing_note'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='expediture',
            options={'permissions': (('edit_paid_expenditures', 'Can edit the description and the accounting info of a paid expenditure'),), 'verbose_name': 'Ticket expediture', 'verbose_name_plural': 'Ticket expeditures'},
        ),
    ]
