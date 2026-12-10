"""PostHog SMS reminders: VisionCast decides who and when, PostHog Workflows sends the text.

Each ``reminder.due`` outbox delivery (one per configured reminder offset, see
``scheduling.process_due_reminders``) becomes one PostHog event, ``sms_reminder_due`` by default.
A PostHog workflow triggered by that event sends the SMS through the project's own Twilio
integration; nothing here talks to Twilio and no Twilio credential is stored.

Contract (PostHog capture API, ``POST https://<us|eu>.i.posthog.com/capture/`` with the project
API key in the body; the same host and key the PostHog analytics destination uses):

* ``event`` (the name the workflow listens for), ``distinct_id`` (the verified email, else the
  platform person id: the same person PostHog analytics uses), ``timestamp`` and ``uuid``. The
  uuid is derived from the delivery id, so a retried delivery is deduplicated by PostHog and never
  texts twice.
* ``properties`` the workflow's SMS step reads: ``phone`` (E.164), ``session_title``,
  ``starts_at_text`` (local time with zone), ``join_url`` and ``first_name``, plus the ids used by
  the other VisionCast events.

Consent. SMS is its own purpose with a versioned disclosure (``webinars.registration``). The
destination always requires the ``sms`` consent (``validate_extra``); delivery re-checks the
person's *latest* consent record, so a withdrawal (STOP, studio erasure) stops every reminder that
has not been sent yet. This adapter checks the snapshot again and skips with
``native_sms_consent_missing`` rather than ever treating a missing record as a grant. No phone, no
send: a registrant who left the optional phone field empty simply gets no text.

How many reminders: one per ``REMINDER_OFFSETS_MINUTES`` entry (default 1440 and 60). Keep it to
three or fewer for SMS, for example ``1440,60,10``.
"""
import re

from webinars import native_integrations as ni
from webinars.native_providers import _transactional_email as tx

PROVIDER = "posthog_sms"
LABEL = "PostHog SMS reminders"
HOSTS = {"us": "us.i.posthog.com", "eu": "eu.i.posthog.com"}
EVENT_TYPES = ("reminder.due",)
REQUIRED_GROUPS = ("identity", "profile", "consents", "registration", "event")
CAPTURE_PATH = "/capture/"
DEFAULT_EVENT_NAME = "sms_reminder_due"
MAX_TITLE_CHARS = 120
# E.164: "+", a non-zero country digit, up to 14 more digits.
E164 = re.compile(r"^\+[1-9][0-9]{6,14}$")
_EVENT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,99}$")
_PROJECT_KEY = re.compile(r"^phc_[A-Za-z0-9]{16,200}$")

FIELDS = (
    ni.Field("region", "PostHog region", "PostHog Cloud region of your project.", choices=(("us", "US Cloud"), ("eu", "EU Cloud"))),
    ni.Field(
        "api_key",
        "Project API key",
        "The project's phc_ key (the same one the PostHog analytics destination uses). Sent in the capture request body to the PostHog ingestion host only.",
        secret=True,
        pattern=_PROJECT_KEY,
    ),
    ni.Field(
        "event_name",
        "Event name",
        f"The PostHog event that triggers your SMS workflow. Default: {DEFAULT_EVENT_NAME}.",
        required=False,
        pattern=_EVENT_NAME,
    ),
    ni.PROCESSING_ACK,
)


def validate_extra(cfg, credentials, add, *, required_consents=(), **kw):
    # SMS consent is the platform's own purpose with a versioned disclosure; it can't be optional.
    if "sms" not in (required_consents or []):
        add("required_consents", "PostHog SMS reminders send text messages: require SMS consent.")


def _phone(facts, body):
    profile = body.get("profile") if isinstance(body.get("profile"), dict) else {}
    phone = profile.get("phone")
    if not isinstance(phone, str) or not E164.match(phone):
        raise ni.Skip("native_no_phone")
    return phone


def plan(cfg, secrets, facts, event_type, body):
    if event_type not in EVENT_TYPES:
        raise ni.Skip("native_event_unsupported")
    if not ni._consent_granted_in(body, "sms"):
        raise ni.Skip("native_sms_consent_missing")
    if (body.get("registration") or {}).get("status") not in (None, "registered"):
        raise ni.Skip("native_registration_not_active")
    ni._require_delivery_id(facts)
    name = cfg.get("event_name") or DEFAULT_EVENT_NAME
    if not _EVENT_NAME.match(name):
        raise ni._Stop(ni.Outcome("dead", "native_config_invalid"))
    phone = _phone(facts, body)
    event = body.get("event") if isinstance(body.get("event"), dict) else {}
    occ = event.get("occurrence") if isinstance(event.get("occurrence"), dict) else {}
    properties = ni._clean(
        {
            **facts["properties"],
            "phone": phone,
            "first_name": tx._clean_text(facts["first_name"], tx.MAX_FIRST_NAME_CHARS) or None,
            "session_title": tx._clean_text(event.get("title"), MAX_TITLE_CHARS) or "your session",
            "starts_at_text": tx.format_local(occ.get("startsAt"), occ.get("timezone")) or "the scheduled time",
            "join_url": tx.join_link(occ, tx.event_url(event)),
        }
    )
    payload = {
        "api_key": secrets["api_key"],
        "event": name,
        "distinct_id": ni.identified_id({}, facts),
        "uuid": ni._stable_uuid(facts["delivery_id"], "sms-reminder"),
        "timestamp": facts["occurred_at"],
        "properties": properties,
    }
    return payload


def run(ctx, base, cfg, secrets, facts, event_type, body):
    payload = plan(cfg, secrets, facts, event_type, body)
    ctx.call("capture", "POST", base + CAPTURE_PATH, payload, ni._headers(None), False)


def preview_sample(sample):
    """A registrant with a phone and an SMS grant, so the preview shows the event."""
    sample["profile"]["phone"] = "+15555550123"
    sample["consents"] = {"sms": {"granted": True, "disclosureVersion": "sample"}}
    sample["eventType"] = "reminder.due"
