"""Offline contract tests: only an injected calendar receives requests."""
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from tests.conftest import JOIN_URL, WAITING_URL, make_registration
from webinars.models import Registration


class Calendar:
    def __init__(self):
        self.posts = []
        self.pages = [[dict(id="gst-in", approval_status="approved", user_email="guest@example.org",
                            user_first_name="Ada", user_last_name="Lovelace")], []]

    def __call__(self, method, url, body, headers, *, allowed_hosts):
        url = urlsplit(url)
        assert url.hostname == 'public-api.luma.com' and url.hostname in allowed_hosts
        assert headers['x-luma-api-key'] == 'mock-only'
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
