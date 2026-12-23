"""
The work of the background jobs of the tracker.

The queue is django-background-tasks. The methods with the @background
decorator in tracker/models.py call these functions. Thus the names of the
jobs in the queue stay the same.
"""
from django.contrib.auth.models import User

from tracker.mediainfo import MediaInfoSync
from tracker.models import MediaInfo, Ticket


def update_mediainfo(ticket_id, user_id):
    """ Make sure that the MediaWiki page of each media has the correct template. """
    try:
        ticket = Ticket.objects.get(id=ticket_id)
        user = User.objects.get(id=user_id)
    except (Ticket.DoesNotExist, User.DoesNotExist):
        return
    MediaInfoSync(user).add_templates(ticket.mediainfo_set.all())


def update_media(ticket_id):
    """ Get the data of all the media of the ticket from MediaWiki. """
    try:
        ticket = Ticket.objects.get(id=ticket_id)
    except Ticket.DoesNotExist:
        return
    MediaInfoSync().refresh_ticket(ticket)

    # A user can remove the template from MediaWiki. Add it again.
    user_id = MediaInfo.get_maintenance_user_id()
    if user_id:
        Ticket._update_mediainfo(ticket.id, user_id)


def add_to_mediawiki(media_id, user_id):
    """ Add the template to the MediaWiki page of the media. """
    try:
        media = MediaInfo.objects.get(id=media_id)
        user = User.objects.get(id=user_id)
    except (MediaInfo.DoesNotExist, User.DoesNotExist):
        return
    MediaInfoSync(user).add_template_to_page(media)


def remove_from_mediawiki(media_id, user_id):
    """ Remove the template from the MediaWiki page with this page ID. """
    try:
        user = User.objects.get(id=user_id)
    except User.DoesNotExist:
        return
    MediaInfoSync(user).remove_template_from_page(media_id)
