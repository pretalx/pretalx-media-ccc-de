import datetime as dt

from django.dispatch import receiver
from django.urls import reverse
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _
from django_scopes import scope, scopes_disabled

from pretalx.agenda.signals import register_recording_provider
from pretalx.common.signals import activitylog_display, minimum_interval, periodic_task
from pretalx.event.models import Event
from pretalx.orga.signals import event_copy_data, nav_event_settings

from .recording import MediaCCCDe


@receiver(register_recording_provider, dispatch_uid="pretalx_media_ccc_de_provider")
def media_ccc_de_provider(sender, **kwargs):
    return MediaCCCDe(sender)


@receiver(periodic_task, dispatch_uid="pretalx_media_ccc_de_periodic_task")
@minimum_interval(minutes_after_success=60)
def gather_media_ccc_de_urls(sender, **kwargs):
    with scopes_disabled():
        active_events = Event.objects.with_plugin("pretalx_media_ccc_de")
    for event in active_events:
        with scope(event=event):
            if now().date() < event.date_from:
                continue
            if now().date() - event.date_to > dt.timedelta(days=7):
                continue
            MediaCCCDe(event).fill_recording_urls()


@receiver(nav_event_settings, dispatch_uid="pretalx_media_ccc_de_nav_event_settings")
def media_ccc_de_settings(sender, request, **kwargs):
    if not request.user.has_perm("event.update_event", request.event):
        return []
    return [
        {
            "label": "media.ccc.de",
            "url": reverse(
                "plugins:pretalx_media_ccc_de:settings",
                kwargs={"event": request.event.slug},
            ),
            "active": request.resolver_match.view_name
            == "plugins:pretalx_media_ccc_de:settings",
        }
    ]


@receiver(event_copy_data, dispatch_uid="media_ccc_de_copy_data")
def clear_copied_conference_id(sender, **kwargs):
    sender.settings.delete("media_ccc_de_id")


@receiver(activitylog_display, dispatch_uid="pretalx_media_ccc_de_activitylog_display")
def media_ccc_de_activitylog_display(sender, activitylog, **kwargs):
    return {
        "pretalx_media_ccc_de.settings.update": _(
            "The media.ccc.de settings have been modified."
        ),
        "pretalx_media_ccc_de.link.update": _(
            "The media.ccc.de recording URL has been modified."
        ),
    }.get(activitylog.action_type)
