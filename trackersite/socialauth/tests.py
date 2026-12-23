"""
Tests of the login with a Wikimedia account (the mediawiki backend) and with a
chapter wiki account (the chapterwiki backend).

The tests do not connect to a wiki. A fake HTTP adapter gives the answers of
the OAuth extension of MediaWiki.
"""
import re
import time
from html.parser import HTMLParser
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import jwt
import requests
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.test.client import Client
from django.urls import reverse
from social_django.models import UserSocialAuth

WIKIS = {
    'mediawiki': 'https://meta.wikimedia.org/w/index.php',
    'chapterwiki': 'https://wiki.wikimedia.cz/mw/index.php',
}
KEYS = {
    'mediawiki': 'mediawiki-consumer-key',
    'chapterwiki': 'chapterwiki-consumer-key',
}
SECRETS = {
    'mediawiki': 'mediawiki-consumer-secret-0123456789abcdef',
    'chapterwiki': 'chapterwiki-consumer-secret-0123456789abcdef',
}
ACCESS_TOKEN = {'oauth_token': 'access-token', 'oauth_token_secret': 'access-secret'}


class PostForms(HTMLParser):
    """ Find the forms that use POST, with their actions and hidden fields. """

    def __init__(self):
        super().__init__()
        self.forms = []
        self._form = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form' and (attrs.get('method') or '').lower() == 'post':
            self._form = {'action': attrs.get('action'), 'fields': {}}
            self.forms.append(self._form)
        elif tag == 'input' and attrs.get('type') == 'hidden' and self._form is not None:
            self._form['fields'][attrs.get('name')] = attrs.get('value')

    def handle_endtag(self, tag):
        if tag == 'form':
            self._form = None


@override_settings(
    SOCIAL_AUTH_MEDIAWIKI_KEY=KEYS['mediawiki'],
    SOCIAL_AUTH_MEDIAWIKI_SECRET=SECRETS['mediawiki'],
    SOCIAL_AUTH_MEDIAWIKI_URL=WIKIS['mediawiki'],
    SOCIAL_AUTH_CHAPTERWIKI_KEY=KEYS['chapterwiki'],
    SOCIAL_AUTH_CHAPTERWIKI_SECRET=SECRETS['chapterwiki'],
    SOCIAL_AUTH_CHAPTERWIKI_URL=WIKIS['chapterwiki'],
)
class WikiLoginTests(TestCase):
    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        # The wikis that got each request
        self.requested_wikis = []
        patcher = patch('requests.adapters.HTTPAdapter.send', new=self._send)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _send(self, request, **kwargs):
        """ Answer a request as the OAuth extension of MediaWiki does. """
        url = urlparse(request.url)
        wiki = '%s://%s%s' % (url.scheme, url.netloc, url.path)
        backends = [name for name, wiki_url in WIKIS.items() if wiki_url == wiki]
        if not backends:
            raise AssertionError('Unexpected request to %s' % request.url)
        backend = backends[0]
        self.requested_wikis.append(backend)

        title = parse_qs(url.query).get('title', [''])[0]
        if title == 'Special:OAuth/initiate':
            body = 'oauth_token=request-token&oauth_token_secret=request-secret&oauth_callback_confirmed=true'
        elif title == 'Special:Oauth/token':
            body = 'oauth_token=%(oauth_token)s&oauth_token_secret=%(oauth_token_secret)s' % ACCESS_TOKEN
        elif title == 'Special:OAuth/identify':
            authorization = request.headers['Authorization']
            if isinstance(authorization, bytes):
                authorization = authorization.decode()
            now = int(time.time())
            body = jwt.encode({
                'iss': 'https://%s' % url.netloc,
                'sub': '1234',
                'aud': KEYS[backend],
                'iat': now,
                'exp': now + 100,
                'nonce': re.search(r'oauth_nonce="([^"]+)"', authorization).group(1),
                'username': 'Wiki user',
                'editcount': 10,
                'confirmed_email': True,
                'blocked': False,
                'registered': '20200101000000',
                'groups': ['*', 'user'],
                'rights': ['read', 'edit'],
            }, SECRETS[backend], algorithm='HS256')
        else:
            raise AssertionError('Unexpected request to %s' % request.url)

        response = requests.Response()
        response.status_code = 200
        response._content = body.encode()
        response.encoding = 'utf-8'
        response.url = request.url
        response.request = request
        return response

    def start_login(self, page_url, backend):
        """
        Submit the form of the page that starts the login with the wiki.
        Return the hidden fields of the form.
        """
        content = self.client.get(page_url).content.decode()
        parser = PostForms()
        parser.feed(content)
        begin_url = reverse('social:begin', args=[backend])
        forms = [form for form in parser.forms if (form['action'] or '').split('?')[0] == begin_url]
        self.assertEqual(len(forms), 1, 'The page has no POST form that starts the login with %s' % backend)
        fields = forms[0]['fields']
        self.assertTrue(fields.get('csrfmiddlewaretoken'), 'The form has no CSRF token')

        response = self.client.post(forms[0]['action'], fields)

        # The tracker sends the user to the wiki to authorize the tracker.
        self.assertEqual(response.status_code, 302)
        location = urlparse(response['Location'])
        self.assertEqual('%s://%s%s' % (location.scheme, location.netloc, location.path), WIKIS[backend])
        self.assertEqual(parse_qs(location.query)['oauth_token'], ['request-token'])
        return fields

    def complete_login(self, backend):
        """ Come back from the wiki, as the wiki redirects the user. """
        return self.client.get(reverse('social:complete', args=[backend]), {
            'oauth_token': 'request-token',
            'oauth_verifier': 'verifier',
        })

    def test_new_user_logs_in_with_wikimedia_account(self):
        self.start_login(reverse('tracker_login'), 'mediawiki')
        response = self.complete_login('mediawiki')

        self.assertRedirects(response, '/account/register/details', fetch_redirect_response=False)
        social = UserSocialAuth.objects.get(provider='mediawiki')
        self.assertEqual(int(self.client.session['_auth_user_id']), social.user.id)
        self.assertEqual(social.uid, '1234')
        self.assertEqual(social.id_key, 'userID')
        # socialauth.api.MediaWiki uses these tokens to edit Commons.
        self.assertEqual(social.extra_data['access_token'], ACCESS_TOKEN)
        self.assertEqual(social.user.trackerprofile.mediawiki_username, 'Wiki user')
        self.assertEqual(set(self.requested_wikis), {'mediawiki'})

    def test_declined_login_is_not_a_server_error(self):
        self.start_login(reverse('tracker_login'), 'mediawiki')

        with self.assertLogs('social', level='WARNING'):
            response = self.client.get(reverse('social:complete', args=['mediawiki']), {
                'oauth_problem': 'user_refused',
            })

        self.assertGreaterEqual(response.status_code, 400)
        self.assertLess(response.status_code, 500)
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertFalse(UserSocialAuth.objects.exists())

    def test_register_page_starts_login_with_wikimedia_account(self):
        self.start_login(reverse('register'), 'mediawiki')

    def test_existing_user_logs_in_with_wikimedia_account(self):
        user = User.objects.create_user(username='foouser')
        UserSocialAuth.objects.create(user=user, provider='mediawiki', uid='1234', id_key='userID', extra_data={})

        self.start_login(reverse('tracker_login'), 'mediawiki')
        response = self.complete_login('mediawiki')

        self.assertRedirects(response, '/', fetch_redirect_response=False)
        self.assertEqual(int(self.client.session['_auth_user_id']), user.id)
        self.assertEqual(UserSocialAuth.objects.get(user=user).extra_data['access_token'], ACCESS_TOKEN)

    def test_user_links_chapter_account(self):
        user = User.objects.create_user(username='foouser')
        self.client.force_login(user)

        self.start_login(reverse('preferences'), 'chapterwiki')
        response = self.complete_login('chapterwiki')

        self.assertRedirects(response, reverse('preferences'), fetch_redirect_response=False)
        social = UserSocialAuth.objects.get(user=user, provider='chapterwiki')
        self.assertEqual(social.uid, '1234')
        self.assertEqual(social.id_key, 'userID')
        user.trackerprofile.refresh_from_db()
        self.assertEqual(user.trackerprofile.chapter_username, 'Wiki user')
        # The chapter wiki backend must not use the URL of the Wikimedia login.
        self.assertEqual(set(self.requested_wikis), {'chapterwiki'})

    def test_existing_user_logs_in_with_chapter_account(self):
        user = User.objects.create_user(username='foouser')
        UserSocialAuth.objects.create(user=user, provider='chapterwiki', uid='1234', id_key='userID', extra_data={})
        # No page of the tracker starts a login with the chapter wiki. Thus
        # send the request directly, without the CSRF check.
        self.client = Client()

        response = self.client.post(reverse('social:begin', args=['chapterwiki']))
        self.assertTrue(response['Location'].startswith(WIKIS['chapterwiki'] + '?'))
        response = self.complete_login('chapterwiki')

        self.assertRedirects(response, '/', fetch_redirect_response=False)
        self.assertEqual(int(self.client.session['_auth_user_id']), user.id)

    def test_invalid_tokens_page_starts_login_with_wikimedia_account(self):
        user = User.objects.create_user(username='foouser')
        self.client.force_login(user)

        fields = self.start_login(
            reverse('invalid_oauth_tokens', kwargs={'provider': 'mediawiki'}) + '?next=/tickets/', 'mediawiki')

        self.assertEqual(fields['next'], '/tickets/')

    def test_media_page_starts_login_with_wikimedia_account(self):
        # Without a connected Wikimedia account, the media page asks the user
        # to connect one.
        user = User.objects.create_user(username='foouser')
        self.client.force_login(user)

        fields = self.start_login(reverse('manage_media', kwargs={'ticket_id': 1}), 'mediawiki')

        self.assertEqual(fields['next'], reverse('manage_media', kwargs={'ticket_id': 1}))


@override_settings(SOCIAL_AUTH_CHAPTERWIKI_KEY=None, SOCIAL_AUTH_CHAPTERWIKI_SECRET=None)
class ChapterWikiNotConfiguredTests(TestCase):
    """ An instance without an OAuth consumer of the chapter wiki, such as tracker2. """

    def setUp(self):
        self.user = User.objects.create_user(username='foouser', password='foo')
        self.client.force_login(self.user)

    def test_preferences_do_not_offer_to_link_chapter_account(self):
        content = self.client.get(reverse('preferences')).content.decode()

        self.assertNotIn(reverse('social:begin', args=['chapterwiki']), content)
        self.assertIn(reverse('social:begin', args=['mediawiki']), content)

    def test_user_can_disconnect_chapter_account(self):
        UserSocialAuth.objects.create(user=self.user, provider='chapterwiki', uid='1234', id_key='userID', extra_data={})
        disconnect_url = reverse('social:disconnect', args=['chapterwiki'])

        content = self.client.get(reverse('preferences')).content.decode()
        self.assertIn(disconnect_url, content)

        response = self.client.post(disconnect_url + '?next=' + reverse('preferences'))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlparse(response['Location']).path, reverse('preferences'))
        self.assertFalse(UserSocialAuth.objects.filter(provider='chapterwiki').exists())
