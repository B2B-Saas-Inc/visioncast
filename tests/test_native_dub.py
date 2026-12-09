"""Dub native adapter: RSVP leads, paid-ticket sales, click-id capture and consent.

No network: transports are fakes and socket connects raise. Request shapes follow Dub's track
lead / track sale references fetched 2026-12-09 (docs/native-integrations.md); nothing here has
been checked against a real Dub workspace.
"""
import copy
import json
import socket

import pytest

from tests.conftest import make_api_key, payload, post_registration
from tests.test_native_integrations import Fake, body
from tests.test_tickets import FakeStripe, _deliver, _event, _hold
from webinars import attribution
from webinars import native_integrations as ni
from webinars.models import Destination
from webinars.native_providers import dub

pytestmark = pytest.mark.django_db

HOST = "api.dub.co"
KEY = "dub_test_key_not_real_0123456789abcdef"
LEAD_URL = f"https://{HOST}/track/lead"
SALE_URL = f"https://{HOST}/track/sale"
CLICK = "cm3w8x2abcDEF123"
DUB = {
    "native_provider": "dub",
    "native_region": "global",
    "native_api_key": KEY,
    "native_processing_ack": "confirmed",
}
KW = dict(event_types=["registration.created"], allowed_groups=list(Destination.GROUPS), required_consents=["advertising"])
PERSON = ni.SAMPLE_BODY["identity"]["personId"]
TICKET = {"orderId": "11111111-2222-4333-8444-555555555555", "amountMinor": 2500, "currency": "usd", "status": "fulfilled",
          "mode": "live", "paidAt": "2026-01-01T12:00:00Z"}
METADATA = {
    "registrationId": ni.SAMPLE_BODY["registration"]["id"],
    "eventId": ni.SAMPLE_BODY["event"]["id"],
    "eventTitle": "Sample webinar",
    "occurrenceId": ni.SAMPLE_BODY["event"]["occurrence"]["id"],
    "startsAt": "2026-01-02T12:00:00Z",
}
CUSTOMER = {"customerExternalId": PERSON, "customerName": "Sample Person", "customerEmail": "person@example.com"}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)


def dub_body(click=CLICK, param=None, ticket=None, status="registered"):
    b = body(org_ids=())
    ids = {"dubClickId": click} if click else {}
    params = {"dub_id": param} if param else {}
    b["attribution"] = {"registrationTouch": {"identifiers": ids, "parameters": params}, "firstTouch": None}
    b["registration"] = {**b["registration"], "status": status}
    if ticket is not None:
        b["registration"]["ticket"] = ticket
    return b


def run(creds=DUB, b=None, event_type="registration.created"):
    fake = Fake()
    return ni.execute("dub", creds, b if b is not None else dub_body(), event_type, fake.ctx()), fake


# --- schema / settings ----------------------------------------------------------


def test_registered_and_offered():
    assert dict(ni.PROVIDER_CHOICES)["dub"] == "Dub"
    assert ni.REGISTRY["dub"] is dub and ni.HOSTS["dub"] == {"global": HOST} and HOST in ni.VENDOR_HOSTS
    assert ni.PROCESSING_ACK in ni.FIELDS["dub"]
    assert ni.supported_event_types("dub") == ("registration.created", "registration.updated")
    assert "attribution" in ni.required_groups("dub")
    assert ni.secrets_set(DUB, "dub") == {"api_key": True} and KEY not in repr(ni.config_of(DUB, "dub"))


def test_valid_config_needs_advertising_consent_and_attribution_group():
    assert ni.validate("dub", DUB, **KW) == {}
    assert "required_consents" in ni.validate("dub", DUB, **{**KW, "required_consents": []})
    assert "required_consents" in ni.validate("dub", DUB, **{**KW, "required_consents": ["analytics"]})
    groups = [g for g in Destination.GROUPS if g != "attribution"]
    assert "allowed_groups" in ni.validate("dub", DUB, **{**KW, "allowed_groups": groups})
    assert "event_types" in ni.validate("dub", DUB, **{**KW, "event_types": ["attendance.recorded"]})
    assert ni.check_send_policy("dub", DUB, Destination(**KW)) is None


@pytest.mark.parametrize("key", ["native_api_key", "native_processing_ack"])
def test_required_fields(key):
    creds = {k: v for k, v in DUB.items() if k != key}
    assert f"native-{key[len('native_'):]}" in ni.validate("dub", creds, **KW)


@pytest.mark.parametrize("key,value", [("native_send_sales", "yes"), ("native_send_customer_details", "1"), ("native_lead_event_name", "x" * 256)])
def test_bad_settings_refused(key, value):
    creds = {**DUB, key: value}
    assert f"native-{key[len('native_'):]}" in ni.validate("dub", creds, **KW)
    outcome, fake = run(creds)
    assert (outcome.kind, outcome.error, fake.calls) == ("dead", "native_config_invalid", [])


# --- request contract -------------------------------------------------------------


def test_free_rsvp_is_one_async_lead():
    outcome, fake = run()
    assert outcome.kind == "delivered"
    [lead] = fake.calls
    assert lead["method"] == "POST" and lead["url"] == LEAD_URL
    assert lead["headers"]["Authorization"] == f"Bearer {KEY}"
    assert lead["json"] == {"clickId": CLICK, "eventName": "Webinar RSVP", **CUSTOMER, "mode": "async", "metadata": METADATA}


def test_query_parameter_click_id_is_used_without_cookie():
    outcome, fake = run(b=dub_body(click=None, param="fromQuery_1"))
    assert outcome.kind == "delivered" and fake.calls[0]["json"]["clickId"] == "fromQuery_1"


def test_paid_live_ticket_is_lead_then_sale():
    outcome, fake = run(creds={**DUB, "native_lead_event_name": "Signed up", "native_sale_event_name": "Ticket"}, b=dub_body(ticket=TICKET))
    assert outcome.kind == "delivered"
    lead, sale = fake.calls
    assert lead["url"] == LEAD_URL and lead["json"]["mode"] == "wait" and lead["json"]["eventName"] == "Signed up"
    assert sale["url"] == SALE_URL
    assert sale["json"] == {
        **CUSTOMER, "amount": 2500, "currency": "usd", "eventName": "Ticket", "paymentProcessor": "stripe",
        "invoiceId": TICKET["orderId"], "metadata": METADATA,
    }


def test_paid_ticket_without_click_is_sale_only():
    outcome, fake = run(b=dub_body(click=None, ticket=TICKET))
    assert outcome.kind == "delivered" and [c["url"] for c in fake.calls] == [SALE_URL]


@pytest.mark.parametrize(
    "ticket",
    [
        {**TICKET, "mode": "test"},
        {**TICKET, "status": "refunded"},
        {**TICKET, "status": "refund_required"},
        {**TICKET, "amountMinor": 0},
        {**TICKET, "amountMinor": "2500"},
        {**TICKET, "currency": "dollars"},
        {**TICKET, "orderId": ""},
    ],
)
def test_unpaid_test_or_invalid_tickets_are_not_sales(ticket):
    outcome, fake = run(b=dub_body(ticket=ticket))
    assert outcome.kind == "delivered" and [c["url"] for c in fake.calls] == [LEAD_URL]
    assert fake.calls[0]["json"]["mode"] == "async"


def test_sales_can_be_turned_off_and_details_withheld():
    creds = {**DUB, "native_send_sales": "false", "native_send_customer_details": "false"}
    outcome, fake = run(creds, b=dub_body(ticket=TICKET))
    [lead] = fake.calls
    assert outcome.kind == "delivered" and lead["url"] == LEAD_URL
    assert "customerEmail" not in lead["json"] and "customerName" not in lead["json"]
    assert lead["json"]["customerExternalId"] == PERSON


@pytest.mark.parametrize("click", [None, "", "has space", "a/b", "x" * 129, "<script>"])
def test_no_valid_click_and_no_sale_is_skipped(click):
    outcome, fake = run(b=dub_body(click=click))
    assert (outcome.kind, outcome.error, fake.calls) == ("cancelled", "native_dub_click_id_missing", [])


def test_cancelled_registration_and_unverified_identity_skipped():
    outcome, fake = run(b=dub_body(status="cancelled"))
    assert outcome.kind == "cancelled" and fake.calls == []
    b = dub_body()
    b["identity"]["verified"] = False
    outcome, fake = run(b=b)
    assert (outcome.kind, outcome.error, fake.calls) == ("cancelled", "native_identity_unverified", [])


@pytest.mark.parametrize("status,kind", [(401, "dead"), (422, "dead"), (429, "retry"), (500, "retry")])
def test_vendor_errors(status, kind):
    fake = Fake(responses=[status])
    outcome = ni.execute("dub", DUB, dub_body(), "registration.created", fake.ctx())
    assert outcome.kind == kind


def test_preview_redacts_key_and_shows_lead_and_sale():
    calls = ni.preview("dub", DUB)
    assert [c["step"] for c in calls] == ["lead", "sale"]
    rendered = json.dumps(calls)
    assert KEY not in rendered and ni.REDACTED in rendered
    assert calls[0]["body"]["clickId"] == dub.SAMPLE_CLICK_ID and calls[1]["body"]["amount"] == 2500
    assert ni.preview_refusal("dub", DUB) is None
    # The shared sample is not changed for other providers.
    assert "attribution" not in ni.SAMPLE_BODY and "ticket" not in ni.SAMPLE_BODY["registration"]


# --- click-id capture -------------------------------------------------------------

GRANTED = {"advertising": {"granted": True}}


def test_clean_attribution_keeps_dub_click_id_only_with_advertising_consent():
    raw = {"parameters": {"dub_id": "q1"}, "identifiers": {"dub_id": "c1"}}
    kept = attribution.clean_attribution(raw, GRANTED)
    assert kept["identifiers"] == {"dubClickId": "c1"} and kept["parameters"] == {"dub_id": "q1"}
    assert attribution.clean_attribution({"identifiers": {"dubClickId": "c2"}}, GRANTED)["identifiers"] == {"dubClickId": "c2"}
    for consents in ({}, {"analytics": {"granted": True}}, {"advertising": {"granted": False}}):
        none = attribution.clean_attribution(raw, consents)
        assert none["identifiers"] == {} and "dub_id" not in none["parameters"]


def test_registration_stores_click_id_and_snapshot_carries_it(client, occurrence):
    from tests.conftest import make_destination
    from webinars.crypto import encrypt_secret
    from webinars.models import AttributionTouch, OutboxMessage

    make_destination(url=f"https://{HOST}", credentials_encrypted=encrypt_secret(json.dumps(DUB)), required_consents=["advertising"])
    b = payload(occurrence, consents={"advertising": {"granted": True}}, attribution={"identifiers": {"dubClickId": CLICK}})
    resp = post_registration(client, b, make_api_key(("proxy",)))
    assert resp.status_code == 201, resp.content
    touch = AttributionTouch.objects.get(touch_type="registration_touch")
    assert touch.identifiers == {"dubClickId": CLICK}
    [msg] = OutboxMessage.objects.filter(event_type="registration.created")
    assert dub.click_id(msg.payload) == CLICK
    assert msg.payload["registration"]["ticket"] is None


# --- paid tickets in the webhook snapshot -------------------------------------------


@pytest.fixture
def account(db):
    from webinars import payments

    return payments.save_account(mode="test", secret_key="sk_test_" + "a" * 24, webhook_secret="whsec_" + "b" * 24, enabled=True)


@pytest.fixture
def stripe(monkeypatch):
    from webinars import payments

    fake = FakeStripe()
    monkeypatch.setattr(payments, "stripe_request", fake)
    return fake


def test_fulfilled_ticket_is_in_registration_created_snapshot(client, occurrence, account, stripe):
    from tests.conftest import make_destination
    from webinars.models import OutboxMessage

    occurrence.ticket_price_minor = 2500
    occurrence.ticket_currency = "usd"
    occurrence.save()
    make_destination()
    _resp, order = _hold(client, occurrence)
    assert _deliver(client, _event(order)).status_code == 200
    order.refresh_from_db()
    assert order.status == "fulfilled"
    [msg] = OutboxMessage.objects.filter(event_type="registration.created")
    ticket = msg.payload["registration"]["ticket"]
    assert ticket["orderId"] == str(order.pk) and ticket["amountMinor"] == 2500 and ticket["currency"] == "usd"
    assert ticket["mode"] == "test" and ticket["paidAt"]
    # Test-mode money is never a Dub sale.
    assert dub.paid_ticket(copy.deepcopy(msg.payload)) is None
    live = copy.deepcopy(msg.payload)
    live["registration"]["ticket"]["mode"] = "live"
    assert dub.paid_ticket(live) == {"amount": 2500, "currency": "usd", "orderId": str(order.pk)}
