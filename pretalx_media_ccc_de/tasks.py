import logging
from contextlib import suppress
from functools import cached_property

import urllib3
from django.core.exceptions import ValidationError
from django.db import transaction
from django_scopes import scope, scopes_disabled

from pretalx.celery_app import app
from pretalx.event.models import Event
from pretalx.submission.models import Submission

from .models import MediaCccDeLink

logger = logging.getLogger(__name__)


@app.task(name="pretalx_media_ccc_de.refresh_recording_urls")
def task_refresh_recording_urls(event_slug):
    try:
        with scopes_disabled():
            event = Event.objects.get(slug__iexact=event_slug)
    except Event.DoesNotExist:
        return

    with scope(event=event):
        if not event.settings.media_ccc_de_id:
            event.settings.media_ccc_de_id = event.slug

        response = urllib3.request(
            "GET",
            f"https://media.ccc.de/public/conferences/{event.settings.media_ccc_de_id}",
            timeout=30,
        )
        if response.status != 200:
            return

        try:
            structure = response.json()
        except ValueError:
            logger.warning(
                "media.ccc.de returned invalid JSON for event %s", event.slug
            )
            return
        if not isinstance(structure, dict):
            return
        submission_finder = SubmissionFinder(event)

        for api_data in structure.get("events", []):
            if not isinstance(api_data, dict) or not api_data.get("frontend_link"):
                continue
            try:
                with transaction.atomic():
                    store_recording(submission_finder, api_data)
            except (KeyError, IndexError, TypeError, ValueError, ValidationError):
                logger.warning(
                    "Skipping malformed media.ccc.de entry for event %s: %r",
                    event.slug,
                    api_data.get("guid"),
                )


def store_recording(submission_finder, api_data):
    submission = submission_finder.find(api_data)
    if submission:
        MediaCccDeLink.objects.update_or_create(
            submission=submission,
            defaults={
                "url": api_data["frontend_link"],
                "release_date": api_data["release_date"],
                "duration_seconds": api_data["duration"],
                "thumbnail_url": api_data["poster_url"],
            },
        )


class SubmissionFinder:
    def __init__(self, event):
        self.event = event

    def find(self, api_data):
        if (guid := api_data.get("guid")) and guid in self.submissions_by_uuid:
            return self.submissions_by_uuid[guid]

        if link := api_data.get("link"):
            with suppress(Submission.DoesNotExist):
                return Submission.objects.get(
                    event=self.event,
                    code__iexact=link.rstrip("/").rsplit("/", maxsplit=1)[-1],
                )
        with suppress(Submission.DoesNotExist):
            return Submission.objects.get(
                event=self.event, pk__iexact=api_data["slug"].split("-")[1]
            )
        with suppress(Submission.DoesNotExist):
            return Submission.objects.get(
                event=self.event, code__iexact=api_data["slug"].split("-")[1]
            )

    @cached_property
    def submissions_by_uuid(self):
        # UUIDs are a property of Slots, but are (currently) only generated from information about the
        # respective Submission (and pretalx instance)
        if not self.event.current_schedule:
            return {}
        slots = self.event.current_schedule.scheduled_talks
        return {str(slot.uuid): slot.submission for slot in slots}
