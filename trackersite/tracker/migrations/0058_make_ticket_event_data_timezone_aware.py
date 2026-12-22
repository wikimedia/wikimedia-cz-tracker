# -*- coding: utf-8 -*-
from __future__ import unicode_literals
import zoneinfo
from django.db import migrations, models
from django.utils import timezone


def make_ticket_timezone_aware(apps, schema_editor):
    Ticket = apps.get_model('tracker', 'Ticket')
    localtz = zoneinfo.ZoneInfo('Europe/Prague')
    for ticket in Ticket.objects.all():
        # Do not change a ticket that has a time zone already.
        if timezone.is_naive(ticket.updated):
            ticket.updated = ticket.updated.replace(tzinfo=localtz)
            ticket.save()


def make_ticket_timezone_unaware(apps, schema_editor):
    Ticket = apps.get_model('tracker', 'Ticket')
    for ticket in Ticket.objects.all():
        ticket.updated = ticket.updated.replace(tzinfo=None)
        ticket.save()


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0057_ticket_statutory_declaration_date'),
    ]

    operations = [
        migrations.RunPython(make_ticket_timezone_aware, make_ticket_timezone_unaware)
    ]
