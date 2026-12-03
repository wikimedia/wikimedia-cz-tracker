# -*- coding: utf-8 -*-
from django.db import migrations

# PaymentService.process_cofinancing_link() writes this description for a
# co-financing from an account. Before migration 0092, the description was the
# only record of the source account.
DESCRIPTION_PREFIX = 'Co-financing income from account '


def copy_source_accounts(Expediture):
    """
    Copy the source account from the description into its own field.

    Return the IDs of the rows that this function cannot read. Do not guess
    an account for such a row. An operator must set it by hand.
    """
    max_length = Expediture._meta.get_field('source_account').max_length
    skipped = []

    # A co-financing from a ticket has an internal transfer. A co-financing
    # from an account has no transfer.
    rows = Expediture.objects.filter(
        payment_type='income',
        linked_expenditure__isnull=True,
        source_account='',
    ).order_by('id')

    for exp in rows:
        account = ''
        if exp.description.startswith(DESCRIPTION_PREFIX):
            account = exp.description[len(DESCRIPTION_PREFIX):].strip()

        if not account or len(account) > max_length:
            skipped.append(exp.id)
            continue

        exp.source_account = account
        exp.save(update_fields=['source_account'])

    return skipped


def populate_source_account(apps, schema_editor):
    skipped = copy_source_accounts(apps.get_model('tracker', 'Expediture'))

    if skipped:
        print(
            '\n  Cannot read the source account of the co-financing expenditures '
            f"{', '.join(str(exp_id) for exp_id in skipped)}. Choose it in the co-financing form of the ticket in the admin."
        )


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0092_expediture_source_account'),
    ]

    operations = [
        # The description keeps the account, thus the reverse step has nothing to restore.
        migrations.RunPython(populate_source_account, migrations.RunPython.noop),
    ]
