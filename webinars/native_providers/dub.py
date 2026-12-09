"""Dub (dub.co) native adapter: RSVPs as Dub leads and paid tickets as Dub sales.

Dub attributes a conversion to the short link (or partner) the visitor clicked through its click
ID. Dub's analytics script (``@dub/analytics``) stores it in the first-party ``dub_id`` cookie
(from ``?dub_id=``, or from a ``?via=`` partner link it resolves). The registration form reads
that cookie, or the ``dub_id`` query parameter, with **advertising** consent only, and the server
keeps it on the registration's attribution touch as ``identifiers.dubClickId`` /
``parameters.dub_id`` (``webinars.attribution``). Nothing is invented: no click ID, no lead.

Contract (official references fetched 2026-12-09 with WebFetch, see docs/native-integrations.md):

* ``POST https://api.dub.co/track/lead`` (Track a lead) with ``clickId``, ``eventName``,
  ``customerExternalId`` (1-100 chars), optional ``customerName``/``customerEmail`` (max 100),
  ``mode`` (``async`` default, ``wait`` blocks until recorded) and ``metadata`` (max 10,000 chars).
  Dub dedupes leads on ``customerExternalId`` + ``eventName``: only the first is tracked, so a retry
  or a second RSVP by the same person never counts twice.
* ``POST https://api.dub.co/track/sale`` (Track a sale) with ``customerExternalId``, ``amount``
  (integer, minor units; the full value for zero-decimal currencies, which is what
  ``amountMinor`` already is), ``currency`` (ISO 4217), ``eventName``, ``paymentProcessor``
  (``stripe``), ``invoiceId`` (idempotency key: one sale per invoice id; the ticket order id here)
  and ``metadata``. The sale is attributed to the customer the lead created.
* Auth: ``Authorization: Bearer <api key>`` to ``api.dub.co`` only. Conversion tracking needs a
  Dub Business plan or higher. Errors are ``{"error": {"code", "message", "doc_url"}}``; 429 on
  rate limits.

The customer external id is the platform person id, so every RSVP and ticket of one person is
one Dub customer.
"""
import re

from webinars import native_integrations as ni

PROVIDER = "dub"
LABEL = "Dub"
HOSTS = {"global": "api.dub.co"}
LEAD_PATH = "/track/lead"
SALE_PATH = "/track/sale"
# Free and paid RSVPs both arrive as registration.created; a paid one carries ``registration.ticket``.
# registration.updated is offered for re-activated (paid) registrations; Dub's dedupe makes repeats harmless.
EVENT_TYPES = ("registration.created", "registration.updated")
REQUIRED_GROUPS = ("identity", "registration", "event", "attribution")

# Dub click ids are short opaque ids (e.g. ``cm3w8x2…``); the bound is ours (format undocumented).
CLICK_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_EVENT_NAME = re.compile(r"^[\x20-\x7e]{1,255}$")
_CURRENCY = re.compile(r"^[a-z]{3}$")
DEFAULT_LEAD_EVENT = "Webinar RSVP"
DEFAULT_SALE_EVENT = "Webinar ticket"
MAX_CUSTOMER_FIELD = 100
MAX_METADATA_BYTES = 10_000
BOOL_CHOICES = (("true", "Yes"), ("false", "No"))
# A refunded or disputed ticket is not reported as revenue.
UNPAID_TICKET_STATUSES = ("refunded", "refund_required")
SAMPLE_CLICK_ID = "sampleClickId0000"

FIELDS = (
    ni.Field("region", "API host", "Dub API host.", choices=(("global", "api.dub.co"),)),
    ni.Field(
        "api_key",
        "API key",
        "A Dub workspace API key (starts with dub_) with conversion tracking write access. Sent only as a Bearer "
        "token to api.dub.co. Conversion tracking needs a Dub Business plan or higher.",
        secret=True,
        pattern=ni._SECRET,
    ),
    ni.Field(
        "lead_event_name",
        "Lead event name",
        f"Name of the Dub lead event for an RSVP. Default: {DEFAULT_LEAD_EVENT}. Dub counts one lead per person and "
        "event name, so a second RSVP by the same person is not a second lead.",
        required=False,
        pattern=_EVENT_NAME,
    ),
    ni.Field(
        "send_sales",
        "Report paid tickets as sales",
        "Default yes: a paid ticket is sent as a Dub sale (amount and currency of the ticket, the order id as the "
        "invoice id). Test-mode, refunded and disputed tickets are never sent.",
        required=False,
        choices=BOOL_CHOICES,
    ),
    ni.Field(
        "sale_event_name",
        "Sale event name",
        f"Name of the Dub sale event for a paid ticket. Default: {DEFAULT_SALE_EVENT}.",
        required=False,
        pattern=_EVENT_NAME,
    ),
    ni.Field(
        "send_customer_details",
        "Send name and email",
        "Default yes: the registrant's name and email are sent so the Dub customer is recognisable. No sends only the "
        "platform's person id (Dub then shows a generated name).",
        required=False,
        choices=BOOL_CHOICES,
    ),
    ni.PROCESSING_ACK,
)


def _bool(cfg, key):
    """``True``/``False`` from the ``true``/``false`` choice (blank = yes); None for anything else."""
    return {"true": True, "false": False}.get(cfg.get(key) or "true")


def validate_extra(cfg, credentials, add, *, required_consents=(), **kw):
    # The click id is an advertising identifier (it is only captured with advertising consent);
    # require the same consent for the destination so nothing is sent without it.
    if "advertising" not in (required_consents or []):
        add("required_consents", "Dub is conversion (advertising) tracking: require Advertising consent.")


def click_id(body):
    """The Dub click id captured at registration (cookie, then query parameter), else None."""
    attribution = body.get("attribution") if isinstance(body.get("attribution"), dict) else {}
    for touch in ("registrationTouch", "firstTouch"):
        t = attribution.get(touch) if isinstance(attribution.get(touch), dict) else {}
        ids = t.get("identifiers") if isinstance(t.get("identifiers"), dict) else {}
        params = t.get("parameters") if isinstance(t.get("parameters"), dict) else {}
        for value in (ids.get("dubClickId"), params.get("dub_id")):
            if isinstance(value, str) and CLICK_ID.match(value):
                return value
    return None


def paid_ticket(body):
    """``registration.ticket`` when it is a live-mode, still-paid ticket, else None."""
    registration = body.get("registration") if isinstance(body.get("registration"), dict) else {}
    ticket = registration.get("ticket")
    if not isinstance(ticket, dict) or ticket.get("mode") != "live" or ticket.get("status") in UNPAID_TICKET_STATUSES:
        return None
    amount, currency, order_id = ticket.get("amountMinor"), ticket.get("currency"), ticket.get("orderId")
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        return None
    if not isinstance(currency, str) or not _CURRENCY.match(currency.lower()) or not isinstance(order_id, str) or not order_id:
        return None
    return {"amount": amount, "currency": currency.lower(), "orderId": order_id}


def _short(value):
    return value if isinstance(value, str) and 0 < len(value) <= MAX_CUSTOMER_FIELD else None


def _metadata(facts):
    p = facts["properties"]
    return ni._clean(
        {
            "registrationId": facts["registration_id"],
            "eventId": p.get("webinar_event_id"),
            "eventTitle": p.get("webinar_event_title"),
            "occurrenceId": p.get("webinar_occurrence_id"),
            "startsAt": p.get("webinar_starts_at"),
        }
    )


def run(ctx, base, cfg, secrets, facts, event_type, body):
    lead_event = cfg.get("lead_event_name") or DEFAULT_LEAD_EVENT
    sale_event = cfg.get("sale_event_name") or DEFAULT_SALE_EVENT
    send_sales, details = _bool(cfg, "send_sales"), _bool(cfg, "send_customer_details")
    if send_sales is None or details is None or not _EVENT_NAME.match(lead_event) or not _EVENT_NAME.match(sale_event):
        raise ni._Stop(ni.Outcome("dead", "native_config_invalid"))
    if event_type not in EVENT_TYPES:
        raise ni.Skip("native_event_unsupported")
    if (body.get("registration") or {}).get("status") not in (None, "registered"):
        raise ni.Skip("native_registration_not_active")
    clicked = click_id(body)
    ticket = paid_ticket(body) if send_sales else None
    if not clicked and not ticket:
        # Not a Dub visitor (or no advertising consent): nothing to attribute.
        raise ni.Skip("native_dub_click_id_missing")
    customer = {"customerExternalId": facts["person_id"]}
    if details:
        name = " ".join(n for n in (facts["first_name"], facts["last_name"]) if n)
        customer.update(ni._clean({"customerName": _short(name), "customerEmail": _short(facts["email"] or facts["identity_email"])}))
    metadata = _metadata(facts)
    headers = ni._headers(f"Bearer {secrets['api_key']}")
    if clicked:
        lead = {
            "clickId": clicked,
            "eventName": lead_event,
            **customer,
            # A sale right after needs the lead (and so the customer) recorded first.
            "mode": "wait" if ticket else "async",
            "metadata": metadata,
        }
        ni._require_size("lead", lead, MAX_METADATA_BYTES)
        ctx.call("lead", "POST", base + LEAD_PATH, lead, headers, False)
    if ticket:
        # Without a click id here, Dub attributes the sale to the customer an earlier lead created
        # (same person id); if there was none, Dub records nothing for it.
        sale = {
            **customer,
            "amount": ticket["amount"],
            "currency": ticket["currency"],
            "eventName": sale_event,
            "paymentProcessor": "stripe",
            "invoiceId": ticket["orderId"],
            "metadata": metadata,
        }
        ni._require_size("sale", sale, MAX_METADATA_BYTES)
        ctx.call("sale", "POST", base + SALE_PATH, sale, headers, False)


def preview_sample(sample):
    """Give the synthetic preview registration a Dub click and a paid live ticket."""
    sample["attribution"] = {"registrationTouch": {"identifiers": {"dubClickId": SAMPLE_CLICK_ID}, "parameters": {}}, "firstTouch": None}
    sample["registration"]["ticket"] = {
        "orderId": "00000000-0000-4000-8000-000000000006",
        "amountMinor": 2500,
        "currency": "usd",
        "status": "fulfilled",
        "mode": "live",
        "paidAt": "2026-01-01T12:00:00Z",
    }
