"""PostHog SMS reminders: consent gating, phone rules, event contract and idempotency.

No network: transports are fakes and socket connects raise. The capture request follows PostHog's
capture API (``/capture/`` with ``api_key``, ``event``, ``distinct_id``, ``uuid``); nothing here
has been checked against a real PostHog project or a real text message.
"""
import socket

import pytest

from tests.test_native_integrations import Fake, body
from webinars import native_integrations as ni
from webinars.models import Destination
from webinars.native_providers import posthog_sms

pytestmark = pytest.mark.django_db

KEY = "phc_ProjectApiKeyNotReal0123456789"
URL = "https://us.i.posthog.com/capture/"
PHONE = "+15555550123"
SMS = {"native_provider": "posthog_sms", "native_region": "us", "native_api_key": KEY, "native_processing_ack": "confirmed"}
KW = dict(event_types=["reminder.due"], allowed_groups=list(Destination.GROUPS), required_consents=["sms"])
DELIVERY_ID = ni.SAMPLE_BODY["delivery_metadata"]["deliveryId"]


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(autouse=True)
def public_urls(settings):
    settings.PUBLIC_BASE_URL = "https://webinars.example.com"
    settings.PUBLIC_EVENT_URL_TEMPLATE = ""


def sms_body(phone=PHONE, sms=True, status="registered", **occurrence):
    b = body(org_ids=())
    b["profile"] = {**b["profile"], "phone": phone} if phone else dict(b["profile"])
    b["consents"] = {"sms": {"granted": sms}}
    b["registration"] = {**b["registration"], "status": status}
    b["event"]["slug"] = "sample-webinar"
    b["event"]["occurrence"].update({"startsAt": "2026-11-03T14:00:00Z", "timezone": "Europe/London", **occurrence})
    return b


def run(creds=SMS, b=None, event_type="reminder.due"):
    fake = Fake()
    return ni.execute("posthog_sms", creds, b if b is not None else sms_body(), event_type, fake.ctx()), fake


def test_registered_with_its_own_events_and_groups():
    assert dict(ni.PROVIDER_CHOICES)["posthog_sms"] == "PostHog SMS reminders"
    assert ni.REGISTRY["posthog_sms"] is posthog_sms and ni.HOSTS["posthog_sms"] == {"us": "us.i.posthog.com", "eu": "eu.i.posthog.com"}
    assert ni.supported_event_types("posthog_sms") == ("reminder.due",)
    assert {"profile", "consents"} <= set(ni.required_groups("posthog_sms"))
    assert ni.secrets_set(SMS, "posthog_sms") == {"api_key": True} and KEY not in repr(ni.config_of(SMS, "posthog_sms"))


def test_valid_config_always_requires_sms_consent():
    assert ni.validate("posthog_sms", SMS, **KW) == {}
    assert "required_consents" in ni.validate("posthog_sms", SMS, **{**KW, "required_consents": []})
    assert "required_consents" in ni.validate("posthog_sms", SMS, **{**KW, "required_consents": ["analytics"]})
    assert "event_types" in ni.validate("posthog_sms", SMS, **{**KW, "event_types": ["registration.created"]})
    groups = [g for g in Destination.GROUPS if g != "consents"]
    assert "allowed_groups" in ni.validate("posthog_sms", SMS, **{**KW, "allowed_groups": groups})
    assert ni.check_send_policy("posthog_sms", SMS, Destination(**KW)) is None


@pytest.mark.parametrize("key", ["native_api_key", "native_processing_ack"])
def test_required_fields(key):
    creds = {k: v for k, v in SMS.items() if k != key}
    assert f"native-{key[len('native_'):]}" in ni.validate("posthog_sms", creds, **KW)


def test_reminder_becomes_one_capture_event():
    outcome, fake = run()
    assert outcome.kind == "delivered"
    [call] = fake.calls
    assert call["method"] == "POST" and call["url"] == URL
    sent = call["json"]
    assert sent["api_key"] == KEY and sent["event"] == "sms_reminder_due"
    assert sent["distinct_id"] == "person@example.com"
    props = sent["properties"]
    assert props["phone"] == PHONE and props["session_title"] == "Sample webinar"
    assert props["starts_at_text"] == "Tue 3 Nov 2026, 14:00 GMT"
    assert props["join_url"].startswith("https://")
    assert props["first_name"] == "Sample"


def test_uuid_is_stable_per_delivery_so_retries_dedupe():
    a = run()[1].calls[0]["json"]["uuid"]
    b = run()[1].calls[0]["json"]["uuid"]
    assert a == b == ni._stable_uuid(DELIVERY_ID, "sms-reminder")


def test_custom_event_name_and_bad_name():
    outcome, fake = run({**SMS, "native_event_name": "text_me"})
    assert fake.calls[0]["json"]["event"] == "text_me"
    outcome, fake = run({**SMS, "native_event_name": "bad name!"})
    assert (outcome.kind, outcome.error, fake.calls) == ("dead", "native_config_invalid", [])


@pytest.mark.parametrize("b,reason", [
    (sms_body(sms=False), "native_sms_consent_missing"),
    (sms_body(phone=None), "native_no_phone"),
    (sms_body(phone="5555550123"), "native_no_phone"),
    (sms_body(phone="+0123456789"), "native_no_phone"),
    (sms_body(status="cancelled"), "native_registration_not_active"),
])
def test_skips_without_consent_phone_or_active_registration(b, reason):
    outcome, fake = run(b=b)
    assert (outcome.kind, outcome.error, fake.calls) == ("cancelled", reason, [])


def test_missing_consents_group_is_never_a_grant():
    b = sms_body()
    del b["consents"]
    outcome, fake = run(b=b)
    assert (outcome.kind, outcome.error, fake.calls) == ("cancelled", "native_sms_consent_missing", [])


def test_other_events_are_not_texted():
    outcome, fake = run(event_type="registration.created")
    assert (outcome.kind, outcome.error, fake.calls) == ("cancelled", "native_event_unsupported", [])


def test_unverified_identity_is_skipped():
    b = sms_body()
    b["identity"]["verified"] = False
    outcome, fake = run(b=b)
    assert outcome.kind == "cancelled" and fake.calls == []


def test_preview_is_redacted():
    calls, refusal = ni._preview("posthog_sms", SMS, "reminder.due")
    assert refusal is None and calls[0]["body"]["api_key"] == ni.REDACTED
    assert calls[0]["body"]["properties"]["phone"] == "+15555550123"


# --- end to end: scheduler -> outbox -> adapter ------------------------------------


def _sms_destination():
    from tests.conftest import make_destination
    from webinars.crypto import encrypt_secret
    import json

    return make_destination(
        event_types=("reminder.due",),
        url="https://us.i.posthog.com",
        credentials_encrypted=encrypt_secret(json.dumps(SMS)),
        required_consents=["sms"],
    )


def _registrant(occurrence, granted=True):
    import uuid

    from tests.conftest import make_person, make_registration
    from webinars.models import ConsentRecord

    person = make_person(email=f"ada{uuid.uuid4().hex[:6]}@example.com", first_name="Ada", phone=PHONE)
    ConsentRecord.objects.create(person=person, purpose="sms", granted=granted, disclosure_version="sms-v1", phone_snapshot=PHONE)
    return make_registration(occurrence, person=person)


def _enqueue(registration):
    from django.db import transaction
    from webinars import outbox

    with transaction.atomic():
        return outbox.enqueue_event("reminder.due", registration=registration, occurrence=registration.occurrence)


def test_consented_registrant_gets_a_reminder_message_the_adapter_accepts(occurrence):
    _sms_destination()
    [msg] = _enqueue(_registrant(occurrence))
    assert msg.payload["profile"]["phone"] == PHONE and msg.payload["consents"]["sms"]["granted"] is True
    outcome, fake = run(b=msg.payload)
    assert outcome.kind == "delivered" and fake.calls[0]["json"]["properties"]["phone"] == PHONE


def test_no_sms_consent_or_a_withdrawal_queues_nothing(occurrence):
    from django.utils import timezone
    from webinars.models import ConsentRecord

    _sms_destination()
    assert _enqueue(_registrant(occurrence, granted=False)) == []
    registration = _registrant(occurrence)
    registration.person.consents.update(withdrawn_at=timezone.now())
    assert _enqueue(registration) == []
    # A later STOP also wins over an earlier grant.
    other = _registrant(occurrence)
    ConsentRecord.objects.create(person=other.person, purpose="sms", granted=False, disclosure_version="sms-v1")
    assert _enqueue(other) == []
