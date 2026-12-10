"""Offline contract tests: only an injected calendar receives requests."""
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from tests.conftest import JOIN_URL, WAITING_URL, make_registration
from webinars.models import Registration


class Calendar:
    key = 'mock-only'

    def __init__(self):
        self.posts = []
        self.pages = [[dict(id="gst-in", approval_status="approved", user_email="guest@example.org",
                            user_first_name="Ada", user_last_name="Lovelace")], []]

    def __call__(self, method, url, body, headers, *, allowed_hosts):
        url = urlsplit(url)
        assert url.hostname == 'public-api.luma.com' and url.hostname in allowed_hosts
        assert headers['x-luma-api-key'] == self.key
        if method == 'GET' and url.path.endswith('/api-keys/get-self'):
            result = {'scope': {'type': 'calendar', 'calendar': {'id': 'cal-test'}}}
        elif method == 'GET' and url.path.endswith('/guests/list'):
            q = parse_qs(url.query)
            assert q['event_id'] == ['evt-test']
            page = int(q.get('pagination_cursor', ['0'])[0])
            result = dict(entries=self.pages[page], has_more=page == 0, next_cursor='1')
        else:
            assert method == 'POST'
            path = url.path.removeprefix('/v1/events/')
            data = json.loads(body)
            self.posts.append((path, data))
            if path == 'guests/add':
                assert data['send_email'] is False
                for guest in data['guests']:
                    self.pages[-1].append(dict(id='gst-out', user_email=guest['email'], approval_status='approved'))
            result = {'create': {'id': 'evt-test'}, 'update': {}, 'guests/add': {'skipped': []},
                      'cancel/request': {'cancellation_token': 'test-token', 'is_paid': False}, 'cancel': {}}[path]
        return 200, json.dumps(result).encode(), None, False


@pytest.fixture
def enabled(occurrence, settings):
    settings.LUMA_OCCURRENCE_IDS = [str(occurrence.pk)]
    settings.LUMA_CALENDAR_ID = 'cal-test'
    settings.LUMA_API_KEY = 'mock-only'
    return occurrence


def test_disabled_missing_key_and_dry_run(occurrence, settings):
    from webinars.luma import sync
    settings.LUMA_OCCURRENCE_IDS = []
    assert sync(occurrence.pk, apply=True) == 'disabled'
    settings.LUMA_OCCURRENCE_IDS = [str(occurrence.pk)]
    settings.LUMA_API_KEY = ''
    call_command('sync_luma', str(occurrence.pk))
    with pytest.raises(CommandError, match='configuration'):
        call_command('sync_luma', str(occurrence.pk), apply=True)


def test_two_way_join_update_and_confirmed_cancel(enabled):
    from webinars.luma import sync
    local = make_registration(enabled)
    waiting = make_registration(enabled)
    api = Calendar()
    api.pages[1].append(dict(id='gst-wait', user_email=waiting.person.email, approval_status='waitlist'))
    def run(**kw):
        return sync(enabled.pk, transport=api, apply=True, **kw)
    run()
    assert Registration.objects.filter(occurrence=enabled, person__email='guest@example.org', person__first_name='Ada').exists()
    assert [p for p, _ in api.posts] == ['create', 'guests/add']
    create, added = [v for _, v in api.posts]
    assert create['name'] == enabled.event.public_title and create['timezone'] == enabled.timezone
    assert create['start_at'] == enabled.starts_at.isoformat() and create['end_at'] == enabled.ends_at.isoformat()
    assert create['description_md'] == enabled.event.summary
    assert JOIN_URL not in str(create) and WAITING_URL not in str(create)
    assert added['guests'] == [{'email': local.person.email, 'name': 'Pat'}]
    run()
    assert len(api.posts) == 2 and enabled.registrations.count() == 3
    enabled.event.summary = 'Changed'
    enabled.event.save()
    run()
    assert api.posts[-1][0] == 'update' and api.posts[-1][1]['description_md'] == 'Changed'
    enabled.status = 'cancelled'
    enabled.save()
    assert 'confirmation' in run() and api.posts[-1][0] == 'update'
    run(confirm_cancel='evt-test')
    assert [p for p, _ in api.posts[-2:]] == ['cancel/request', 'cancel']
    run(confirm_cancel='evt-test')
    assert len(api.posts) == 5


def test_erasure_before_export_is_acknowledged_does_not_reimport(enabled):
    from django.utils import timezone

    from webinars.luma import SyncError, sync
    reg = make_registration(enabled)
    api = Calendar()
    sync(enabled.pk, apply=True, transport=api)
    reg.person.email, reg.person.email_key, reg.person.erased_at = '', None, timezone.now()
    reg.person.save()
    with pytest.raises(SyncError, match='erased'):
        sync(enabled.pk, apply=True, transport=api)
    assert enabled.registrations.count() == 2


def test_wrong_calendar_rejected_before_writes(enabled, settings):
    from webinars.luma import SyncError, sync
    api = Calendar()
    settings.LUMA_CALENDAR_ID = 'cal-wrong'
    with pytest.raises(SyncError, match='scope'):
        sync(enabled.pk, apply=True, transport=api)
    assert not api.posts


def test_lost_create_response_never_creates_again(enabled):
    from webinars.luma import SyncError, sync
    api = Calendar()
    def uncertain(*args, **kwargs):
        result = api(*args, **kwargs)
        if args[1].endswith('/create'):
            raise TimeoutError
        return result
    with pytest.raises(SyncError):
        sync(enabled.pk, apply=True, transport=uncertain)
    with pytest.raises(SyncError, match='reconcile'):
        sync(enabled.pk, apply=True, transport=api)
    assert [p for p, _ in api.posts] == ['create']


# ---- studio: Connect > Luma and the session panel

STUDIO_KEY = 'secret-luma-key-0123456789'


@pytest.fixture
def studio_calendar(monkeypatch, db, settings):
    from webinars.hosting import base
    settings.LUMA_OCCURRENCE_IDS, settings.LUMA_API_KEY, settings.LUMA_CALENDAR_ID = [], '', ''
    cal = Calendar()
    cal.key = STUDIO_KEY
    monkeypatch.setattr(base, 'default_transport', cal)
    return cal


def _editor(client, django_user_model):
    from django.contrib.auth.models import Group

    from webinars.roles import EDITOR
    user = django_user_model.objects.create_user('ed', 'ed@example.com', 'x' * 20)
    user.groups.add(Group.objects.get_or_create(name=EDITOR)[0])
    other = client.__class__()
    other.force_login(user)
    return other


def test_settings_page_is_administrators_only_and_keeps_the_key_secret(admin_client, client, django_user_model, studio_calendar):
    from webinars.models import LumaCalendar
    assert _editor(client, django_user_model).get('/studio/luma/').status_code == 403
    assert 'studio/luma' in admin_client.get('/studio/').content.decode()
    r = admin_client.post('/studio/luma/', {'calendar_id': 'cal-test', 'api_key': STUDIO_KEY})
    assert r.status_code == 302
    row = LumaCalendar.objects.get()
    assert row.api_key_encrypted and STUDIO_KEY not in row.api_key_encrypted
    page = admin_client.get('/studio/luma/').content.decode()
    assert STUDIO_KEY not in page and 'cal-test' in page
    # Blank key keeps the stored one; a new calendar needs its own key.
    assert admin_client.post('/studio/luma/', {'calendar_id': 'cal-test', 'api_key': ''}).status_code == 302
    assert LumaCalendar.objects.get().api_key_encrypted
    assert admin_client.post('/studio/luma/', {'calendar_id': 'cal-other', 'api_key': ''}).status_code == 400
    assert admin_client.post('/studio/luma/', {'calendar_id': 'not-a-calendar', 'api_key': ''}).status_code == 400


def test_check_connection_reads_only(admin_client, studio_calendar):
    from webinars import luma
    from webinars.models import LumaCalendar
    luma.save_calendar(calendar_id='cal-test', api_key=STUDIO_KEY)
    assert admin_client.post('/studio/luma/check').status_code == 302
    assert LumaCalendar.objects.get().check_result == 'Connected to cal-test.'
    assert studio_calendar.posts == []
    luma.save_calendar(calendar_id='cal-wrong', api_key=STUDIO_KEY)
    assert luma.check_connection().startswith('Check failed')


def test_session_panel_switches_sync_on_and_runs_it(admin_client, studio_calendar, occurrence):
    from webinars import luma
    from webinars.models import LumaEventLink
    page = admin_client.get(f'/studio/sessions/{occurrence.pk}/').content.decode()
    assert 'Luma event' not in page  # hidden until a calendar is set up
    luma.save_calendar(calendar_id='cal-test', api_key=STUDIO_KEY)
    page = admin_client.get(f'/studio/sessions/{occurrence.pk}/').content.decode()
    assert 'Sync to Luma' in page
    assert admin_client.post(f'/studio/sessions/{occurrence.pk}/luma', {'action': 'enable'}).status_code == 302
    link = LumaEventLink.objects.get(pk=occurrence.pk)
    assert link.enabled and link.event_id == 'evt-test' and link.calendar_id == 'cal-test'
    assert link.synced_at and 'imported=1' in link.last_result and not link.last_error
    assert [p for p, _ in studio_calendar.posts][:1] == ['create']
    page = admin_client.get(f'/studio/sessions/{occurrence.pk}/').content.decode()
    assert 'evt-test' in page and 'Sync now' in page and 'Sessions syncing' not in page
    assert admin_client.post(f'/studio/sessions/{occurrence.pk}/luma', {'action': 'disable'}).status_code == 302
    assert luma.sync(occurrence.pk, apply=True) == 'disabled'
    assert LumaEventLink.objects.get(pk=occurrence.pk).event_id == 'evt-test'  # nothing removed


def test_session_actions_need_change_permission(client, django_user_model, studio_calendar, occurrence):
    from django.contrib.auth.models import Group

    from webinars import luma
    from webinars.roles import ANALYST
    luma.save_calendar(calendar_id='cal-test', api_key=STUDIO_KEY)
    user = django_user_model.objects.create_user('an', 'an@example.com', 'x' * 20)
    user.groups.add(Group.objects.get_or_create(name=ANALYST)[0])
    client.force_login(user)
    assert client.post(f'/studio/sessions/{occurrence.pk}/luma', {'action': 'enable'}).status_code == 403
    assert studio_calendar.posts == []


def test_sync_errors_are_recorded_and_unlock_is_admin_only(admin_client, client, django_user_model, studio_calendar, occurrence):
    from webinars import luma
    from webinars.models import LumaEventLink
    luma.save_calendar(calendar_id='cal-test', api_key=STUDIO_KEY)
    luma.enable(occurrence, True)
    LumaEventLink.objects.filter(pk=occurrence.pk).update(busy=True)
    admin_client.post(f'/studio/sessions/{occurrence.pk}/luma', {'action': 'sync'})
    assert 'reconcile' in LumaEventLink.objects.get(pk=occurrence.pk).last_error
    assert 'Unlock' in admin_client.get(f'/studio/sessions/{occurrence.pk}/').content.decode()
    assert _editor(client, django_user_model).post(f'/studio/sessions/{occurrence.pk}/luma', {'action': 'unlock'}).status_code == 403
    admin_client.post(f'/studio/sessions/{occurrence.pk}/luma', {'action': 'unlock'})
    assert not LumaEventLink.objects.get(pk=occurrence.pk).busy


def test_environment_settings_still_work_and_studio_takes_precedence(enabled, settings):
    from webinars import luma
    assert luma.credentials() == ('mock-only', 'cal-test', 'environment')
    assert luma.is_enabled(enabled.pk)
    luma.save_calendar(calendar_id='cal-studio', api_key=STUDIO_KEY)
    assert luma.credentials() == (STUDIO_KEY, 'cal-studio', 'studio')


def test_describe_puts_guest_counts_into_words():
    from webinars.luma import describe
    assert describe('imported=1, exported=2, needs_review=0, matched=0') == 'Event up to date; guests: 1 brought in from Luma, 2 added to Luma'
    assert describe('imported=0, exported=0, needs_review=0, matched=3') == 'Event up to date; guests: 3 already on both lists'
    assert describe('cancelled') == 'cancelled'
