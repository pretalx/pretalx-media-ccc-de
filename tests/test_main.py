import datetime as dt
import types
from unittest.mock import MagicMock, patch

import pytest
from django.urls import reverse
from django.utils.timezone import now
from django_scopes import scope, scopes_disabled

from pretalx.common.models import ActivityLog
from pretalx.event.domain.event import copy_event_data, initialise_event
from pretalx.event.domain.plugins import enable_plugin
from pretalx.event.models import Event
from pretalx.person.enums import EmailVerificationState
from pretalx.person.models import User

from pretalx_media_ccc_de.forms import MediaCCCDeSettingsForm, MediaCCCDeUrlForm
from pretalx_media_ccc_de.models import MediaCccDeLink
from pretalx_media_ccc_de.recording import MediaCCCDe
from pretalx_media_ccc_de.signals import (
    gather_media_ccc_de_urls,
    media_ccc_de_activitylog_display,
    media_ccc_de_provider,
    media_ccc_de_settings,
)
from pretalx_media_ccc_de.tasks import SubmissionFinder, task_refresh_recording_urls

SETTINGS_URL_NAME = "plugins:pretalx_media_ccc_de:settings"


@pytest.mark.django_db
def test_orga_can_access_settings(orga_client, event):
    response = orga_client.get(
        reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug}), follow=True
    )
    assert response.status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize("user_kind", ("anonymous", "no_access", "reviewer"))
@pytest.mark.parametrize("method", ("get", "post"))
def test_settings_rejects_unauthorised(client, event, review_user, user_kind, method):
    if user_kind == "reviewer":
        client.force_login(review_user)
    elif user_kind == "no_access":
        client.force_login(
            User.objects.create_user(
                email="nobody@example.org",
                password="nobodypw1!",
                email_verification_state=EmailVerificationState.VERIFIED,
            )
        )
    response = getattr(client, method)(
        reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug}),
        {"media_ccc_de_id": "evil", "action": "save"},
    )
    if user_kind == "anonymous":
        assert response.status_code == 302
        assert "/login/" in response.url
    else:
        assert response.status_code == 404
    event.settings.flush()
    assert event.settings.media_ccc_de_id != "evil"


XSS = '"><script>alert(1)</script>'


@pytest.mark.django_db
def test_settings_help_text_escapes_media_ccc_de_id(event):
    event.settings.media_ccc_de_id = XSS
    form = MediaCCCDeSettingsForm(obj=event, attribute_name="settings")
    help_text = str(form.fields["media_ccc_de_id"].help_text)
    assert "<script>" not in help_text
    assert "&lt;script&gt;" in help_text


@pytest.mark.django_db
def test_url_form_help_text_escapes_stored_url(event, submission, schedule_with_talk):
    with scopes_disabled():
        MediaCccDeLink.objects.create(
            submission=submission, url=f"https://media.ccc.de/v/x{XSS}"
        )
    with scope(event=event):
        form = MediaCCCDeUrlForm(event=event)
    help_text = str(form.fields[f"video_id_{submission.code}"].help_text)
    assert "<script>" not in help_text
    assert "&lt;script&gt;" in help_text


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("view_name", "active"),
    ((SETTINGS_URL_NAME, True), ("orga:settings.event.view", False)),
)
def test_settings_nav_marks_active(orga_user, event, view_name, active):
    request = types.SimpleNamespace(
        user=orga_user,
        event=event,
        resolver_match=types.SimpleNamespace(view_name=view_name, url_name="settings"),
    )
    (entry,) = media_ccc_de_settings(None, request)
    assert entry["active"] is active


def _logs(event, action_type):
    with scopes_disabled():
        return list(
            ActivityLog.objects.filter(event=event, action_type=action_type)
            .select_related("event", "person")
            .order_by("pk")
        )


@pytest.mark.django_db
def test_settings_change_is_logged(orga_client, orga_user, event):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    orga_client.post(url, {"media_ccc_de_id": "my-conference", "action": "save"})
    orga_client.post(url, {"media_ccc_de_id": "my-conference", "action": "save"})
    (log,) = _logs(event, "pretalx_media_ccc_de.settings.update")
    assert log.person == orga_user
    assert log.is_orga_action
    assert log.data["changes"]["media_ccc_de_id"]["new"] == "my-conference"
    assert str(log.display) == "The media.ccc.de settings have been modified."
    other = types.SimpleNamespace(action_type="pretalx.event.update")
    assert media_ccc_de_activitylog_display(event, other) is None


@pytest.mark.django_db
def test_url_changes_are_logged(
    orga_client, orga_user, event, schedule_with_talk, submission
):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    field = f"video_id_{submission.code}"
    for value in ("https://media.ccc.de/v/a", "https://media.ccc.de/v/a", ""):
        orga_client.post(url, {"action": "urls", field: value})
    logs = _logs(event, "pretalx_media_ccc_de.link.update")
    assert [log.data["changes"]["url"] for log in logs] == [
        {"old": None, "new": "https://media.ccc.de/v/a"},
        {"old": "https://media.ccc.de/v/a", "new": None},
    ]
    assert all(log.person == orga_user for log in logs)
    assert logs[0].object_id == submission.pk
    assert str(logs[0].display) == "The media.ccc.de recording URL has been modified."


@pytest.mark.django_db
def test_orga_can_save_settings(orga_client, event):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    response = orga_client.post(
        url, {"media_ccc_de_id": "my-conference", "action": "save"}, follow=True
    )
    assert response.status_code == 200
    event.settings.flush()
    assert event.settings.media_ccc_de_id == "my-conference"


@pytest.mark.django_db
@patch("pretalx_media_ccc_de.recording.task_refresh_recording_urls")
def test_orga_can_regenerate(mock_task, orga_client, event):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    response = orga_client.post(
        url, {"media_ccc_de_id": event.slug, "action": "regenerate"}, follow=True
    )
    assert response.status_code == 200
    mock_task.apply_async.assert_called_once()


@pytest.mark.django_db
def test_orga_can_save_urls(orga_client, event, schedule_with_talk, submission):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    response = orga_client.post(
        url,
        {
            "action": "urls",
            f"video_id_{submission.code}": "https://media.ccc.de/v/test-talk",
        },
        follow=True,
    )
    assert response.status_code == 200
    with scopes_disabled():
        assert MediaCccDeLink.objects.filter(submission=submission).exists()
        assert (
            MediaCccDeLink.objects.get(submission=submission).url
            == "https://media.ccc.de/v/test-talk"
        )


@pytest.mark.django_db
def test_orga_can_clear_url(orga_client, event, schedule_with_talk, submission):
    with scopes_disabled():
        MediaCccDeLink.objects.create(
            submission=submission, url="https://media.ccc.de/v/old"
        )
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    response = orga_client.post(
        url, {"action": "urls", f"video_id_{submission.code}": ""}, follow=True
    )
    assert response.status_code == 200
    with scopes_disabled():
        assert not MediaCccDeLink.objects.filter(submission=submission).exists()


@pytest.mark.django_db
def test_settings_page_shows_url_form_with_schedule(
    orga_client, event, schedule_with_talk
):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    response = orga_client.get(url)
    assert response.status_code == 200
    assert "url_form" in response.context


@pytest.mark.django_db
def test_settings_page_no_url_form_without_schedule(orga_client, event):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    response = orga_client.get(url)
    assert response.status_code == 200
    assert "url_form" not in response.context or response.context["url_form"] is None


@pytest.mark.django_db
def test_media_ccc_de_link_iframe(submission):
    with scopes_disabled():
        link = MediaCccDeLink.objects.create(
            submission=submission, url="https://media.ccc.de/v/test-talk"
        )
    assert "iframe" in link.iframe
    assert "https://media.ccc.de/v/test-talk/oembed" in link.iframe


@pytest.mark.django_db
def test_media_ccc_de_link_iframe_escapes_url(submission):
    # The iframe markup is rendered with |safe on the public talk page, so the
    # url (organiser/feed-controlled) must be HTML-escaped at build time.
    with scopes_disabled():
        link = MediaCccDeLink.objects.create(
            submission=submission,
            url='https://media.ccc.de/x"></iframe><script>alert(1)</script',
        )
    iframe = link.iframe
    assert "<script>" not in iframe
    assert '"></iframe>' not in iframe
    assert "&lt;script&gt;" in iframe


@pytest.mark.django_db
def test_media_ccc_de_link_serialize(submission):
    with scopes_disabled():
        link = MediaCccDeLink.objects.create(
            submission=submission,
            url="https://media.ccc.de/v/test-talk",
            duration_seconds=1800,
        )
    data = link.serialize()
    assert data["submission"] == submission.code
    assert data["url"] == "https://media.ccc.de/v/test-talk"
    assert data["duration_seconds"] == 1800
    assert data["release_date"] is None


@pytest.mark.django_db
def test_recording_provider_get_recording_with_link(event, submission):
    with scopes_disabled():
        MediaCccDeLink.objects.create(
            submission=submission, url="https://media.ccc.de/v/test-talk"
        )
        submission = (
            type(submission)
            .objects.select_related("media_ccc_de_link")
            .get(pk=submission.pk)
        )
    provider = MediaCCCDe(event)
    with scope(event=event):
        result = provider.get_recording(submission)
    assert result is not None
    assert "iframe" in result
    assert result["csp_header"] == "https://media.ccc.de"


@pytest.mark.django_db
def test_recording_provider_get_recording_without_link(event, submission):
    with scope(event=event):
        provider = MediaCCCDe(event)
        result = provider.get_recording(submission)
        assert result is None


@pytest.mark.django_db
@patch("pretalx_media_ccc_de.tasks.urllib3.request")
def test_task_refresh_creates_links(mock_get, event, submission, schedule_with_talk):
    event.settings.media_ccc_de_id = "testconf"
    with scopes_disabled():
        slot = schedule_with_talk.talks.select_related("submission__event").first()
    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.json.return_value = {
        "events": [
            {
                "guid": str(slot.uuid),
                "frontend_link": "https://media.ccc.de/v/test-talk",
                "release_date": "2024-01-01T00:00:00Z",
                "duration": 1800,
                "poster_url": "https://media.ccc.de/thumb.jpg",
                "slug": "test-123",
            }
        ]
    }
    mock_get.return_value = mock_response
    task_refresh_recording_urls(event.slug)
    with scopes_disabled():
        assert MediaCccDeLink.objects.filter(submission=submission).exists()
        link = MediaCccDeLink.objects.get(submission=submission)
        assert link.url == "https://media.ccc.de/v/test-talk"
        assert link.duration_seconds == 1800


def _api_entry(**kwargs):
    return {
        "frontend_link": "https://media.ccc.de/v/test-talk",
        "release_date": "2024-01-01T00:00:00Z",
        "duration": 1800,
        "poster_url": "https://media.ccc.de/thumb.jpg",
        "link": "",
        **kwargs,
    }


@pytest.mark.django_db
@patch("pretalx_media_ccc_de.tasks.urllib3.request")
def test_task_refresh_skips_malformed_entries(
    mock_get, event, submission, schedule_with_talk
):
    event.settings.media_ccc_de_id = "testconf"
    mock_get.return_value = MagicMock(status=200)
    mock_get.return_value.json.return_value = {
        "events": [
            "not a dict",
            _api_entry(slug="nodash"),
            _api_entry(slug=f"talk-{submission.code}", duration="long"),
            {
                key: value
                for key, value in _api_entry(slug=f"talk-{submission.code}").items()
                if key != "release_date"
            },
            _api_entry(slug=f"talk-{submission.code}"),
        ]
    }
    task_refresh_recording_urls(event.slug)
    with scopes_disabled():
        link = MediaCccDeLink.objects.get(submission=submission)
    assert link.duration_seconds == 1800


@pytest.mark.django_db
@pytest.mark.parametrize("payload", (ValueError("not json"), ["a", "list"]))
@patch("pretalx_media_ccc_de.tasks.urllib3.request")
def test_task_refresh_handles_unexpected_response(mock_get, event, payload):
    mock_get.return_value = MagicMock(status=200)
    if isinstance(payload, Exception):
        mock_get.return_value.json.side_effect = payload
    else:
        mock_get.return_value.json.return_value = payload
    assert task_refresh_recording_urls(event.slug) is None


@pytest.mark.django_db
@patch("pretalx_media_ccc_de.tasks.urllib3.request")
def test_task_refresh_without_schedule(mock_get, event, submission):
    mock_get.return_value = MagicMock(status=200)
    mock_get.return_value.json.return_value = {
        "events": [_api_entry(guid="some-guid", slug=f"talk-{submission.code}")]
    }
    task_refresh_recording_urls(event.slug)
    with scopes_disabled():
        assert MediaCccDeLink.objects.filter(submission=submission).exists()


@pytest.mark.django_db
@patch("pretalx_media_ccc_de.tasks.urllib3.request")
def test_task_refresh_handles_missing_event(mock_get):
    task_refresh_recording_urls("nonexistent-event")
    mock_get.assert_not_called()


@pytest.mark.django_db
@patch("pretalx_media_ccc_de.tasks.urllib3.request")
def test_task_refresh_handles_api_error(mock_get, event):
    event.settings.media_ccc_de_id = "testconf"
    mock_response = MagicMock()
    mock_response.status = 404
    mock_get.return_value = mock_response
    result = task_refresh_recording_urls(event.slug)
    assert result is None


@pytest.mark.django_db
def test_submission_finder_by_link(event, submission, schedule_with_talk):
    with scope(event=event):
        finder = SubmissionFinder(event)
        api_data = {
            "link": f"https://example.com/talk/{submission.code}",
            "slug": "irrelevant-123",
        }
        result = finder.find(api_data)
    assert result == submission


@pytest.mark.django_db
def test_submission_finder_by_code_in_slug(event, submission, schedule_with_talk):
    with scope(event=event):
        finder = SubmissionFinder(event)
        api_data = {"slug": f"talk-{submission.code}", "link": ""}
        result = finder.find(api_data)
    assert result == submission


@pytest.mark.django_db
def test_submission_finder_no_match(event, submission, schedule_with_talk):
    with scope(event=event):
        finder = SubmissionFinder(event)
        api_data = {"slug": "talk-ZZZZZ", "link": ""}
        result = finder.find(api_data)
    assert result is None


@pytest.mark.django_db
def test_recording_provider_signal(event):
    result = media_ccc_de_provider(event)
    assert isinstance(result, MediaCCCDe)


@pytest.mark.django_db
@patch("pretalx_media_ccc_de.tasks.urllib3.request")
def test_task_refresh_sets_default_id(mock_get, event):
    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.json.return_value = {"events": []}
    mock_get.return_value = mock_response
    task_refresh_recording_urls(event.slug)
    event.settings.flush()
    assert event.settings.media_ccc_de_id == event.slug


@pytest.mark.django_db
def test_url_form_without_event_returns_early():
    form = MediaCCCDeUrlForm(event=None)
    assert not form.fields


@pytest.mark.django_db
def test_orga_save_urls_invalid_url(orga_client, event, schedule_with_talk, submission):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    response = orga_client.post(
        url, {"action": "urls", f"video_id_{submission.code}": "not a url"}, follow=True
    )
    assert response.status_code == 200
    with scopes_disabled():
        assert not MediaCccDeLink.objects.filter(submission=submission).exists()


@pytest.mark.django_db
@patch("pretalx_media_ccc_de.signals.MediaCCCDe")
def test_gather_calls_fill_for_active_event(mock_provider, event):
    gather_media_ccc_de_urls(sender=None)
    mock_provider.assert_called_once_with(event)
    mock_provider.return_value.fill_recording_urls.assert_called_once()


@pytest.mark.django_db
@patch("pretalx_media_ccc_de.signals.MediaCCCDe")
def test_gather_skips_event_without_plugin(mock_provider, event):
    with scopes_disabled():
        event.plugins = "media_ccc_de"
        event.save()
    gather_media_ccc_de_urls(sender=None)
    mock_provider.assert_not_called()


@pytest.mark.django_db
@patch("pretalx_media_ccc_de.signals.MediaCCCDe")
def test_gather_skips_future_event(mock_provider, event):
    with scopes_disabled():
        event.date_from = now().date() + dt.timedelta(days=1)
        event.save()
    gather_media_ccc_de_urls(sender=None)
    mock_provider.assert_not_called()


@pytest.mark.django_db
@patch("pretalx_media_ccc_de.signals.MediaCCCDe")
def test_gather_skips_long_finished_event(mock_provider, event):
    with scopes_disabled():
        today = now().date()
        event.date_from = today - dt.timedelta(days=40)
        event.date_to = today - dt.timedelta(days=37)
        event.save()
    gather_media_ccc_de_urls(sender=None)
    mock_provider.assert_not_called()


@pytest.mark.django_db
@patch("pretalx_media_ccc_de.tasks.urllib3.request")
def test_task_refresh_skips_unmatched_event(
    mock_get, event, submission, schedule_with_talk
):
    event.settings.media_ccc_de_id = "testconf"
    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.json.return_value = {
        "events": [
            {
                "guid": "no-match",
                "link": "",
                "slug": "talk-ZZZZZ",
                "frontend_link": "https://media.ccc.de/v/nope",
                "release_date": "2024-01-01T00:00:00Z",
                "duration": 1,
                "poster_url": "u",
            }
        ]
    }
    mock_get.return_value = mock_response
    task_refresh_recording_urls(event.slug)
    with scopes_disabled():
        assert not MediaCccDeLink.objects.filter(submission=submission).exists()


@pytest.mark.django_db
@patch("pretalx_media_ccc_de.tasks.urllib3.request")
def test_task_refresh_skips_events_without_frontend_link(
    mock_get, event, submission, schedule_with_talk
):
    event.settings.media_ccc_de_id = "testconf"
    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.json.return_value = {"events": [{"guid": "abc", "slug": "test-123"}]}
    mock_get.return_value = mock_response
    task_refresh_recording_urls(event.slug)
    with scopes_disabled():
        assert not MediaCccDeLink.objects.filter(submission=submission).exists()


def _copied_event(event, plugin):
    with scopes_disabled():
        new_event = Event.objects.create(
            name="Copied event",
            slug="copied",
            email="orga@orga.org",
            date_from=event.date_from + dt.timedelta(days=7),
            date_to=event.date_to + dt.timedelta(days=7),
            organiser=event.organiser,
        )
        initialise_event(new_event)
        enable_plugin(new_event, plugin)
        copy_event_data(event=new_event, source=event)
    return new_event


@pytest.mark.django_db
def test_event_copy_clears_conference_id(event):
    event.settings.media_ccc_de_id = "oldconf"
    new_event = _copied_event(event, "pretalx_media_ccc_de")
    assert new_event.settings.media_ccc_de_id is None
    assert event.settings.media_ccc_de_id == "oldconf"
