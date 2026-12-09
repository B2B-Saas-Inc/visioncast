"""Sponsor billing through Stripe invoices (webinars/sponsor_billing.py). Stripe is always mocked."""
import json
import uuid

import pytest
from django.core.exceptions import ValidationError

from tests.conftest import make_api_key
from tests.test_sponsors import client_for, make_sponsor, make_tier, user_with
from tests.test_tickets import SK, WHSEC, _deliver
from webinars import payments, sponsor_billing, sponsors
from webinars.models import AuditLog, Sponsor, SponsorInvoice

pytestmark = pytest.mark.django_db


class FakeStripe:
    """Answers like Stripe: one object per Idempotency-Key, ids from the step."""

    def __init__(self, overrides=None):
        self.calls = []
        self.overrides = dict(overrides or {})
        self.seen = {}

    def __call__(self, method, path, *, secret, form=None, idempotency_key=None):
        self.calls.append({"method": method, "path": path, "form": form or {}, "idem": idempotency_key})
        for fragment, responses in self.overrides.items():
            if fragment in path and responses:
                return responses.pop(0)
        if idempotency_key in self.seen:
            return self.seen[idempotency_key]
        n = len(self.seen)
        if path == "/v1/customers":
            result = ("ok", {"id": f"cus_{n}"})
        elif path == "/v1/invoices":
            result = ("ok", {"id": f"in_{n}"})
        elif path == "/v1/invoiceitems":
            result = ("ok", {"id": f"ii_{n}"})
        elif path.endswith("/finalize"):
            result = ("ok", {"id": path.split("/")[3], "amount_due": self.amount, "number": "INV-0001"})
        elif path.endswith("/send"):
            result = ("ok", {"id": path.split("/")[3], "amount_due": self.amount, "number": "INV-0001",
                             "hosted_invoice_url": "https://invoice.stripe.com/i/acct_1/test_x"})
        elif path.endswith("/void"):
            result = ("ok", {"id": path.split("/")[3], "status": "void"})
        else:
            result = ("failed", {"error": "http 404"})
        self.seen[idempotency_key] = result
        return result

    amount = 500000


@pytest.fixture
def account(db):
    return payments.save_account(mode="test", secret_key=SK, webhook_secret=WHSEC, enabled=True)


@pytest.fixture
def stripe(monkeypatch):
    fake = FakeStripe()
    monkeypatch.setattr(payments, "stripe_request", fake)
    return fake


@pytest.fixture
def es(event):
    sponsor = make_sponsor(contact_email="ap@acme.example.org", contact_name="Pat")
    return sponsors.attach(event, {"sponsor": sponsor.pk, "tier": make_tier().pk, "price_minor": 500000, "currency": "usd"})


def test_full_invoice_is_created_finalized_and_sent(account, stripe, es):
    invoice = sponsor_billing.create_invoice(es)
    assert (invoice.amount_minor, invoice.currency, invoice.status) == (500000, "usd", "draft")
    invoice = sponsor_billing.send_invoice(invoice)
    assert invoice.status == "open"
    assert invoice.number == "INV-0001" and invoice.hosted_invoice_url.startswith("https://invoice.stripe.com/")
    paths = [c["path"] for c in stripe.calls]
    assert paths == ["/v1/customers", "/v1/invoices", "/v1/invoiceitems",
                     f"/v1/invoices/{invoice.stripe_invoice_id}/finalize", f"/v1/invoices/{invoice.stripe_invoice_id}/send"]
    create = stripe.calls[1]["form"]
    assert create["collection_method"] == "send_invoice" and create["auto_advance"] == "false"
    assert create["pending_invoice_items_behavior"] == "exclude"
    assert create["metadata[sponsor_invoice_id]"] == str(invoice.pk)
    assert stripe.calls[0]["form"]["email"] == "ap@acme.example.org"
    assert all(c["idem"] for c in stripe.calls)
    assert Sponsor.objects.get(pk=es.sponsor_id).stripe_customer_id == "cus_0"
    assert AuditLog.objects.filter(action="sponsor_invoice.sent").exists()


def test_customer_is_reused_for_the_next_invoice(account, stripe, es):
    stripe.amount = 200000
    first = sponsor_billing.send_invoice(sponsor_billing.create_invoice(es, amount_minor=200000, kind="deposit"))
    second = sponsor_billing.send_invoice(sponsor_billing.create_invoice(es, amount_minor=200000, kind="installment"))
    assert first.status == second.status == "open"
    assert [c["path"] for c in stripe.calls].count("/v1/customers") == 1
    assert sponsor_billing.summary(es)["billedMinor"] == 400000
    assert sponsor_billing.summary(es)["remainingMinor"] == 100000


def test_invoices_cannot_exceed_the_agreed_price(account, stripe, es):
    sponsor_billing.create_invoice(es, amount_minor=400000, kind="deposit")
    with pytest.raises(ValidationError) as exc:
        sponsor_billing.create_invoice(es, amount_minor=200000)
    assert "amount_minor" in exc.value.message_dict
    with pytest.raises(ValidationError) as exc:
        sponsor_billing.create_invoice(es, amount_minor=1000, currency="eur")
    assert "currency" in exc.value.message_dict


def test_contact_email_required(account, stripe, event):
    es = sponsors.attach(event, {"sponsor": make_sponsor("nomail", name="No Mail").pk, "price_minor": 1000, "currency": "usd"})
    with pytest.raises(ValidationError) as exc:
        sponsor_billing.create_invoice(es)
    assert "contact_email" in exc.value.message_dict


def test_no_stripe_account_sends_nothing(stripe, es):
    with pytest.raises(sponsor_billing.BillingUnavailable):
        sponsor_billing.create_invoice(es)
    assert stripe.calls == []
    assert sponsor_billing.billing_problems()


def test_unknown_outcome_retries_with_the_same_keys(account, monkeypatch, es):
    fake = FakeStripe({"/v1/invoiceitems": [("unknown", {"error": "ReadTimeout"})]})
    monkeypatch.setattr(payments, "stripe_request", fake)
    invoice = sponsor_billing.send_invoice(sponsor_billing.create_invoice(es))
    assert invoice.status == "needs_reconciliation" and invoice.stripe_invoice_id
    first_item_key = fake.calls[-1]["idem"]
    invoice = sponsor_billing.send_invoice(invoice, retry=True)
    assert invoice.status == "open"
    paths = [c["path"] for c in fake.calls]
    assert paths.count("/v1/invoices") == 1  # never a second invoice
    item_calls = [c for c in fake.calls if c["path"] == "/v1/invoiceitems"]
    assert item_calls[1]["idem"] == first_item_key


def test_definitive_failure_retries_with_new_keys(account, monkeypatch, es):
    fake = FakeStripe({"/v1/customers": [("failed", {"error": "http 400"})]})
    monkeypatch.setattr(payments, "stripe_request", fake)
    invoice = sponsor_billing.send_invoice(sponsor_billing.create_invoice(es))
    assert invoice.status == "failed" and "customer" in invoice.last_error
    first_key = fake.calls[0]["idem"]
    invoice = sponsor_billing.send_invoice(invoice, retry=True)
    assert invoice.status == "open" and invoice.attempt == 2
    assert fake.calls[1]["idem"] != first_key


def test_open_invoice_cannot_be_sent_twice(account, stripe, es):
    invoice = sponsor_billing.send_invoice(sponsor_billing.create_invoice(es))
    with pytest.raises(ValidationError):
        sponsor_billing.send_invoice(invoice, retry=True)


def _invoice_event(invoice, etype="invoice.paid", **overrides):
    obj = {"object": "invoice", "id": invoice.stripe_invoice_id, "metadata": {"sponsor_invoice_id": str(invoice.pk)},
           "livemode": False, "amount_paid": invoice.amount_minor, "currency": invoice.currency, "status": "paid"}
    obj.update(overrides)
    return {"id": f"evt_{uuid.uuid4().hex}", "type": etype, "livemode": False, "data": {"object": obj}}


def test_signed_paid_webhook_marks_paid_once(client, account, stripe, es):
    invoice = sponsor_billing.send_invoice(sponsor_billing.create_invoice(es))
    event = _invoice_event(invoice)
    assert _deliver(client, event).status_code == 200
    invoice.refresh_from_db()
    assert invoice.status == "paid" and invoice.paid_at is not None
    assert _deliver(client, event).json().get("duplicate") is True
    assert sponsor_billing.summary(es)["paidMinor"] == 500000


@pytest.mark.parametrize("override", [{"id": "in_someone_else"}, {"amount_paid": 1}, {"currency": "eur"}, {"livemode": True}])
def test_mismatched_paid_webhook_is_ignored(client, account, stripe, es, override):
    invoice = sponsor_billing.send_invoice(sponsor_billing.create_invoice(es))
    event = _invoice_event(invoice, **override)
    if override.get("livemode"):
        event["livemode"] = True
    _deliver(client, event)
    invoice.refresh_from_db()
    assert invoice.status == "open"


def test_unsigned_webhook_rejected(client, account, stripe, es):
    invoice = sponsor_billing.send_invoice(sponsor_billing.create_invoice(es))
    assert _deliver(client, _invoice_event(invoice), sig="t=1,v1=bad").status_code == 400
    invoice.refresh_from_db()
    assert invoice.status == "open"


def test_voided_and_uncollectible_webhooks(client, account, stripe, es):
    stripe.amount = 100000
    a = sponsor_billing.send_invoice(sponsor_billing.create_invoice(es, amount_minor=100000, kind="deposit"))
    b = sponsor_billing.send_invoice(sponsor_billing.create_invoice(es, amount_minor=100000, kind="installment"))
    _deliver(client, _invoice_event(a, "invoice.voided"))
    _deliver(client, _invoice_event(b, "invoice.marked_uncollectible"))
    a.refresh_from_db()
    b.refresh_from_db()
    assert (a.status, b.status) == ("void", "uncollectible")
    assert sponsor_billing.summary(es)["billedMinor"] == 0


def test_void_and_refund_bookkeeping(account, stripe, es):
    stripe.amount = 100000
    open_inv = sponsor_billing.send_invoice(sponsor_billing.create_invoice(es, amount_minor=100000, kind="deposit"))
    voided = sponsor_billing.void_invoice(open_inv)
    assert voided.status == "void" and stripe.calls[-1]["path"].endswith("/void")
    local = sponsor_billing.create_invoice(es, amount_minor=100000)
    assert sponsor_billing.void_invoice(local).status == "void"
    with pytest.raises(ValidationError):
        sponsor_billing.mark_refunded(open_inv)
    paid = sponsor_billing.send_invoice(sponsor_billing.create_invoice(es, amount_minor=100000))
    SponsorInvoice.objects.filter(pk=paid.pk).update(status="paid")
    assert sponsor_billing.mark_refunded(paid).status == "refunded"


def test_invoiced_sponsor_stays_on_event(account, stripe, es):
    sponsor_billing.create_invoice(es)
    with pytest.raises(ValidationError):
        sponsors.detach(es)
    from webinars import services

    assert services.event_delete_problem(es.event)


def test_management_api_billing(client, account, stripe, es):
    raw = make_api_key(scopes=("payments_admin",), name="pay")
    auth = {"HTTP_AUTHORIZATION": f"Bearer {raw}"}
    resp = client.post(f"/api/v1/manage/event-sponsors/{es.pk}/invoices", data=json.dumps({"kind": "full"}),
                       content_type="application/json", **auth)
    assert resp.status_code == 201, resp.content
    body = resp.json()
    assert body["status"] == "open" and body["amountMinor"] == 500000
    listing = client.get(f"/api/v1/manage/event-sponsors/{es.pk}/invoices", **auth).json()
    assert listing["summary"]["remainingMinor"] == 0 and len(listing["results"]) == 1
    resp = client.post(f"/api/v1/manage/sponsor-invoices/{body['id']}/void", data=json.dumps({}),
                       content_type="application/json", **auth)
    assert resp.status_code == 400
    resp = client.post(f"/api/v1/manage/sponsor-invoices/{body['id']}/void", data=json.dumps({"confirm": True}),
                       content_type="application/json", **auth)
    assert resp.status_code == 200 and resp.json()["status"] == "void"
    content = make_api_key(scopes=("content_write",), name="content")
    assert client.get(f"/api/v1/manage/event-sponsors/{es.pk}/invoices",
                      HTTP_AUTHORIZATION=f"Bearer {content}").status_code == 403


def test_management_api_without_stripe_is_503(client, stripe, es):
    raw = make_api_key(scopes=("payments_admin",), name="pay")
    resp = client.post(f"/api/v1/manage/event-sponsors/{es.pk}/invoices", data=json.dumps({}),
                       content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {raw}")
    assert resp.status_code == 503


def test_studio_billing_is_for_administrators(django_user_model, settings, account, stripe, es):
    settings.WEBHOOK_HOST_ALLOWLIST = ["api.stripe.com"]
    editor = client_for(user_with(django_user_model, "ed", "Editor"))
    page = editor.get(f"/studio/event-sponsors/{es.pk}/").content.decode()
    assert "Billing" in page and "Send invoice" not in page
    assert editor.post(f"/studio/event-sponsors/{es.pk}/invoices", {"kind": "full"}).status_code == 403
    admin = client_for(user_with(django_user_model, "adm", "Administrator"))
    assert "Send invoice" in admin.get(f"/studio/event-sponsors/{es.pk}/").content.decode()
    resp = admin.post(f"/studio/event-sponsors/{es.pk}/invoices", {"kind": "full", "amount": "5000.00", "currency": "usd",
                                                                   "description": "Gold sponsorship", "days_until_due": "14"})
    assert resp.status_code == 302
    invoice = SponsorInvoice.objects.get()
    assert invoice.status == "open" and invoice.days_until_due == 14 and invoice.description == "Gold sponsorship"
    assert admin.post(f"/studio/sponsor-invoices/{invoice.pk}/void").status_code == 302
    invoice.refresh_from_db()
    assert invoice.status == "void"
