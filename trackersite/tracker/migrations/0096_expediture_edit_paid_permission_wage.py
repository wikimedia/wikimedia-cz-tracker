from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0095_expediture_edit_paid_permission'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='expediture',
            options={'permissions': (('edit_paid_expenditures', 'Can edit the description, the accounting info and the wage of a paid expenditure'),), 'verbose_name': 'Ticket expediture', 'verbose_name_plural': 'Ticket expeditures'},
        ),
    ]
