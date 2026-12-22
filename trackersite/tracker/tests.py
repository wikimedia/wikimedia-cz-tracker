# -*- coding: utf-8 -*-

import ast
import base64
import csv
import datetime
import importlib
import io
import json
import pathlib
import random
import re
import warnings
import xml.etree.ElementTree as ET
import zoneinfo
from collections import Counter
from decimal import Decimal
from unittest.mock import patch, Mock

import requests

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import User, Permission
from django.contrib.contenttypes.models import ContentType
from django.contrib.staticfiles import finders
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.forms.formsets import DELETION_FIELD_NAME
from django.forms.models import inlineformset_factory
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from background_task.models import Task
from django_comments.forms import CommentSecurityForm
from django_comments.models import Comment
from social_django.models import UserSocialAuth

from socialauth.api import MediaWiki, MediaWikiError

from tracker.admin import CofinancingAdmin, CofinancingAdminForm, ExpeditureAdmin, ExpeditureInlineFormSet
from tracker.fio import BANK_TIMEZONE_NAME, FioPaymentManager
from tracker.mediainfo import MediaInfoSync
from tracker.services import PaymentService
from tracker.models import Ticket, Topic, Subtopic, Grant, MediaInfo, Expediture, Preexpediture, TrackerProfile, \
    Document, TrackerPreferences, BankAccount, Template, PaymentInfo, PaymentType, ExpenditureState, ImportInfo, \
    ReconciledTransaction, FinanceStatus, TicketAck
from users.models import UserWrapper
from tracker.validators import validate_full_bank_account
from tracker.views import TicketForm


class SimpleTicketTest(TestCase):
    def setUp(self):
        self.topic = Topic(name='topic1', grant=Grant.objects.create(full_name='g', short_name='g', slug='g'))
        self.topic.save()

        self.ticket1 = Ticket(name='foo', requested_text='req1', topic=self.topic, description='foo foo')
        self.ticket1.save()

        self.ticket2 = Ticket(name='bar', requested_text='req2', topic=self.topic, description='bar bar')
        self.ticket2.save()

    def test_ticket_timestamps(self):
        self.assertTrue(self.ticket2.created >= self.ticket1.created)  # check ticket 2 is newer

        # check new update of ticket changed updated ts
        old_updated = self.ticket1.updated
        self.ticket1.description = 'updated description'
        self.ticket1.save()
        self.assertTrue(self.ticket1.updated > old_updated)

    def test_ticket_list(self):
        response = Client().get(reverse('ticket_list'))
        self.assertEqual(response.status_code, 200)

    def test_ticket_json(self):
        for langcode, langname in settings.LANGUAGES:
            response = Client().get(reverse('tickets_json', kwargs={'lang': langcode}))
            self.assertEqual(response.status_code, 200)
            if response.status_code == 200:
                try:
                    json.loads(response.content.decode('utf8'))
                except ValueError:
                    self.fail("Response was not JSON as expected!")

    def test_ticket_detail(self):
        response = Client().get(reverse('ticket_detail', kwargs={'pk': self.ticket1.id}))
        self.assertEqual(response.status_code, 200)

    def test_ticket_absolute_url(self):
        t = self.ticket1
        self.assertEqual(reverse('ticket_detail', kwargs={'pk': t.id}), t.get_absolute_url())

    def test_topic_list(self):
        response = Client().get(reverse('topic_list'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['topic_list']), 1)

    def test_topic_detail(self):
        response = Client().get(reverse('topic_detail', kwargs={'pk': self.topic.id}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['topic'].ticket_set.all()), 2)

    def test_topic_absolute_url(self):
        t = self.topic
        self.assertEqual(reverse('topic_detail', kwargs={'pk': t.id}), t.get_absolute_url())

    def test_historical(self):
        self.ticket1.imported = True
        self.ticket1.save()
        self.assertEqual(self.ticket1.state_str(), 'historical')

    def test_is_completed(self):
        self.assertFalse(self.ticket1.is_completed)
        self.ticket1.add_acks('archive')
        self.assertTrue(self.ticket1.is_completed)
        self.ticket1.ticketack_set.filter(ack_type='archive').delete()
        self.assertFalse(self.ticket1.is_completed)

        self.ticket1.add_acks('close')
        self.assertTrue(self.ticket1.is_completed)
        self.ticket1.ticketack_set.filter(ack_type='close').delete()
        self.assertFalse(self.ticket1.is_completed)


class OldRedirectTests(TestCase):
    def setUp(self):
        self.topic = Topic(name='topic', grant=Grant.objects.create(full_name='g', short_name='g', slug='g'))
        self.topic.save()
        self.ticket = Ticket(name='foo', requested_text='req', topic=self.topic, description='foo foo')
        self.ticket.save()

    def assert301(self, *args, **kwargs):
        kwargs['status_code'] = 301
        self.assertRedirects(*args, **kwargs)

    def test_old_index(self):
        response = Client().get('/old/')
        self.assert301(response, '/', target_status_code=302)  # 302 = now index is a non-permanent redirect

    def test_topic_index(self):
        response = Client().get('/old/topics/')
        self.assert301(response, reverse('topic_list'))

    def test_ticket(self):
        response = Client().get('/old/ticket/%s/' % self.ticket.id)
        self.assert301(response, self.ticket.get_absolute_url())

    def test_new_ticket(self):
        response = Client().get('/old/ticket/new/')
        self.assert301(response, reverse('create_ticket'), target_status_code=302)  # 302 = redirect to login

    def test_topic(self):
        response = Client().get('/old/topic/%s/' % self.topic.id)
        self.assert301(response, self.topic.get_absolute_url())


class TicketSumTests(TestCase):
    def setUp(self):
        self.topic = Topic(name='topic', grant=Grant.objects.create(full_name='g', short_name='g', slug='g'))
        self.topic.save()

    def test_empty_ticket(self):
        empty_ticket = Ticket(topic=self.topic, requested_text='someone', name='empty ticket')
        empty_ticket.save()

        self.assertEqual(0, empty_ticket.media_count())
        self.assertEqual(0, empty_ticket.expeditures()['count'])
        self.assertEqual(0, self.topic.media_count())
        self.assertEqual(0, self.topic.expeditures()['count'])

    def test_full_ticket(self):
        full_ticket = Ticket(topic=self.topic, requested_text='someone', name='full ticket')
        full_ticket.save()
        full_ticket.mediainfoold_set.create(description='Vague pictures')
        full_ticket.mediainfoold_set.create(description='Counted pictures', count=15)
        full_ticket.mediainfoold_set.create(description='Even more pictures', count=16)
        full_ticket.mediainfo_set.create(page_title='testSummary.jpg')
        full_ticket.expediture_set.create(description='Some expense', amount=99)
        full_ticket.expediture_set.create(description='Some other expense', amount=101)
        full_ticket.preexpediture_set.create(description='Preexpediture', amount=99)
        full_ticket.preexpediture_set.create(description='Preexpediture', amount=101)

        self.assertEqual(32, full_ticket.media_count())
        self.assertEqual({'count': 2, 'amount': 200}, full_ticket.expeditures())
        self.assertEqual(32, self.topic.media_count())
        self.assertEqual({'count': 2, 'amount': 200}, self.topic.expeditures())
        self.assertEqual({'count': 2, 'amount': 200}, full_ticket.preexpeditures())


class TopicFinanceTests(TestCase):
    def setUp(self):
        # payment_summary() is cached by the topic ID. Other tests can use the same ID.
        cache.clear()
        self.topic = Topic.objects.create(name='topic',
                                          grant=Grant.objects.create(full_name='g', short_name='g', slug='g'))

    def create_ticket(self, *expeditures):
        ticket = Ticket.objects.create(topic=self.topic, requested_text='someone', name='ticket')
        for amount, paid in expeditures:
            ticket.expediture_set.create(description='expense', amount=amount, paid=paid)
        ticket.refresh_from_db()
        return ticket

    def make_stale(self, ticket):
        # Before the fix, a delete of an expenditure did not update the payment status.
        # Production has tickets with such a stale status.
        Ticket.objects.filter(id=ticket.id).update(payment_status='partially_paid')

    def test_delete_of_unpaid_expediture_updates_payment_status(self):
        ticket = self.create_ticket((20, True), (30, False))
        self.assertEqual('partially_paid', ticket.payment_status)

        ticket.expediture_set.get(paid=False).delete()

        ticket.refresh_from_db()
        self.assertEqual('paid', ticket.payment_status)

    def test_delete_of_last_expediture_updates_payment_status(self):
        ticket = self.create_ticket((30, False))

        ticket.expediture_set.get().delete()

        ticket.refresh_from_db()
        self.assertEqual('n/a', ticket.payment_status)

    def test_delete_of_ticket_deletes_its_expeditures(self):
        # The delete of the ticket also deletes its expenditures. Make sure that the
        # update of the payment status does not save the deleted ticket again.
        ticket = self.create_ticket((20, True), (30, False))

        ticket.delete()

        self.assertFalse(Ticket.objects.filter(id=ticket.id).exists())
        self.assertFalse(Expediture.objects.filter(ticket_id=ticket.id).exists())

    def test_payment_summary_of_stale_ticket_without_unpaid_expeditures(self):
        stale = self.create_ticket((20, True))
        # Tickets are in the order -id. Thus the summary adds this ticket first.
        self.create_ticket((10, False))
        self.make_stale(stale)

        summary = self.topic.payment_summary()

        self.assertEqual(FinanceStatus(unpaid=0, paid=20), summary)
        self.assertIsInstance(summary.unpaid, Decimal)
        self.assertIsInstance(summary.paid, Decimal)

    def test_payment_summary_of_stale_ticket_without_paid_expeditures(self):
        stale = self.create_ticket((30, False))
        # Tickets are in the order -id. Thus the summary adds this ticket first.
        self.create_ticket((10, True))
        self.make_stale(stale)

        summary = self.topic.payment_summary()

        self.assertEqual(FinanceStatus(unpaid=30, paid=0), summary)
        self.assertIsInstance(summary.unpaid, Decimal)
        self.assertIsInstance(summary.paid, Decimal)

    def test_topic_finance_page_with_stale_ticket(self):
        stale = self.create_ticket((20, True))
        self.create_ticket((10, False))
        self.make_stale(stale)

        response = Client().get(reverse('topic_finance'))

        self.assertEqual(200, response.status_code)


class TicketTests(TestCase):
    def setUp(self):
        self.open_topic = Topic(name='test_topic', open_for_tickets=True, ticket_media=True, grant=self.get_grant())
        self.open_topic.save()

        self.statutory_declaration_topic = Topic(name='statutory_topic', open_for_tickets=True, ticket_media=True, ticket_statutory_declaration=True, grant=self.get_grant())
        self.statutory_declaration_topic.save()

        self.subtopic = Subtopic(name='Test', topic=self.open_topic)
        self.subtopic2 = Subtopic(name='Test2', topic=self.statutory_declaration_topic)
        self.subtopic.save()
        self.subtopic2.save()

        self.password = 'password'
        self.user = User(username='user')
        self.user.set_password(self.password)
        self.user.save()

    def get_grant(self):
        q = Grant.objects.filter(slug='g')
        if len(q) == 0:
            return Grant.objects.create(full_name='g', short_name='g', slug='g')
        return q.all()[0]

    def get_client(self):
        c = Client()
        c.login(username=self.user.username, password=self.password)
        return c

    def test_ticket_creation_denied(self):
        response = Client().get(reverse('create_ticket'))
        self.assertEqual(302, response.status_code)  # redirects to login

    @override_settings(STATIC_URL='/assets/')
    def test_ticket_form_loads_admin_scripts_from_static_url(self):
        # The form scripts get their URLs from STATIC_URL. The tracker does
        # not need an ADMIN_MEDIA_PREFIX setting.
        response = self.get_client().get(reverse('create_ticket'))
        for path in ('admin/js/vendor/jquery/jquery.min.js', 'jquery.both.js',
                     'admin/js/core.js', 'admin/js/inlines.js'):
            self.assertContains(response, '<script src="/assets/%s"></script>' % path, html=True)

    def test_ticket_creation(self):
        c = self.get_client()
        response = c.get(reverse('create_ticket'))
        self.assertEqual(200, response.status_code)

        response = c.post(reverse('create_ticket'))
        self.assertEqual(400, response.status_code)

        response = c.post(reverse('create_ticket'), {
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '0',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '0',
        })
        self.assertEqual(200, response.status_code)
        self.assertFormError(response.context['ticketform'], 'name', 'This field is required.')
        self.assertFormError(response.context['ticketform'], 'deposit', 'This field is required.')

        response = c.post(reverse('create_ticket'), {
            'name': 'ticket',
            'topic': self.statutory_declaration_topic.id,
            'description': 'some desc',
            'deposit': '0',
            'car_travel': True,
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '0',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '0',
        })
        self.assertEqual(200, response.status_code)
        self.assertFormError(response.context['ticketform'], 'statutory_declaration', 'You are required to do statutory declaration')

        response = c.post(reverse('create_ticket'), {
            'name': 'ticket',
            'topic': self.open_topic.id,
            'description': 'some desc',
            'deposit': '0',
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '0',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '0',
        })
        self.assertEqual(302, response.status_code)
        self.assertEqual(1, Ticket.objects.count())
        ticket = Ticket.objects.order_by('-created')[0]
        self.assertEqual(self.user, ticket.requested_user)
        self.assertEqual(self.user.username, ticket.requested_by())
        self.assertEqual('draft', ticket.state_str())
        self.assertRedirects(response, reverse('ticket_detail', kwargs={'pk': ticket.id}))

    def test_wrong_topic_id(self):
        c = self.get_client()
        response = c.post(reverse('create_ticket'), {
            'name': 'ticket',
            'topic': 'gogo',
            'description': 'some desc',
            'deposit': '0',
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '0',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '0',
        })
        self.assertEqual(200, response.status_code)
        self.assertFormError(response.context['ticketform'], 'topic', 'Select a valid choice. That choice is not one of the available choices.')

    def test_closed_topic(self):
        closed_topic = Topic(name='closed topic', open_for_tickets=False, grant=self.get_grant())
        closed_topic.save()

        c = self.get_client()
        response = c.post(reverse('create_ticket'), {
            'name': 'ticket',
            'topic': closed_topic.id,
            'description': 'some desc',
            'deposit': '0',
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '0',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '0',
        })
        self.assertEqual(200, response.status_code)
        self.assertFormError(response.context['ticketform'], 'topic', 'Select a valid choice. That choice is not one of the available choices.')

    def test_too_big_deposit(self):
        c = self.get_client()
        response = c.post(reverse('create_ticket'), {
            'name': 'ticket',
            'topic': self.open_topic.id,
            'description': 'some desc',
            'deposit': '100',
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '0',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '0',
        })
        self.assertEqual(200, response.status_code)
        self.assertFormError(response.context['ticketform'], 'deposit', 'Your deposit is bigger than your preexpeditures')

    def test_too_big_deposit2(self):
        c = self.get_client()
        response = c.post(reverse('create_ticket'), {
            'name': 'ticket',
            'topic': self.open_topic.id,
            'description': 'some desc',
            'deposit': '50.01',
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '0',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '1',
            'preexpediture-0-description': 'foo',
            'preexpediture-0-amount': '50',
        })
        self.assertEqual(200, response.status_code)
        self.assertFormError(response.context['ticketform'], 'deposit', 'Your deposit is bigger than your preexpeditures')

    def test_too_big_deposit3(self):
        c = self.get_client()
        response = c.post(reverse('create_ticket'), {
            'name': 'ticket',
            'topic': self.open_topic.id,
            'description': 'some desc',
            'deposit': '50.01',
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '0',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '1',
            'preexpediture-0-description': 'foo',
            'preexpediture-0-amount': '-1000',
        })
        self.assertEqual(200, response.status_code)
        self.assertFormError(response.context['ticketform'], 'deposit', 'Your deposit is bigger than your preexpeditures')

    def test_correct_deposit2(self):
        c = self.get_client()
        response = c.post(reverse('create_ticket'), {
            'name': 'ticket',
            'topic': self.open_topic.id,
            'description': 'some desc',
            'deposit': '0',
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '0',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '1',
            'preexpediture-0-description': 'foo',
            'preexpediture-0-amount': '-1000',
        })
        self.assertEqual(302, response.status_code)
        self.assertEqual(1, Ticket.objects.count())
        ticket = Ticket.objects.order_by('-created')[0]
        self.assertEqual(Decimal('0'), ticket.deposit)

    def test_invalid_subtopic(self):
        c = self.get_client()
        response = c.post(reverse('create_ticket'), {
            'name': 'ticket',
            'topic': self.open_topic.id,
            'subtopic': self.subtopic2.id,
            'description': 'some desc',
            'deposit': '0',
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '0',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '0',
        })
        self.assertEqual(200, response.status_code)
        self.assertFormError(response.context['ticketform'], 'subtopic', 'Subtopic must belong to the topic you used. You probably have JavaScript turned off.')

    def test_valid_subtopic(self):
        c = self.get_client()
        response = c.post(reverse('create_ticket'), {
            'name': 'ticket',
            'topic': self.open_topic.id,
            'subtopic': self.subtopic.id,
            'description': 'some desc',
            'deposit': '0',
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '0',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '0',
        })
        self.assertEqual(302, response.status_code)
        ticket = Ticket.objects.order_by('-created')[0]
        self.assertRedirects(response, reverse('ticket_detail', kwargs={'pk': ticket.id}))

    def test_correct_deposit(self):
        c = self.get_client()
        response = c.post(reverse('create_ticket'), {
            'name': 'ticket',
            'topic': self.open_topic.id,
            'description': 'some desc',
            'deposit': '30.1',
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '0',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '2',
            'preexpediture-0-description': 'pre1',
            'preexpediture-0-amount': '10.0',
            'preexpediture-1-description': 'pre2',
            'preexpediture-1-amount': '20.1',
            'preexpediture-1-wage': 'true',
        })
        self.assertEqual(302, response.status_code)
        self.assertEqual(1, Ticket.objects.count())
        ticket = Ticket.objects.order_by('-created')[0]
        self.assertEqual(Decimal('30.1'), ticket.deposit)

        preexpeditures = ticket.preexpediture_set.order_by('description')
        self.assertEqual(2, len(preexpeditures))
        self.assertEqual('pre1', preexpeditures[0].description)
        self.assertEqual(Decimal(10), preexpeditures[0].amount)
        self.assertEqual(False, preexpeditures[0].wage)
        self.assertEqual('pre2', preexpeditures[1].description)
        self.assertEqual(Decimal('20.1'), preexpeditures[1].amount)
        self.assertEqual(True, preexpeditures[1].wage)


class TicketEditTests(TestCase):
    def setUp(self):
        self.topic = Topic(name='topic', grant=self.get_grant())
        self.topic.save()

        self.statutory_topic = Topic(name='statutory_topic', ticket_statutory_declaration=True, grant=self.get_grant())
        self.statutory_topic.save()

        self.subtopic = Subtopic(name='subtopic', topic=self.topic)
        self.subtopic2 = Subtopic(name='subtopic2', topic=self.statutory_topic)
        self.subtopic.save()
        self.subtopic2.save()

        self.password = 'my_password'
        self.user = User(username='my_user')
        self.user.set_password(self.password)
        self.user.save()

    def get_grant(self):
        q = Grant.objects.filter(slug='g')
        if len(q) == 0:
            return Grant.objects.create(full_name='g', short_name='g', slug='g')
        return q.all()[0]

    def test_correct_choices(self):
        grant = self.get_grant()
        t_closed = Topic(name='t1', open_for_tickets=False, grant=grant)
        t_closed.save()
        t_open = Topic(name='t2', open_for_tickets=True, grant=grant)
        t_open.save()
        t_assigned = Topic(name='t3', open_for_tickets=False, grant=grant)
        t_assigned.save()
        ticket = Ticket(name='ticket', topic=t_assigned)
        ticket.save()

        from tracker.views import get_edit_ticket_form_class
        EditForm = get_edit_ticket_form_class(ticket)
        choices = {t.id for t in EditForm().fields['topic'].queryset.all()}
        wanted_choices = {t_open.id, t_assigned.id, self.topic.id, self.statutory_topic.id}
        self.assertEqual(wanted_choices, choices)

    def test_ticket_edit_anonymous(self):
        ticket = Ticket(name='ticket', topic=self.topic, requested_user=None, requested_text='foo')
        ticket.save()
        ticket.add_acks('close')

        c = Client()
        response = c.get(reverse('edit_ticket', kwargs={'pk': ticket.id}))
        self.assertEqual(302, response.status_code)  # should be redirect to login page

    def test_ticket_edit_not_owned(self):
        ticket = Ticket(name='ticket', topic=self.topic, requested_user=None, requested_text='foo')
        ticket.save()
        ticket.add_acks('close')

        c = Client()
        c.login(username=self.user.username, password=self.password)
        response = c.get(reverse('edit_ticket', kwargs={'pk': ticket.id}))
        self.assertEqual(403, response.status_code)  # denies edit of non-own ticket

    def test_ticket_edit_locked(self):
        ticket = Ticket(name='ticket', topic=self.topic, requested_user=self.user)
        ticket.save()
        ticket.add_acks('close')

        c = Client()
        c.login(username=self.user.username, password=self.password)

        response = c.get(reverse('edit_ticket', kwargs={'pk': ticket.id}))
        self.assertEqual(403, response.status_code)  # still deny edit, ticket locked

    def test_ticket_edit_loaded(self):
        ticket = Ticket(name='ticket', topic=self.topic, requested_user=self.user)
        ticket.save()

        c = Client()
        c.login(username=self.user.username, password=self.password)

        response = c.get(reverse('edit_ticket', kwargs={'pk': ticket.id}))
        self.assertEqual(200, response.status_code)  # now it should pass

    def test_ticket_edit_submit(self):
        ticket = Ticket(name='ticket', topic=self.topic, requested_user=self.user)
        ticket.save()

        c = Client()
        c.login(username=self.user.username, password=self.password)

        # try to submit the form
        response = c.post(reverse('edit_ticket', kwargs={'pk': ticket.id}), {
            'name': 'new name',
            'topic': ticket.topic.id,
            'description': 'new desc',
            'deposit': '0',
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '0',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '0',
        })
        self.assertRedirects(response, reverse('ticket_detail', kwargs={'pk': ticket.id}))

        # check changed ticket data
        ticket = Ticket.objects.get(id=ticket.id)
        self.assertEqual(self.user, ticket.requested_user)
        self.assertEqual('new name', ticket.name)
        self.assertEqual('new desc', ticket.description)

    def test_ticket_edit_expediture_broken(self):
        ticket = Ticket(name='ticket', topic=self.topic, requested_user=self.user)
        ticket.save()

        c = Client()
        c.login(username=self.user.username, password=self.password)

        # b0rked expediture items aborts the submit
        response = c.post(reverse('edit_ticket', kwargs={'pk': ticket.id}), {
            'name': 'ticket',
            'topic': ticket.topic.id,
            'description': 'some desc',
            'deposit': '0',
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '1',
            'expediture-0-description': 'foo',
            'expediture-0-amount': '',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '0',
        })
        self.assertEqual(200, response.status_code)
        self.assertEqual('This field is required.', response.context['expeditures'].forms[0].errors['amount'][0])

    def test_ticket_edit_expediture_okay(self):
        ticket = Ticket(name='ticket', topic=self.topic, requested_user=self.user)
        ticket.save()

        c = Client()
        c.login(username=self.user.username, password=self.password)
        response = c.get(reverse('edit_ticket', kwargs={'pk': ticket.id}))
        self.assertEqual(response.status_code, 200)

        # add some inline items
        response = c.post(reverse('edit_ticket', kwargs={'pk': ticket.id}), {
            'name': 'new name',
            'topic': ticket.topic.id,
            'description': 'new desc',
            'deposit': '0',
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '2',
            'expediture-0-description': 'ten fifty',
            'expediture-0-amount': '10.50',
            'expediture-0-payment_type': 'bank_transfer',
            'expediture-1-description': 'hundred',
            'expediture-1-amount': '100',
            'expediture-1-payment_type': 'bank_transfer',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '0',
        })
        self.assertRedirects(response, reverse('ticket_detail', kwargs={'pk': ticket.id}))
        expeditures = ticket.expediture_set.order_by('amount')
        self.assertEqual(2, len(expeditures))
        self.assertEqual('ten fifty', expeditures[0].description)
        self.assertEqual(10.5, expeditures[0].amount)
        self.assertEqual('hundred', expeditures[1].description)
        self.assertEqual(100, expeditures[1].amount)

        # edit inline items
        response = c.post(reverse('edit_ticket', kwargs={'pk': ticket.id}), {
            'name': 'new name',
            'topic': ticket.topic.id,
            'description': 'new desc',
            'deposit': '0',
            'expediture-INITIAL_FORMS': '2',
            'expediture-TOTAL_FORMS': '3',
            'expediture-0-id': expeditures[0].id,
            'expediture-0-description': 'ten fifty',
            'expediture-0-amount': '10.50',
            'expediture-0-payment_type': 'cash',
            'expediture-0-DELETE': 'on',
            'expediture-1-id': expeditures[1].id,
            'expediture-1-description': 'hundred+1',
            'expediture-1-amount': '101',
            'expediture-1-payment_type': 'card',
            'expediture-2-description': '',
            'expediture-2-amount': '',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '0',
        })
        self.assertRedirects(response, reverse('ticket_detail', kwargs={'pk': ticket.id}))
        expeditures = ticket.expediture_set.order_by('amount')
        self.assertEqual(1, len(expeditures))
        self.assertEqual('hundred+1', expeditures[0].description)
        self.assertEqual(101, expeditures[0].amount)

    def test_ticket_edit_precontent_preexpeditures_ignored(self):
        ticket = Ticket(name='ticket', topic=self.topic, requested_user=self.user)
        ticket.save()

        c = Client()
        c.login(username=self.user.username, password=self.password)

        # add preexpeditures, and amount flag preack
        deposit_amount = Decimal('12324.37')
        ticket = Ticket.objects.get(id=ticket.id)
        ticket.deposit = deposit_amount
        ticket.preexpediture_set.create(description='some preexp', amount=15)
        ticket.save()
        ticket.add_acks('precontent')

        # edit should work and ignore new data
        response = c.get(reverse('edit_ticket', kwargs={'pk': ticket.id}))
        self.assertEqual(response.status_code, 200)

        response = c.post(reverse('edit_ticket', kwargs={'pk': ticket.id}), {
            'name': 'new name',
            'topic': ticket.topic.id,
            'description': 'new desc',
            'deposit': '333',
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '0',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '0',
        })
        self.assertRedirects(response, reverse('ticket_detail', kwargs={'pk': ticket.id}))
        ticket = Ticket.objects.get(id=ticket.id)
        self.assertEqual(deposit_amount, ticket.deposit)
        self.assertEqual(1, ticket.preexpediture_set.count())

    def test_ticket_edit_precontent_no_preexpeditures(self):
        ticket = Ticket(name='ticket', topic=self.topic, requested_user=self.user)
        ticket.save()

        c = Client()
        c.login(username=self.user.username, password=self.password)
        ticket.preexpediture_set.create(description='test', amount=15)
        ticket.save()
        ticket.add_acks('precontent')

        # also, edit should work and not fail on missing preack-ignored fields
        response = c.get(reverse('edit_ticket', kwargs={'pk': ticket.id}))
        self.assertEqual(response.status_code, 200)

        response = c.post(reverse('edit_ticket', kwargs={'pk': ticket.id}), {
            'name': 'new name',
            'topic': ticket.topic.id,
            'description': 'new desc',
            'expediture-INITIAL_FORMS': '0',
            'expediture-TOTAL_FORMS': '0',
        })
        self.assertRedirects(response, reverse('ticket_detail', kwargs={'pk': ticket.id}))
        ticket = Ticket.objects.get(id=ticket.id)
        self.assertEqual(1, ticket.preexpediture_set.count())


class TicketAckTests(TestCase):
    def setUp(self):
        self.grant = self.get_grant()
        self.topic = Topic.objects.create(name='t', grant=self.grant)
        self.password = 'my_password'
        self.user = User(username='my_user')
        self.user.set_password(self.password)
        self.user.save()
        self.ticket = Ticket.objects.create(name='ticket', topic=self.topic, requested_user=self.user)

    def get_grant(self):
        q = Grant.objects.filter(slug='g')
        if len(q) == 0:
            return Grant.objects.create(full_name='g', short_name='g', slug='g')
        return q.all()[0]

    def test_ack_user_edit(self):
        # two user acks are possible
        self.assertEqual(
            {'user_precontent', 'user_content', 'user_docs'},
            {a.ack_type for a in self.ticket.possible_user_acks()}
        )

        # add some acks, now only user_content is possible to add
        self.ticket.add_acks('user_docs', 'user_precontent')
        self.assertEqual(
            {'user_content'},
            {a.ack_type for a in self.ticket.possible_user_acks()}
        )

        # user_docs can be removed
        ud = self.ticket.ticketack_set.get(ack_type='user_docs')
        self.assertTrue(ud.user_removable)

        # content can't be removed
        self.ticket.add_acks('content')
        cont = self.ticket.ticketack_set.get(ack_type='content')
        self.assertFalse(cont.user_removable)

    def test_ack_user_add(self):
        c = Client()
        c.login(username=self.user.username, password=self.password)
        add_url = reverse('ticket_ack_add', kwargs={
            'pk': self.ticket.id,
            'ack_type': 'user_content'
        })
        response = c.get(add_url)
        self.assertEqual(response.status_code, 200)

        response = c.post(add_url)
        self.assertRedirects(response, reverse('ticket_detail', kwargs={'pk': self.ticket.id}))
        self.assertTrue('user_content' in self.ticket.ack_set())

    def test_ack_user_delete(self):
        self.ticket.add_acks('user_docs')
        ud = self.ticket.ticketack_set.get(ack_type='user_docs')

        c = Client()
        c.login(username=self.user.username, password=self.password)
        delete_url = reverse('ticket_ack_delete', kwargs={'pk': self.ticket.id, 'ack_id': ud.id})
        response = c.get(delete_url)
        self.assertEqual(response.status_code, 200)

        response = c.post(delete_url)
        self.assertRedirects(response, reverse('ticket_detail', kwargs={'pk': self.ticket.id}))
        self.assertTrue('user_docs' not in self.ticket.ack_set())

    def test_ack_not_deletable_by_anon(self):
        self.ticket.add_acks('user_docs')
        ud = self.ticket.ticketack_set.get(ack_type='user_docs')

        c = Client()
        response = c.post(reverse('ticket_ack_delete', kwargs={'pk': self.ticket.id, 'ack_id': ud.id}))
        self.assertEqual(response.status_code, 403)

    def test_ack_not_deletable_when_admin_only(self):
        self.ticket.add_acks('content')
        cont = self.ticket.ticketack_set.get(ack_type='content')

        c = Client()
        c.login(username=self.user.username, password=self.password)
        response = c.post(reverse('ticket_ack_delete', kwargs={'pk': self.ticket.id, 'ack_id': cont.id}))
        self.assertEqual(response.status_code, 403)

    def test_ack_not_deletable_with_delete_method(self):
        """
        DeletionMixin.delete() handles the DELETE method without the checks of
        the view. Thus the view must refuse that method.
        """
        self.ticket.add_acks('content')
        cont = self.ticket.ticketack_set.get(ack_type='content')

        c = Client()
        c.login(username=self.user.username, password=self.password)
        response = c.delete(reverse('ticket_ack_delete', kwargs={'pk': self.ticket.id, 'ack_id': cont.id}))
        self.assertEqual(response.status_code, 405)
        self.assertTrue(self.ticket.ticketack_set.filter(id=cont.id).exists())

    def test_topic_content_acks_per_user(self):
        c = Client()
        response = c.get(reverse('topic_content_acks_per_user'))
        self.assertEqual(response.status_code, 200)

    def test_topic_content_acks_per_user_csv(self):
        c = Client()
        response = c.get(reverse('topic_content_acks_per_user_csv'))
        self.assertEqual(response.status_code, 200)

    def test_ack_not_submittable_by_anon(self):
        c = Client()
        add_url = reverse('ticket_ack_add', kwargs={
            'pk': self.ticket.id,
            'ack_type': 'user_content'
        })
        response = c.get(add_url)
        self.assertEqual(response.status_code, 403)

        response = c.post(add_url)
        self.assertEqual(response.status_code, 403)

    def test_ack_add_with_comment(self):
        c = Client()
        c.login(username=self.user.username, password=self.password)

        add_url = reverse('ticket_ack_add', kwargs={
            'pk': self.ticket.id,
            'ack_type': 'user_content'
        })

        c.post(add_url, {
            'comment': 'test_comment'
        })
        ack = self.ticket.ticketack_set.get(ack_type='user_content')
        self.assertEqual('test_comment', ack.comment)

    def test_ack_not_submittable_when_archived(self):
        c = Client()
        c.login(username=self.user.username, password=self.password)
        self.ticket.add_acks('archive')

        add_url = reverse('ticket_ack_add', kwargs={
            'pk': self.ticket.id,
            'ack_type': 'user_content'
        })
        response = c.get(add_url)
        self.assertEqual(response.status_code, 403)

        response = c.post(add_url)
        self.assertEqual(response.status_code, 403)


class TicketEditLinkTests(TestCase):
    def setUp(self):
        self.topic = Topic(name='topic', grant=self.get_grant())
        self.topic.save()

        self.password = 'my_password'
        self.user = User(username='my_user')
        self.user.set_password(self.password)
        self.user.save()

        self.ticket = Ticket(name='ticket', topic=self.topic, requested_user=None, requested_text='foo')
        self.ticket.save()

    def get_grant(self):
        q = Grant.objects.filter(slug='g')
        if len(q) == 0:
            return Grant.objects.create(full_name='g', short_name='g', slug='g')
        return q.all()[0]

    def get_ticket_response(self):
        c = Client()
        c.login(username=self.user.username, password=self.password)
        response = c.get(reverse('ticket_detail', kwargs={'pk': self.ticket.id}))
        self.assertEqual(response.status_code, 200)
        return response

    def test_clear_ticket(self):
        response = self.get_ticket_response()
        self.assertEqual(False, response.context['user_can_edit_ticket'])
        self.assertEqual(False, response.context['user_can_edit_ticket_in_admin'])

    def test_own_ticket(self):
        self.ticket.requested_user = self.user
        self.ticket.save()
        response = self.get_ticket_response()
        self.assertEqual(True, response.context['user_can_edit_ticket'])
        self.assertEqual(False, response.context['user_can_edit_ticket_in_admin'])

    def test_bare_admin(self):
        self.user.is_staff = True
        self.user.save()
        response = self.get_ticket_response()
        self.assertEqual(False, response.context['user_can_edit_ticket'])
        self.assertEqual(False, response.context['user_can_edit_ticket_in_admin'])

    def test_tracker_supervisor(self):
        self.user.is_staff = True
        topic_content = ContentType.objects.get(app_label='tracker', model='topic')
        self.user.user_permissions.add(Permission.objects.get(content_type=topic_content, codename='supervisor'))
        self.user.save()

        response = self.get_ticket_response()
        self.assertEqual(False, response.context['user_can_edit_ticket'])
        self.assertEqual(True, response.context['user_can_edit_ticket_in_admin'])

    def test_total_supervisor(self):
        self.user.is_staff = True
        self.user.is_superuser = True
        self.user.save()

        response = self.get_ticket_response()
        self.assertEqual(False, response.context['user_can_edit_ticket'])
        self.assertEqual(True, response.context['user_can_edit_ticket_in_admin'])

    def test_own_topic(self):
        self.user.is_staff = True
        self.user.topic_set.add(self.topic)
        self.user.save()

        response = self.get_ticket_response()
        self.assertEqual(False, response.context['user_can_edit_ticket'])
        self.assertEqual(True, response.context['user_can_edit_ticket_in_admin'])


class UserDetailsTest(TestCase):
    def setUp(self):
        self.topic = Topic(name='test_topic', open_for_tickets=True, ticket_media=True, grant=Grant.objects.create(full_name='g', short_name='g', slug='g'))
        self.topic.save()

        self.user = User(username='user')
        self.user.save()

        self.ticket = Ticket(name='foo', requested_user=self.user, topic=self.topic, description='foo foo')
        self.ticket.save()

    def test_user_details(self):
        c = Client()
        response = c.get(UserWrapper(self.user).get_absolute_url())
        self.assertEqual(200, response.status_code)
        self.assertEqual(self.ticket, response.context['ticket_list'][0])


class SummaryTest(TestCase):
    def setUp(self):
        self.user = User(username='user')
        self.user.save()

        self.topic = Topic(name='test_topic', ticket_expenses=True, grant=self.get_grant())
        self.topic.save()

        self.ticket = Ticket(name='foo', requested_user=self.user, topic=self.topic, rating_percentage=50)
        self.ticket.save()
        self.ticket.add_acks('content', 'docs', 'archive')
        self.ticket.expediture_set.create(description='foo', amount=200)
        self.ticket.expediture_set.create(description='foo', amount=100)
        self.ticket.mediainfoold_set.create(description='foo', count=5)
        self.ticket.mediainfo_set.create(page_title='test_summaryTest.jpg')
        self.ticket.mediainfo_set.create(page_title='test2_summary.jpg')

        self.ticket2 = Ticket(name='foo', requested_user=self.user, topic=self.topic, rating_percentage=100)
        self.ticket2.save()
        self.ticket2.add_acks('content', 'docs', 'archive')
        self.ticket2.expediture_set.create(description='foo', amount=600)
        self.ticket2.expediture_set.create(description='foo', amount=10)
        self.ticket2.mediainfoold_set.create(description='foo', count=5)
        self.ticket2.mediainfoold_set.create(description='foo', count=3)
        self.ticket2.mediainfo_set.create(page_title='test_summaryTest.jpg')

    def get_grant(self):
        q = Grant.objects.filter(slug='g')
        if len(q) == 0:
            return Grant.objects.create(full_name='g', short_name='g', slug='g')
        return q.all()[0]

    def test_topic_ticket_counts(self):
        self.assertEqual({'unpaid': 2}, self.topic.tickets_per_payment_status())
        for e in self.ticket.expediture_set.all():
            e.mark_paid()
        self.assertEqual({'unpaid': 1, 'paid': 1}, self.topic.tickets_per_payment_status())

    def test_topic_ticket_counts2(self):
        """ change event_date (and thus sort_date) of one ticket, make sure it
            does not break grouping
        """
        self.ticket.event_date = datetime.date(2016, 1, 1)
        self.ticket.save()
        self.assertEqual({'unpaid': 2}, self.topic.tickets_per_payment_status())

    def test_ticket_name(self):
        self.ticket.ticketack_set.filter(ack_type='content').delete()
        self.ticket.rating_percentage = None
        self.ticket.save()

        self.assertEqual(7, self.ticket.media_count())
        self.assertEqual({'objects': 1, 'media': 5}, self.ticket.media_old_count())
        self.assertEqual({'count': 2, 'amount': 300}, self.ticket.expeditures())
        self.assertEqual(0, self.ticket.accepted_expeditures())

        self.ticket.rating_percentage = 50
        self.ticket.save()
        self.assertEqual(0, self.ticket.accepted_expeditures())

        self.ticket.add_acks('content')
        self.assertEqual(150, self.ticket.accepted_expeditures())

    def test_topic_name(self):
        self.assertEqual(16, self.topic.media_count())
        self.assertEqual({'count': 4, 'amount': 910}, self.topic.expeditures())
        self.assertEqual(150 + 610, self.topic.accepted_expeditures())

    def test_user_name(self):
        profile = self.user.trackerprofile
        self.assertEqual(16, profile.media_count())
        self.assertEqual(150 + 610, profile.accepted_expeditures())

    def test_topic_finance(self):
        response = Client().get(reverse('topic_finance'))
        self.assertEqual(response.status_code, 200)


class UserProfileTests(TestCase):
    def setUp(self):
        self.user1 = User.objects.create(username='simpleuser')
        self.user2 = User.objects.create(username='simple_user5547')
        self.user3 = User.objects.create(username='simple_user_5547@+.-')

    def test_simple_create(self):
        user = User.objects.create(username='new_user')
        try:
            user.trackerprofile
        except TrackerProfile.DoesNotExist:
            self.fail('Failed to create trackerprofile for new user')

    def test_profile_route(self):
        response = Client().get(reverse('user_list'))
        self.assertEqual(200, response.status_code)

    def test_user_profile_load(self):
        c = Client()
        response = c.get(UserWrapper(self.user1).get_absolute_url())
        self.assertEqual(200, response.status_code)

        response = c.get(UserWrapper(self.user2).get_absolute_url())
        self.assertEqual(200, response.status_code)

        response = c.get(UserWrapper(self.user3).get_absolute_url())
        self.assertEqual(200, response.status_code)


class ImportTests(TestCase):

    def get_test_data(self, type):
        csvfile = io.StringIO()
        csvwriter = csv.writer(csvfile, delimiter=';')
        if type == 'ticket':
            csvwriter.writerow(['event_date', 'name', 'topic', 'event_url', 'description', 'deposit'])
            csvwriter.writerow([u'2010-04-23', u'Nazev ticketu', u'Nazev tematu', u'http://wikimedia.cz', u'Popis ticketu', u'0'])
        elif type == 'topic':
            csvwriter.writerow(['name', 'grant', 'open_for_new_tickets', 'media', 'preexpenses', 'expenses', 'description', 'form_description'])
            csvwriter.writerow([u'Nazev tematu', u'Nazev grantu', u'True', u'True', u'True', u'True', u'Popis tematu', u'Popis formulare tematu'])
        elif type == 'grant':
            csvwriter.writerow(['full_name', 'short_name', 'slug', 'description'])
            csvwriter.writerow([u'Nazev grantu', u'grant', u'grant', u'Popis'])
        elif type == 'user':
            csvwriter.writerow(['username', 'password', 'first_name', 'last_name', 'is_superuser', 'is_staff', 'is_active', 'email'])
            csvwriter.writerow([u'username', u'Heslo', u'name', u'surname', u'False', u'False', u'True', u'emailova@adresa.cz'])
        elif type == 'media':
            csvwriter.writerow(['ticket_id', 'url', 'description', 'number'])
            csvwriter.writerow(['1', 'http://wikimedia.cz', 'popis', '1'])
        elif type == 'expense':
            csvwriter.writerow(['ticket_id', 'description', 'amount', 'wage', 'accounting_info', 'paid'])
            csvwriter.writerow(['1', 'popisek', '100', True, 'accounting info', False])
        elif type == 'preexpense':
            csvwriter.writerow(['ticket_id', 'description', 'amount', 'wage'])
            csvwriter.writerow(['1', 'popisek', '100', True])
        csvfile.seek(0)
        return csvfile

    def reset_attempt(self, type):
        if type == 'ticket':
            for t in Ticket.objects.all():
                t.delete()
        if type == 'topic':
            for t in Topic.objects.all():
                t.delete()
        if type == 'grant':
            for t in Grant.objects.all():
                t.delete()
        if type == 'user':
            for t in User.objects.exclude(username='user').exclude(username='staffer').exclude(username='superuser'):
                t.delete()
        if type == 'media':
            for t in MediaInfo.objects.all():
                t.delete()
        if type == 'expense':
            for t in Expediture.objects.all():
                t.delete()
        if type == 'preexpense':
            for t in Preexpediture.objects.all():
                t.delete()

    def test_access_rights(self):
        user = {'user': User.objects.create(username='user'), 'password': 'pw1'}
        staffer = {'user': User.objects.create(username='staffer', is_staff=True), 'password': 'pw2'}
        superuser = {'user': User.objects.create(username='superuser', is_staff=True, is_superuser=True), 'password': 'pw3'}
        for u in (user, staffer, superuser):
            u['user'].set_password(u['password'])
            u['user'].save()
        testConfigurations = [
            {
                'type': 'grant',
                'normal': 403,
                'staffer': 302,
                'superuser': 302,
            },
            {
                'type': 'topic',
                'normal': 403,
                'staffer': 302,
                'superuser': 302,
            },
            {
                'type': 'user',
                'normal': 403,
                'staffer': 403,
                'superuser': 302,
            },
            {
                'type': 'ticket',
                'normal': 302,
                'staffer': 302,
                'superuser': 302
            },
        ]
        for testConfiguration in testConfigurations:
            c = Client()
            c.login(username=user['user'].username, password=user['password'])  # Login with normal user account
            response = c.post(reverse('importcsv'), {
                'type': testConfiguration['type'],
                'csvfile': self.get_test_data(testConfiguration['type'])
            })
            self.assertEqual(testConfiguration['normal'], response.status_code)
            self.reset_attempt(testConfiguration['type'])
            c = Client()
            c.login(username=staffer['user'].username, password=staffer['password'])  # Login with staffer user account
            response = c.post(reverse('importcsv'), {
                'type': testConfiguration['type'],
                'csvfile': self.get_test_data(testConfiguration['type'])
            })
            self.assertEqual(testConfiguration['staffer'], response.status_code)
            self.reset_attempt(testConfiguration['type'])
            c = Client()
            c.login(username=superuser['user'].username, password=superuser['password'])  # Login with superuser user account
            response = c.post(reverse('importcsv'), {
                'type': testConfiguration['type'],
                'csvfile': self.get_test_data(testConfiguration['type'])
            })
            self.assertEqual(testConfiguration['superuser'], response.status_code)


class ExportTests(TestCase):
    def setUp(self):
        self.client = Client()

        self.password = 'user_password'
        self.standardUser = User.objects.create_user(username='standard_user', password=self.password)
        self.staffUser = User.objects.create_user(username='staff_user', password=self.password)
        self.staffUser.is_staff = True
        self.staffUser.save()
        self.superuser = User.objects.create_superuser(username='superuser', password=self.password, email='test@test')

        self.grant1 = Grant.objects.create(full_name='g1full', short_name='g1short', slug='g1slug')
        self.grant2 = Grant.objects.create(full_name='g2full', short_name='g2short', slug='g2slug')

        self.topic1 = Topic.objects.create(name='t1', grant=self.grant1)
        self.topic2 = Topic.objects.create(name='t2', grant=self.grant2)

        self.ticket1 = Ticket.objects.create(name='t1', topic=self.topic1, requested_user=self.standardUser)
        self.ticket2 = Ticket.objects.create(name='t2', topic=self.topic2, requested_user=self.standardUser, mandatory_report=True)

        self.preexpeditureWithWage1 = Preexpediture.objects.create(ticket=self.ticket1, description='t1', amount='22', wage=True)
        self.preexpeditureWithWage2 = Preexpediture.objects.create(ticket=self.ticket1, description='t2', amount='23', wage=True)
        self.preexpeditureWithoutWage = Preexpediture.objects.create(ticket=self.ticket2, description='f', amount='24', wage=False)

        self.expeditureWithWagePaid1 = Expediture.objects.create(ticket=self.ticket1, description='tt1', amount='32', accounting_info='', wage=True, paid=True)
        self.expeditureWithWagePaid2 = Expediture.objects.create(ticket=self.ticket1, description='tt2', amount='33', accounting_info='', wage=True, paid=True)
        self.expeditureWithoutWagePaid = Expediture.objects.create(ticket=self.ticket2, description='ff', amount='34', accounting_info='', wage=False, paid=False)

    def read_csv(self, csvContent):
        result = []
        content = csv.reader(io.StringIO(csvContent.decode('utf-8')))
        for row in content:
            result.append(row[0].replace('\"', '').split(';'))
        return result

    def test_export_tickets(self):
        # Request without ticket-report-mandatory property
        # In this case, the system will return all tickets from the database
        response = self.client.post(reverse('export'), {
            'type': 'ticket',
            'preexpeditures-larger': '',
            'preexpeditures-smaller': '',
            'expeditures-larger': '',
            'expeditures-smaller': '',
            'acceptedexpeditures-larger': '',
            'acceptedexpeditures-smaller': ''
        })
        csvContent = self.read_csv(response.content)
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(csvContent) - 1, 2)
        self.assertEqual(csvContent[1][0], str(self.ticket1.id))
        self.assertEqual(csvContent[2][0], str(self.ticket2.id))

        # Request with ticket-report-mandatory property
        # In this case, the system will return only tickets which have mandatory_report property enabled
        response = self.client.post(reverse('export'), {
            'type': 'ticket',
            'preexpeditures-larger': '',
            'preexpeditures-smaller': '',
            'expeditures-larger': '',
            'expeditures-smaller': '',
            'acceptedexpeditures-larger': '',
            'acceptedexpeditures-smaller': '',
            'ticket-report-mandatory': ''
        })
        csvContent = self.read_csv(response.content)
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(csvContent) - 1, 1)
        self.assertEqual(csvContent[1][0], str(self.ticket2.id))
        self.assertEqual(csvContent[1][13], str(self.ticket2.mandatory_report))

    def test_export_grants(self):
        response = self.client.post(reverse('export'), {
            'type': 'grant'
        })
        csvContent = self.read_csv(response.content)
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(csvContent) - 1, 2)

    def test_export_preexpeditures(self):
        # Request with preexpediture-wage property
        response = self.client.post(reverse('export'), {
            'type': 'preexpediture',
            'preexpediture-amount-larger': '',
            'preexpediture-wage': ''
        })
        csvContent = self.read_csv(response.content)
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(csvContent) - 1, 2)
        self.assertEqual(csvContent[1][0], str(self.ticket1.id))
        self.assertEqual(csvContent[1][3], str(self.preexpeditureWithWage1.wage))

        self.assertEqual(csvContent[2][0], str(self.ticket1.id))
        self.assertEqual(csvContent[2][3], str(self.preexpeditureWithWage2.wage))

        # Request without preexpediture-wage property
        response = self.client.post(reverse('export'), {
            'type': 'preexpediture',
            'preexpediture-amount-larger': ''
        })
        csvContent = self.read_csv(response.content)
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(csvContent) - 1, 1)
        self.assertEqual(csvContent[1][0], str(self.ticket2.id))
        self.assertEqual(csvContent[1][3], str(self.expeditureWithoutWagePaid.wage))

    def test_export_expeditures(self):
        # Request with expediture-wage and expediture-paid properties
        response = self.client.post(reverse('export'), {
            'type': 'expediture',
            'expediture-amount-larger': '',
            'expediture-amount-smaller': '',
            'expediture-wage': '',
            'expediture-paid': ''
        })
        csvContent = self.read_csv(response.content)
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(csvContent) - 1, 2)
        self.assertEqual(csvContent[1][0], str(self.ticket1.id))
        self.assertEqual(csvContent[1][3], str(self.expeditureWithWagePaid1.wage))
        self.assertEqual(csvContent[1][4], str(self.expeditureWithWagePaid1.paid))

        self.assertEqual(csvContent[2][0], str(self.ticket1.id))
        self.assertEqual(csvContent[2][3], str(self.expeditureWithWagePaid2.wage))
        self.assertEqual(csvContent[2][4], str(self.expeditureWithWagePaid2.paid))

        # Request without expediture-wage and expediture-paid properties
        response = self.client.post(reverse('export'), {
            'type': 'expediture',
            'expediture-amount-larger': '',
            'expediture-amount-smaller': ''
        })
        csvContent = self.read_csv(response.content)
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(csvContent) - 1, 1)
        self.assertEqual(csvContent[1][0], str(self.ticket2.id))
        self.assertEqual(csvContent[1][3], str(self.expeditureWithoutWagePaid.wage))
        self.assertEqual(csvContent[1][4], str(self.expeditureWithoutWagePaid.paid))

    def test_export_topics(self):
        # Request with default value of topics-paymentstate property
        response = self.client.post(reverse('export'), {
            'type': 'topic',
            'topics-tickets-larger': '',
            'topics-tickets-smaller': '',
            'topics-paymentstate': 'default'
        })
        csvContent = self.read_csv(response.content)
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(csvContent) - 1, 2)
        self.assertEqual(csvContent[1][0], str(self.topic1.name))
        self.assertEqual(csvContent[1][1], str(self.grant1.full_name))

        self.assertEqual(csvContent[2][0], str(self.topic2.name))
        self.assertEqual(csvContent[2][1], str(self.grant2.full_name))

        # Request with topics-paymentstate property
        response = self.client.post(reverse('export'), {
            'type': 'topic',
            'topics-tickets-larger': '',
            'topics-tickets-smaller': '',
            'topics-paymentstate': '',
            'topics-paymentstate-larger': '',
            'topics-paymentstate-smaller': ''
        })
        csvContent = self.read_csv(response.content)
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(csvContent) - 1, 2)
        self.assertEqual(csvContent[1][0], str(self.topic1.name))
        self.assertEqual(csvContent[2][0], str(self.topic2.name))

    def test_export_users(self):
        # Request from unauthorized user
        response = self.client.post(reverse('export'), {
            'type': 'user',
            'users-created-larger': '',
            'users-created-smaller': '',
            'users-accepted-larger': '',
            'users-accepted-smaller': '',
            'users-paid-larger': ''
        })
        self.assertEqual(403, response.status_code)

        self.client.login(username=self.standardUser.username, password=self.password)

        # Request from authorized user without enabled is_staff property
        response = self.client.post(reverse('export'), {
            'type': 'user',
            'users-created-larger': '',
            'users-created-smaller': '',
            'users-accepted-larger': '',
            'users-accepted-smaller': '',
            'users-paid-larger': ''
        })
        self.assertEqual(403, response.status_code)

        self.client.logout()
        self.client.login(username=self.staffUser.username, password=self.password)

        # Request without user-permision property
        # In this case, the system will return all users from the database
        response = self.client.post(reverse('export'), {
            'type': 'user',
            'users-created-larger': '',
            'users-created-smaller': '',
            'users-accepted-larger': '',
            'users-accepted-smaller': '',
            'users-paid-larger': ''
        })
        csvContent = self.read_csv(response.content)
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(csvContent) - 1, 3)

        userIDs = {int(u[0]) for u in csvContent[1:]}
        wantedUserIDs = {self.standardUser.id, self.staffUser.id, self.superuser.id}
        self.assertEqual(userIDs, wantedUserIDs)

        # Request with valid user-permision property
        response = self.client.post(reverse('export'), {
            'type': 'user',
            'users-created-larger': '',
            'users-created-smaller': '',
            'users-accepted-larger': '',
            'users-accepted-smaller': '',
            'users-paid-larger': '',
            'user-permision': 'normal'
        })
        csvContent = self.read_csv(response.content)
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(csvContent) - 1, 1)
        self.assertEqual(csvContent[1][0], str(self.standardUser.id))

        response = self.client.post(reverse('export'), {
            'type': 'user',
            'users-created-larger': '',
            'users-created-smaller': '',
            'users-accepted-larger': '',
            'users-accepted-smaller': '',
            'users-paid-larger': '',
            'user-permision': 'staff'
        })
        csvContent = self.read_csv(response.content)
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(csvContent) - 1, 2)

        userIDs = {int(u[0]) for u in csvContent[1:]}
        wantedUserIDs = {self.staffUser.id, self.superuser.id}
        self.assertEqual(userIDs, wantedUserIDs)

        response = self.client.post(reverse('export'), {
            'type': 'user',
            'users-created-larger': '',
            'users-created-smaller': '',
            'users-accepted-larger': '',
            'users-accepted-smaller': '',
            'users-paid-larger': '',
            'user-permision': 'superuser'
        })
        csvContent = self.read_csv(response.content)
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(csvContent) - 1, 1)
        self.assertEqual(csvContent[1][0], str(self.superuser.id))

        # Request with invalid user-permision property
        response = self.client.post(reverse('export'), {
            'type': 'user',
            'users-created-larger': '',
            'users-created-smaller': '',
            'users-accepted-larger': '',
            'users-accepted-smaller': '',
            'users-paid-larger': '',
            'user-permision': 'invalid_user_permission'
        })
        self.assertEqual(400, response.status_code)

    def test_invalid_export_type(self):
        response = self.client.post(reverse('export'), {
            'type': 'invalid_export_type'
        })
        self.assertEqual(400, response.status_code)


class DocumentAccessTests(TestCase):
    def setUp(self):
        self.owner = {'user': User.objects.create(username='ticket_owner'), 'password': 'pw1'}
        self.other_user = {'user': User.objects.create(username='other_user'), 'password': 'pwo'}
        for u in (self.owner, self.other_user):
            u['user'].set_password(u['password'])
            u['user'].save()

        self.topic = Topic.objects.create(name='test_topic', ticket_expenses=True, grant=Grant.objects.create(full_name='g', short_name='g', slug='g'))
        self.ticket = Ticket.objects.create(name='ticket', topic=self.topic, requested_user=self.owner['user'])

        self.doc = {'name': 'test.txt', 'content_type': 'text/plain', 'payload': 'hello, world!'}
        document = Document(ticket=self.ticket, filename=self.doc['name'], size=len(self.doc['payload']), content_type=self.doc['content_type'])
        document.payload.save(self.doc['name'], ContentFile(self.doc['payload']))

    def check_user_access(self, user, can_see, can_edit):
        c = Client()
        if user is not None:
            c.login(username=user['user'].username, password=user['password'])
            deny_code = 403
        else:
            deny_code = 302

        response = c.get(reverse('ticket_detail', kwargs={'pk': self.ticket.id}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['user_can_see_all_documents'], can_see)
        self.assertEqual(response.context['user_can_edit_documents'], can_edit)

        response = c.get(reverse('edit_ticket_docs', kwargs={'pk': self.ticket.id}))
        self.assertEqual(response.status_code, {True: 200, False: deny_code}[can_edit])

        response = c.get(reverse('upload_ticket_doc', kwargs={'pk': self.ticket.id}))
        self.assertEqual(response.status_code, {True: 200, False: deny_code}[can_edit])

        response = c.get(reverse('download_document', kwargs={'ticket_id': self.ticket.id, 'filename': self.doc['name']}))
        if can_see:
            self.assertEqual(response.status_code, 200)
            file_bytes = b''.join(response.streaming_content)
            self.assertEqual(file_bytes.decode('utf-8'), self.doc['payload'])
        else:
            self.assertEqual(response.status_code, deny_code)

    def test_anonymous_user_access(self):
        self.check_user_access(user=None, can_see=False, can_edit=False)

    def test_unrelated_user_access(self):
        self.check_user_access(user=self.other_user, can_see=False, can_edit=True)

    def test_ticket_owner_access(self):
        self.check_user_access(user=self.owner, can_see=True, can_edit=True)

    def test_auditor_access(self):
        topic_content = ContentType.objects.get(app_label='tracker', model='document')
        ou = self.other_user['user']
        ou.user_permissions.add(Permission.objects.get(content_type=topic_content, codename='see_all_docs'))
        ou.save()
        self.check_user_access(user=self.other_user, can_see=True, can_edit=True)

    def test_supervisor_access(self):
        topic_content = ContentType.objects.get(app_label='tracker', model='document')
        ou = self.other_user['user']
        ou.user_permissions.add(Permission.objects.get(content_type=topic_content, codename='edit_all_docs'))
        ou.save()
        self.check_user_access(user=self.other_user, can_see=True, can_edit=True)


class CacheTicketsTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create(username='ticket_owner')
        self.topic = Topic.objects.create(name='test_topic', ticket_expenses=True, grant=Grant.objects.create(full_name='g', short_name='g', slug='g'))
        self.ticket = Ticket.objects.create(name='ticket', topic=self.topic, requested_user=self.owner)

        # Run cache_tickets, to have script already run in tests; record if it fails
        call_command('cachetickets', *[], **{'base_path': '/tmp'})

    def test_cachetickets_is_json(self):
        for langcode, language in settings.LANGUAGES:
            json.loads(open('/tmp/%s.json' % langcode).read())
        is_json = True
        try:
            for langcode, language in settings.LANGUAGES:
                json.loads(open('/tmp/%s.json' % langcode).read())
        except Exception:
            is_json = False
        self.assertTrue(is_json)


class AdminTests(TestCase):
    def setUp(self):
        self.password = 'bar'
        self.user = User.objects.create_superuser(username='admin',
                                                  password=self.password,
                                                  email='test@test')

    def get_client(self):
        c = Client()
        c.login(username=self.user.username, password=self.password)
        return c

    def test_admin_ticket_not_found(self):
        # Generate and make sure the Ticket with the selected id doesn't exist
        while True:
            random_id = random.randint(1, 999999)
            if len(Ticket.objects.filter(id=random_id)) == 0:
                break

        c = self.get_client()
        response = c.get('/admin/tracker/ticket/%d/change/' % random_id)
        self.assertEqual(404, response.status_code)

    def test_ticket_change_page_carries_the_javascript_hooks(self):
        """
        expediture.js is a static file, thus Django does not render it. It must
        not hold a template tag, it must find the payment fieldset by a class,
        and it must write the total into the element that the template has
        already translated.
        """
        grant = Grant.objects.create(full_name='g', short_name='g', slug='g')
        topic = Topic.objects.create(name='topic', grant=grant)
        ticket = Ticket.objects.create(name='T1', topic=topic)
        Preexpediture.objects.create(ticket=ticket, description='p', amount=20)
        Expediture.objects.create(ticket=ticket, description='e', amount=10, accounting_info='60x')
        Expediture.objects.create(ticket=ticket, description='c', amount=-5, payment_type=PaymentType.INCOME)

        c = self.get_client()
        response = c.get('/admin/tracker/ticket/%d/change/' % ticket.id)
        self.assertEqual(200, response.status_code)

        html = response.content.decode('utf-8')
        self.assertIn('payment-details', html)
        self.assertRegex(html, r'<p class="total">\s*[^<]*<b>')

        # expediture.js finds the preexpediture total in this wrapper. The
        # wrapper holds the inline of Django and, after it, the total.
        self.assertRegex(
            html,
            r'(?s)<div id="preexpediture_set-wrapper">\s*<div[^>]* id="preexpediture_set-group"'
            r'(?:(?!_set-wrapper").)*<p class="total">\s*[^<]*<b>',
        )

        # expediture.js finds the expenditure total in the co-financing wrapper.
        self.assertRegex(
            html,
            r'(?s)<div id="expediture_set-2-wrapper">\s*<div[^>]* id="expediture_set-2-group"'
            r'(?:(?!-wrapper").)*<p class="total">\s*[^<]*<b>',
        )

        # expediture.js finds the wrappers by their id. If two elements have
        # the same id, it finds only the first one.
        ids = Counter(re.findall(r'\sid="([^"]+)"', html))
        self.assertEqual({}, {i: n for i, n in ids.items() if n > 1})

        # expediture.js finds the amounts by the name of the input. A row of the
        # stacked inline has the class of each field on it, thus a class selector
        # also finds the description and the accounting info.
        self.assertIn('name="preexpediture_set-0-amount"', html)
        self.assertIn('name="expediture_set-0-amount"', html)
        self.assertIn('name="expediture_set-2-0-cofinance_amount"', html)

        js_path = finders.find('admin/tracker/ticket/expediture.js')
        self.assertIsNotNone(js_path)
        with open(js_path, encoding='utf-8') as fd:
            js = fd.read()
        self.assertNotIn('{%', js)
        self.assertIn("'#preexpediture_set-wrapper'", js)
        self.assertIn("'#expediture_set-wrapper'", js)
        self.assertIn("'#expediture_set-2-wrapper'", js)
        self.assertIn('\'input[name$="-amount"]\'', js)
        self.assertIn('\'input[name$="-cofinance_amount"]\'', js)
        self.assertNotIn('.field-amount input', js)
        self.assertNotIn('.field-cofinance_amount input', js)

    def test_ticket_change_page_uses_the_inline_templates_of_django(self):
        """
        The ticket change page must render the tabular inlines with the
        template of Django, not with a copy. A copy does not get the changes
        of new Django releases.
        """
        grant = Grant.objects.create(full_name='g', short_name='g', slug='g')
        topic = Topic.objects.create(name='topic', grant=grant)
        ticket = Ticket.objects.create(name='T1', topic=topic)

        c = self.get_client()
        response = c.get('/admin/tracker/ticket/%d/change/' % ticket.id)
        self.assertEqual(200, response.status_code)

        templates = [t.name for t in response.templates]
        self.assertIn('admin/tracker/ticket/preexpediture.html', templates)
        # The signatures, the media and the preexpenditures are tabular inlines.
        self.assertGreaterEqual(templates.count('admin/edit_inline/tabular.html'), 3)


class PreferencesTests(TestCase):
    def setUp(self):
        self.password = 'bar'
        self.user = User.objects.create_user(username='test', password=self.password)

    def get_client(self):
        c = Client()
        c.login(username=self.user.username, password=self.password)
        return c

    def test_details_load(self):
        c = self.get_client()
        r = c.get(reverse('user_details_change'))
        self.assertEqual(r.status_code, 200)

    def test_details_submit(self):
        c = self.get_client()
        r = c.post(reverse('user_details_change'), {
            'email': 'test@example.com',
            'first_name': 'Test',
            'last_name': 'User',
            'other_contact': 'foo',
            'other_identification': 'bar'
        })
        self.assertEqual(r.status_code, 302)
        user = User.objects.get(id=self.user.id)
        self.assertEqual(user.email, 'test@example.com')
        self.assertEqual(user.first_name, 'Test')
        self.assertEqual(user.last_name, 'User')
        self.assertEqual(user.trackerprofile.other_contact, 'foo')
        self.assertEqual(user.trackerprofile.other_identification, 'bar')

    def test_details_submit_keeps_deprecated_bank_account(self):
        profile = self.user.trackerprofile
        profile.bank_account = '63770002/5500'
        profile.save()

        c = self.get_client()
        r = c.post(reverse('user_details_change'), {
            'email': 'test@example.com',
            'first_name': 'Test',
            'last_name': 'User',
            'bank_account': '2101865133/2010',
            'other_contact': 'foo',
            'other_identification': 'bar'
        })
        self.assertEqual(r.status_code, 302)
        user = User.objects.get(id=self.user.id)
        self.assertEqual(user.trackerprofile.bank_account, '63770002/5500')

    def test_preferences_load(self):
        c = self.get_client()
        r = c.get(reverse('preferences'))
        self.assertEqual(r.status_code, 200)

    def test_preferences_submit(self):
        c = self.get_client()
        r = c.post(reverse("preferences"), {
            "document": "",
            "media_new": "",
            "comment": "",
            "user_content": "",
            "close": "",
            "display_items": "20",
            "email_language": "es"
        }, follow=True)

        self.assertEqual(r.status_code, 200)

        for notification in r.context["notification_types"]:
            if notification[0] in ("document", "media_new", "comment"):
                self.assertEqual(notification[2], True)
            else:
                self.assertEqual(notification[2], False)

        for ack_type in r.context["ack_types"]:
            if ack_type[0] in ("user_content", "close"):
                self.assertEqual(ack_type[2], True)
            else:
                self.assertEqual(ack_type[2], False)

        preferences = TrackerPreferences.objects.get(user=self.user)

        self.assertTrue("document" in preferences.muted_notifications)
        self.assertTrue("media_new" in preferences.muted_notifications)
        self.assertTrue("comment" in preferences.muted_notifications)
        self.assertTrue("user_content" in preferences.muted_ack)
        self.assertTrue("close" in preferences.muted_ack)
        self.assertEqual(preferences.display_items, 20)
        self.assertEqual(preferences.email_language, "es")


class DeactivateAccountTests(TestCase):
    def setUp(self):
        self.password = 'bar'
        self.user = User.objects.create_user(username='leaving', email='leaving@example.com', password=self.password)
        self.client.login(username=self.user.username, password=self.password)

    def test_deactivation_sends_an_email_and_logs_out(self):
        response = self.client.post(reverse('deactivate_account'), {'password': self.password})

        self.assertRedirects(response, reverse('ticket_list'))
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['leaving@example.com'])
        self.assertIn('"leaving"', mail.outbox[0].body)

    def test_deactivation_message_shows_after_the_logout(self):
        response = self.client.post(reverse('deactivate_account'), {'password': self.password}, follow=True)

        self.assertContains(response, 'Your account has been deactivated.')

    def test_wrong_password_keeps_the_account(self):
        response = self.client.post(reverse('deactivate_account'), {'password': 'wrong'})

        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertIn('_auth_user_id', self.client.session)


class FakeCommons:
    """
    A fake of the MediaWiki API of Wikimedia Commons, for MediaWiki.request.

    It has the limits of the real API: 50 pages in each request, and a limit
    on the categories and the usages in each response.
    """

    def __init__(self, list_limit=500):
        self.files = {}
        self.contents = {}
        self.list_limit = list_limit
        self.calls = []
        self.edits = []
        self.fail_page_ids = set()
        # The response to the next edit requests, instead of a successful edit
        self.edit_responses = []

    def add_redirect(self, page_id, title, target_page_id):
        """ Add a redirect page to a file. """
        self.files[page_id] = {'title': title, 'redirect': target_page_id, 'categories': [], 'usages': []}

    def add_file(self, page_id, title, categories=(), usages=(), content=None, width=4000, height=3000):
        self.files[page_id] = {
            'title': title,
            'width': width,
            'height': height,
            'categories': list(categories),
            'usages': list(usages),
        }
        if content is not None:
            self.contents[page_id] = content

    def request(self, payload, method="POST", authorized_only=False, retries=0):
        payload = dict(payload)
        self.calls.append(payload)
        if payload.get('action') == 'edit':
            if self.edit_responses:
                return self._response(self.edit_responses.pop(0))
            # MediaWiki marks the edit as minor when the minor parameter is in the request, with any value
            self.edits.append((payload['pageid'], payload['text'], 'minor' in payload))
            self.contents[payload['pageid']] = payload['text']
            return self._response({'edit': {'result': 'Success'}})
        if payload.get('meta') == 'tokens':
            return self._response({'query': {'tokens': {'csrftoken': '+\\'}}})
        if 'titles' in payload:
            return self._response(self._query_titles(payload))
        raw_page_ids = payload['pageids']
        if isinstance(raw_page_ids, list):
            raw_page_ids = '|'.join(str(page_id) for page_id in raw_page_ids)
        page_ids = [int(page_id) for page_id in str(raw_page_ids).split('|')]
        if len(page_ids) > 50:
            return self._response({'error': {'code': 'toomanyvalues'}})
        if self.fail_page_ids.intersection(page_ids):
            raise requests.exceptions.ConnectionError('fake connection error')
        if payload.get('prop') == 'revisions':
            return self._response(self._query_revisions(payload, page_ids))
        return self._response(self._query_files(payload, page_ids))

    @staticmethod
    def _response(data):
        response = Mock()
        response.json.return_value = data
        return response

    def _query_titles(self, payload):
        titles = payload['titles'].split('|') if isinstance(payload['titles'], str) else [payload['titles']]
        normalized = []
        pages = []
        by_title = {f['title']: page_id for page_id, f in self.files.items()}
        for title in titles:
            target = title.replace('_', ' ')
            if target != title:
                normalized.append({'from': title, 'to': target})
            if target in by_title:
                pages.append({'pageid': by_title[target], 'ns': 6, 'title': target})
            else:
                pages.append({'ns': 6, 'title': target, 'missing': True})
        if payload.get('formatversion') != 2:
            return {'query': {'pages': {
                str(page.get('pageid', -1)): {'title': page['title']} for page in pages
            }}}
        return {'query': {'normalized': normalized, 'pages': pages}}

    def _query_revisions(self, payload, page_ids):
        pages = []
        for page_id in page_ids:
            if page_id not in self.contents:
                pages.append({'pageid': page_id, 'missing': True})
                continue
            pages.append({'pageid': page_id, 'ns': 6, 'title': 'File:%d' % page_id, 'revisions': [
                {'slots': {'main': {'content': self.contents[page_id]}}}
            ]})
        if payload.get('formatversion') != 2:
            return {'query': {'pages': {
                str(page['pageid']): {'revisions': [{'slots': {'main': {'*': page['revisions'][0]['slots']['main']['content']}}}]}
                for page in pages if 'revisions' in page
            }}}
        return {'query': {'pages': pages}}

    def _query_files(self, payload, page_ids):
        props = payload['prop'].split('|')
        pages = {}
        for page_id in page_ids:
            if page_id not in self.files:
                pages[page_id] = {'pageid': page_id, 'missing': True}
                continue
            pages[page_id] = {'pageid': page_id, 'ns': 6, 'title': self.files[page_id]['title']}
            if 'imageinfo' in props:
                # The image info of a redirect is the image info of the target file
                f = self.files[self.files[page_id].get('redirect', page_id)]
                imageinfo = {
                    'canonicaltitle': f['title'],
                    'width': f['width'],
                    'height': f['height'],
                    'url': 'https://upload.example/%d.jpg' % self.files[page_id].get('redirect', page_id),
                }
                if payload.get('iiurlwidth'):
                    imageinfo['thumburl'] = 'https://upload.example/%dpx-%d.jpg' % (
                        payload['iiurlwidth'], self.files[page_id].get('redirect', page_id))
                pages[page_id]['imageinfo'] = [imageinfo]

        result = {'query': {'pages': list(pages.values())}}
        continuation = {}
        if 'imageinfo' in props and len(page_ids) == 1:
            # The real API continues to the old versions of a single file
            continuation['iistart'] = '2006-03-07T15:51:32Z'
        for prop, key, field, make_item in (
                ('categories', 'clcontinue', 'categories', self._category),
                ('globalusage', 'gucontinue', 'usages', self._usage),
        ):
            if prop not in props:
                continue
            start_page_id, start_index = [int(x) for x in payload[key].split('|')] if key in payload else (0, 0)
            left = self.list_limit
            for page_id in sorted(page_ids):
                if page_id < start_page_id or page_id not in self.files:
                    continue
                items = self.files[page_id][field]
                index = start_index if page_id == start_page_id else 0
                while index < len(items) and left > 0:
                    pages[page_id].setdefault(prop, []).append(make_item(items[index]))
                    index += 1
                    left -= 1
                if index < len(items):
                    continuation[key] = '%d|%d' % (page_id, index)
                    break
        if continuation:
            continuation['continue'] = '||'
            result['continue'] = continuation
        return result

    @staticmethod
    def _category(category):
        title, hidden = category if isinstance(category, tuple) else (category, False)
        # With formatversion=2, the API gives the hidden flag for all the categories
        return {'ns': 14, 'title': title, 'hidden': hidden}

    @staticmethod
    def _usage(title):
        return {'title': title, 'wiki': 'cs.wikipedia.org', 'url': 'https://cs.wikipedia.org/wiki/%s' % title}

    def file_requests(self):
        return [call for call in self.calls if 'imageinfo' in call.get('prop', '')]


def make_response(status_code, headers=None, data=None):
    response = requests.Response()
    response.status_code = status_code
    response.reason = 'fake'
    response.url = 'https://commons.wikimedia.org/w/api.php'
    response.headers.update(headers or {})
    response._content = json.dumps(data or {}).encode('utf-8')
    response.request = Mock(headers={})
    return response


class MediaWikiClientTests(SimpleTestCase):
    def setUp(self):
        self.mw = MediaWiki(user=None, api_url='https://commons.wikimedia.org/w/api.php')

    @patch('socialauth.api.time.sleep')
    @patch('requests.Session.post')
    def test_request_sets_timeout(self, post, sleep):
        post.return_value = make_response(200)
        self.mw.request({'action': 'query'})
        self.assertEqual(post.call_args[1]['timeout'], MediaWiki.TIMEOUT)
        sleep.assert_not_called()

    @patch('socialauth.api.time.sleep')
    @patch('requests.Session.post')
    def test_request_does_not_retry_by_default(self, post, sleep):
        post.return_value = make_response(503)
        with self.assertRaises(requests.exceptions.HTTPError):
            self.mw.request({'action': 'query'})
        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()

    @patch('socialauth.api.time.sleep')
    @patch('requests.Session.post')
    def test_request_retries_with_retry_after(self, post, sleep):
        post.side_effect = [make_response(429, {'Retry-After': '7'}), make_response(200, data={'ok': True})]
        response = self.mw.request({'action': 'query'}, retries=3)
        self.assertEqual(response.json(), {'ok': True})
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(7)

    @patch('socialauth.api.time.sleep')
    @patch('requests.Session.post')
    def test_request_limits_retry_wait(self, post, sleep):
        post.side_effect = [make_response(503, {'Retry-After': '100000'}), make_response(200)]
        self.mw.request({'action': 'query'}, retries=1)
        sleep.assert_called_once_with(MediaWiki.MAX_RETRY_WAIT)

    @patch('socialauth.api.time.sleep')
    @patch('requests.Session.post')
    def test_request_raises_after_last_retry(self, post, sleep):
        post.side_effect = requests.exceptions.ConnectionError('down')
        with self.assertRaises(requests.exceptions.ConnectionError):
            self.mw.request({'action': 'query'}, retries=2)
        self.assertEqual(post.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    @patch('socialauth.api.time.sleep')
    @patch('requests.Session.post')
    def test_request_does_not_retry_client_errors(self, post, sleep):
        post.return_value = make_response(400)
        with self.assertRaises(requests.exceptions.HTTPError):
            self.mw.request({'action': 'query'}, retries=3)
        self.assertEqual(post.call_count, 1)

    def test_get_contents_follows_continuation(self):
        responses = [
            {'continue': {'rvcontinue': '2|x', 'continue': '||'}, 'query': {'pages': [
                {'pageid': 1, 'revisions': [{'slots': {'main': {'content': 'one'}}}]},
                {'pageid': 2},
                {'pageid': 3, 'missing': True},
            ]}},
            {'query': {'pages': [
                {'pageid': 1},
                {'pageid': 2, 'revisions': [{'slots': {'main': {'content': 'two'}}}]},
                {'pageid': 3, 'missing': True},
            ]}},
        ]
        with patch.object(MediaWiki, 'request', side_effect=[Mock(json=Mock(return_value=r)) for r in responses]) as request:
            contents = self.mw.get_contents([1, 2, 3], retries=2)
        self.assertEqual(contents, {1: 'one', 2: 'two'})
        self.assertEqual(request.call_args_list[0][0][0]['pageids'], '1|2|3')
        self.assertEqual(request.call_args_list[1][0][0]['rvcontinue'], '2|x')
        self.assertEqual(request.call_args_list[1][1]['retries'], 2)

    def test_get_contents_raises_api_error(self):
        response = Mock(json=Mock(return_value={'error': {'code': 'toomanyvalues'}}))
        with patch.object(MediaWiki, 'request', return_value=response):
            with self.assertRaises(MediaWikiError):
                self.mw.get_contents([1])


class CommentPostTests(TestCase):
    def test_comment_has_a_submit_date_with_a_time_zone(self):
        """
        USE_TZ is on, thus the submit date of a comment must have a time zone.
        For a naive date, Django gives a RuntimeWarning, and it reads the date
        in TIME_ZONE. On a system in another time zone, the date is then wrong.
        """
        User.objects.create_user(username='commenter', password='pw')
        topic = Topic.objects.create(name='t', grant=Grant.objects.create(full_name='g', short_name='g', slug='g'))
        ticket = Ticket.objects.create(name='T1', topic=topic)
        self.client.login(username='commenter', password='pw')
        data = CommentSecurityForm(ticket).generate_security_data()
        data.update(name='commenter', comment='A comment.')

        with warnings.catch_warnings():
            warnings.simplefilter('error', RuntimeWarning)
            response = self.client.post(reverse('comments-post-comment'), data)

        self.assertEqual(302, response.status_code)
        self.assertTrue(Comment.objects.filter(object_pk=str(ticket.pk), comment='A comment.').exists())


class UnsavedTicketTests(TestCase):
    def test_new_ticket_reads_no_relations(self):
        """
        Ticket.save() and TicketForm read the expenditures, the acks and the
        signatures of a new ticket before its first save. From Django 4.1, a
        related manager of an object that is not saved raises ValueError.
        """
        ticket = Ticket(name='new')
        with self.assertNumQueries(0):
            ticket.update_payment_status(save_afterwards=False)
            self.assertEqual(set(), ticket.ack_set())
        self.assertEqual('n/a', ticket.payment_status)
        self.assertFalse(TicketForm().fields['statutory_declaration'].initial)


class MediaInfoTestCase(TestCase):
    def setUp(self):
        self.owner = User.objects.create(username='ticket_owner')
        self.topic = Topic.objects.create(name='test_topic', ticket_expenses=True,
                                          grant=Grant.objects.create(full_name='g', short_name='g', slug='g'))
        self.ticket = Ticket.objects.create(name='ticket', topic=self.topic, requested_user=self.owner)
        self.commons = FakeCommons()
        patcher = patch.object(MediaWiki, 'request', self.commons.request)
        patcher.start()
        self.addCleanup(patcher.stop)

    def create_media(self, page_id, title=None, ticket=None):
        media = MediaInfo.objects.create(ticket=ticket or self.ticket, page_id=page_id, page_title=title)
        Task.objects.all().delete()
        return media

    def tasks(self, name):
        return Task.objects.filter(task_name='tracker.models.%s' % name)


class MediaInfoTitleTests(MediaInfoTestCase):
    MISSING = {'query': {'pages': {'123': {'pageid': 123, 'missing': ''}}}}

    def test_missing_page_has_a_string_and_a_link(self):
        """
        Commons gives no title for a deleted file. The string of the media
        must still be a string, because the pages and the API show it.
        """
        media = self.create_media(123)
        with patch.object(MediaWiki, 'request', return_value=Mock(json=Mock(return_value=self.MISSING))):
            self.assertEqual('Special:Redirect/page/123', str(media))
        self.assertEqual(settings.MEDIAINFO_MEDIAWIKI_ARTICLE + 'Special:Redirect/page/123', media.mediawiki_link())
        media.refresh_from_db()
        self.assertIsNone(media.page_title)

    def test_show_media_with_a_missing_page(self):
        self.create_media(123)
        with patch.object(MediaWiki, 'request', return_value=Mock(json=Mock(return_value=self.MISSING))):
            response = self.client.get(reverse('show_media', kwargs={'ticket_id': self.ticket.id}))
        self.assertEqual(200, response.status_code)
        self.assertContains(response, '>Special:Redirect/page/123</a>')

    def test_media_without_id_and_title(self):
        media = MediaInfo(ticket=self.ticket)
        with patch.object(MediaWiki, 'request') as request:
            self.assertEqual('', str(media))
        request.assert_not_called()


class MediaInfoRefreshTests(MediaInfoTestCase):
    def test_refresh_sends_batches_of_50(self):
        for page_id in range(1, 121):
            self.commons.add_file(page_id, 'File:%d.jpg' % page_id)
            self.create_media(page_id, 'File:%d.jpg' % page_id)

        Ticket.update_media.task_function(self.ticket.id)

        requests_sent = self.commons.file_requests()
        self.assertEqual(len(requests_sent), 3)
        self.assertTrue(all(len(call['pageids'].split('|')) <= 50 for call in requests_sent))
        media = MediaInfo.objects.get(page_id=77)
        self.assertEqual(media.page_title, 'File:77.jpg')
        self.assertEqual(media.thumb_url, 'https://upload.example/200px-77.jpg')
        self.assertEqual((media.width, media.height), (4000, 3000))

    def test_refresh_stores_all_categories_and_usages(self):
        self.commons.list_limit = 2
        categories = ['Category:A', ('Category:Hidden', True), 'Category:B', 'Category:C', 'Category:D']
        usages = ['U1', 'U2', 'U3', 'U4', 'U5']
        self.commons.add_file(1, 'File:1.jpg', categories=categories, usages=usages)
        self.commons.add_file(2, 'File:2.jpg', categories=['Category:E'], usages=['U6'])
        media = self.create_media(1, 'File:1.jpg')
        self.create_media(2, 'File:2.jpg')

        Ticket.update_media.task_function(self.ticket.id)

        self.assertEqual(sorted(media.mediainfocategory_set.values_list('title', flat=True)),
                         ['Category:A', 'Category:B', 'Category:C', 'Category:D'])
        self.assertEqual(sorted(media.mediainfousage_set.values_list('title', flat=True)), usages)
        self.assertEqual(list(MediaInfo.objects.get(page_id=2).mediainfousage_set.values_list('title', flat=True)),
                         ['U6'])
        self.assertTrue(len(self.commons.calls) > 1)

    def test_refresh_stores_visible_categories(self):
        self.commons.add_file(1, 'File:1.jpg', categories=['Category:Visible', ('Category:Hidden', True)])
        media = self.create_media(1, 'File:1.jpg')

        Ticket.update_media.task_function(self.ticket.id)

        self.assertEqual(list(media.mediainfocategory_set.values_list('title', flat=True)), ['Category:Visible'])

    def test_refresh_uses_page_id_of_redirect_target(self):
        self.commons.add_file(200, 'File:Target.jpg', categories=['Category:A'], usages=['U1'])
        self.commons.add_redirect(100, 'File:Redirect.jpg', 200)
        media = self.create_media(100, 'File:Target.jpg')
        without_title = self.create_media(100, None, ticket=Ticket.objects.create(name='other', topic=self.topic))

        Ticket.update_media.task_function(self.ticket.id)
        Ticket.update_media.task_function(without_title.ticket_id)

        for media in (MediaInfo.objects.get(id=media.id), MediaInfo.objects.get(id=without_title.id)):
            self.assertEqual(media.page_id, 200)
            self.assertEqual(media.page_title, 'File:Target.jpg')
            self.assertEqual(list(media.mediainfocategory_set.values_list('title', flat=True)), ['Category:A'])
            self.assertEqual(list(media.mediainfousage_set.values_list('title', flat=True)), ['U1'])

    def test_refresh_of_one_file_does_not_get_old_versions(self):
        self.commons.add_file(1, 'File:1.jpg', categories=['Category:A'])
        self.create_media(1, 'File:1.jpg')

        Ticket.update_media.task_function(self.ticket.id)

        self.assertEqual(len(self.commons.calls), 1)
        self.assertFalse(any('iistart' in call for call in self.commons.calls))

    def test_refresh_does_not_write_unchanged_data(self):
        self.commons.add_file(1, 'File:1.jpg', categories=['Category:A', 'Category:B'], usages=['U1'])
        media = self.create_media(1, 'File:1.jpg')
        Ticket.update_media.task_function(self.ticket.id)
        category_ids = set(media.mediainfocategory_set.values_list('id', flat=True))
        usage_ids = set(media.mediainfousage_set.values_list('id', flat=True))

        with patch.object(MediaInfo, 'save', autospec=True) as save:
            Ticket.update_media.task_function(self.ticket.id)
        save.assert_not_called()
        self.assertEqual(set(media.mediainfocategory_set.values_list('id', flat=True)), category_ids)
        self.assertEqual(set(media.mediainfousage_set.values_list('id', flat=True)), usage_ids)

    def test_refresh_writes_only_changed_rows(self):
        self.commons.add_file(1, 'File:1.jpg', categories=['Category:A', 'Category:B'], usages=['U1', 'U2'])
        media = self.create_media(1, 'File:1.jpg')
        Ticket.update_media.task_function(self.ticket.id)
        kept_category = media.mediainfocategory_set.get(title='Category:A')
        kept_usage = media.mediainfousage_set.get(title='U1')

        self.commons.files[1]['categories'] = ['Category:A', 'Category:C']
        self.commons.files[1]['usages'] = ['U1', 'U3']
        Ticket.update_media.task_function(self.ticket.id)

        self.assertEqual(sorted(media.mediainfocategory_set.values_list('title', flat=True)), ['Category:A', 'Category:C'])
        self.assertEqual(sorted(media.mediainfousage_set.values_list('title', flat=True)), ['U1', 'U3'])
        self.assertTrue(media.mediainfocategory_set.filter(id=kept_category.id).exists())
        self.assertTrue(media.mediainfousage_set.filter(id=kept_usage.id).exists())

    def test_refresh_stores_new_title_of_renamed_file(self):
        self.commons.add_file(1, 'File:New name.jpg')
        media = self.create_media(1, 'File:Old name.jpg')

        Ticket.update_media.task_function(self.ticket.id)

        media.refresh_from_db()
        self.assertEqual(media.page_title, 'File:New name.jpg')

    def test_refresh_finds_new_page_id_from_title(self):
        self.commons.add_file(200, 'File:Uploaded again.jpg', usages=['U1'])
        media = self.create_media(100, 'File:Uploaded again.jpg')

        Ticket.update_media.task_function(self.ticket.id)

        media.refresh_from_db()
        self.assertEqual(media.page_id, 200)
        self.assertEqual(media.thumb_url, 'https://upload.example/200px-200.jpg')
        self.assertEqual(list(media.mediainfousage_set.values_list('title', flat=True)), ['U1'])

    def test_refresh_finds_page_id_of_media_without_page_id(self):
        self.commons.add_file(5, 'File:No id.jpg')
        media = self.create_media(5, 'File:No id.jpg')
        MediaInfo.objects.filter(id=media.id).update(page_id=None)

        Ticket.update_media.task_function(self.ticket.id)

        media.refresh_from_db()
        self.assertEqual(media.page_id, 5)
        self.assertEqual(media.width, 4000)

    def test_refresh_deletes_media_of_missing_file(self):
        self.commons.add_file(1, 'File:Exists.jpg')
        self.create_media(1, 'File:Exists.jpg')
        self.create_media(2, 'File:Deleted.jpg')

        Ticket.update_media.task_function(self.ticket.id)

        self.assertEqual(list(MediaInfo.objects.values_list('page_title', flat=True)), ['File:Exists.jpg'])

    def test_refresh_keeps_media_without_page_id_and_title(self):
        media = self.create_media(3, 'File:x.jpg')
        MediaInfo.objects.filter(id=media.id).update(page_id=None, page_title=None)

        Ticket.update_media.task_function(self.ticket.id)

        self.assertTrue(MediaInfo.objects.filter(id=media.id).exists())

    def test_refresh_deletes_duplicate_media(self):
        self.commons.add_file(1, 'File:Same file.jpg')
        self.create_media(1, 'File:Same file.jpg')
        duplicate = self.create_media(9, 'File:Same_file.jpg')
        MediaInfo.objects.filter(id=duplicate.id).update(page_id=None)

        Ticket.update_media.task_function(self.ticket.id)

        self.assertEqual(list(MediaInfo.objects.values_list('page_title', flat=True)), ['File:Same file.jpg'])

    def test_failed_batch_does_not_stop_other_batches(self):
        for page_id in range(1, 61):
            self.commons.add_file(page_id, 'File:%d.jpg' % page_id)
            self.create_media(page_id, 'File:Old %d.jpg' % page_id)
        self.commons.fail_page_ids = {10}

        with self.assertRaises(MediaWikiError):
            Ticket.update_media.task_function(self.ticket.id)

        # The first batch failed. Its media do not change, and they are not deleted.
        self.assertEqual(MediaInfo.objects.count(), 60)
        self.assertEqual(MediaInfo.objects.get(page_id=10).page_title, 'File:Old 10.jpg')
        self.assertEqual(MediaInfo.objects.get(page_id=55).page_title, 'File:55.jpg')
        self.ticket.refresh_from_db()
        self.assertIsNone(self.ticket.media_updated)

    def test_update_media_does_not_save_ticket(self):
        self.commons.add_file(1, 'File:1.jpg')
        self.create_media(1, 'File:1.jpg')
        updated = Ticket.objects.get(id=self.ticket.id).updated
        refresh = MediaInfoSync.refresh

        def refresh_with_concurrent_edit(sync, medias):
            Ticket.objects.filter(id=self.ticket.id).update(name='edited during refresh')
            return refresh(sync, medias)

        with patch.object(MediaInfoSync, 'refresh', autospec=True, side_effect=refresh_with_concurrent_edit):
            Ticket.update_media.task_function(self.ticket.id)

        ticket = Ticket.objects.get(id=self.ticket.id)
        self.assertIsNotNone(ticket.media_updated)
        self.assertEqual(ticket.updated, updated)
        self.assertEqual(ticket.name, 'edited during refresh')

    def test_update_media_flushes_media_count(self):
        self.commons.add_file(1, 'File:1.jpg')
        self.create_media(1, 'File:1.jpg')
        self.create_media(2, 'File:Deleted.jpg')
        self.assertEqual(Ticket.objects.get(id=self.ticket.id).media_count(), 2)

        Ticket.update_media.task_function(self.ticket.id)

        self.assertEqual(Ticket.objects.get(id=self.ticket.id).media_count(), 1)

    def test_update_media_schedules_template_update(self):
        self.commons.add_file(1, 'File:1.jpg')
        self.create_media(1, 'File:1.jpg')

        with override_settings(TRACKER_MAINTENANCE_USER_ID=self.owner.id):
            Ticket.update_media.task_function(self.ticket.id)

        task = self.tasks('_update_mediainfo').get()
        self.assertEqual(json.loads(task.task_params), [[self.ticket.id, self.owner.id], {}])

    def test_queued_store_mediawiki_data_task_still_works(self):
        self.commons.add_file(1, 'File:Example.svg')
        media = self.create_media(1)

        MediaInfo.store_mediawiki_data.task_function(media.id)

        media.refresh_from_db()
        self.assertEqual(media.page_title, 'File:Example.svg')


class MediaInfoSchedulingTests(MediaInfoTestCase):
    def test_update_media_is_in_queue_once(self):
        Ticket.update_media(self.ticket.id)
        Ticket.update_media(self.ticket.id)
        Ticket.update_media(self.ticket.id + 1)

        self.assertEqual(self.tasks('update_media').filter(task_params='[[%d], {}]' % self.ticket.id).count(), 1)
        self.assertEqual(self.tasks('update_media').count(), 2)

    def test_new_media_schedule_one_refresh(self):
        for page_id in range(1, 4):
            MediaInfo.objects.create(ticket=self.ticket, page_id=page_id, page_title='File:%d.jpg' % page_id)

        self.assertEqual(self.tasks('update_media').count(), 1)
        self.assertEqual(self.tasks('store_mediawiki_data').count(), 0)

    def test_media_saved_during_refresh_schedules_new_refresh(self):
        Ticket.update_media(self.ticket.id)
        Task.objects.update(locked_by='1234', locked_at=timezone.now())

        MediaInfo.objects.create(ticket=self.ticket, page_id=1, page_title='File:1.jpg')

        self.assertEqual(self.tasks('update_media').count(), 2)

    @override_settings(TRACKER_MAINTENANCE_USER_ID=1)
    def test_ticket_save_does_not_update_templates(self):
        self.create_media(1, 'File:1.jpg')
        ticket = Ticket.objects.get(id=self.ticket.id)
        ticket.description = 'changed'
        ticket.save()
        ticket.update_payment_status()

        self.assertEqual(self.tasks('_update_mediainfo').count(), 0)

    def test_subtopic_change_updates_templates(self):
        self.create_media(1, 'File:1.jpg')
        subtopic = Subtopic.objects.create(name='subtopic', topic=self.topic)
        ticket = Ticket.objects.get(id=self.ticket.id)
        ticket.subtopic = subtopic

        with override_settings(TRACKER_MAINTENANCE_USER_ID=self.owner.id):
            ticket.save()

        task = self.tasks('_update_mediainfo').get()
        self.assertEqual(json.loads(task.task_params), [[self.ticket.id, self.owner.id], {}])

    def test_new_ticket_does_not_update_templates(self):
        subtopic = Subtopic.objects.create(name='subtopic', topic=self.topic)
        with override_settings(TRACKER_MAINTENANCE_USER_ID=self.owner.id):
            Ticket.objects.create(name='new', topic=self.topic, subtopic=subtopic)

        self.assertEqual(self.tasks('_update_mediainfo').count(), 0)


class MediaInfoTemplateTests(MediaInfoTestCase):
    def template(self, media):
        return '{{%s|podtéma=%s|rok=%d|tiket=%d}}' % (
            settings.MEDIAINFO_MEDIAWIKI_TEMPLATE, media.ticket.subtopic or '', media.created.year, media.ticket.id)

    def test_add_to_mediawiki(self):
        self.commons.contents[937952] = '{{Information|description=Example}}\n[[Category:Example]]'
        media = self.create_media(937952)

        MediaInfo.add_to_mediawiki.task_function(media.id, self.owner.id)

        page_id, text, minor = self.commons.edits[0]
        self.assertEqual(page_id, 937952)
        self.assertEqual(text, '{{Information|description=Example}}\n%s\n[[Category:Example]]' % self.template(media))
        self.assertFalse(minor)

    def test_remove_from_mediawiki(self):
        media = self.create_media(937952)
        self.commons.contents[937952] = '{{Information}}\n%s\n[[Category:Example]]' % self.template(media)

        MediaInfo.remove_from_mediawiki.task_function(media.page_id, self.owner.id)

        self.assertEqual(self.commons.edits, [(937952, '{{Information}}\n[[Category:Example]]', True)])

    def test_failed_edit_raises_error(self):
        self.commons.contents[1] = '{{Information}}'
        self.commons.contents[2] = '{{Information}}'
        media = self.create_media(1, 'File:1.jpg')
        self.create_media(2, 'File:2.jpg')
        self.commons.edit_responses = [
            {'error': {'code': 'maxlag', 'info': 'Waiting for a database server'}},
            {'edit': {'result': 'Failure', 'code': 'abusefilter-disallowed'}},
            {'error': {'code': 'protectedpage', 'info': 'This page has been protected'}},
        ]

        with self.assertRaises(MediaWikiError):
            Ticket._update_mediainfo.task_function(self.ticket.id, self.owner.id)
        with self.assertRaises(MediaWikiError):
            MediaInfo.add_to_mediawiki.task_function(media.id, self.owner.id)

        self.assertEqual(self.commons.edits, [])

    def test_add_templates_reads_pages_in_batches(self):
        for page_id in range(1, 61):
            self.commons.contents[page_id] = '{{Information}}'
            self.create_media(page_id, 'File:%d.jpg' % page_id)

        Ticket._update_mediainfo.task_function(self.ticket.id, self.owner.id)

        reads = [call for call in self.commons.calls if call.get('prop') == 'revisions']
        self.assertEqual(len(reads), 2)
        self.assertTrue(all(len(call['pageids'].split('|')) <= 50 for call in reads))
        self.assertEqual(len(self.commons.edits), 60)

    def test_add_templates_edits_only_pages_that_change(self):
        subtopic = Subtopic.objects.create(name='new subtopic', topic=self.topic)
        Ticket.objects.filter(id=self.ticket.id).update(subtopic=subtopic)
        correct = self.create_media(1, 'File:1.jpg')
        outdated = self.create_media(2, 'File:2.jpg')
        without_information = self.create_media(3, 'File:3.jpg')
        self.create_media(4, 'File:Missing.jpg')
        self.commons.contents[1] = '{{Information}}\n' + self.template(MediaInfo.objects.get(id=correct.id))
        self.commons.contents[2] = '{{Information}}\n{{%s|podtéma=old|rok=2020|tiket=%d}}\n[[Category:A]]' % (
            settings.MEDIAINFO_MEDIAWIKI_TEMPLATE, self.ticket.id)
        self.commons.contents[3] = 'No information template'

        Ticket._update_mediainfo.task_function(self.ticket.id, self.owner.id)

        outdated = MediaInfo.objects.get(id=outdated.id)
        without_information = MediaInfo.objects.get(id=without_information.id)
        self.assertEqual(self.commons.edits, [
            (2, '{{Information}}\n' + self.template(outdated) + '\n[[Category:A]]', False),
            (3, 'No information template\n' + self.template(without_information), True),
        ])

    def test_failed_read_does_not_stop_other_batches(self):
        for page_id in range(1, 61):
            self.commons.contents[page_id] = '{{Information}}'
            self.create_media(page_id, 'File:%d.jpg' % page_id)
        self.commons.fail_page_ids = {1}

        with self.assertRaises(MediaWikiError):
            Ticket._update_mediainfo.task_function(self.ticket.id, self.owner.id)

        self.assertEqual(sorted(page_id for page_id, text, minor in self.commons.edits), list(range(51, 61)))

    def test_template_update_is_in_queue_once(self):
        Ticket._update_mediainfo(self.ticket.id, self.owner.id)
        Ticket._update_mediainfo(self.ticket.id, self.owner.id)

        self.assertEqual(self.tasks('_update_mediainfo').count(), 1)

    @override_settings(MEDIAINFO_MEDIAWIKI_TEMPLATE=None)
    def test_disabled_templates_do_not_change_pages(self):
        self.commons.contents[1] = '{{Information}}'
        media = self.create_media(1, 'File:1.jpg')

        Ticket._update_mediainfo.task_function(self.ticket.id, self.owner.id)
        MediaInfo.add_to_mediawiki.task_function(media.id, self.owner.id)
        MediaInfo.remove_from_mediawiki.task_function(media.page_id, self.owner.id)

        self.assertEqual(self.commons.calls, [])


class MediaInfoSyncTemplateTextTests(SimpleTestCase):
    template = '{{%s|podtéma=|rok=2026|tiket=1}}' % settings.MEDIAINFO_MEDIAWIKI_TEMPLATE

    def test_add_template_after_information_template(self):
        text = '{{Information|description={{cs|Popis}}}}\n[[Category:A]]'
        self.assertEqual(MediaInfoSync.add_template(text, self.template), (
            '{{Information|description={{cs|Popis}}}}\n%s\n[[Category:A]]' % self.template, False))

    def test_add_template_at_end_without_information_template(self):
        self.assertEqual(MediaInfoSync.add_template('Text', self.template), ('Text\n' + self.template, True))

    def test_add_template_replaces_old_template(self):
        text = '{{Information}}\n{{%s|podtéma=old|rok=2020|tiket=1}}\n[[Category:A]]' % settings.MEDIAINFO_MEDIAWIKI_TEMPLATE
        self.assertEqual(MediaInfoSync.add_template(text, self.template), (
            '{{Information}}\n%s\n[[Category:A]]' % self.template, False))

    def test_add_template_does_not_change_text_with_template(self):
        self.assertEqual(MediaInfoSync.add_template('{{Information}}\n' + self.template, self.template), (None, None))


class MediaImportTests(MediaInfoTestCase):
    def test_import_saves_each_ticket_once(self):
        User.objects.create_superuser(username='importer', password='pw', email='importer@example.com')
        other_ticket = Ticket.objects.create(name='other', topic=self.topic)
        for page_id in range(1, 4):
            self.commons.add_file(page_id, 'File:%d.jpg' % page_id)
        csvfile = io.BytesIO(b'ticket_id;name\n%d;File:1.jpg\n%d;File:2.jpg\n%d;File:3.jpg\n' % (
            self.ticket.id, self.ticket.id, other_ticket.id))
        csvfile.name = 'media.csv'
        client = Client()
        client.login(username='importer', password='pw')

        with patch.object(Ticket, 'save', autospec=True, side_effect=Ticket.save) as save:
            response = client.post(reverse('importcsv'), {'type': 'media', 'csvfile': csvfile})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(sorted(call[0][0].id for call in save.call_args_list), sorted([self.ticket.id, other_ticket.id]))
        self.assertEqual(sorted(self.ticket.mediainfo_set.values_list('page_title', flat=True)), ['File:1.jpg', 'File:2.jpg'])
        self.assertEqual(self.tasks('_update_mediainfo').count(), 0)

    def test_import_of_media_that_the_ticket_has(self):
        User.objects.create_superuser(username='importer', password='pw', email='importer@example.com')
        for page_id in range(1, 3):
            self.commons.add_file(page_id, 'File:%d.jpg' % page_id)
        self.create_media(1, 'File:1.jpg')
        csvfile = io.BytesIO(b'ticket_id;name\n%d;File:1.jpg\n%d;File:2.jpg\n%d;File:2.jpg\n' % (
            self.ticket.id, self.ticket.id, self.ticket.id))
        csvfile.name = 'media.csv'
        client = Client()
        client.login(username='importer', password='pw')

        response = client.post(reverse('importcsv'), {'type': 'media', 'csvfile': csvfile})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(sorted(self.ticket.mediainfo_set.values_list('page_title', flat=True)), ['File:1.jpg', 'File:2.jpg'])


class MediaInfoApiTests(MediaInfoTestCase):
    def test_list_filters_by_ticket(self):
        other_ticket = Ticket.objects.create(name='other', topic=self.topic)
        self.create_media(1, 'File:1.jpg')
        self.create_media(2, 'File:2.jpg', ticket=other_ticket)

        response = Client().get('/api/tracker/mediainfo/', {'ticket': self.ticket.id})

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['page_title'] for item in response.json()], ['File:1.jpg'])


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                                       'LOCATION': 'oauth-middleware-tests'}})
class InvalidOauthMiddlewareTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username='oauth_user', password='pw')
        self.social = UserSocialAuth.objects.create(user=self.user, provider='mediawiki', uid='1', extra_data={
            'access_token': {'oauth_token': 'token-1', 'oauth_token_secret': 'secret'}
        })
        self.client.login(username='oauth_user', password='pw')

    def userinfo_response(self, data):
        return Mock(json=Mock(return_value=data))

    def test_valid_tokens_are_checked_once(self):
        with patch.object(MediaWiki, 'request', return_value=self.userinfo_response({'query': {'userinfo': {}}})) as request:
            self.client.get(reverse('ticket_list'))
            self.client.get(reverse('ticket_list'))
        self.assertEqual(request.call_count, 1)

    def test_new_tokens_are_checked_again(self):
        with patch.object(MediaWiki, 'request', return_value=self.userinfo_response({'query': {'userinfo': {}}})) as request:
            self.client.get(reverse('ticket_list'))
            self.social.extra_data = {'access_token': {'oauth_token': 'token-2', 'oauth_token_secret': 'secret'}}
            self.social.save()
            self.client.get(reverse('ticket_list'))
        self.assertEqual(request.call_count, 2)

    def test_invalid_tokens_redirect_every_time(self):
        invalid = self.userinfo_response({'error': {'code': 'mwoauth-invalid-authorization'}})
        with patch.object(MediaWiki, 'request', return_value=invalid) as request:
            first = self.client.get(reverse('ticket_list'))
            second = self.client.get(reverse('ticket_list'))
        expected = reverse('invalid_oauth_tokens', kwargs={'provider': 'mediawiki'})
        self.assertTrue(first['Location'].startswith(expected))
        self.assertTrue(second['Location'].startswith(expected))
        self.assertEqual(request.call_count, 2)


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                                       'LOCATION': 'cached-model-tests'}})
class CachedModelTests(TestCase):
    def setUp(self):
        cache.clear()
        grant = Grant.objects.create(full_name='g', short_name='g', slug='g')
        topic = Topic.objects.create(name='t', grant=grant)
        self.ticket = Ticket.objects.create(name='ticket', topic=topic)

    def lose_version_key(self):
        """ The version key can expire, or the cache can evict it. """
        cache.delete(self.ticket._get_version_key())

    def test_flush_does_not_reuse_a_version(self):
        versions = {self.ticket._cache_version()}
        for _ in range(3):
            self.lose_version_key()
            self.ticket.flush_cache()
            version = self.ticket._cache_version()
            self.assertNotIn(version, versions)
            versions.add(version)

    def test_missing_version_key_gets_a_new_stored_version(self):
        old_version = self.ticket._cache_version()
        self.lose_version_key()
        new_version = self.ticket._cache_version()
        self.assertNotEqual(old_version, new_version)
        # All later reads must use the same version, else the cache never hits.
        self.assertEqual(new_version, self.ticket._cache_version())

    def test_added_ack_is_not_offered_after_lost_version_key(self):
        """
        The ticket page must not offer an ack that the user added, also when
        the version key is lost before the add.
        """
        for ack_type in ('user_precontent', 'user_content'):
            self.assertIn(ack_type, self.ticket.possible_user_ack_types())
            self.lose_version_key()
            TicketAck.objects.create(ticket=self.ticket, ack_type=ack_type)
            self.assertNotIn(ack_type, self.ticket.possible_user_ack_types())


class BankAccountDeleteTests(TestCase):
    def setUp(self):
        self.password = 'bar'
        self.user = User.objects.create_user(username='owner', password=self.password)
        self.account = BankAccount.objects.create(user=self.user.trackerprofile, name='Main', number='2000145399', bank='0800')
        self.payment_info = PaymentInfo.objects.create(saved_account=self.account)
        self.url = reverse('bank_account_delete', kwargs={'pk': self.account.id})
        self.client.login(username=self.user.username, password=self.password)

    def test_delete_marks_the_account_as_deleted(self):
        """
        Payment details link to a saved account. Thus a delete must keep the
        row and only mark it as deleted.
        """
        self.assertEqual(200, self.client.get(self.url).status_code)

        response = self.client.post(self.url)
        self.assertRedirects(response, reverse('bank_account_list'))

        self.account.refresh_from_db()
        self.assertIsNotNone(self.account.deleted_at)
        self.payment_info.refresh_from_db()
        self.assertEqual(self.account, self.payment_info.saved_account)

    def test_delete_method_is_refused(self):
        """
        DeletionMixin.delete() removes the row. Thus the view must refuse the
        DELETE method.
        """
        self.assertEqual(405, self.client.delete(self.url).status_code)
        self.account.refresh_from_db()
        self.assertIsNone(self.account.deleted_at)


class AutomationPaymentTests(TestCase):
    def setUp(self):
        self.grant = Grant.objects.create(full_name='Auto Grant', short_name='AG', slug='ag')
        self.topic = Topic.objects.create(name='Auto Topic', grant=self.grant)
        self.password = 'bar'
        self.user = User.objects.create_user(username='test', password=self.password)

        self.profile = self.user.trackerprofile

        self.saved_acc = BankAccount.objects.create(
            user=self.profile,
            name='My account',
            number='2000145399',
            bank='0800'
        )

    def test_template_validation(self):
        # A) no bank account -> ValidationError
        t_empty = Template(template_name="blank template", amount=100)
        with self.assertRaises(ValidationError):
            t_empty.clean()

        # B) both saved account link and manual account -> ValidationError
        t_both = Template(
            template_name="wrong template",
            amount=100,
            saved_account=self.saved_acc,
            account_number="19-2000145399/0800"
        )
        with self.assertRaises(ValidationError):
            t_both.clean()

        # C) just saved account -> ok
        t_saved = Template(
            template_name="saved account template",
            amount=100,
            saved_account=self.saved_acc
        )
        try:
            t_saved.clean()
        except ValidationError:
            self.fail("Template.clean() throw an error")

        # D) just manual account -> ok
        t_manual = Template(
            template_name="manual account template",
            amount=100,
            account_number="19-2000145399/0800"
        )
        try:
            t_manual.clean()
        except ValidationError:
            self.fail("Template.clean() throw an error")

        # E) wrong manual account -> error
        t_wrong_manual = Template(
            template_name="wrong manual account template",
            amount=100,
            account_number="0123456789/0800"
        )
        with self.assertRaises(ValidationError):
            t_wrong_manual.full_clean()

    def test_bank_account_validator(self):
        # valid account
        try:
            validate_full_bank_account("19-2000145399/0800")
            validate_full_bank_account("2101865133/2010")
        except ValidationError:
            self.fail("Validátor nečekaně vyhodil platné číslo bankovního účtu.")

        # invalid formats -> ValidationError
        with self.assertRaises(ValidationError):
            validate_full_bank_account("abcd")

        with self.assertRaises(ValidationError):
            validate_full_bank_account("2101865133")  # missing bank code

        with self.assertRaises(ValidationError):
            validate_full_bank_account("2101865133/123")  # wrong bank code

        with self.assertRaises(ValidationError):
            validate_full_bank_account("2101865133/ABCD")  # wrong bank code

    def test_payment_info_target_account(self):
        # A) saved account
        info_saved = PaymentInfo.objects.create(saved_account=self.saved_acc)
        self.assertEqual(info_saved.get_target_account(), self.saved_acc.full_number)

        # B) manual account
        info_manual = PaymentInfo.objects.create(account_number="111222333/0100")
        self.assertEqual(info_manual.get_target_account(), "111222333/0100")

    def test_expenditure_computed_state(self):
        from tracker.models import Ticket
        ticket = Ticket.objects.create(name='Test ticket', topic=self.topic, requested_user=self.user)

        # cash expenditure
        exp = Expediture.objects.create(
            ticket=ticket,
            description='Test výdaj',
            amount=500,
            payment_type=PaymentType.CASH
        )

        self.assertEqual(exp.get_computed_state(), ExpenditureState.WAITING)

        # bank transfer without account
        exp.payment_type = PaymentType.BANK_TRANSFER
        exp.save()
        self.assertEqual(exp.get_computed_state(), ExpenditureState.MISSING)

        # with account
        exp.payment_info = PaymentInfo.objects.create(saved_account=self.saved_acc)

        # grant fix
        self.grant.source_bank_account = "19-123457/0710"
        self.grant.save()
        exp.save()

        self.assertEqual(exp.get_computed_state(), ExpenditureState.READY)

        # with import error
        exp.import_info = ImportInfo.objects.create(error=True)
        exp.save()

        self.assertEqual(exp.get_computed_state(), ExpenditureState.ERROR)

        # imported
        exp.import_info.error = False
        exp.import_info.imported_at = timezone.now()
        exp.import_info.due_date = timezone.now().date()
        exp.import_info.save()
        exp.save()

        self.assertEqual(exp.get_computed_state(), ExpenditureState.IMPORTED)

        # paid
        exp.mark_paid()

        self.assertEqual(exp.get_computed_state(), ExpenditureState.PAID)


class CofinancingServiceTests(TestCase):
    def setUp(self):
        self.grant = Grant.objects.create(full_name='g', short_name='g', slug='g')
        self.topic = Topic.objects.create(name='topic', grant=self.grant)
        self.ticket1 = Ticket.objects.create(name='T1', topic=self.topic)
        self.ticket2 = Ticket.objects.create(name='T2', topic=self.topic)
        self.expenditure = Expediture.objects.create(ticket=self.ticket1, description='Nakup techniky', amount=1000)

    def test_process_cofinancing_link_ticket(self):
        PaymentService.process_cofinancing_link(self.expenditure, self.ticket2, None, 500)
        self.expenditure.refresh_from_db()

        self.assertEqual(self.expenditure.amount, -500)

        linked = self.expenditure.linked_expenditure
        self.assertIsNotNone(linked)
        self.assertEqual(linked.ticket, self.ticket2)
        self.assertEqual(linked.amount, 500)
        self.assertEqual(linked.payment_type, PaymentType.INTERNAL_TRANSFER)

    def test_process_cofinancing_link_switch_to_account(self):
        PaymentService.process_cofinancing_link(self.expenditure, self.ticket2, None, 500)
        self.expenditure.refresh_from_db()
        transfer_id = self.expenditure.linked_expenditure_id
        self.assertIsNotNone(transfer_id)

        # switching the source from a ticket to a bare account must drop the transfer
        # without taking the income row with it.
        PaymentService.process_cofinancing_link(self.expenditure, None, '2000145399/2010', 500)

        self.expenditure.refresh_from_db()
        self.assertIsNone(self.expenditure.linked_expenditure)
        self.assertFalse(Expediture.objects.filter(id=transfer_id).exists())
        self.assertEqual('2000145399/2010', self.expenditure.source_account)

    def test_process_cofinancing_link_switch_to_ticket_clears_source_account(self):
        PaymentService.process_cofinancing_link(self.expenditure, None, '2000145399/2010', 500)
        self.expenditure.refresh_from_db()
        self.assertEqual('2000145399/2010', self.expenditure.source_account)

        PaymentService.process_cofinancing_link(self.expenditure, self.ticket2, None, 500)

        self.expenditure.refresh_from_db()
        self.assertEqual('', self.expenditure.source_account)
        self.assertIsNotNone(self.expenditure.linked_expenditure)

    def test_mark_paid_syncs_cofinancing_pair(self):
        PaymentService.process_cofinancing_link(self.expenditure, self.ticket2, None, 500)
        self.expenditure.refresh_from_db()

        transfer = self.expenditure.linked_expenditure
        transfer.mark_paid()

        transfer.refresh_from_db()
        self.expenditure.refresh_from_db()
        self.assertTrue(transfer.paid)
        self.assertTrue(self.expenditure.paid)

        transfer.mark_paid(False)
        transfer.refresh_from_db()
        self.expenditure.refresh_from_db()
        self.assertFalse(transfer.paid)
        self.assertFalse(self.expenditure.paid)


class CofinancingAdminFormTests(TestCase):
    def setUp(self):
        self.open_grant = Grant.objects.create(full_name='open', short_name='open', slug='open')
        # Two open topics make sure that the grant shows only one time.
        Topic.objects.create(name='open 1', grant=self.open_grant, open_for_tickets=True)
        Topic.objects.create(name='open 2', grant=self.open_grant, open_for_tickets=True)
        self.target_topic = Topic.objects.create(name='closed in open grant', grant=self.open_grant, open_for_tickets=False)

        self.closed_grant = Grant.objects.create(full_name='closed', short_name='closed', slug='closed')
        self.closed_topic = Topic.objects.create(name='closed', grant=self.closed_grant, open_for_tickets=False)

        self.empty_grant = Grant.objects.create(full_name='empty', short_name='empty', slug='empty')

    def grant_choices(self, form):
        return list(form.fields['cofinance_filter_grant'].queryset)

    def test_grant_filter_shows_only_active_grants(self):
        form = CofinancingAdminForm()
        self.assertEqual([self.open_grant], self.grant_choices(form))

    def test_grant_filter_keeps_closed_grant_of_existing_source(self):
        target = Ticket.objects.create(name='target', topic=self.target_topic)
        source = Ticket.objects.create(name='source', topic=self.closed_topic)
        income = Expediture.objects.create(ticket=target, description='income', amount=0, payment_type=PaymentType.INCOME)
        PaymentService.process_cofinancing_link(income, source, None, 500)
        income.refresh_from_db()

        form = CofinancingAdminForm(instance=income)
        self.assertEqual([self.closed_grant, self.open_grant], self.grant_choices(form))
        self.assertEqual(self.closed_grant.id, form.fields['cofinance_filter_grant'].initial)

    def test_paid_cofinancing_from_closed_grant_is_valid(self):
        """
        A paid co-financing has disabled fields. Django then validates the
        initial values. The grant of the source ticket must thus stay a valid
        choice, also when the grant is closed.
        """
        target = Ticket.objects.create(name='target', topic=self.target_topic)
        source = Ticket.objects.create(name='source', topic=self.closed_topic)
        income = Expediture.objects.create(ticket=target, description='income', amount=0, payment_type=PaymentType.INCOME)
        PaymentService.process_cofinancing_link(income, source, None, 500)
        income.refresh_from_db()
        income.mark_paid()
        income.refresh_from_db()

        form = CofinancingAdminForm(data={}, instance=income)
        self.assertTrue(form.fields['cofinance_filter_grant'].disabled)
        self.assertTrue(form.is_valid(), form.errors)

    def ticket_choices(self, form):
        return set(form.fields['cofinance_source_ticket'].queryset)

    def ticket_grant_mapping(self, form):
        return json.loads(form.fields['cofinance_source_ticket'].widget.attrs['data-ticket-grants'])

    def test_source_ticket_does_not_show_completed_tickets(self):
        active = Ticket.objects.create(name='active', topic=self.target_topic)
        archived = Ticket.objects.create(name='archived', topic=self.target_topic)
        archived.add_acks('archive')
        closed = Ticket.objects.create(name='closed', topic=self.target_topic)
        closed.add_acks('close')

        form = CofinancingAdminForm()
        self.assertEqual({active}, self.ticket_choices(form))
        self.assertEqual({str(active.id)}, set(self.ticket_grant_mapping(form)))

    def test_source_ticket_keeps_completed_source_of_existing_cofinancing(self):
        target = Ticket.objects.create(name='target', topic=self.target_topic)
        source = Ticket.objects.create(name='source', topic=self.target_topic)
        other_closed = Ticket.objects.create(name='other closed', topic=self.target_topic)
        income = Expediture.objects.create(ticket=target, description='income', amount=0, payment_type=PaymentType.INCOME)
        PaymentService.process_cofinancing_link(income, source, None, 500)
        income.refresh_from_db()
        source.add_acks('close')
        other_closed.add_acks('close')

        form = CofinancingAdminForm(instance=income)
        self.assertIn(source, self.ticket_choices(form))
        self.assertNotIn(other_closed, self.ticket_choices(form))
        self.assertEqual(source.id, form.fields['cofinance_source_ticket'].initial)

    def test_paid_cofinancing_from_completed_ticket_is_valid(self):
        """
        A paid co-financing has disabled fields. Django then validates the
        initial values. The source ticket must thus stay a valid choice, also
        when the ticket is completed.
        """
        target = Ticket.objects.create(name='target', topic=self.target_topic)
        source = Ticket.objects.create(name='source', topic=self.target_topic)
        income = Expediture.objects.create(ticket=target, description='income', amount=0, payment_type=PaymentType.INCOME)
        PaymentService.process_cofinancing_link(income, source, None, 500)
        income.refresh_from_db()
        income.mark_paid()
        income.refresh_from_db()
        source.add_acks('archive')

        form = CofinancingAdminForm(data={}, instance=income)
        self.assertTrue(form.fields['cofinance_source_ticket'].disabled)
        self.assertTrue(form.is_valid(), form.errors)

    def test_source_account_initial_comes_from_the_field(self):
        target = Ticket.objects.create(name='target', topic=self.target_topic)
        income = Expediture.objects.create(ticket=target, description='income', amount=0, payment_type=PaymentType.INCOME)
        PaymentService.process_cofinancing_link(income, None, '2000145399/2010', 500)
        # The form must not read the account from the description.
        Expediture.objects.filter(id=income.id).update(description='Co-financing income from account 1111111111/2010')
        income.refresh_from_db()

        form = CofinancingAdminForm(instance=income)
        self.assertEqual('2000145399/2010', form.fields['cofinance_source_account'].initial)
        self.assertIsNone(form.fields['cofinance_source_ticket'].initial)


class CofinancingSourceAccountTests(TestCase):
    """get_source_account() tells the account that a Fio order pays from."""

    def setUp(self):
        self.target_grant = Grant.objects.create(full_name='target', short_name='target', slug='target', source_bank_account='2000145399/2010')
        self.source_grant = Grant.objects.create(full_name='source', short_name='source', slug='source', source_bank_account='2000145400/2010')
        self.target = Ticket.objects.create(name='target', topic=Topic.objects.create(name='target', grant=self.target_grant))
        self.source = Ticket.objects.create(name='source', topic=Topic.objects.create(name='source', grant=self.source_grant))
        self.income = Expediture.objects.create(ticket=self.target, description='income', amount=0, payment_type=PaymentType.INCOME)

    def test_income_from_account_uses_the_recorded_account(self):
        PaymentService.process_cofinancing_link(self.income, None, '2000145401/2010', 500)
        self.income.refresh_from_db()

        self.assertEqual('2000145401/2010', self.income.get_source_account())

    def test_income_from_ticket_uses_the_grant_account_of_the_source_ticket(self):
        PaymentService.process_cofinancing_link(self.income, self.source, None, 500)
        self.income.refresh_from_db()

        self.assertEqual('2000145400/2010', self.income.get_source_account())

    def test_income_without_source_does_not_use_its_own_grant_account(self):
        # The grant account of the target ticket receives the money. An order
        # from that account pays the account itself.
        self.assertEqual('', self.income.get_source_account())

    def test_bank_transfer_uses_the_grant_account_of_its_ticket(self):
        exp = Expediture.objects.create(ticket=self.target, description='invoice', amount=100)

        self.assertEqual('2000145399/2010', exp.get_source_account())


@override_settings(FIO_API_TOKENS={'2000145401/2010': 'source_token'})
class CofinancingFromAccountImportTests(TestCase):
    """A co-financing from an account has no transfer, thus its income row goes to the bank."""

    OK_RESPONSE = (
        '<?xml version="1.0" encoding="UTF-8"?><response><result><status>ok</status>'
        '<errorCode>0</errorCode><idInstruction>777</idInstruction></result></response>'
    )

    def setUp(self):
        self.grant = Grant.objects.create(full_name='g', short_name='g', slug='g', source_bank_account='2000145399/2010')
        self.topic = Topic.objects.create(name='topic', grant=self.grant)
        self.ticket = Ticket.objects.create(name='target', topic=self.topic)
        self.income = self._income()
        PaymentService.process_cofinancing_link(self.income, None, '2000145401/2010', Decimal('500.00'))
        self.income.refresh_from_db()

    def _income(self):
        return Expediture.objects.create(ticket=self.ticket, description='income', amount=0, payment_type=PaymentType.INCOME)

    def _reload_income(self):
        return Expediture.objects.get(id=self.income.id)

    def test_income_from_account_is_ready(self):
        self.assertEqual(ExpenditureState.READY, self.income.get_computed_state())

    def test_income_from_ticket_waits_for_its_transfer(self):
        source = Ticket.objects.create(name='source', topic=self.topic)
        income = self._income()
        PaymentService.process_cofinancing_link(income, source, None, 500)
        income.refresh_from_db()

        self.assertEqual(ExpenditureState.WAITING, income.get_computed_state())
        self.assertEqual(ExpenditureState.READY, income.linked_expenditure.get_computed_state())

    def test_income_without_source_account_is_missing(self):
        Expediture.objects.filter(id=self.income.id).update(source_account='')
        income = self._reload_income()

        self.assertEqual(ExpenditureState.MISSING, income.get_computed_state())
        self.assertEqual('Source account is not specified.', str(income.get_import_block_reason()))

    def test_income_without_grant_account_is_missing(self):
        Grant.objects.filter(id=self.grant.id).update(source_bank_account='')
        income = self._reload_income()

        self.assertEqual(ExpenditureState.MISSING, income.get_computed_state())
        self.assertEqual('Grant bank account is not specified.', str(income.get_import_block_reason()))

    @patch('tracker.fio.requests.post')
    def test_import_sends_a_positive_order_from_the_source_account(self, mock_post):
        mock_post.return_value = Mock(status_code=200, text=self.OK_RESPONSE)

        report = FioPaymentManager().process_expenditures([self.income], datetime.date.today().isoformat())

        self.assertEqual(1, report['success_count'], report)
        self.assertEqual('source_token', mock_post.call_args.kwargs['data']['token'])

        root = ET.fromstring(mock_post.call_args.kwargs['files']['file'][1])
        order = root.find('Orders/DomesticTransaction')
        self.assertEqual('2000145401', order.findtext('accountFrom'))
        self.assertEqual('2000145399', order.findtext('accountTo'))
        self.assertEqual('2010', order.findtext('bankCode'))
        self.assertEqual('500.00', order.findtext('amount'))
        self.assertEqual(f'Kofinancování ticketu #{self.ticket.id}_ko', order.findtext('messageForRecipient'))

        income = self._reload_income()
        self.assertEqual(ExpenditureState.IMPORTED, income.get_computed_state())
        self.assertEqual('777', income.import_info.order_number)

    @patch('tracker.fio.requests.get')
    @patch('tracker.fio.requests.post')
    def test_sync_marks_the_imported_income_as_paid(self, mock_post, mock_get):
        mock_post.return_value = Mock(status_code=200, text=self.OK_RESPONSE)
        FioPaymentManager().process_expenditures([self.income], datetime.date.today().isoformat())

        # The statement of the source account shows the order as an outgoing payment.
        mock_get.return_value = FioPaymentManagerTests._fio_response(
            FioPaymentManagerTests._fio_transaction(
                -500.0, f'Kofinancování ticketu #{self.ticket.id}_ko', order_number='777',
                account='2000145399', bank='2010', transaction_id='88001',
            )
        )

        report = FioPaymentManager().sync_transactions()

        self.assertEqual(1, report['marked_paid'], report)
        self.assertTrue(self._reload_income().paid)

    def _sync(self, mock_get, message, account='2000145399', transaction_id='88002'):
        """Sync one outgoing payment of 500 from the statement of the source account."""
        mock_get.return_value = FioPaymentManagerTests._fio_response(
            FioPaymentManagerTests._fio_transaction(
                -500.0, message, account=account, bank='2010', transaction_id=transaction_id,
            )
        )
        return FioPaymentManager().sync_transactions()

    @patch('tracker.fio.requests.get')
    def test_sync_matches_income_without_an_order_number(self, mock_get):
        # An order expires after its due date, and an admin can pay by hand.
        # The payment then has no order number of ours. The message, the
        # amount and the target account must find the row.
        report = self._sync(mock_get, f'Kofinancování ticketu #{self.ticket.id}_ko')

        self.assertEqual(1, report['marked_paid'], report)
        self.assertEqual([], report['errors'])
        self.assertTrue(self._reload_income().paid)
        self.assertEqual(self.income.id, ReconciledTransaction.objects.get(transaction_id='88002').expediture_id)

    @patch('tracker.fio.requests.get')
    def test_sync_needs_the_grant_account_as_the_target(self, mock_get):
        report = self._sync(mock_get, f'Kofinancování ticketu #{self.ticket.id}_ko', account='123456789')

        self.assertEqual(0, report['marked_paid'], report)
        self.assertFalse(self._reload_income().paid)

    @patch('tracker.fio.requests.get')
    def test_sync_needs_the_message(self, mock_get):
        report = self._sync(mock_get, 'Kofinancování ticketu #999999_ko')

        self.assertEqual(0, report['marked_paid'], report)
        self.assertFalse(self._reload_income().paid)

    @patch('tracker.fio.requests.get')
    def test_sync_pays_the_transfer_of_a_cofinancing_from_ticket(self, mock_get):
        # With the accounting info, the transfer and its income row have the
        # same reference. Only the transfer goes to the bank, thus only the
        # transfer can match. mark_paid() then marks the income row too.
        source = Ticket.objects.create(name='source', topic=self.topic)
        income = self._income()
        PaymentService.process_cofinancing_link(income, source, None, 500)
        Expediture.objects.filter(id=income.id).update(accounting_info='3134k')
        income.refresh_from_db()
        transfer = income.linked_expenditure

        manager = FioPaymentManager()
        self.assertEqual(
            manager.MATCH_NONE,
            manager._match_strength(income, Decimal('500.00'), None, 'Kofinancování ticketu #3134k_ko', '2000145399/2010'),
        )

        report = self._sync(mock_get, 'Kofinancování ticketu #3134k_ko')

        self.assertEqual([], report['errors'])
        self.assertEqual(1, report['marked_paid'], report)
        self.assertEqual(transfer.id, ReconciledTransaction.objects.get(transaction_id='88002').expediture_id)
        income.refresh_from_db()
        transfer.refresh_from_db()
        self.assertTrue(transfer.paid)
        self.assertTrue(income.paid)
        self.assertFalse(self._reload_income().paid)


@override_settings(FIO_API_TOKENS={'2000145399/2010': 'grant_token'})
class FioIncomingPaymentTests(TestCase):
    """
    The money of a co-financing can come from an account that the tracker
    cannot read. Only the statement of the grant account then shows it.
    """

    GRANT_ACCOUNT = '2000145399/2010'

    def setUp(self):
        self.grant = Grant.objects.create(full_name='g', short_name='g', slug='g', source_bank_account=self.GRANT_ACCOUNT)
        self.topic = Topic.objects.create(name='topic', grant=self.grant)
        self.ticket = Ticket.objects.create(name='target', topic=self.topic)
        self.income = Expediture.objects.create(
            ticket=self.ticket, description='income', amount=0, payment_type=PaymentType.INCOME,
        )
        # The source is a foreign currency account without a token.
        PaymentService.process_cofinancing_link(self.income, None, '2900000001/2010', Decimal('8730.04'))
        Expediture.objects.filter(id=self.income.id).update(accounting_info='3156f_ko')

    def _income(self):
        return Expediture.objects.get(id=self.income.id)

    def _sync(self, mock_get, *transactions, **kwargs):
        mock_get.return_value = FioPaymentManagerTests._fio_response(*transactions)
        return FioPaymentManager().sync_transactions(**kwargs)

    @staticmethod
    def _incoming(amount=8730.04, message='Proplacení nákladů', comment='WMCZ ticket #3156f_ko; Proplacení nákladů',
                  transaction_id='99001'):
        # The counterparty of an incoming payment is the sender.
        return FioPaymentManagerTests._fio_transaction(
            amount, message, comment=comment, account='2900000001', bank='2010', transaction_id=transaction_id,
        )

    @patch('tracker.fio.requests.get')
    def test_sync_matches_reference_in_the_comment_of_the_receiving_account(self, mock_get):
        report = self._sync(mock_get, self._incoming())

        self.assertEqual([], report['errors'])
        self.assertEqual(1, report['marked_paid'], report)
        self.assertTrue(self._income().paid)
        reconciled = ReconciledTransaction.objects.get(transaction_id='99001')
        self.assertEqual(self.income.id, reconciled.expediture_id)
        self.assertEqual(Decimal('8730.04'), reconciled.amount)

    @patch('tracker.fio.requests.get')
    def test_sync_matches_the_cofinancing_message(self, mock_get):
        Expediture.objects.filter(id=self.income.id).update(accounting_info='')

        report = self._sync(mock_get, self._incoming(
            message=f'Kofinancování ticketu #{self.ticket.id}_ko', comment=None,
        ))

        self.assertEqual(1, report['marked_paid'], report)
        self.assertTrue(self._income().paid)

    @patch('tracker.fio.requests.get')
    def test_sync_needs_the_amount(self, mock_get):
        report = self._sync(mock_get, self._incoming(amount=8730.05))

        self.assertEqual(0, report['marked_paid'], report)
        self.assertFalse(self._income().paid)

    @patch('tracker.fio.requests.get')
    def test_sync_needs_the_reference(self, mock_get):
        report = self._sync(mock_get, self._incoming(comment='WMCZ ticket #3156f'))

        self.assertEqual(0, report['marked_paid'], report)
        self.assertFalse(self._income().paid)

    @override_settings(FIO_API_TOKENS={'2000145399/2010': 'grant_token', '2000145401/2010': 'other_token'})
    @patch('tracker.fio.requests.get')
    def test_sync_needs_the_grant_account_as_the_receiver(self, mock_get):
        report = self._sync(mock_get, self._incoming(), accounts=['2000145401'])

        self.assertEqual(0, report['marked_paid'], report)
        self.assertFalse(self._income().paid)

    @patch('tracker.fio.requests.get')
    def test_sync_does_not_pay_an_expenditure_with_incoming_money(self, mock_get):
        exp = Expediture.objects.create(
            ticket=self.ticket, description='invoice', amount=Decimal('8730.04'),
            payment_type=PaymentType.BANK_TRANSFER, accounting_info='3156h',
        )

        report = self._sync(mock_get, self._incoming(comment='WMCZ ticket #3156h'))

        self.assertEqual(0, report['marked_paid'], report)
        exp.refresh_from_db()
        self.assertFalse(exp.paid)

    @patch('tracker.fio.requests.get')
    def test_sync_pays_both_halves_of_a_cofinancing_from_ticket(self, mock_get):
        source_grant = Grant.objects.create(full_name='s', short_name='s', slug='s', source_bank_account='2900000001/2010')
        source = Ticket.objects.create(name='source', topic=Topic.objects.create(name='s', grant=source_grant))
        income = Expediture.objects.create(ticket=self.ticket, description='income 2', amount=0, payment_type=PaymentType.INCOME)
        PaymentService.process_cofinancing_link(income, source, None, Decimal('100.00'))
        Expediture.objects.filter(id=income.id).update(accounting_info='3156k')

        report = self._sync(mock_get, self._incoming(amount=100.0, comment='Kofinancování ticketu #3156k_ko'))

        self.assertEqual(1, report['marked_paid'], report)
        income.refresh_from_db()
        income.linked_expenditure.refresh_from_db()
        self.assertTrue(income.paid)
        self.assertTrue(income.linked_expenditure.paid)

    @override_settings(FIO_API_TOKENS={'2000145399/2010': 'grant_token', '2900000001/2010': 'source_token'})
    @patch('tracker.fio.requests.get')
    def test_dry_run_counts_one_payment_seen_on_both_accounts(self, mock_get):
        source_grant = Grant.objects.create(full_name='s', short_name='s', slug='s', source_bank_account='2900000001/2010')
        source = Ticket.objects.create(name='source', topic=Topic.objects.create(name='s', grant=source_grant))
        income = Expediture.objects.create(ticket=self.ticket, description='income 2', amount=0, payment_type=PaymentType.INCOME)
        PaymentService.process_cofinancing_link(income, source, None, Decimal('100.00'))
        Expediture.objects.filter(id=income.id).update(accounting_info='3156k')
        message = 'Kofinancování ticketu #3156k_ko'

        statements = {
            'grant_token': FioPaymentManagerTests._fio_response(
                self._incoming(amount=100.0, message=message, comment=None, transaction_id='99010'),
            ),
            'source_token': FioPaymentManagerTests._fio_response(
                FioPaymentManagerTests._fio_transaction(
                    -100.0, message, account='2000145399', bank='2010', transaction_id='99011',
                ),
            ),
        }
        mock_get.side_effect = lambda url, **kwargs: next(r for t, r in statements.items() if f'/{t}/' in url)

        report = FioPaymentManager().sync_transactions(dry_run=True)

        self.assertEqual([], report['errors'])
        self.assertEqual(1, report['marked_paid'], report)


class PopulateSourceAccountMigrationTests(TestCase):
    """Migration 0093 copies the source account from the description."""

    def setUp(self):
        self.migration = importlib.import_module('tracker.migrations.0093_populate_expediture_source_account')
        grant = Grant.objects.create(full_name='g', short_name='g', slug='g')
        topic = Topic.objects.create(name='topic', grant=grant)
        self.target = Ticket.objects.create(name='target', topic=topic)
        self.source = Ticket.objects.create(name='source', topic=topic)

    def _income(self, description):
        # Make the row as the code before migration 0093 did. That code
        # recorded the account only in the description.
        return Expediture.objects.create(ticket=self.target, description=description, amount=-500, payment_type=PaymentType.INCOME)

    def test_copies_the_account_from_the_description(self):
        income = self._income('Co-financing income from account 2000145399/2010')

        skipped = self.migration.copy_source_accounts(Expediture)

        income.refresh_from_db()
        self.assertEqual([], skipped)
        self.assertEqual('2000145399/2010', income.source_account)
        self.assertEqual('Co-financing income from account 2000145399/2010', income.description)

    def test_ignores_a_co_financing_from_a_ticket(self):
        income = self._income('income')
        PaymentService.process_cofinancing_link(income, self.source, None, 500)

        skipped = self.migration.copy_source_accounts(Expediture)

        income.refresh_from_db()
        self.assertEqual([], skipped)
        self.assertEqual('', income.source_account)

    def test_ignores_other_payment_types(self):
        exp = Expediture.objects.create(ticket=self.target, description='Co-financing income from account 2000145399/2010', amount=100)

        skipped = self.migration.copy_source_accounts(Expediture)

        exp.refresh_from_db()
        self.assertEqual([], skipped)
        self.assertEqual('', exp.source_account)

    def test_reports_a_description_that_it_cannot_read(self):
        unknown = self._income('Grant from the city')
        empty = self._income('Co-financing income from account ')
        too_long = self._income('Co-financing income from account ' + '1' * 51)

        skipped = self.migration.copy_source_accounts(Expediture)

        self.assertEqual([unknown.id, empty.id, too_long.id], skipped)
        for exp in (unknown, empty, too_long):
            exp.refresh_from_db()
            self.assertEqual('', exp.source_account)

    def test_keeps_an_account_that_is_already_set(self):
        income = self._income('Co-financing income from account 2000145399/2010')
        Expediture.objects.filter(id=income.id).update(source_account='2000145400/2010')

        self.migration.copy_source_accounts(Expediture)

        income.refresh_from_db()
        self.assertEqual('2000145400/2010', income.source_account)


class AdminExpeditureDeleteGuardTests(TestCase):
    """
    A co-financing pair is two rows that point at each other with a mutual
    CASCADE. A delete of one row therefore also removes the other row, which
    can be paid or can have an order at the bank. The admin formset must refuse
    to delete either row.
    """

    def setUp(self):
        self.grant = Grant.objects.create(full_name='g', short_name='g', slug='g')
        self.topic = Topic.objects.create(name='topic', grant=self.grant)
        self.ticket1 = Ticket.objects.create(name='T1', topic=self.topic)
        self.ticket2 = Ticket.objects.create(name='T2', topic=self.topic)

        self.income = Expediture.objects.create(
            ticket=self.ticket1, description='Nakup techniky', amount=1000,
            payment_type=PaymentType.INCOME,
        )
        PaymentService.process_cofinancing_link(self.income, self.ticket2, None, 500)
        self.income.refresh_from_db()
        self.transfer = self.income.linked_expenditure

    def _build_formset(self, ticket, expenditure):
        """Build a bound admin inline formset that asks to delete one row."""
        formset_class = inlineformset_factory(
            Ticket, Expediture, formset=ExpeditureInlineFormSet,
            fields=('description', 'amount'), extra=0, can_delete=True,
        )
        prefix = formset_class.get_default_prefix()
        data = {
            '%s-TOTAL_FORMS' % prefix: '1',
            '%s-INITIAL_FORMS' % prefix: '1',
            '%s-MIN_NUM_FORMS' % prefix: '0',
            '%s-MAX_NUM_FORMS' % prefix: '1000',
            '%s-0-id' % prefix: str(expenditure.pk),
            '%s-0-ticket' % prefix: str(ticket.pk),
            '%s-0-description' % prefix: expenditure.description,
            '%s-0-amount' % prefix: str(expenditure.amount),
            '%s-0-DELETE' % prefix: 'on',
        }
        return formset_class(data, instance=ticket, queryset=Expediture.objects.filter(pk=expenditure.pk))

    def _try_to_delete(self, ticket, expenditure):
        formset = self._build_formset(ticket, expenditure)
        if formset.is_valid():
            formset.save()

    def test_delete_is_disabled_for_both_halves(self):
        for ticket, expenditure in ((self.ticket1, self.income), (self.ticket2, self.transfer)):
            formset = self._build_formset(ticket, expenditure)
            self.assertTrue(formset.forms[0].fields[DELETION_FIELD_NAME].disabled)

    def test_deleting_the_income_row_keeps_the_pair(self):
        self._try_to_delete(self.ticket1, self.income)

        self.assertTrue(Expediture.objects.filter(pk=self.income.pk).exists())
        self.assertTrue(Expediture.objects.filter(pk=self.transfer.pk).exists())

    def test_deleting_the_transfer_row_keeps_the_pair(self):
        self._try_to_delete(self.ticket2, self.transfer)

        self.assertTrue(Expediture.objects.filter(pk=self.income.pk).exists())
        self.assertTrue(Expediture.objects.filter(pk=self.transfer.pk).exists())

    def test_imported_expenditure_cannot_be_deleted(self):
        expenditure = Expediture.objects.create(
            ticket=self.ticket1, description='Kancelarske potreby', amount=200,
            import_info=ImportInfo.objects.create(),
        )

        self._try_to_delete(self.ticket1, expenditure)

        self.assertTrue(Expediture.objects.filter(pk=expenditure.pk).exists())

    def test_plain_expenditure_can_still_be_deleted(self):
        expenditure = Expediture.objects.create(
            ticket=self.ticket1, description='Kancelarske potreby', amount=200,
        )

        self._try_to_delete(self.ticket1, expenditure)

        self.assertFalse(Expediture.objects.filter(pk=expenditure.pk).exists())


class CofinancingPairTestCase(TestCase):
    """
    A co-financing pair is two rows. The income row is on the target ticket.
    The internal transfer is on the source ticket. This class makes one pair
    and builds the admin inlines that edit it.
    """

    def setUp(self):
        self.grant = Grant.objects.create(full_name='g', short_name='g', slug='g')
        self.topic = Topic.objects.create(name='topic', grant=self.grant)
        self.target = Ticket.objects.create(name='T1', topic=self.topic)
        self.source = Ticket.objects.create(name='T2', topic=self.topic)

        self.income = Expediture.objects.create(
            ticket=self.target, description='Co-financing', amount=-500,
            payment_type=PaymentType.INCOME,
        )
        PaymentService.process_cofinancing_link(self.income, self.source, None, 500)
        self.income.refresh_from_db()
        self.transfer = self.income.linked_expenditure

        self.request = RequestFactory().post('/')
        self.request.user = User.objects.create_superuser(username='admin', password='bar', email='test@test')

    def _use_admin_without_paid_permission(self):
        """Use an admin that can edit expenditures, but not paid expenditures."""
        user = User.objects.create_user(username='staff', password='bar', is_staff=True)
        user.user_permissions.add(*Permission.objects.filter(
            content_type__app_label='tracker',
            codename__in=('add_expediture', 'change_expediture', 'delete_expediture', 'view_expediture'),
        ))
        self.request.user = User.objects.get(pk=user.pk)

    def _formset(self, inline_class, ticket, rows=None):
        """
        Build the formset of one admin inline, as the ticket change page does.
        Give rows to bind the formset to POST data. Put the rows that have an
        id before the new rows.
        """
        inline = inline_class(Ticket, admin.site)
        formset_class = inline.get_formset(self.request, ticket)
        prefix = formset_class.get_default_prefix()

        data = None
        if rows is not None:
            data = {
                '%s-TOTAL_FORMS' % prefix: str(len(rows)),
                '%s-INITIAL_FORMS' % prefix: str(sum(1 for row in rows if row.get('id'))),
                '%s-MIN_NUM_FORMS' % prefix: '0',
                '%s-MAX_NUM_FORMS' % prefix: '1000',
            }
            for index, row in enumerate(rows):
                for name, value in row.items():
                    data['%s-%d-%s' % (prefix, index, name)] = value

        return formset_class(data, instance=ticket, prefix=prefix, queryset=inline.get_queryset(self.request))

    def _income_row(self, accounting_info, source_accounting_info='', **extra):
        """
        Give the POST data of the income row in the co-financing inline.
        Give extra to add more fields, for example wage='on'.
        """
        row = {
            'id': str(self.income.pk),
            'cofinance_filter_grant': '',
            'cofinance_source_ticket': str(self.source.pk),
            'cofinance_source_account': '',
            'cofinance_amount': '500.00',
            'accounting_info': accounting_info,
            'cofinance_source_accounting_info': source_accounting_info,
        }
        row.update(extra)
        return row


class AdminCofinancingAccountingInfoTests(CofinancingPairTestCase):
    """
    Each row of a co-financing pair has its own accounting info. The
    co-financing inline on the target ticket edits both values. The
    expenditure inline on the source ticket also edits the value of the
    transfer.
    """

    def test_cofinancing_inline_offers_both_accounting_infos(self):
        self.transfer.accounting_info = '3134e'
        self.transfer.save()

        formset = self._formset(CofinancingAdmin, self.target)

        self.assertEqual([self.income], [form.instance for form in formset.forms])
        form = formset.forms[0]
        self.assertFalse(form.fields['accounting_info'].disabled)
        self.assertFalse(form.fields['cofinance_source_accounting_info'].disabled)
        self.assertEqual('3134e', form.fields['cofinance_source_accounting_info'].initial)

    def test_ticket_change_page_shows_both_accounting_infos(self):
        c = Client()
        c.force_login(self.request.user)
        response = c.get(reverse('admin:tracker_ticket_change', args=[self.target.id]))
        self.assertEqual(200, response.status_code)

        # The expenditure inline and the co-financing inline both use the
        # Expediture model. Django gives the second inline the "-2" prefix.
        html = response.content.decode('utf-8')
        for name in ('accounting_info', 'cofinance_source_accounting_info'):
            self.assertRegex(html, r'<input type="text" name="expediture_set-2-0-%s"(?![^>]*disabled)[^>]*>' % name)

    def test_cofinancing_inline_saves_both_accounting_infos(self):
        formset = self._formset(CofinancingAdmin, self.target, [self._income_row('3134f', '3134g')])
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.income.refresh_from_db()
        self.transfer.refresh_from_db()
        self.assertEqual('3134f', self.income.accounting_info)
        self.assertEqual('3134g', self.transfer.accounting_info)
        self.assertEqual(Decimal('-500.00'), self.income.amount)
        self.assertEqual(self.transfer, self.income.linked_expenditure)
        self.assertEqual(Decimal('500.00'), self.transfer.amount)
        self.assertEqual(self.source, self.transfer.ticket)

        # The payment reference of the transfer uses the accounting info of
        # the income row.
        self.assertEqual('Kofinancování ticketu #3134f_ko', FioPaymentManager()._get_payment_message(self.transfer))

    def test_new_cofinancing_gets_both_accounting_infos(self):
        target = Ticket.objects.create(name='T3', topic=self.topic)

        formset = self._formset(CofinancingAdmin, target, [{
            'cofinance_filter_grant': '',
            'cofinance_source_ticket': str(self.source.pk),
            'cofinance_source_account': '',
            'cofinance_amount': '200.00',
            'accounting_info': '3134h',
            'cofinance_source_accounting_info': '3134i',
        }])
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        income = Expediture.objects.get(ticket=target)
        self.assertEqual(PaymentType.INCOME, income.payment_type)
        self.assertEqual('3134h', income.accounting_info)
        self.assertEqual(self.source, income.linked_expenditure.ticket)
        self.assertEqual(PaymentType.INTERNAL_TRANSFER, income.linked_expenditure.payment_type)
        self.assertEqual('3134i', income.linked_expenditure.accounting_info)

    def test_expenditure_inline_saves_accounting_info_of_transfer_row(self):
        formset = self._formset(ExpeditureAdmin, self.source, [{
            'id': str(self.transfer.pk),
            'accounting_info': '3134j',
        }])

        field = formset.forms[0].fields['accounting_info']
        self.assertFalse(field.disabled)
        self.assertTrue(formset.forms[0].fields['amount'].disabled)

        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.income.refresh_from_db()
        self.transfer.refresh_from_db()
        self.assertEqual('3134j', self.transfer.accounting_info)
        self.assertEqual(Decimal('500.00'), self.transfer.amount)
        self.assertEqual(PaymentType.INTERNAL_TRANSFER, self.transfer.payment_type)
        self.assertEqual('', self.income.accounting_info)

        # The co-financing inline on the target ticket shows the new value.
        cofinancing_formset = self._formset(CofinancingAdmin, self.target)
        self.assertEqual('3134j', cofinancing_formset.forms[0].fields['cofinance_source_accounting_info'].initial)

    def test_accounting_info_is_locked_when_pair_is_paid(self):
        self._use_admin_without_paid_permission()
        self.transfer.mark_paid()

        income_formset = self._formset(CofinancingAdmin, self.target, [self._income_row('3134k', '3134l')])
        self.assertTrue(income_formset.forms[0].fields['accounting_info'].disabled)
        self.assertTrue(income_formset.forms[0].fields['cofinance_source_accounting_info'].disabled)
        self.assertTrue(income_formset.is_valid(), income_formset.errors)
        income_formset.save()

        transfer_formset = self._formset(ExpeditureAdmin, self.source, [{
            'id': str(self.transfer.pk),
            'accounting_info': '3134m',
        }])
        self.assertTrue(transfer_formset.forms[0].fields['accounting_info'].disabled)
        self.assertTrue(transfer_formset.is_valid(), transfer_formset.errors)
        transfer_formset.save()

        self.income.refresh_from_db()
        self.transfer.refresh_from_db()
        self.assertEqual('', self.income.accounting_info)
        self.assertEqual('', self.transfer.accounting_info)

    def test_permission_unlocks_accounting_info_when_pair_is_paid(self):
        self.transfer.mark_paid()

        income_formset = self._formset(CofinancingAdmin, self.target, [self._income_row('3134q', '3134r', wage='on')])
        form = income_formset.forms[0]
        self.assertFalse(form.fields['accounting_info'].disabled)
        self.assertFalse(form.fields['cofinance_source_accounting_info'].disabled)
        self.assertFalse(form.fields['wage'].disabled)
        self.assertTrue(form.fields['cofinance_amount'].disabled)
        self.assertTrue(income_formset.is_valid(), income_formset.errors)
        income_formset.save()

        self.income.refresh_from_db()
        self.transfer.refresh_from_db()
        self.assertEqual('3134q', self.income.accounting_info)
        self.assertEqual('3134r', self.transfer.accounting_info)
        self.assertEqual(Decimal('-500.00'), self.income.amount)
        self.assertTrue(self.income.wage)
        self.assertFalse(self.transfer.wage)
        self.assertTrue(self.income.paid)

        transfer_formset = self._formset(ExpeditureAdmin, self.source, [{
            'id': str(self.transfer.pk),
            'description': 'Corrected description',
            'accounting_info': '3134s',
            'amount': '1.00',
        }])
        form = transfer_formset.forms[0]
        self.assertFalse(form.fields['accounting_info'].disabled)
        self.assertFalse(form.fields['description'].disabled)
        self.assertTrue(form.fields['amount'].disabled)
        self.assertTrue(transfer_formset.is_valid(), transfer_formset.errors)
        transfer_formset.save()

        self.transfer.refresh_from_db()
        self.assertEqual('3134s', self.transfer.accounting_info)
        self.assertEqual('Corrected description', self.transfer.description)
        self.assertEqual(Decimal('500.00'), self.transfer.amount)
        self.assertTrue(self.transfer.paid)

    def test_source_accounting_info_is_locked_when_transfer_is_imported(self):
        self.transfer.accounting_info = '3134n'
        self.transfer.import_info = ImportInfo.objects.create(order_number='123')
        self.transfer.save()

        formset = self._formset(CofinancingAdmin, self.target, [self._income_row('3134o', '3134p')])
        self.assertTrue(formset.forms[0].fields['cofinance_source_accounting_info'].disabled)
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.transfer.refresh_from_db()
        self.assertEqual('3134n', self.transfer.accounting_info)


class PaidExpenditureAdminTests(CofinancingPairTestCase):
    """
    A paid expenditure is locked in the admin. A user with the
    edit_paid_expenditures permission can still edit its description, its
    accounting info and its wage flag.
    """

    def setUp(self):
        super().setUp()
        self.payment_info = PaymentInfo.objects.create(account_number='2000145399/0800', variable_symbol='123')
        self.expenditure = Expediture.objects.create(
            ticket=self.source, description='Train ticket', amount=100, accounting_info='old',
            payment_type=PaymentType.BANK_TRANSFER, payment_info=self.payment_info,
        )

    def _save_row(self):
        formset = self._formset(ExpeditureAdmin, self.source, [{
            'id': str(self.expenditure.pk),
            'description': 'Train ticket to Brno',
            'accounting_info': 'new',
            'wage': 'on',
            'amount': '999.00',
            'variable_symbol': '999',
        }])
        form = next(f for f in formset.forms if f.instance.pk == self.expenditure.pk)
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        self.expenditure.refresh_from_db()
        return form

    def _assert_payment_unchanged(self):
        self.payment_info.refresh_from_db()
        self.assertEqual(Decimal('100.00'), self.expenditure.amount)
        self.assertEqual(PaymentType.BANK_TRANSFER, self.expenditure.payment_type)
        self.assertEqual(self.payment_info, self.expenditure.payment_info)
        self.assertEqual('123', self.payment_info.variable_symbol)
        self.assertTrue(self.expenditure.paid)

    def test_permission_unlocks_description_accounting_info_and_wage(self):
        self.expenditure.mark_paid()

        form = self._save_row()
        for name in ('description', 'accounting_info', 'wage'):
            self.assertFalse(form.fields[name].disabled, name)
        for name in ('amount', 'payment_type', 'paid', 'variable_symbol'):
            self.assertTrue(form.fields[name].disabled, name)

        self.assertEqual('Train ticket to Brno', self.expenditure.description)
        self.assertEqual('new', self.expenditure.accounting_info)
        self.assertTrue(self.expenditure.wage)
        self._assert_payment_unchanged()

    def test_paid_expenditure_is_locked_without_permission(self):
        self._use_admin_without_paid_permission()
        self.expenditure.mark_paid()

        form = self._save_row()
        for name in ('description', 'accounting_info', 'wage'):
            self.assertTrue(form.fields[name].disabled, name)

        self.assertEqual('Train ticket', self.expenditure.description)
        self.assertEqual('old', self.expenditure.accounting_info)
        self.assertFalse(self.expenditure.wage)
        self._assert_payment_unchanged()

    def test_imported_expenditure_stays_locked_with_permission(self):
        self.expenditure.import_info = ImportInfo.objects.create(order_number='123', imported_at=timezone.now())
        self.expenditure.save()

        form = self._save_row()
        for name in ('description', 'accounting_info', 'wage'):
            self.assertTrue(form.fields[name].disabled, name)

        self.assertEqual('Train ticket', self.expenditure.description)
        self.assertEqual('old', self.expenditure.accounting_info)
        self.assertFalse(self.expenditure.wage)


class CofinancingWageTests(CofinancingPairTestCase):
    """
    Each row of a co-financing pair has its own wage flag. The user and the
    admin can set it on both rows, until the pair is paid or imported. The
    other fields of the rows stay locked.
    """

    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(username='owner', password='bar')
        for ticket in (self.target, self.source):
            ticket.requested_user = self.owner
            ticket.save()

        # The ticket edit form of each ticket shows one co-financing row.
        self.rows = ((self.target, self.income), (self.source, self.transfer))

    def _post_ticket_form(self, ticket, row):
        """Submit the ticket edit form with one existing expenditure row."""
        data = {
            'name': ticket.name,
            'topic': ticket.topic.id,
            'description': 'desc',
            'deposit': '0',
            'expediture-INITIAL_FORMS': '1',
            'expediture-TOTAL_FORMS': '1',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '0',
        }
        for name, value in row.items():
            data['expediture-0-%s' % name] = value

        return self.client.post(reverse('edit_ticket', kwargs={'pk': ticket.id}), data)

    def test_cofinancing_inline_saves_wage_of_income_row(self):
        formset = self._formset(CofinancingAdmin, self.target, [self._income_row('', wage='on')])
        self.assertFalse(formset.forms[0].fields['wage'].disabled)
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.income.refresh_from_db()
        self.transfer.refresh_from_db()
        self.assertTrue(self.income.wage)
        self.assertEqual(Decimal('-500.00'), self.income.amount)
        self.assertFalse(self.transfer.wage)

    def test_expenditure_inline_saves_wage_of_transfer_row(self):
        formset = self._formset(ExpeditureAdmin, self.source, [{
            'id': str(self.transfer.pk),
            'wage': 'on',
        }])
        self.assertFalse(formset.forms[0].fields['wage'].disabled)
        self.assertTrue(formset.forms[0].fields['amount'].disabled)
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.income.refresh_from_db()
        self.transfer.refresh_from_db()
        self.assertTrue(self.transfer.wage)
        self.assertEqual(Decimal('500.00'), self.transfer.amount)
        self.assertEqual(PaymentType.INTERNAL_TRANSFER, self.transfer.payment_type)
        self.assertFalse(self.income.wage)

    def test_admin_locks_wage_when_pair_is_paid(self):
        self._use_admin_without_paid_permission()
        self.transfer.mark_paid()

        income_formset = self._formset(CofinancingAdmin, self.target, [self._income_row('', wage='on')])
        self.assertTrue(income_formset.forms[0].fields['wage'].disabled)
        self.assertTrue(income_formset.is_valid(), income_formset.errors)
        income_formset.save()

        transfer_formset = self._formset(ExpeditureAdmin, self.source, [{
            'id': str(self.transfer.pk),
            'wage': 'on',
        }])
        self.assertTrue(transfer_formset.forms[0].fields['wage'].disabled)
        self.assertTrue(transfer_formset.is_valid(), transfer_formset.errors)
        transfer_formset.save()

        self.income.refresh_from_db()
        self.transfer.refresh_from_db()
        self.assertFalse(self.income.wage)
        self.assertFalse(self.transfer.wage)

    def test_ticket_form_offers_wage_of_cofinancing_rows(self):
        self.client.force_login(self.owner)

        for ticket, row in self.rows:
            with self.subTest(payment_type=row.payment_type):
                response = self.client.get(reverse('edit_ticket', kwargs={'pk': ticket.id}))
                self.assertEqual(200, response.status_code)

                form = response.context['expeditures'].forms[0]
                self.assertEqual(row, form.instance)
                self.assertFalse(form.fields['wage'].disabled)
                for name in ('description', 'amount', 'payment_type'):
                    self.assertTrue(form.fields[name].disabled, name)

                html = response.content.decode('utf-8')
                self.assertRegex(html, r'<input type="checkbox" name="expediture-0-wage"(?![^>]*disabled)[^>]*>')

    def test_ticket_form_saves_wage_of_cofinancing_rows(self):
        self.client.force_login(self.owner)

        for ticket, row in self.rows:
            with self.subTest(payment_type=row.payment_type):
                description, amount = row.description, row.amount

                # The form ignores a change to a locked field.
                response = self._post_ticket_form(ticket, {
                    'id': str(row.pk),
                    'description': 'changed',
                    'amount': '1.00',
                    'wage': 'on',
                })
                self.assertRedirects(response, reverse('ticket_detail', kwargs={'pk': ticket.id}))

                row.refresh_from_db()
                self.assertTrue(row.wage)
                self.assertEqual(description, row.description)
                self.assertEqual(amount, row.amount)

                # The user can also remove the wage flag.
                response = self._post_ticket_form(ticket, {'id': str(row.pk)})
                self.assertRedirects(response, reverse('ticket_detail', kwargs={'pk': ticket.id}))

                row.refresh_from_db()
                self.assertFalse(row.wage)

    def test_ticket_form_locks_wage_of_paid_cofinancing_rows(self):
        self.transfer.mark_paid()
        self.client.force_login(self.owner)

        for ticket, row in self.rows:
            with self.subTest(payment_type=row.payment_type):
                response = self._post_ticket_form(ticket, {'id': str(row.pk), 'wage': 'on'})
                self.assertRedirects(response, reverse('ticket_detail', kwargs={'pk': ticket.id}))

                row.refresh_from_db()
                self.assertFalse(row.wage)


class CofinancingNoteTests(CofinancingPairTestCase):
    """
    The admin explains a co-financing in its note. The income row keeps the
    note. The source ticket and the target ticket both show it, together with
    a link to the other ticket.
    """

    def _cofinancing_from_account(self):
        income = Expediture.objects.create(ticket=self.target, description='income', amount=0, payment_type=PaymentType.INCOME)
        PaymentService.process_cofinancing_link(income, None, '2000145401/2010', 300)
        income.refresh_from_db()
        return income

    def _ticket_link(self, ticket):
        return '<a href="%s" title="%s">#%d %s</a>' % (ticket.get_absolute_url(), ticket.name, ticket.id, ticket.name)

    def test_cofinancing_inline_saves_note_on_income_row(self):
        formset = self._formset(CofinancingAdmin, self.target, [self._income_row('', cofinancing_note='Reason')])
        self.assertFalse(formset.forms[0].fields['cofinancing_note'].disabled)
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.income.refresh_from_db()
        self.transfer.refresh_from_db()
        self.assertEqual('Reason', self.income.cofinancing_note)
        self.assertEqual('', self.transfer.cofinancing_note)

        # The transfer gives the note of its income row.
        self.assertEqual('Reason', self.income.get_cofinancing_note())
        self.assertEqual('Reason', self.transfer.get_cofinancing_note())

    def test_other_expenditure_has_no_note(self):
        exp = Expediture.objects.create(ticket=self.target, description='invoice', amount=100, cofinancing_note='stray')

        self.assertEqual('', exp.get_cofinancing_note())

    def test_note_of_paid_pair_is_editable(self):
        self._use_admin_without_paid_permission()
        self.transfer.mark_paid()

        formset = self._formset(CofinancingAdmin, self.target, [
            self._income_row('3134q', '3134r', cofinance_amount='1.00', cofinancing_note='Reason'),
        ])
        form = formset.forms[0]
        self.assertFalse(form.fields['cofinancing_note'].disabled)
        for name in ('cofinance_source_ticket', 'cofinance_amount', 'wage', 'accounting_info', 'cofinance_source_accounting_info'):
            self.assertTrue(form.fields[name].disabled, name)
        self.assertTrue(formset.is_valid(), formset.errors)

        # The co-financing link must not write the paid pair again.
        with patch.object(PaymentService, 'process_cofinancing_link') as link:
            formset.save()
        link.assert_not_called()

        self.income.refresh_from_db()
        self.transfer.refresh_from_db()
        self.assertEqual('Reason', self.income.cofinancing_note)
        self.assertTrue(self.income.paid)
        self.assertEqual(Decimal('-500.00'), self.income.amount)
        self.assertEqual('', self.income.accounting_info)
        self.assertEqual(Decimal('500.00'), self.transfer.amount)
        self.assertEqual('', self.transfer.accounting_info)
        self.assertEqual('Reason', self.transfer.get_cofinancing_note())

    @override_settings(FIO_API_TOKENS={'2000145401/2010': 'source_token'})
    def test_note_of_imported_cofinancing_from_account_is_editable(self):
        income = self._cofinancing_from_account()
        income.import_info = ImportInfo.objects.create(order_number='777')
        income.save(update_fields=['import_info'])

        form = CofinancingAdminForm(data={'cofinancing_note': 'Reason'}, instance=income)
        self.assertFalse(form.fields['cofinancing_note'].disabled)
        self.assertTrue(form.fields['cofinance_source_account'].disabled)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        income.refresh_from_db()
        self.assertEqual('Reason', income.cofinancing_note)
        self.assertEqual('2000145401/2010', income.source_account)
        self.assertEqual(Decimal('-300.00'), income.amount)

    def test_cofinancing_html_links_the_other_ticket(self):
        self.assertEqual(
            'Co-financing from ticket %s' % self._ticket_link(self.source),
            self.income.cofinancing_html(),
        )
        self.assertEqual(
            'Co-financing for ticket %s' % self._ticket_link(self.target),
            self.transfer.cofinancing_html(),
        )

    def test_cofinancing_html_of_cofinancing_from_account(self):
        income = self._cofinancing_from_account()

        self.assertEqual('Co-financing from account 2000145401/2010', income.cofinancing_html())

    def test_cofinancing_html_without_source_gives_description(self):
        income = Expediture.objects.create(ticket=self.target, description='Old <b>row</b>', amount=0, payment_type=PaymentType.INCOME)

        self.assertEqual('Old &lt;b&gt;row&lt;/b&gt;', income.cofinancing_html())

    def test_cofinancing_html_escapes_and_shortens_the_ticket_name(self):
        self.source.name = '<script>alert(1)</script>' + 'x' * 70
        self.source.save()
        income = Expediture.objects.get(id=self.income.id)

        html = income.cofinancing_html()

        self.assertNotIn('<script>', html)
        escaped_name = '&lt;script&gt;alert(1)&lt;/script&gt;' + 'x' * 70
        self.assertIn('title="%s"' % escaped_name, html)
        self.assertNotIn('%s</a>' % escaped_name, html)
        self.assertTrue(html.endswith('…</a>'), html)

    def test_ticket_detail_shows_note_on_both_tickets(self):
        self.income.cofinancing_note = 'Reason <b>1</b>\nline 2'
        self.income.save()

        for ticket, row in ((self.target, self.income), (self.source, self.transfer)):
            with self.subTest(payment_type=row.payment_type):
                row = Expediture.objects.get(id=row.id)
                response = self.client.get(reverse('ticket_detail', kwargs={'pk': ticket.id}))
                self.assertEqual(200, response.status_code)

                self.assertContains(response, row.cofinancing_html())
                self.assertContains(
                    response, '<div class="cofinancing-note">Reason &lt;b&gt;1&lt;/b&gt;<br>line 2</div>', html=True
                )

    def test_ticket_detail_shows_no_empty_note(self):
        response = self.client.get(reverse('ticket_detail', kwargs={'pk': self.target.id}))

        self.assertContains(response, self.income.cofinancing_html())
        self.assertNotContains(response, 'cofinancing-note')

    def test_ticket_form_shows_note_instead_of_description(self):
        owner = User.objects.create_user(username='owner', password='bar')
        self.target.requested_user = owner
        self.target.save()
        self.income.cofinancing_note = 'Reason'
        self.income.save()
        self.client.force_login(owner)

        response = self.client.get(reverse('edit_ticket', kwargs={'pk': self.target.id}))
        self.assertEqual(200, response.status_code)

        self.assertContains(response, self.income.cofinancing_html())
        self.assertContains(response, '<div class="cofinancing-note">Reason</div>', html=True)
        self.assertNotContains(response, 'name="expediture-0-description"')


class OrphanInternalTransferTests(CofinancingPairTestCase):
    """
    Only the co-financing link makes an internal transfer. An earlier version
    of the admin also let an admin select the internal transfer as the payment
    type. Such a row has no linked row, thus it is not a part of a
    co-financing. A user must be able to correct it or delete it, and the
    import must not pay it.
    """

    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(username='owner', password='bar')
        self.source.requested_user = self.owner
        self.source.save()

        self.orphan = Expediture.objects.create(
            ticket=self.source, description='Kofinanc I. ctvrtleti', amount=Decimal('-15000.00'),
            payment_type=PaymentType.INTERNAL_TRANSFER,
        )

    def _admin_row(self, expenditure, **extra):
        """Give the POST data of one row in the expenditure inline."""
        row = {
            'id': str(expenditure.pk),
            'description': expenditure.description,
            'amount': str(expenditure.amount),
            'payment_type': expenditure.payment_type,
            'accounting_info': expenditure.accounting_info,
        }
        row.update(extra)
        return row

    def _form_of(self, formset, expenditure):
        return next(f for f in formset.forms if f.instance.pk == expenditure.pk)

    def test_orphan_transfer_is_not_a_cofinancing(self):
        self.assertFalse(self.orphan.is_cofinancing())
        self.assertFalse(self.orphan.is_locked_for_user())

        self.assertTrue(self.transfer.is_cofinancing())
        self.assertTrue(self.transfer.is_locked_for_user())

    def test_orphan_transfer_is_not_ready_for_import(self):
        self.assertEqual(ExpenditureState.MISSING, self.orphan.get_computed_state())
        self.assertEqual('This internal transfer is not a part of a co-financing.', self.orphan.get_import_block_reason())

        self.assertEqual(ExpenditureState.READY, self.transfer.get_computed_state())

    def test_admin_does_not_offer_internal_transfer(self):
        plain = Expediture.objects.create(ticket=self.source, description='Train ticket', amount=100)

        formset = self._formset(ExpeditureAdmin, self.source)

        plain_choices = [c[0] for c in self._form_of(formset, plain).fields['payment_type'].choices]
        self.assertNotIn(PaymentType.INTERNAL_TRANSFER, plain_choices)
        self.assertNotIn(PaymentType.INCOME, plain_choices)

        # A row of a co-financing keeps its type as a choice.
        transfer_choices = [c[0] for c in self._form_of(formset, self.transfer).fields['payment_type'].choices]
        self.assertIn(PaymentType.INTERNAL_TRANSFER, transfer_choices)

    def test_admin_refuses_to_select_internal_transfer(self):
        plain = Expediture.objects.create(ticket=self.source, description='Train ticket', amount=100)

        formset = self._formset(ExpeditureAdmin, self.source, [
            {'id': str(self.transfer.pk)},
            self._admin_row(self.orphan),
            self._admin_row(plain, payment_type=PaymentType.INTERNAL_TRANSFER),
        ])

        self.assertFalse(formset.is_valid())
        self.assertIn('payment_type', self._form_of(formset, plain).errors)
        plain.refresh_from_db()
        self.assertEqual(PaymentType.BANK_TRANSFER, plain.payment_type)

    def test_admin_deletes_orphan_transfer(self):
        formset = self._formset(ExpeditureAdmin, self.source, [
            {'id': str(self.transfer.pk)},
            self._admin_row(self.orphan, DELETE='on'),
        ])

        self.assertFalse(self._form_of(formset, self.orphan).fields[DELETION_FIELD_NAME].disabled)
        self.assertTrue(self._form_of(formset, self.transfer).fields[DELETION_FIELD_NAME].disabled)
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.assertFalse(Expediture.objects.filter(pk=self.orphan.pk).exists())
        self.assertTrue(Expediture.objects.filter(pk=self.transfer.pk).exists())
        self.assertTrue(Expediture.objects.filter(pk=self.income.pk).exists())

    def test_admin_changes_orphan_transfer_to_bank_transfer(self):
        formset = self._formset(ExpeditureAdmin, self.source, [
            {'id': str(self.transfer.pk)},
            self._admin_row(self.orphan, payment_type=PaymentType.BANK_TRANSFER, account_number='2000145399/0800'),
        ])

        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.orphan.refresh_from_db()
        self.assertEqual(PaymentType.BANK_TRANSFER, self.orphan.payment_type)
        self.assertEqual('2000145399/0800', self.orphan.payment_info.account_number)

    def test_ticket_form_deletes_orphan_transfer(self):
        self.client.force_login(self.owner)

        response = self.client.get(reverse('edit_ticket', kwargs={'pk': self.source.id}))
        self.assertEqual(200, response.status_code)
        orphan_form = next(f for f in response.context['expeditures'].forms if f.instance.pk == self.orphan.pk)
        self.assertFalse(orphan_form.fields['description'].disabled)

        response = self.client.post(reverse('edit_ticket', kwargs={'pk': self.source.id}), {
            'name': self.source.name,
            'topic': self.source.topic.id,
            'description': 'desc',
            'deposit': '0',
            'expediture-INITIAL_FORMS': '2',
            'expediture-TOTAL_FORMS': '2',
            'expediture-0-id': str(self.transfer.pk),
            'expediture-1-id': str(self.orphan.pk),
            'expediture-1-description': self.orphan.description,
            'expediture-1-amount': str(self.orphan.amount),
            'expediture-1-payment_type': PaymentType.INTERNAL_TRANSFER,
            'expediture-1-DELETE': 'on',
            'preexpediture-INITIAL_FORMS': '0',
            'preexpediture-TOTAL_FORMS': '0',
        })
        self.assertRedirects(response, reverse('ticket_detail', kwargs={'pk': self.source.id}))

        self.assertFalse(Expediture.objects.filter(pk=self.orphan.pk).exists())
        self.assertTrue(Expediture.objects.filter(pk=self.transfer.pk).exists())
        self.assertTrue(Expediture.objects.filter(pk=self.income.pk).exists())


class FioMessageMatchingTests(SimpleTestCase):
    """
    Fio's message field can carry extra text around our payment reference, so
    the matcher does a substring search -- but it must be anchored, or
    "WMCZ ticket #1" silently matches ticket #12's transaction.
    """

    CASES = [
        # (expected_msg, bank_message, should_match, description)
        ('WMCZ ticket #12', 'WMCZ ticket #12', True, 'exact'),
        ('WMCZ ticket #12', 'PLATBA WMCZ ticket #12 faktura', True, 'embedded in longer text'),
        ('WMCZ ticket #12', 'WMCZ ticket #12, dekujeme', True, 'followed by punctuation'),
        ('WMCZ ticket #12', 'WMCZ ticket #12-faktura', True, 'followed by a hyphen'),
        ('WMCZ ticket #1', 'WMCZ ticket #12', False, 'prefix of a longer ticket number'),
        ('WMCZ ticket #1', 'WMCZ ticket #1234', False, 'prefix of a much longer number'),
        ('WMCZ ticket #12', 'WMCZ ticket #1', False, 'longer than the message reference'),
        ('WMCZ ticket #1', 'WMCZ ticket #31', False, 'different number sharing a digit'),
        ('WMCZ ticket #61', 'WMCZ ticket #61a', False, 'prefix of an alphanumeric accounting_info'),
        ('WMCZ ticket #61a', 'WMCZ ticket #61a', True, 'alphanumeric accounting_info'),
        # the trailing _ko already terminates the co-financing reference; these
        # cases are here so that nobody drops it as redundant
        ('Kofinancování ticketu #7_ko', 'Kofinancování ticketu #7_ko', True, 'co-financing exact'),
        ('Kofinancování ticketu #7_ko', 'Kofinancování ticketu #71_ko', False, 'co-financing prefix'),
        ('', 'WMCZ ticket #12', False, 'empty reference'),
        ('WMCZ ticket #12', '', False, 'empty bank message'),
        ('WMCZ ticket #12', None, False, 'missing bank message'),
    ]

    def test_message_matching(self):
        for expected_msg, message, should_match, description in self.CASES:
            with self.subTest(case=description):
                self.assertEqual(
                    FioPaymentManager._message_matches(expected_msg, message),
                    should_match,
                )


class BankTimezoneTests(SimpleTestCase):
    def test_bank_timezone_without_the_system_database(self):
        """
        A small container can leave out the time zone database of the system.
        zoneinfo then reads the tzdata package, which requirements.txt names.
        """
        zoneinfo.reset_tzpath(to=[])
        self.addCleanup(zoneinfo.reset_tzpath)

        zone = zoneinfo.ZoneInfo.no_cache(BANK_TIMEZONE_NAME)
        self.assertEqual(datetime.timedelta(hours=1), datetime.datetime(2026, 1, 15, 12, tzinfo=zone).utcoffset())
        self.assertEqual(datetime.timedelta(hours=2), datetime.datetime(2026, 7, 15, 12, tzinfo=zone).utcoffset())


class PytzImportTests(SimpleTestCase):
    def test_no_file_imports_pytz(self):
        """
        Django 4.0 does not install pytz. Django imports each migration file
        when it makes the migration graph. Thus an import of pytz in any file,
        also in an old migration, stops the site or the migrations.
        """
        site_dir = pathlib.Path(__file__).resolve().parent.parent
        imports = []
        for path in sorted(site_dir.rglob('*.py')):
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    modules = [node.module]
                else:
                    continue
                if any(module.split('.')[0] == 'pytz' for module in modules):
                    imports.append('%s:%d' % (path.relative_to(site_dir), node.lineno))
        self.assertEqual([], imports)


@override_settings(FIO_API_TOKENS={'2000145399/2010': 'mock_fio_token'})
class FioPaymentManagerTests(TestCase):
    def setUp(self):
        self.grant = Grant.objects.create(full_name='g', short_name='g', slug='g', source_bank_account='2000145399/2010')
        self.topic = Topic.objects.create(name='topic', grant=self.grant)
        self.ticket = Ticket.objects.create(name='T1', topic=self.topic)
        self.payment_info = PaymentInfo.objects.create(account_number='123456789/0300')
        # Pin the accounting info. Every unpaid expenditure is a candidate for
        # the sync, thus an empty value makes the reference of this expenditure
        # 'WMCZ ticket #<ticket id>'. The id comes from the auto-increment, and
        # so it can collide with a reference that a sync test pins.
        self.expenditure = Expediture.objects.create(
            ticket=self.ticket,
            description='Platba faktury',
            amount=1000,
            payment_type=PaymentType.BANK_TRANSFER,
            accounting_info='base',
            payment_info=self.payment_info
        )

    def _imported_expenditure(self, accounting_info, order_number, amount=1000):
        """An expenditure already sent to Fio, and so a candidate for matching."""
        return Expediture.objects.create(
            ticket=self.ticket,
            description=f'expenditure {accounting_info}',
            amount=amount,
            payment_type=PaymentType.BANK_TRANSFER,
            accounting_info=accounting_info,
            payment_info=PaymentInfo.objects.create(account_number='123456789/0300'),
            import_info=ImportInfo.objects.create(order_number=order_number, due_date=datetime.date.today()),
        )

    @staticmethod
    def _fio_transaction(amount, message, order_number=None, account='123456789', bank='0300', comment=None,
                         transaction_id=None, date=None):
        return {
            "column0": {"value": date} if date else None,  # date
            "column1": {"value": amount},  # amount
            "column2": {"value": account} if account else None,  # target account
            "column3": {"value": bank} if bank else None,  # bank code
            "column17": {"value": order_number} if order_number else None,  # ID instruction
            "column16": {"value": message} if message else None,  # msg
            "column22": {"value": transaction_id} if transaction_id else None,  # ID of the transaction
            "column25": {"value": comment} if comment else None,  # comment
        }

    @staticmethod
    def _fio_response(*transactions):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {
            "accountStatement": {"transactionList": {"transaction": list(transactions)}}
        }
        return response

    @patch('tracker.fio.requests.post')
    def test_process_expenditures_success(self, mock_post):
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = '<?xml version="1.0" encoding="UTF-8"?><response><result><status>ok</status><errorCode>0</errorCode><idInstruction>12345</idInstruction></result></response>'
        mock_post.return_value = mock_response

        manager = FioPaymentManager()
        report = manager.process_expenditures([self.expenditure], '2026-10-10')

        self.assertEqual(report['success_count'], 1)
        self.assertEqual(len(report['errors']), 0)

        self.expenditure.refresh_from_db()
        self.assertIsNotNone(self.expenditure.import_info)
        self.assertEqual(self.expenditure.import_info.order_number, '12345')

    @patch('tracker.fio.requests.post')
    def test_process_expenditures_rate_limit(self, mock_post):
        mock_response = Mock()
        mock_response.status_code = 409
        mock_post.return_value = mock_response

        manager = FioPaymentManager()
        report = manager.process_expenditures([self.expenditure], '2026-10-10')

        self.assertEqual(report['success_count'], 0)
        self.assertEqual(len(report['warnings']), 1)

        self.expenditure.refresh_from_db()
        self.assertIsNone(self.expenditure.import_info)

    @patch('tracker.fio.requests.post')
    def test_import_keeps_the_claim_when_the_result_is_unknown(self, mock_post):
        # A lost response does not tell us whether Fio took the order. The
        # expenditure must stay out of the queue, or the next import pays twice.
        mock_post.side_effect = requests.exceptions.ReadTimeout('timed out')

        report = FioPaymentManager().process_expenditures([self.expenditure], '2026-10-10')

        self.assertEqual(report['success_count'], 0)
        self.assertEqual(len(report['errors']), 1)

        self.expenditure.refresh_from_db()
        self.assertIsNotNone(self.expenditure.import_info)
        self.assertFalse(self.expenditure.import_info.error)
        self.assertEqual(self.expenditure.get_computed_state(), ExpenditureState.IMPORTED)

    @patch('tracker.fio.requests.post')
    def test_import_refuses_an_expenditure_that_is_already_imported(self, mock_post):
        self.expenditure.import_info = ImportInfo.objects.create(due_date=datetime.date.today())
        self.expenditure.save(update_fields=['import_info'])

        report = FioPaymentManager().process_expenditures([self.expenditure], '2026-10-10')

        mock_post.assert_not_called()
        self.assertEqual(report['success_count'], 0)
        self.assertEqual(len(report['warnings']), 1)

    @patch('tracker.fio.requests.post')
    def test_import_uses_a_timeout(self, mock_post):
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = '<?xml version="1.0" encoding="UTF-8"?><response><result><status>ok</status><errorCode>0</errorCode><idInstruction>12345</idInstruction></result></response>'
        mock_post.return_value = mock_response

        FioPaymentManager().process_expenditures([self.expenditure], '2026-10-10')

        self.assertEqual(mock_post.call_args.kwargs['timeout'], FioPaymentManager.HTTP_TIMEOUT)

    @patch('tracker.fio.requests.get')
    def test_sync_transactions_match(self, mock_get):
        self.expenditure.import_info = ImportInfo.objects.create(order_number='12345', due_date=datetime.date.today())
        self.expenditure.save()

        mock_get.return_value = self._fio_response(
            self._fio_transaction(-1000.0, f'WMCZ ticket #{self.ticket.id}', order_number='12345')
        )

        manager = FioPaymentManager()
        report = manager.sync_transactions(days_back=14, expiry_days=0)

        self.assertEqual(report['marked_paid'], 1)
        self.expenditure.refresh_from_db()
        self.assertTrue(self.expenditure.paid)

    @patch('tracker.fio.requests.get')
    def test_sync_transactions_card_match(self, mock_get):
        card_exp = Expediture.objects.create(
            ticket=self.ticket,
            description='card payment',
            amount=500,
            payment_type=PaymentType.CARD,
            accounting_info='61a'
        )

        mock_get.return_value = self._fio_response(
            self._fio_transaction(-500.0, 'WMCZ ticket #61a', account=None, bank=None)
        )

        manager = FioPaymentManager()
        report = manager.sync_transactions(days_back=14, expiry_days=0)

        self.assertEqual(report['marked_paid'], 1)
        card_exp.refresh_from_db()
        self.assertTrue(card_exp.paid)

    def test_transaction_id_reads_a_numeric_value(self):
        # Fio sends the id as a JSON number, but the record keeps a string.
        self.assertEqual(FioPaymentManager._transaction_id({'column22': {'value': 1148734530}}), '1148734530')
        self.assertIsNone(FioPaymentManager._transaction_id({'column22': None}))
        self.assertIsNone(FioPaymentManager._transaction_id({}))

    def test_transaction_date_reads_both_fio_forms(self):
        cases = [
            # the JSON API gives milliseconds at midnight in the zone of the
            # bank; these three values come from the Fio API documentation
            (1340661600000, datetime.date(2012, 6, 26)),
            (1341007200000, datetime.date(2012, 6, 30)),
            # winter time, because a fixed offset moves the date by one day
            (1764547200000, datetime.date(2025, 12, 1)),
            # the XML API gives a date with a time zone
            ('2012-07-27+02:00', datetime.date(2012, 7, 27)),
            ('2026-09-04+0200', datetime.date(2026, 9, 4)),
            ('nonsense', None),
            ('', None),
        ]

        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(
                    FioPaymentManager._transaction_date({'column0': {'value': value}}),
                    expected,
                )

        self.assertIsNone(FioPaymentManager._transaction_date({'column0': None}))
        self.assertIsNone(FioPaymentManager._transaction_date({}))

    def _paid_expenditure(self, accounting_info, amount=1000):
        """An expenditure the bank paid, with no live Fio order left."""
        return Expediture.objects.create(
            ticket=self.ticket,
            description=f'expenditure {accounting_info}',
            amount=amount,
            payment_type=PaymentType.BANK_TRANSFER,
            accounting_info=accounting_info,
            payment_info=PaymentInfo.objects.create(account_number='123456789/0300'),
        )

    @patch('tracker.fio.requests.get')
    def test_sync_matches_expenditure_whose_order_expired(self, mock_get):
        # Fio refuses an order after the due date, thus the sync deletes the
        # ImportInfo row. The bank can pay on the due date itself. A missing
        # order must not hide the payment.
        exp = self._paid_expenditure(accounting_info='3134f', amount=Decimal('300.00'))

        mock_get.return_value = self._fio_response(
            self._fio_transaction(-300.0, 'WMCZ ticket #3134f', transaction_id='55001')
        )

        report = FioPaymentManager().sync_transactions(days_back=90, expiry_days=0)

        exp.refresh_from_db()
        self.assertIsNone(exp.import_info)
        self.assertTrue(exp.paid)
        self.assertEqual(report['marked_paid'], 1)

    @patch('tracker.fio.requests.get')
    def test_sync_uses_one_transaction_only_once(self, mock_get):
        # A history run reads transactions that an earlier run already used.
        # Without the record, the second run pays a different expenditure with
        # the same money.
        first = self._paid_expenditure(accounting_info='3134f', amount=Decimal('300.00'))
        mock_get.return_value = self._fio_response(
            self._fio_transaction(-300.0, 'WMCZ ticket #3134f', transaction_id='55001')
        )
        FioPaymentManager().sync_transactions(days_back=90, expiry_days=0)

        first.refresh_from_db()
        self.assertTrue(first.paid)
        self.assertEqual(ReconciledTransaction.objects.get(transaction_id='55001').expediture_id, first.id)

        second = self._paid_expenditure(accounting_info='3134f', amount=Decimal('300.00'))
        report = FioPaymentManager().sync_transactions(days_back=90, expiry_days=0)

        second.refresh_from_db()
        self.assertFalse(second.paid, 'the same transaction must not pay a second expenditure')
        self.assertEqual(report['marked_paid'], 0)

    @patch('tracker.fio.requests.get')
    def test_sync_records_the_transaction_it_used(self, mock_get):
        exp = self._paid_expenditure(accounting_info='3134g', amount=Decimal('1200.00'))

        mock_get.return_value = self._fio_response(
            self._fio_transaction(
                -1200.0, 'WMCZ ticket #3134g', transaction_id='55002', date='2026-09-04+0200',
            )
        )

        FioPaymentManager().sync_transactions(days_back=90, expiry_days=0)

        record = ReconciledTransaction.objects.get(transaction_id='55002')
        self.assertEqual(record.expediture_id, exp.id)
        self.assertEqual(record.amount, Decimal('1200.00'))
        self.assertEqual(record.date, datetime.date(2026, 9, 4))
        self.assertEqual(record.account, '2000145399/2010')
        self.assertIn('WMCZ ticket #3134g', record.reference)

    @patch('tracker.fio.requests.get')
    def test_sync_still_needs_the_target_account_without_an_order(self, mock_get):
        # Dropping the ImportInfo filter must not let the reference alone
        # decide. The amount and the target account still have to agree.
        exp = self._paid_expenditure(accounting_info='3134h', amount=Decimal('300.00'))

        mock_get.return_value = self._fio_response(
            self._fio_transaction(
                -300.0, 'WMCZ ticket #3134h', account='987654321', bank='0800', transaction_id='55003',
            )
        )

        report = FioPaymentManager().sync_transactions(days_back=90, expiry_days=0)

        exp.refresh_from_db()
        self.assertFalse(exp.paid)
        self.assertEqual(report['marked_paid'], 0)

    @patch('tracker.fio.requests.get')
    def test_sync_matches_an_expenditure_with_no_payment_data(self, mock_get):
        # An operator can pay an expenditure by hand in internet banking. The
        # expenditure then keeps no payment data, and so we have no account to
        # compare. The reference and the amount must decide alone, or the sync
        # can never reconcile such a payment.
        exp = Expediture.objects.create(
            ticket=self.ticket,
            description='no payment info',
            amount=Decimal('300.00'),
            payment_type=PaymentType.BANK_TRANSFER,
            accounting_info='3134i',
        )

        mock_get.return_value = self._fio_response(
            self._fio_transaction(-300.0, 'WMCZ ticket #3134i', transaction_id='55004')
        )

        report = FioPaymentManager().sync_transactions(days_back=90, expiry_days=0)

        exp.refresh_from_db()
        self.assertTrue(exp.paid)
        self.assertEqual(report['marked_paid'], 1)

    @patch('tracker.fio.requests.get')
    def test_sync_matches_an_expenditure_with_a_blank_account(self, mock_get):
        # Payment data can exist and still name no account. That is the same
        # lack of evidence as no payment data at all.
        exp = Expediture.objects.create(
            ticket=self.ticket,
            description='blank account',
            amount=Decimal('300.00'),
            payment_type=PaymentType.BANK_TRANSFER,
            accounting_info='3134m',
            payment_info=PaymentInfo.objects.create(account_number=''),
        )

        mock_get.return_value = self._fio_response(
            self._fio_transaction(-300.0, 'WMCZ ticket #3134m', transaction_id='55011')
        )

        report = FioPaymentManager().sync_transactions(days_back=90, expiry_days=0)

        exp.refresh_from_db()
        self.assertTrue(exp.paid)
        self.assertEqual(report['marked_paid'], 1)

    @patch('tracker.fio.requests.get')
    def test_sync_needs_the_amount_when_no_account_is_known(self, mock_get):
        # An unknown account removes one piece of evidence. The amount is then
        # the only field left beside the reference, and so it must still agree.
        exp = Expediture.objects.create(
            ticket=self.ticket,
            description='no payment info, wrong amount',
            amount=Decimal('300.00'),
            payment_type=PaymentType.BANK_TRANSFER,
            accounting_info='3134k',
        )

        mock_get.return_value = self._fio_response(
            self._fio_transaction(-900.0, 'WMCZ ticket #3134k', transaction_id='55009')
        )

        report = FioPaymentManager().sync_transactions(days_back=90, expiry_days=0)

        exp.refresh_from_db()
        self.assertFalse(exp.paid)
        self.assertEqual(report['marked_paid'], 0)

    @patch('tracker.fio.requests.get')
    def test_sync_dry_run_writes_nothing(self, mock_get):
        exp = self._paid_expenditure(accounting_info='3134j', amount=Decimal('300.00'))
        expiring = self._imported_expenditure(accounting_info='3134k', order_number='999')
        expiring.import_info.due_date = datetime.date.today() - datetime.timedelta(days=5)
        expiring.import_info.save(update_fields=['due_date'])

        mock_get.return_value = self._fio_response(
            self._fio_transaction(-300.0, 'WMCZ ticket #3134j', transaction_id='55005')
        )

        report = FioPaymentManager().sync_transactions(days_back=90, expiry_days=0, dry_run=True)

        self.assertEqual(report['marked_paid'], 1)
        self.assertEqual(report['reverted'], 1)
        self.assertEqual(len(report['matches']), 1)
        self.assertIn(str(exp.id), report['matches'][0])

        exp.refresh_from_db()
        expiring.refresh_from_db()
        self.assertFalse(exp.paid)
        self.assertIsNotNone(expiring.import_info)
        self.assertFalse(ReconciledTransaction.objects.exists())

    @patch('tracker.fio.requests.get')
    def test_sync_dry_run_does_not_reuse_one_transaction(self, mock_get):
        # A dry run writes no paid flag, thus the run itself has to remember
        # which expenditure a transaction already took.
        self._paid_expenditure(accounting_info='3134l', amount=Decimal('300.00'))

        mock_get.return_value = self._fio_response(
            self._fio_transaction(-300.0, 'WMCZ ticket #3134l', transaction_id='55006'),
            self._fio_transaction(-300.0, 'WMCZ ticket #3134l', transaction_id='55007'),
        )

        report = FioPaymentManager().sync_transactions(days_back=90, expiry_days=0, dry_run=True)

        self.assertEqual(report['marked_paid'], 1)

    @patch('tracker.fio.requests.get')
    def test_sync_does_not_record_a_transaction_it_did_not_use(self, mock_get):
        # A transaction that pays nothing stays unrecorded, and so a later run
        # looks at it again. This is deliberate: the bank can pay before the
        # operator writes the expenditure in Tracker, thus the sync must not
        # spend a transaction that it cannot place yet.
        paid_already = self._paid_expenditure(accounting_info='3134f', amount=Decimal('300.00'))
        paid_already.paid = True
        paid_already.save(update_fields=['paid'])

        mock_get.return_value = self._fio_response(
            self._fio_transaction(-300.0, 'WMCZ ticket #3134f', transaction_id='90001')
        )

        report = FioPaymentManager().sync_transactions(days_back=400, expiry_days=0)

        self.assertEqual(report['marked_paid'], 0)
        self.assertFalse(ReconciledTransaction.objects.exists())

    @patch('tracker.fio.requests.get')
    def test_sync_does_not_match_reference_prefix(self, mock_get):
        # _get_payment_message() prefers accounting_info over the ticket id, so
        # pinning it keeps the references stable whatever the auto-increment ids are.
        short = self._imported_expenditure(accounting_info='1', order_number='999')
        long_ref = self._imported_expenditure(accounting_info='12', order_number='999')

        mock_get.return_value = self._fio_response(
            self._fio_transaction(-1000.0, 'WMCZ ticket #12', order_number='999')
        )

        report = FioPaymentManager().sync_transactions(days_back=14, expiry_days=0)

        short.refresh_from_db()
        long_ref.refresh_from_db()
        self.assertFalse(short.paid, 'ticket #1 must not be paid by ticket #12 transaction')
        self.assertTrue(long_ref.paid)
        self.assertEqual(report['marked_paid'], 1)

    @patch('tracker.fio.requests.get')
    def test_sync_refuses_to_guess_between_identical_orders(self, mock_get):
        first = self._imported_expenditure(accounting_info='40', order_number='777')
        second = self._imported_expenditure(accounting_info='41', order_number='777')

        # same amount, same target account, same batch, and a bank message that
        # identifies neither -- there is nothing left to tell them apart, so
        # marking either one would be a guess
        mock_get.return_value = self._fio_response(
            self._fio_transaction(-1000.0, '', order_number='777')
        )

        report = FioPaymentManager().sync_transactions(days_back=14, expiry_days=0)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertFalse(first.paid)
        self.assertFalse(second.paid)
        self.assertEqual(report['marked_paid'], 0)
        self.assertEqual(len(report['errors']), 1)

    @patch('tracker.fio.requests.get')
    def test_sync_matches_amount_that_is_not_binary_exact(self, mock_get):
        # Decimal('10.10') != 10.1, so comparing the model amount against the raw
        # JSON float drops most real amounts with cents
        exp = self._imported_expenditure(accounting_info='77', order_number='555', amount=Decimal('10.10'))

        mock_get.return_value = self._fio_response(
            self._fio_transaction(-10.1, 'WMCZ ticket #77', order_number='555')
        )

        report = FioPaymentManager().sync_transactions(days_back=14, expiry_days=0)

        exp.refresh_from_db()
        self.assertTrue(exp.paid)
        self.assertEqual(report['marked_paid'], 1)

    @patch('tracker.fio.requests.get')
    def test_sync_matches_amount_with_cents_without_order_number(self, mock_get):
        # Fio does not return the order number for every transaction. Then the
        # amount and the target account must confirm the message, and so the
        # amount decides. Decimal('10.10') != 10.1, thus a comparison against
        # the raw JSON float drops the transaction.
        exp = self._imported_expenditure(accounting_info='78', order_number='556', amount=Decimal('10.10'))

        mock_get.return_value = self._fio_response(
            self._fio_transaction(-10.1, 'WMCZ ticket #78')
        )

        report = FioPaymentManager().sync_transactions(days_back=14, expiry_days=0)

        exp.refresh_from_db()
        self.assertTrue(exp.paid)
        self.assertEqual(report['marked_paid'], 1)

    @patch('tracker.fio.requests.get')
    def test_sync_matches_card_amount_with_cents(self, mock_get):
        # A card payment never has an order number, and so the amount always
        # decides.
        card_exp = Expediture.objects.create(
            ticket=self.ticket,
            description='card payment with cents',
            amount=Decimal('10.10'),
            payment_type=PaymentType.CARD,
            accounting_info='88a'
        )

        mock_get.return_value = self._fio_response(
            self._fio_transaction(-10.1, 'WMCZ ticket #88a', account=None, bank=None)
        )

        report = FioPaymentManager().sync_transactions(days_back=14, expiry_days=0)

        card_exp.refresh_from_db()
        self.assertTrue(card_exp.paid)
        self.assertEqual(report['marked_paid'], 1)

    @patch('tracker.fio.requests.get')
    def test_sync_matches_card_reference_in_the_comment(self, mock_get):
        # A card transaction cannot carry a message for the recipient. Fio puts
        # the merchant and the date there, and the operator writes our
        # reference in the comment.
        card_exp = Expediture.objects.create(
            ticket=self.ticket,
            description='card payment',
            amount=Decimal('735.00'),
            payment_type=PaymentType.CARD,
            accounting_info='94j'
        )

        mock_get.return_value = self._fio_response(
            self._fio_transaction(
                -735.0,
                'Nakup: ROESEL, PRAHA, CZ, dne 21.9.2026, castka 735.00 CZK',
                account=None,
                bank=None,
                comment='WMCZ ticket #94j',
            )
        )

        report = FioPaymentManager().sync_transactions(days_back=14, expiry_days=0)

        card_exp.refresh_from_db()
        self.assertTrue(card_exp.paid)
        self.assertEqual(report['marked_paid'], 1)

    @patch('tracker.fio.requests.get')
    def test_sync_matches_transfer_reference_in_the_comment(self, mock_get):
        # Fio does not always return the message for the recipient. The comment
        # carries the same text, because _generate_xml() writes both. Leave out
        # the order number, or the batch alone confirms the transaction and the
        # comment decides nothing.
        exp = self._imported_expenditure(accounting_info='95', order_number='321')

        mock_get.return_value = self._fio_response(
            self._fio_transaction(-1000.0, None, comment='WMCZ ticket #95')
        )

        report = FioPaymentManager().sync_transactions(days_back=14, expiry_days=0)

        exp.refresh_from_db()
        self.assertTrue(exp.paid)
        self.assertEqual(report['marked_paid'], 1)

    @patch('tracker.fio.requests.get')
    def test_sync_does_not_match_a_comment_that_names_another_expenditure(self, mock_get):
        # The comment is a second place to read the reference, not a weaker one.
        # It must keep the same anchor as the message for the recipient.
        short = self._imported_expenditure(accounting_info='2', order_number='888')
        long_ref = self._imported_expenditure(accounting_info='21', order_number='888')

        mock_get.return_value = self._fio_response(
            self._fio_transaction(-1000.0, None, order_number='888', comment='WMCZ ticket #21')
        )

        report = FioPaymentManager().sync_transactions(days_back=14, expiry_days=0)

        short.refresh_from_db()
        long_ref.refresh_from_db()
        self.assertFalse(short.paid, 'ticket #2 must not be paid by a ticket #21 comment')
        self.assertTrue(long_ref.paid)
        self.assertEqual(report['marked_paid'], 1)

    @patch('tracker.fio.requests.get')
    def test_sync_uses_a_timeout(self, mock_get):
        mock_get.return_value = self._fio_response()

        FioPaymentManager().sync_transactions(days_back=14, expiry_days=0)

        self.assertEqual(mock_get.call_args.kwargs['timeout'], FioPaymentManager.HTTP_TIMEOUT)


@override_settings(FIO_API_TOKENS={'2000145399/2010': 'token_a', '2000145400/2010': 'token_b'})
class FioAccountFilterTests(TestCase):
    """The sync can read one account instead of every registered one."""

    ACCOUNT_A = '2000145399/2010'
    ACCOUNT_B = '2000145400/2010'

    def setUp(self):
        self.ticket_a = self._ticket('a', self.ACCOUNT_A)
        self.ticket_b = self._ticket('b', self.ACCOUNT_B)

    @staticmethod
    def _ticket(slug, source_bank_account):
        grant = Grant.objects.create(
            full_name=slug, short_name=slug, slug=slug, source_bank_account=source_bank_account,
        )
        topic = Topic.objects.create(name=f'topic {slug}', grant=grant)
        return Ticket.objects.create(name=f'T {slug}', topic=topic)

    @staticmethod
    def _expired_expenditure(ticket, accounting_info):
        """An expenditure whose Fio order is past its due date."""
        return Expediture.objects.create(
            ticket=ticket,
            description=f'expenditure {accounting_info}',
            amount=Decimal('1000.00'),
            payment_type=PaymentType.BANK_TRANSFER,
            accounting_info=accounting_info,
            payment_info=PaymentInfo.objects.create(account_number='123456789/0300'),
            import_info=ImportInfo.objects.create(
                order_number='999',
                due_date=datetime.date.today() - datetime.timedelta(days=5),
            ),
        )

    @staticmethod
    def _empty_response():
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"accountStatement": {"transactionList": {"transaction": []}}}
        return response

    @staticmethod
    def _requested_tokens(mock_get):
        return sorted(call.args[0].split('/')[6] for call in mock_get.call_args_list)

    @patch('tracker.fio.requests.get')
    def test_sync_reads_every_account_by_default(self, mock_get):
        mock_get.return_value = self._empty_response()

        FioPaymentManager().sync_transactions(days_back=14, expiry_days=0)

        self.assertEqual(self._requested_tokens(mock_get), ['token_a', 'token_b'])

    @patch('tracker.fio.requests.get')
    def test_sync_reads_only_the_selected_account(self, mock_get):
        mock_get.return_value = self._empty_response()

        FioPaymentManager().sync_transactions(days_back=14, expiry_days=0, accounts=[self.ACCOUNT_A])

        self.assertEqual(self._requested_tokens(mock_get), ['token_a'])

    @patch('tracker.fio.requests.get')
    def test_sync_reads_the_selected_accounts(self, mock_get):
        mock_get.return_value = self._empty_response()

        FioPaymentManager().sync_transactions(
            days_back=14, expiry_days=0, accounts=[self.ACCOUNT_B, self.ACCOUNT_A],
        )

        self.assertEqual(self._requested_tokens(mock_get), ['token_a', 'token_b'])

    @patch('tracker.fio.requests.get')
    def test_sync_adds_the_fio_bank_code_to_the_selected_account(self, mock_get):
        mock_get.return_value = self._empty_response()

        FioPaymentManager().sync_transactions(days_back=14, expiry_days=0, accounts=['2000145399'])

        self.assertEqual(self._requested_tokens(mock_get), ['token_a'])

    @patch('tracker.fio.requests.get')
    def test_sync_refuses_an_account_with_no_token(self, mock_get):
        with self.assertRaises(ValueError) as cm:
            FioPaymentManager().sync_transactions(days_back=14, expiry_days=0, accounts=['1111111111/2010'])

        self.assertIn('1111111111/2010', str(cm.exception))
        self.assertIn(self.ACCOUNT_A, str(cm.exception))
        mock_get.assert_not_called()

    @patch('tracker.fio.requests.get')
    def test_default_expires_the_orders_of_every_account(self, mock_get):
        mock_get.return_value = self._empty_response()
        expired_a = self._expired_expenditure(self.ticket_a, 'exp-a')
        expired_b = self._expired_expenditure(self.ticket_b, 'exp-b')

        report = FioPaymentManager().sync_transactions(days_back=14, expiry_days=0)

        self.assertEqual(report['reverted'], 2)
        expired_a.refresh_from_db()
        expired_b.refresh_from_db()
        self.assertIsNone(expired_a.import_info)
        self.assertIsNone(expired_b.import_info)

    @patch('tracker.fio.requests.get')
    def test_sync_expires_only_the_orders_of_the_selected_account(self, mock_get):
        # The bank can have paid the order on account B. A run that did not
        # read the statement of account B must not revert that order.
        mock_get.return_value = self._empty_response()
        expired_a = self._expired_expenditure(self.ticket_a, 'exp-a')
        expired_b = self._expired_expenditure(self.ticket_b, 'exp-b')

        report = FioPaymentManager().sync_transactions(
            days_back=14, expiry_days=0, accounts=[self.ACCOUNT_A],
        )

        self.assertEqual(report['reverted'], 1)
        expired_a.refresh_from_db()
        expired_b.refresh_from_db()
        self.assertIsNone(expired_a.import_info)
        self.assertIsNotNone(expired_b.import_info)


class PaymentServiceTests(TestCase):
    def setUp(self):
        self.grant = Grant.objects.create(full_name='g', short_name='g', slug='g')
        self.topic = Topic.objects.create(name='topic', grant=self.grant)
        self.ticket = Ticket.objects.create(name='T1', topic=self.topic)

    def test_revert_import(self):
        exp = Expediture.objects.create(ticket=self.ticket, description='Test Revert', amount=100)
        exp.import_info = ImportInfo.objects.create(order_number='12345')
        exp.save()

        result = PaymentService.revert_import(exp.id)
        self.assertTrue(result)

        exp.refresh_from_db()
        self.assertIsNone(exp.import_info)

        exp.paid = True
        exp.import_info = ImportInfo.objects.create(order_number='99999')
        exp.save()

        with self.assertRaises(ValueError):
            PaymentService.revert_import(exp.id)

        exp2 = Expediture.objects.create(ticket=self.ticket, description='Test No Import', amount=200)
        result2 = PaymentService.revert_import(exp2.id)
        self.assertFalse(result2)


class CommandFiosyncTests(TestCase):
    @patch('tracker.fio.FioPaymentManager.sync_transactions')
    def test_fiosync_command_output(self, mock_sync):
        mock_sync.return_value = {
            'marked_paid': 2,
            'reverted': 1,
            'errors': ['Fio API error timeout'],
            'matches': [],
            'dry_run': False,
        }

        out = io.StringIO()
        call_command('fiosync', days=10, expiry=3, stdout=out)
        output = out.getvalue()

        mock_sync.assert_called_once_with(days_back=10, expiry_days=3, dry_run=False, accounts=None)

        self.assertIn(
            'Starting Fio synchronization (accounts: all registered accounts, history: 10 days, '
            'expiry after: 3 days)...',
            output,
        )
        self.assertIn('Successfully matched and marked as PAID: 2 expenditures.', output)
        self.assertIn('Expired and reverted to WAITING: 1 expenditures.', output)
        self.assertIn('- Fio API error timeout', output)

    @patch('tracker.fio.FioPaymentManager.sync_transactions')
    def test_fiosync_command_dry_run(self, mock_sync):
        mock_sync.return_value = {
            'marked_paid': 1,
            'reverted': 0,
            'errors': [],
            'matches': ['2026-09-04 300.00 on 2000145399/2010 -> expenditure 7 (ticket 3134, faktura)'],
            'dry_run': True,
        }

        out = io.StringIO()
        call_command('fiosync', days=90, dry_run=True, stdout=out)
        output = out.getvalue()

        mock_sync.assert_called_once_with(days_back=90, expiry_days=0, dry_run=True, accounts=None)

        self.assertIn('Dry run. Nothing is written.', output)
        self.assertIn('-> expenditure 7 (ticket 3134, faktura)', output)
        self.assertIn('Would mark as PAID: 1 expenditures.', output)

    @patch('tracker.fio.FioPaymentManager.sync_transactions')
    def test_fiosync_command_account(self, mock_sync):
        mock_sync.return_value = {
            'marked_paid': 0,
            'reverted': 0,
            'errors': [],
            'matches': [],
            'dry_run': False,
        }

        out = io.StringIO()
        call_command('fiosync', '--account', '2000145399/2010', '--account', '2000145400', stdout=out)

        mock_sync.assert_called_once_with(
            days_back=14, expiry_days=0, dry_run=False, accounts=['2000145399/2010', '2000145400'],
        )
        self.assertIn('accounts: 2000145399/2010, 2000145400', out.getvalue())

    @override_settings(FIO_API_TOKENS={'2000145399/2010': 'mock_fio_token'})
    def test_fiosync_command_rejects_an_unknown_account(self):
        with self.assertRaises(CommandError) as cm:
            call_command('fiosync', '--account', '1111111111/2010', stdout=io.StringIO())

        self.assertIn('1111111111/2010', str(cm.exception))


class ExpeditureApiTests(TestCase):
    """The API must not be a way around the locks of the payment automation."""

    def setUp(self):
        self.password = 'secret'
        self.user = User.objects.create_user('apiuser', 'api@example.com', self.password)
        self.grant = Grant.objects.create(full_name='g', short_name='g', slug='g', source_bank_account='2000145399/2010')
        self.topic = Topic.objects.create(name='topic', grant=self.grant)
        self.ticket = Ticket.objects.create(name='T1', topic=self.topic, requested_user=self.user)
        self.expenditure = Expediture.objects.create(
            ticket=self.ticket,
            description='Platba faktury',
            amount=Decimal('1000.00'),
            payment_type=PaymentType.BANK_TRANSFER,
            payment_info=PaymentInfo.objects.create(account_number='123456789/0300'),
        )

    def _auth(self):
        """Use HTTP Basic, because it needs no CSRF token."""
        credentials = base64.b64encode(f'apiuser:{self.password}'.encode()).decode('ascii')
        return {'HTTP_AUTHORIZATION': f'Basic {credentials}'}

    def _detail_url(self, expenditure):
        return reverse('expediture-detail', kwargs={'pk': expenditure.id})

    def _mark_imported(self):
        self.expenditure.import_info = ImportInfo.objects.create(order_number='12345')
        self.expenditure.save(update_fields=['import_info'])

    def _patch(self, body):
        return self.client.patch(
            self._detail_url(self.expenditure),
            data=json.dumps(body),
            content_type='application/json',
            **self._auth()
        )

    def test_api_reads_an_expenditure_that_has_payment_details(self):
        # The API does not publish PaymentInfo and ImportInfo. A hyperlink to
        # them cannot resolve, thus these two fields must stay out of the API.
        self._mark_imported()

        response = self.client.get(self._detail_url(self.expenditure), **self._auth())

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('payment_info', response.json())
        self.assertNotIn('import_info', response.json())

    def test_api_refuses_to_change_an_imported_expenditure(self):
        self._mark_imported()

        response = self._patch({'amount': '9999.00'})

        self.assertEqual(response.status_code, 400)
        self.expenditure.refresh_from_db()
        self.assertEqual(self.expenditure.amount, Decimal('1000.00'))

    def test_api_cannot_clear_the_import_mark(self):
        # If the API clears the mark, the expenditure returns to the import
        # queue and the same order goes to the bank a second time.
        self._mark_imported()

        self._patch({'import_info': None})

        self.expenditure.refresh_from_db()
        self.assertIsNotNone(self.expenditure.import_info)
        self.assertEqual(self.expenditure.get_computed_state(), ExpenditureState.IMPORTED)

    def test_api_cannot_change_the_payment_type(self):
        response = self._patch({'payment_type': PaymentType.INTERNAL_TRANSFER})

        self.assertEqual(response.status_code, 200)
        self.expenditure.refresh_from_db()
        self.assertEqual(self.expenditure.payment_type, PaymentType.BANK_TRANSFER)

    def test_api_cannot_link_another_expenditure(self):
        # mark_paid() marks the linked expenditure as paid too. A link that a
        # user makes can thus mark the expenditure of another ticket as paid.
        other = Expediture.objects.create(ticket=self.ticket, description='other', amount=Decimal('5.00'))

        self._patch({'linked_expenditure': self._detail_url(other)})

        self.expenditure.refresh_from_db()
        self.assertIsNone(self.expenditure.linked_expenditure)

    def test_api_cannot_set_the_source_account(self):
        # The source account tells the Fio import which account pays.
        response = self._patch({'source_account': '2000145400/2010'})

        self.assertEqual(response.status_code, 200)
        self.expenditure.refresh_from_db()
        self.assertEqual('', self.expenditure.source_account)

    def test_api_cannot_set_the_cofinancing_note(self):
        # Only the admin explains a co-financing.
        response = self._patch({'cofinancing_note': 'Reason'})

        self.assertEqual(response.status_code, 200)
        self.expenditure.refresh_from_db()
        self.assertEqual('', self.expenditure.cofinancing_note)

    def test_api_cannot_delete_a_paid_expenditure(self):
        self.expenditure.paid = True
        self.expenditure.save(update_fields=['paid'])

        response = self.client.delete(self._detail_url(self.expenditure), **self._auth())

        self.assertEqual(response.status_code, 403)
        self.assertTrue(Expediture.objects.filter(id=self.expenditure.id).exists())


class GlobalTicketImportViewTests(TestCase):
    """The import overview must show only the tickets that still wait for a payment."""

    def setUp(self):
        self.grant = Grant.objects.create(full_name='g', short_name='g', slug='g')
        self.topic = Topic.objects.create(name='topic', grant=self.grant)

        self.user = User.objects.create_user(username='accountant', password='pass')
        ticket_type = ContentType.objects.get_for_model(Ticket)
        self.user.user_permissions.add(
            Permission.objects.get(content_type=ticket_type, codename='import_expenditures')
        )
        self.client.login(username='accountant', password='pass')

    def _ticket_with_expenditure(self, name):
        ticket = Ticket.objects.create(name=name, topic=self.topic)
        Expediture.objects.create(ticket=ticket, description='e', amount=100)
        return ticket

    def _listed_ticket_ids(self):
        response = self.client.get(reverse('global_expediture_import'))
        self.assertEqual(response.status_code, 200)
        return [summary['ticket'].id for summary in response.context['ticket_summaries']]

    def test_open_ticket_is_listed(self):
        ticket = self._ticket_with_expenditure('open')
        self.assertEqual(self._listed_ticket_ids(), [ticket.id])

    def test_closed_ticket_is_not_listed(self):
        ticket = self._ticket_with_expenditure('closed')
        ticket.add_acks('close')
        self.assertEqual(self._listed_ticket_ids(), [])

    def test_archived_ticket_is_not_listed(self):
        ticket = self._ticket_with_expenditure('archived')
        ticket.add_acks('archive')
        self.assertEqual(self._listed_ticket_ids(), [])

    def test_historical_ticket_is_not_listed(self):
        ticket = self._ticket_with_expenditure('historical')
        ticket.imported = True
        ticket.save()
        self.assertEqual(self._listed_ticket_ids(), [])

    def _cofinancing(self, source_ticket=None, source_account=None):
        """Make a co-financing and give the ticket that receives it."""
        Grant.objects.filter(id=self.grant.id).update(source_bank_account='2000145399/2010')
        ticket = Ticket.objects.create(name='target', topic=self.topic)
        income = Expediture.objects.create(ticket=ticket, description='income', amount=0, payment_type=PaymentType.INCOME)
        PaymentService.process_cofinancing_link(income, source_ticket, source_account, 500)
        return ticket

    def test_cofinancing_from_account_is_ready(self):
        ticket = self._cofinancing(source_account='2000145401/2010')

        response = self.client.get(reverse('global_expediture_import'))

        summaries = response.context['ticket_summaries']
        self.assertEqual([ticket.id], [summary['ticket'].id for summary in summaries])
        self.assertEqual(1, summaries[0]['ready_count'])
        self.assertEqual(1, response.context['ready_expenditures_count'])

    def test_internal_transfer_without_link_is_missing_data(self):
        ticket = Ticket.objects.create(name='orphan', topic=self.topic)
        Expediture.objects.create(ticket=ticket, description='e', amount=100, payment_type=PaymentType.INTERNAL_TRANSFER)

        response = self.client.get(reverse('global_expediture_import'))

        summaries = response.context['ticket_summaries']
        self.assertEqual([ticket.id], [summary['ticket'].id for summary in summaries])
        self.assertEqual(0, summaries[0]['ready_count'])
        self.assertEqual(1, summaries[0]['missing_count'])

    def test_cofinancing_from_ticket_lists_only_the_transfer(self):
        source = Ticket.objects.create(name='source', topic=self.topic)
        self._cofinancing(source_ticket=source)

        self.assertEqual([source.id], self._listed_ticket_ids())

    def test_ticket_import_offers_cofinancing_from_account(self):
        ticket = self._cofinancing(source_account='2000145401/2010')

        response = self.client.get(reverse('ticket_expediture_import', kwargs={'ticket_id': ticket.id}))

        self.assertEqual(200, response.status_code)
        self.assertEqual(
            [PaymentType.INCOME],
            [exp.payment_type for exp in response.context['ready_expenditures']],
        )
