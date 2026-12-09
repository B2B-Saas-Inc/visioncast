"""Sponsor analytics, lead sharing and the sponsor report link (docs/sponsors.md).

Metrics, per sponsor on an event (``report``):

* ``audience``: registrations on the event's sessions (registered, attended, no-show). Attendance
  is counted exactly as recorded; an RSVP is never counted as attendance.
* ``impressions``: times the sponsor was shown, per placement. The waiting room counts its own
  renders. The event page and live room count through ``impressionUrl`` (the ``/s/<token>/view``
  beacon), so they only count on pages that load it. Emails are not counted as impressions.
* ``clicks``: counted tracked-link clicks per placement (``/s/<token>``), at most 3 per visitor
  and link every 10 minutes.
* ``ctr``: clicks / impressions per placement, null where nothing was counted as shown.
* ``leads``: registrants who agreed to share their details with this sponsor. Only for
  sponsors with ``lead_sharing``; otherwise null.

Leads need the registrant's own consent on the registration form (``consents.sponsors``). The
disclosure names the lead-sharing sponsors and the fields shared; its version is a hash of both,
so the form must show the current list. A sponsor added after someone agreed never receives
that person's details. Cancelled registrations, unverified submissions and erased people are
never leads.

Report link: ``/sponsor-report/<token>`` shows the metrics (and the leads export when the sponsor
has lead sharing) without a studio login. Only the SHA-256 of the token is stored; it expires
90 days after the event's last session ends by default and can be replaced or revoked.
"""
import csv
import hashlib
import io
import secrets
from collections import defaultdict
from datetime import timedelta
from datetime import timezone as dt_timezone

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Max, Q, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from webinars.audit import audit
from webinars.models import (
    SPONSOR_PLACEMENT_KEYS,
    EventSponsor,
    Registration,
    SponsorClick,
    SponsorImpression,
    SponsorLeadConsent,
)

CONSENT_KEY = "sponsors"
LEAD_FIELDS = (
    ("firstName", "first_name"),
    ("lastName", "last_name"),
    ("email", "email"),
    ("company", "company"),
    ("jobTitle", "job_title"),
)
REPORT_LINK_DAYS = 90
MAX_REPORT_LINK_DAYS = 365
IMPRESSION_PLACEMENTS = ("event_page", "lobby", "live_room")


# ---------------------------------------------------------------------------
# Lead sharing disclosure and consent
# ---------------------------------------------------------------------------


def lead_sponsors(event):
    from webinars.sponsors import event_sponsors

    return [es for es in event_sponsors(event) if es.lead_sharing]


def disclosure(event):
    """``{"version", "text", "sponsors"}`` for the event's lead-sharing sponsors, or None."""
    rows = lead_sponsors(event)
    if not rows:
        return None
    names = [es.sponsor.name for es in rows]
    text = (
        f"Share my name, email address, company and job title with this event's sponsors "
        f"({', '.join(names)}) so they can contact me about their products and services. "
        "I can withdraw this at any time."
    )
    ids = sorted(str(es.pk) for es in rows)
    version = hashlib.sha256(("|".join(ids) + "\n" + text).encode("utf-8")).hexdigest()[:16]
    return {"version": version, "text": text, "sponsors": names, "eventSponsorIds": ids}


def public_disclosure(event):
    """The event API's ``sponsorLeadSharing``: what a registration form shows next to the checkbox."""
    current = disclosure(event)
    if current is None:
        return None
    return {"disclosureVersion": current["version"], "disclosureText": current["text"], "sponsors": current["sponsors"]}


def validate_payload_entry(entry):
    """Shape errors for ``consents.sponsors`` in a registration payload (``{}`` when fine)."""
    if not isinstance(entry, dict) or not isinstance(entry.get("granted"), bool):
        return {f"consents.{CONSENT_KEY}": "Must be an object with boolean granted."}
    if "disclosureVersion" in entry and not isinstance(entry["disclosureVersion"], (str, type(None))):
        return {f"consents.{CONSENT_KEY}.disclosureVersion": "Must be a string."}
    return {}


def check_consent(event, entry):
    """The current disclosure when ``entry`` grants consent to it.

    Returns ``(disclosure, error)``: ``error`` is a field error dict when the entry grants consent
    to a disclosure that is no longer current (or when no sponsor shares leads)."""
    if not entry:
        return None, None
    current = disclosure(event)
    if not entry.get("granted"):
        return current, None
    if current is None or entry.get("disclosureVersion") != current["version"]:
        return None, {f"consents.{CONSENT_KEY}.disclosureVersion": "Does not match the current sponsor disclosure."}
    return current, None


def latest_consent(registration):
    return SponsorLeadConsent.objects.filter(registration=registration).order_by("-recorded_at", "-id").first()


def record_consent(registration, entry, current, *, source=SponsorLeadConsent.Source.CLIENT_CLAIM):
    """Append the registrant's answer. A decline after an earlier grant is a withdrawal."""
    granted = bool(entry.get("granted")) and current is not None
    previous = latest_consent(registration)
    if previous is None and not granted:
        return None  # nothing to withdraw; the default is "not shared"
    if previous is not None and previous.granted == granted and (
        not granted or previous.disclosure_version == current["version"]
    ):
        return None  # same answer to the same disclosure: nothing new to record
    now = timezone.now()
    return SponsorLeadConsent.objects.create(
        registration=registration,
        event=registration.occurrence.event,
        granted=granted,
        disclosure_version=current["version"] if granted else (entry.get("disclosureVersion") or "")[:64],
        disclosure_text_snapshot=current["text"] if granted else "",
        event_sponsor_ids=current["eventSponsorIds"] if granted else [],
        source=source,
        recorded_at=now,
        withdrawn_at=now if (not granted and previous is not None and previous.granted) else None,
    )


def withdraw(registration, *, user=None, api_key=None):
    """Record a withdrawal made on the registrant's behalf (studio)."""
    previous = latest_consent(registration)
    if previous is None or not previous.granted:
        return None
    now = timezone.now()
    record = SponsorLeadConsent.objects.create(
        registration=registration, event=previous.event, granted=False,
        source=SponsorLeadConsent.Source.ADMIN, recorded_at=now, withdrawn_at=now,
    )
    audit("sponsor.lead_consent_withdrawn", user=user, api_key=api_key, obj=registration)
    return record


def current_consents(event):
    """``{registration_id: latest SponsorLeadConsent}`` for one event."""
    latest = {}
    for record in SponsorLeadConsent.objects.filter(event=event).order_by("registration_id", "-recorded_at", "-id"):
        latest.setdefault(record.registration_id, record)
    return latest


def _lead_registrations(es):
    if not es.lead_sharing:
        return Registration.objects.none()
    ids = [
        rid for rid, record in current_consents(es.event).items()
        if record.granted and str(es.pk) in (record.event_sponsor_ids or [])
    ]
    return Registration.objects.filter(
        pk__in=ids,
        occurrence__event=es.event,
        status=Registration.Status.REGISTERED,
        identity_verified=True,
        person__erased_at__isnull=True,
    )


def lead_count(es):
    return _lead_registrations(es).count() if es.lead_sharing else None


def leads(es):
    """Rows for the leads export, oldest registration first."""
    consents = current_consents(es.event)
    rows = []
    for reg in _lead_registrations(es).select_related("person", "occurrence").order_by("created_at"):
        person = reg.person
        row = {key: getattr(person, attr) or "" for key, attr in LEAD_FIELDS}
        row.update({
            "sessionStartsAt": _iso(reg.occurrence.starts_at),
            "attendance": reg.attendance,
            "registeredAt": _iso(reg.created_at),
            "consentedAt": _iso(consents[reg.pk].recorded_at),
        })
        rows.append(row)
    return rows


def consent_summary(registration):
    """The ``registration.sponsorLeadSharing`` object in webhook payloads, or None."""
    record = latest_consent(registration)
    if record is None:
        return None
    names = []
    if record.granted:
        rows = EventSponsor.objects.filter(pk__in=record.event_sponsor_ids or [], lead_sharing=True).select_related("sponsor")
        names = sorted(({"id": str(es.pk), "name": es.sponsor.name, "slug": es.sponsor.slug} for es in rows),
                       key=lambda item: item["name"])
    return {
        "granted": record.granted,
        "sponsors": names,
        "disclosureVersion": record.disclosure_version or None,
        "recordedAt": _iso(record.recorded_at),
        "withdrawnAt": _iso(record.withdrawn_at),
    }


# ---------------------------------------------------------------------------
# Impressions
# ---------------------------------------------------------------------------


def count_impressions(event_sponsor_ids, placement):
    """Add one impression to each sponsor for today (UTC)."""
    if placement not in IMPRESSION_PLACEMENTS or not event_sponsor_ids:
        return
    day = timezone.now().date()
    for es_id in event_sponsor_ids:
        updated = SponsorImpression.objects.filter(event_sponsor_id=es_id, placement=placement, day=day).update(
            count=F("count") + 1
        )
        if not updated:
            try:
                with transaction.atomic():
                    SponsorImpression.objects.create(event_sponsor_id=es_id, placement=placement, day=day, count=1)
            except IntegrityError:  # another request created today's row first
                SponsorImpression.objects.filter(event_sponsor_id=es_id, placement=placement, day=day).update(
                    count=F("count") + 1
                )


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def _iso(dt):
    if dt is None:
        return None
    return dt.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _audience(event):
    qs = Registration.objects.filter(occurrence__event=event)
    agg = qs.aggregate(
        registered=Count("id", filter=Q(status=Registration.Status.REGISTERED)),
        cancelled=Count("id", filter=Q(status=Registration.Status.CANCELLED)),
        attended=Count("id", filter=Q(attendance=Registration.Attendance.ATTENDED)),
        no_show=Count("id", filter=Q(attendance=Registration.Attendance.NO_SHOW)),
    )
    return {"registered": agg["registered"], "cancelled": agg["cancelled"], "attended": agg["attended"],
            "noShow": agg["no_show"]}


def deliverable_row(item):
    from webinars.sponsor_deliverables import serialize

    return serialize(item, private=False)


def report(es):
    """Metrics for one sponsor on one event (see the module docstring for definitions)."""
    impressions = {p: 0 for p in IMPRESSION_PLACEMENTS}
    by_day = defaultdict(lambda: {"impressions": 0, "clicks": 0})
    for placement, day, n in SponsorImpression.objects.filter(event_sponsor=es).values_list("placement", "day", "count"):
        if placement in impressions:
            impressions[placement] += n
        by_day[day.isoformat()]["impressions"] += n
    clicks = {p: 0 for p in SPONSOR_PLACEMENT_KEYS}
    clicks["link"] = 0  # tracked link used without a placement
    for placement, n in SponsorClick.objects.filter(event_sponsor=es).values_list("placement").annotate(n=Count("id")).values_list("placement", "n"):
        clicks[placement if placement in clicks else "link"] += n
    for day, n in (
        SponsorClick.objects.filter(event_sponsor=es)
        .annotate(day=TruncDate("clicked_at", tzinfo=dt_timezone.utc))
        .values_list("day")
        .annotate(n=Count("id"))
        .values_list("day", "n")
    ):
        by_day[day.isoformat()]["clicks"] += n
    ctr = {p: (round(clicks[p] / impressions[p], 4) if impressions[p] else None) for p in IMPRESSION_PLACEMENTS}
    total_impressions = sum(impressions.values())
    total_clicks = sum(clicks.values())
    shown_clicks = sum(clicks[p] for p in IMPRESSION_PLACEMENTS)
    return {
        "eventSponsorId": str(es.pk),
        "sponsor": {"name": es.sponsor.name, "slug": es.sponsor.slug},
        "event": {"title": es.event.public_title, "slug": es.event.slug},
        "tier": es.tier.name if es.tier_id else None,
        "placements": es.effective_placements,
        "audience": _audience(es.event),
        "impressions": {**impressions, "total": total_impressions},
        "clicks": {**clicks, "total": total_clicks},
        "ctr": {**ctr, "total": round(shown_clicks / total_impressions, 4) if total_impressions else None},
        "leadSharing": es.lead_sharing,
        "leads": lead_count(es),
        "deliverables": [deliverable_row(d) for d in es.deliverables.all()],
        "daily": [{"day": day, **values} for day, values in sorted(by_day.items())],
        "generatedAt": _iso(timezone.now()),
    }


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------


def _cell(value):
    """Spreadsheet-safe cell: text that a spreadsheet would run as a formula gets a leading quote."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _csv(header, rows):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    for row in rows:
        writer.writerow([_cell(v) for v in row])
    return buf.getvalue()


def metrics_csv(es):
    data = report(es)
    rows = [("audience", key, "", value) for key, value in data["audience"].items()]
    for placement in IMPRESSION_PLACEMENTS:
        rows.append(("placement", placement, "impressions", data["impressions"][placement]))
        rows.append(("placement", placement, "clicks", data["clicks"][placement]))
        rows.append(("placement", placement, "ctr", "" if data["ctr"][placement] is None else data["ctr"][placement]))
    rows.append(("placement", "emails", "clicks", data["clicks"]["emails"]))
    rows.append(("placement", "link", "clicks", data["clicks"]["link"]))
    rows.append(("total", "impressions", "", data["impressions"]["total"]))
    rows.append(("total", "clicks", "", data["clicks"]["total"]))
    rows.append(("total", "leads", "", "" if data["leads"] is None else data["leads"]))
    for item in data["daily"]:
        rows.append(("daily", item["day"], "impressions", item["impressions"]))
        rows.append(("daily", item["day"], "clicks", item["clicks"]))
    return _csv(("section", "name", "metric", "value"), rows)


LEAD_CSV_HEADER = ("first_name", "last_name", "email", "company", "job_title", "session_starts_at", "attendance",
                   "registered_at", "consented_at")


def leads_csv(es):
    rows = [
        (r["firstName"], r["lastName"], r["email"], r["company"], r["jobTitle"], r["sessionStartsAt"], r["attendance"],
         r["registeredAt"], r["consentedAt"])
        for r in leads(es)
    ]
    return _csv(LEAD_CSV_HEADER, rows), len(rows)


def csv_filename(es, kind):
    return f"{es.event.slug}-{es.sponsor.slug}-{kind}.csv"


# ---------------------------------------------------------------------------
# Report link
# ---------------------------------------------------------------------------


def _hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def report_url(token):
    base = (getattr(settings, "PUBLIC_BASE_URL", "") or "").rstrip("/")
    return f"{base}/sponsor-report/{token}"


def default_expiry(es):
    last_end = es.event.occurrences.aggregate(end=Max("ends_at"))["end"]
    start = max(last_end or timezone.now(), timezone.now())
    return start + timedelta(days=REPORT_LINK_DAYS)


def issue_report_link(es, *, days=None, user=None, api_key=None):
    """Make (or replace) the report link. Returns ``(url, expires_at)``; the url is not stored."""
    token = secrets.token_urlsafe(24)
    if days is None:
        expires = default_expiry(es)
    else:
        expires = timezone.now() + timedelta(days=max(1, min(int(days), MAX_REPORT_LINK_DAYS)))
    es.report_token_hash = _hash(token)
    es.report_expires_at = expires
    es.save(update_fields=["report_token_hash", "report_expires_at", "updated_at"])
    audit("sponsor.report_link_issued", user=user, api_key=api_key, obj=es, expires_at=_iso(expires))
    return report_url(token), expires


def revoke_report_link(es, *, user=None, api_key=None):
    if not es.report_token_hash:
        return False
    es.report_token_hash = ""
    es.report_expires_at = None
    es.save(update_fields=["report_token_hash", "report_expires_at", "updated_at"])
    audit("sponsor.report_link_revoked", user=user, api_key=api_key, obj=es)
    return True


def report_link_active(es):
    return bool(es.report_token_hash) and es.report_expires_at is not None and es.report_expires_at > timezone.now()


def for_report_token(token):
    if not token or len(token) > 64:
        return None
    es = (
        EventSponsor.objects.select_related("event", "sponsor", "tier")
        .filter(report_token_hash=_hash(token))
        .first()
    )
    if es is None or not report_link_active(es):
        return None
    return es


def totals_for_event(event):
    """``{event_sponsor_id: {"impressions": n, "clicks": n}}`` for the studio list."""
    out = defaultdict(lambda: {"impressions": 0, "clicks": 0})
    for es_id, n in SponsorImpression.objects.filter(event_sponsor__event=event).values_list("event_sponsor_id").annotate(
        n=Sum("count")
    ).values_list("event_sponsor_id", "n"):
        out[es_id]["impressions"] = n or 0
    for es_id, n in SponsorClick.objects.filter(event_sponsor__event=event).values_list("event_sponsor_id").annotate(
        n=Count("id")
    ).values_list("event_sponsor_id", "n"):
        out[es_id]["clicks"] = n
    return out
