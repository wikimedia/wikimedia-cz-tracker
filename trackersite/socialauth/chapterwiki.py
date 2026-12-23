"""
The login with the chapter wiki (wiki.wikimedia.cz).

The chapter wiki uses the OAuth extension of MediaWiki. Thus this backend is
the MediaWiki backend of social-core with a different name and URL.
"""

from django.conf import settings

from socialauth.providers import MediaWikiWithUA


def is_configured():
    """ Return True if the settings give an OAuth consumer of the chapter wiki. """
    key = getattr(settings, 'SOCIAL_AUTH_CHAPTERWIKI_KEY', None)
    secret = getattr(settings, 'SOCIAL_AUTH_CHAPTERWIKI_SECRET', None)
    return bool(key and secret)


class ChapterWiki(MediaWikiWithUA):
    """
    Handles the handshake with the chapter wiki and fetching of user data.
    """
    name = 'chapterwiki'
    URL = 'https://wiki.wikimedia.cz/mw/index.php'

    def setting(self, name, default=None):
        # The MediaWiki backend reads the URL of the wiki from MEDIAWIKI_URL.
        # For this backend, SOCIAL_AUTH_CHAPTERWIKI_URL gives the URL. Do not
        # use SOCIAL_AUTH_MEDIAWIKI_URL, which is the URL of the Wikimedia
        # login.
        if name == 'MEDIAWIKI_URL':
            return super().setting('URL', default=self.URL)
        return super().setting(name, default=default)
