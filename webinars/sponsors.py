"""Event sponsors: the saved sponsor library, tiers, sponsors on events and tracked links.

Writes from the studio and the management API go through the ``save_*`` / ``attach`` /
``update_event_sponsor`` / ``detach`` functions here, so both apply the same validation, the
tier's inventory cap (counted under the event row lock) and the same audit entries.

Public projection (``public_sponsors``): name, tagline, tier, logos (light and dark, with alt
text), the tracked ``clickUrl`` and the placements. Contact details, notes, prices and the lead
sharing flag are never public.

Tracked links: ``/s/<click_token>?p=<placement>`` (``click_redirect``) counts one click (no
visitor data: placement and time only) and redirects to the sponsor's link with UTM parameters
added. Parameters the planner already put on the link win. Only sponsors on public or unlisted
events redirect; anything else is a 404, so drafts can't be discovered.
"""
import re
import secrets
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404, HttpResponse, HttpResponseRedirect

from webinars import payments, ratelimit
from webinars.audit import audit
from webinars.models import (
    SPONSOR_PLACEMENT_KEYS,
    SPONSOR_PLACEMENTS,
    Event,
    EventSponsor,
    Sponsor,
    SponsorClick,
    SponsorTier,
)
from webinars.validation import validate_public_https_url

UTM_SOURCE = "visioncast"
UTM_MEDIUM = "sponsorship"
PLACEMENT_LABELS = dict(SPONSOR_PLACEMENTS)
LISTED_VISIBILITIES = (Event.Visibility.PUBLIC, Event.Visibility.UNLISTED)
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,32}$")
UNCHANGED = object()


class SponsorErrors(Exception):
    """Field errors from a sponsor write: ``errors`` maps model field names to a list of messages."""

    def __init__(self, errors):
        super().__init__("Sponsor validation failed.")
        self.errors = errors


def _check_https(form, field):
    value = form.cleaned_data.get(field, "")
    if value:
        try:
            validate_public_https_url(value)
        except ValidationError as exc:
            form.add_error(field, exc.messages[0])
    return value


def clean_placements(value, field="placements"):
    """A list of known placement keys, in canonical order, without duplicates."""
    if value in (None, ""):
        return []
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
        raise ValidationError({field: "Choose placements from the list."})
    unknown = [v for v in value if v not in SPONSOR_PLACEMENT_KEYS]
    if unknown:
        raise ValidationError({field: f"Unknown placement(s): {', '.join(unknown)}."})
    return [key for key in SPONSOR_PLACEMENT_KEYS if key in value]


def _clean_price(amount, currency, amount_field, currency_field):
    try:
        return payments.clean_price(amount, currency)
    except ValidationError as exc:
        errors = {}
        for key, messages in exc.message_dict.items():
            errors[currency_field if key == "ticket_currency" else amount_field] = messages
        raise ValidationError(errors)


# ---------------------------------------------------------------------------
# Forms (model field names; shared by the studio and the management API)
# ---------------------------------------------------------------------------


class SponsorForm(forms.ModelForm):
    class Meta:
        model = Sponsor
        fields = (
            "name", "slug", "tagline", "website_url", "logo_image_url", "logo_dark_image_url", "logo_alt",
            "contact_name", "contact_email", "notes",
        )

    def clean(self):
        data = super().clean()
        for field in ("website_url", "logo_image_url", "logo_dark_image_url"):
            _check_https(self, field)
        return data


class SponsorTierForm(forms.ModelForm):
    placements = forms.JSONField(required=False)

    class Meta:
        model = SponsorTier
        fields = ("name", "slug", "rank", "logo_size", "placements", "max_per_event", "default_price_minor", "currency")

    def clean(self):
        data = super().clean()
        try:
            data["placements"] = clean_placements(data.get("placements"))
        except ValidationError as exc:
            self.add_error(None, exc)
        try:
            data["default_price_minor"], data["currency"] = _clean_price(
                data.get("default_price_minor"), data.get("currency"), "default_price_minor", "currency"
            )
        except ValidationError as exc:
            self.add_error(None, exc)
        return data


class EventSponsorForm(forms.ModelForm):
    placements = forms.JSONField(required=False)

    class Meta:
        model = EventSponsor
        fields = ("sponsor", "tier", "position", "placements", "link_url", "cta_label", "lead_sharing",
                  "price_minor", "currency", "contract_status", "contract_signed_on", "contract_url")

    def clean(self):
        data = super().clean()
        _check_https(self, "link_url")
        _check_https(self, "contract_url")
        if data.get("contract_status") != "signed":
            data["contract_signed_on"] = None
        elif not data.get("contract_signed_on"):
            from django.utils import timezone

            data["contract_signed_on"] = timezone.localdate()
        try:
            data["placements"] = clean_placements(data.get("placements"))
        except ValidationError as exc:
            self.add_error(None, exc)
        try:
            data["price_minor"], data["currency"] = _clean_price(
                data.get("price_minor"), data.get("currency"), "price_minor", "currency"
            )
        except ValidationError as exc:
            self.add_error(None, exc)
        return data


def _errors(form):
    return {name: [str(m) for m in messages] for name, messages in form.errors.items()}


# ---------------------------------------------------------------------------
# Sponsor library
# ---------------------------------------------------------------------------


def save_sponsor(data, *, user=None, api_key=None, instance=None, logo=UNCHANGED, logo_dark=UNCHANGED):
    """Create or update a saved sponsor. ``logo``/``logo_dark``: a saved ``CoverImage``,
    ``None`` to remove the upload, or ``UNCHANGED``. An upload and a URL can't both be set.
    Returns ``(sponsor, changed_fields)``; raises ``SponsorErrors``."""
    with transaction.atomic():
        sponsor = instance or Sponsor()
        if instance is not None:
            sponsor = Sponsor.objects.select_for_update().get(pk=instance.pk)
        before_logo, before_dark = sponsor.logo_image_id, sponsor.logo_dark_image_id
        if logo is not UNCHANGED:
            sponsor.logo_image = logo
        if logo_dark is not UNCHANGED:
            sponsor.logo_dark_image = logo_dark
        form = SponsorForm(data=data, instance=sponsor)
        if not form.is_valid():
            raise SponsorErrors(_errors(form))
        errors = {}
        if form.cleaned_data.get("logo_image_url") and sponsor.logo_image_id:
            errors["logo_image_url"] = ["Use either an uploaded logo or a logo URL, not both."]
        if form.cleaned_data.get("logo_dark_image_url") and sponsor.logo_dark_image_id:
            errors["logo_dark_image_url"] = ["Use either an uploaded logo or a logo URL, not both."]
        if errors:
            raise SponsorErrors(errors)
        changed = list(form.changed_data)
        if sponsor.logo_image_id != before_logo:
            changed.append("logo_image")
        if sponsor.logo_dark_image_id != before_dark:
            changed.append("logo_dark_image")
        if instance is not None and not changed:
            return sponsor, []
        sponsor = form.save()
        audit("sponsor.saved", user=user, api_key=api_key, obj=sponsor, created=instance is None, fields=sorted(changed))
        return sponsor, sorted(changed)


def sponsor_delete_problem(sponsor):
    if sponsor.event_sponsors.exists():
        return "This sponsor is on at least one event. Remove it from those events first."
    return None


def delete_sponsor(sponsor, *, user=None, api_key=None):
    problem = sponsor_delete_problem(sponsor)
    if problem:
        raise ValidationError(problem)
    pk = sponsor.pk
    sponsor.delete()
    audit("sponsor.deleted", user=user, api_key=api_key, sponsor_id=str(pk))


# ---------------------------------------------------------------------------
# Tiers
# ---------------------------------------------------------------------------


def save_tier(data, *, user=None, api_key=None, instance=None):
    form = SponsorTierForm(data=data, instance=instance)
    if not form.is_valid():
        raise SponsorErrors(_errors(form))
    if instance is not None and not form.has_changed():
        return instance
    with transaction.atomic():
        tier = form.save()
        audit("sponsor_tier.saved", user=user, api_key=api_key, obj=tier, created=instance is None,
              fields=sorted(form.changed_data))
    return tier


def tier_delete_problem(tier):
    if tier.event_sponsors.exists():
        return "Sponsors on events use this tier. Move them to another tier first."
    return None


def delete_tier(tier, *, user=None, api_key=None):
    problem = tier_delete_problem(tier)
    if problem:
        raise ValidationError(problem)
    pk = tier.pk
    tier.delete()
    audit("sponsor_tier.deleted", user=user, api_key=api_key, tier_id=str(pk))


# ---------------------------------------------------------------------------
# Sponsors on events
# ---------------------------------------------------------------------------


def new_click_token():
    return secrets.token_urlsafe(12)


def _check_cap(event, tier, exclude_pk=None):
    if tier is None or tier.max_per_event is None:
        return
    taken = EventSponsor.objects.filter(event=event, tier=tier)
    if exclude_pk is not None:
        taken = taken.exclude(pk=exclude_pk)
    if taken.count() >= tier.max_per_event:
        raise SponsorErrors({"tier": [f"This event already has {tier.max_per_event} {tier.name} sponsor"
                                      f"{'s' if tier.max_per_event != 1 else ''}, the most this tier allows."]})


def _event_sponsor_data(es):
    return {
        "sponsor": es.sponsor_id,
        "tier": es.tier_id,
        "position": es.position,
        "placements": list(es.placements or []),
        "link_url": es.link_url,
        "cta_label": es.cta_label,
        "lead_sharing": es.lead_sharing,
        "price_minor": es.price_minor,
        "currency": es.currency,
        "contract_status": es.contract_status,
        "contract_signed_on": es.contract_signed_on,
        "contract_url": es.contract_url,
    }


def attach(event, data, *, user=None, api_key=None):
    """Put a saved sponsor on ``event``. ``data`` uses model field names (``sponsor``/``tier`` are
    primary keys). Without a price, the tier's default price is used. Raises ``SponsorErrors``."""
    data = {"position": 0, "placements": [], "lead_sharing": False, "contract_status": "none", **data}
    with transaction.atomic():
        event = Event.objects.select_for_update().get(pk=event.pk)
        form = EventSponsorForm(data=data, instance=EventSponsor(event=event))
        if not form.is_valid():
            raise SponsorErrors(_errors(form))
        sponsor, tier = form.cleaned_data["sponsor"], form.cleaned_data.get("tier")
        if EventSponsor.objects.filter(event=event, sponsor=sponsor).exists():
            raise SponsorErrors({"sponsor": ["This sponsor is already on the event."]})
        _check_cap(event, tier)
        es = form.save(commit=False)
        if es.price_minor is None and tier is not None and tier.default_price_minor is not None:
            es.price_minor, es.currency = tier.default_price_minor, tier.currency
        es.click_token = new_click_token()
        es.save()
        audit("event_sponsor.added", user=user, api_key=api_key, obj=es, event_id=str(event.pk),
              sponsor_id=str(sponsor.pk))
        return es


def update_event_sponsor(es, values, *, user=None, api_key=None):
    """Change an event sponsor; ``values`` is a partial dict of model field names. The sponsor
    itself can't change (remove and add instead), so clicks always belong to one sponsor."""
    if "sponsor" in values and values["sponsor"] != es.sponsor_id:
        raise SponsorErrors({"sponsor": ["The sponsor can't change. Remove it and add the other sponsor."]})
    with transaction.atomic():
        Event.objects.select_for_update().get(pk=es.event_id)
        es = EventSponsor.objects.select_related("event", "sponsor", "tier").get(pk=es.pk)
        data = {**_event_sponsor_data(es), **values}
        form = EventSponsorForm(data=data, instance=es)
        if not form.is_valid():
            raise SponsorErrors(_errors(form))
        if not form.has_changed():
            return es
        tier = form.cleaned_data.get("tier")
        if tier is not None and "tier" in form.changed_data:
            _check_cap(es.event, tier, exclude_pk=es.pk)
        es = form.save()
        audit("event_sponsor.saved", user=user, api_key=api_key, obj=es, fields=sorted(form.changed_data))
        return es


def detach(es, *, user=None, api_key=None):
    """Remove a sponsor from an event. Refused (``ValidationError``) while it has invoices that
    aren't void: they are the billing record."""
    from webinars.sponsor_billing import detach_problem

    problem = detach_problem(es)
    if problem:
        raise ValidationError(problem)
    pk, event_id, sponsor_id = es.pk, es.event_id, es.sponsor_id
    es.delete()
    audit("event_sponsor.removed", user=user, api_key=api_key, event_sponsor_id=str(pk), event_id=str(event_id),
          sponsor_id=str(sponsor_id))


def event_sponsors(event):
    """Sponsors on ``event`` in display order: tier rank (no tier last), then position."""
    if "event_sponsors" in getattr(event, "_prefetched_objects_cache", {}):
        rows = list(event.event_sponsors.all())  # queries.event_queryset prefetches them
    else:
        rows = list(
            EventSponsor.objects.filter(event=event).select_related(
                "sponsor", "sponsor__logo_image", "sponsor__logo_dark_image", "tier"
            )
        )
    rows.sort(key=lambda es: (es.tier.rank if es.tier_id else 10_000, es.position, es.created_at))
    return rows


def click_counts(event):
    """``{event_sponsor_id: total clicks}`` for one event (studio and reports)."""
    from django.db.models import Count

    return dict(
        SponsorClick.objects.filter(event_sponsor__event=event)
        .values_list("event_sponsor_id")
        .annotate(n=Count("id"))
        .values_list("event_sponsor_id", "n")
    )


# ---------------------------------------------------------------------------
# Public projection
# ---------------------------------------------------------------------------


def _base_url():
    return (getattr(settings, "PUBLIC_BASE_URL", "") or "").rstrip("/")


def click_url(es, placement=None):
    if not es.target_url:
        return None
    url = f"{_base_url()}/s/{es.click_token}"
    return f"{url}?p={placement}" if placement else url


def impression_url(es):
    """Beacon a page loads (as an image) where it shows the sponsor; add ``?p=<placement>``."""
    return f"{_base_url()}/s/{es.click_token}/view"


def _logo(image, url, alt):
    if image is not None:
        return {"url": image.public_url, "width": image.width, "height": image.height, "alt": alt}
    if url:
        return {"url": url, "width": None, "height": None, "alt": alt}
    return None


def serialize_public(es):
    sponsor = es.sponsor
    tier = es.tier
    return {
        "name": sponsor.name,
        "slug": sponsor.slug,
        "tagline": sponsor.tagline,
        "tier": {"name": tier.name, "slug": tier.slug, "rank": tier.rank, "logoSize": tier.logo_size} if tier else None,
        "logo": _logo(sponsor.logo_image, sponsor.logo_image_url, sponsor.alt_text),
        "logoDark": _logo(sponsor.logo_dark_image, sponsor.logo_dark_image_url, sponsor.alt_text),
        "websiteUrl": sponsor.website_url or None,
        "clickUrl": click_url(es),
        "impressionUrl": impression_url(es),
        "ctaLabel": es.cta_label or None,
        "placements": es.effective_placements,
    }


def public_sponsors(event, placement=None):
    rows = event_sponsors(event)
    if placement:
        rows = [es for es in rows if placement in es.effective_placements]
    return [serialize_public(es) for es in rows]


def for_placement(event, placement):
    """Rows for server-rendered pages (the waiting room): each with ``logo``, ``alt`` and ``href``."""
    out = []
    for es in event_sponsors(event):
        if placement not in es.effective_placements:
            continue
        sponsor = es.sponsor
        out.append({
            "id": es.pk,
            "name": sponsor.name,
            "logo": sponsor.logo_src or "",
            "logo_dark": sponsor.logo_dark_src or "",
            "alt": sponsor.alt_text,
            "href": click_url(es, placement) or "",
            "size": es.tier.logo_size if es.tier_id else SponsorTier.LogoSize.MEDIUM,
            "tier": es.tier.name if es.tier_id else "",
        })
    return out


LIVE_PLACEMENTS = ("lobby", "live_room")
MAX_LIVE_SPONSORS = 12


def live_room_payload(event):
    """Sponsors for a self-hosted live room (``visioncast-live``): those placed in the lobby or the
    live room, in display order. Logos must be https; the live page allows exactly their origins."""
    out = []
    for es in event_sponsors(event):
        placements = [p for p in es.effective_placements if p in LIVE_PLACEMENTS]
        if not placements:
            continue
        sponsor = es.sponsor
        logo, dark = sponsor.logo_src or "", sponsor.logo_dark_src or ""
        out.append({
            "name": sponsor.name[:120],
            "logoUrl": logo if logo.startswith("https://") else "",
            "logoDarkUrl": dark if dark.startswith("https://") else "",
            "alt": sponsor.alt_text[:200],
            "clickUrl": (click_url(es) or "") if (click_url(es) or "").startswith("https://") else "",
            "impressionUrl": impression_url(es) if impression_url(es).startswith("https://") else "",
            "size": es.tier.logo_size if es.tier_id else SponsorTier.LogoSize.MEDIUM,
            "placements": placements,
        })
        if len(out) >= MAX_LIVE_SPONSORS:
            break
    return out


def live_room_hash(payload):
    import hashlib
    import json

    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


MAX_EMAIL_SPONSORS = 10


def _email_text(value, limit):
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or ""))).strip()[:limit]


def email_sponsors(sponsors):
    """Sponsors placed in ``emails`` from the payload's ``event.sponsors``, in display order:
    ``{"name", "href", "cta", "tagline", "logo", "logoDark"}`` with one-line text. ``href`` is the
    tracked link with ``p=emails`` (or None); logos are the raw payload objects, checked by the
    caller that renders them."""
    out = []
    for item in sponsors or []:
        if not isinstance(item, dict) or "emails" not in (item.get("placements") or []):
            continue
        name = _email_text(item.get("name"), 120)
        if not name:
            continue
        link = item.get("clickUrl")
        href = None
        if isinstance(link, str) and link.startswith("https://") and not re.search(r"\s", link):
            href = f"{link}{'&' if '?' in link else '?'}p=emails"
        out.append({
            "name": name,
            "href": href,
            "cta": _email_text(item.get("ctaLabel"), 60) or f"Visit {name}",
            "tagline": _email_text(item.get("tagline"), 160),
            "logo": item.get("logo") if isinstance(item.get("logo"), dict) else None,
            "logoDark": item.get("logoDark") if isinstance(item.get("logoDark"), dict) else None,
        })
        if len(out) >= MAX_EMAIL_SPONSORS:
            break
    return out


def email_line(sponsors):
    """Plain-text sponsor block for attendee emails from the payload's ``event.sponsors``.

    Only sponsors placed in ``emails``. Each line carries the tracked link (``p=emails``) when the
    sponsor has one. Empty string when there's nothing to show, so templates collapse the gap."""
    lines = [f"{s['name']}: {s['href']}" if s["href"] else s["name"] for s in email_sponsors(sponsors)]
    if not lines:
        return ""
    return "Brought to you by:\n" + "\n".join(lines)


def email_presented_by(sponsors):
    """One line naming the email sponsors (``Presented by A and B``), or ``""``."""
    names = [s["name"] for s in email_sponsors(sponsors)]
    if not names:
        return ""
    joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    return f"Presented by {joined}"


# ---------------------------------------------------------------------------
# Tracked redirect
# ---------------------------------------------------------------------------


def with_utm(url, *, campaign, placement):
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    present = {k for k, _ in query}
    for key, value in (
        ("utm_source", UTM_SOURCE),
        ("utm_medium", UTM_MEDIUM),
        ("utm_campaign", campaign),
        ("utm_content", placement),
    ):
        if value and key not in present:
            query.append((key, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def click_redirect(request, token):
    if request.method not in ("GET", "HEAD"):
        response = HttpResponse(status=405)
        response["Allow"] = "GET, HEAD"
        return response
    if not _TOKEN_RE.match(token or ""):
        raise Http404("No such link")
    es = (
        EventSponsor.objects.select_related("event", "sponsor")
        .filter(click_token=token, event__visibility__in=LISTED_VISIBILITIES)
        .first()
    )
    if es is None or not es.target_url:
        raise Http404("No such link")
    placement = request.GET.get("p", "")
    if placement not in SPONSOR_PLACEMENT_KEYS:
        placement = ""
    # Count GETs only, and at most a few per visitor and link: a reload loop can't inflate the report.
    if request.method == "GET" and ratelimit.hit(request, "sponsor_click", key_suffix=token):
        SponsorClick.objects.create(event_sponsor=es, placement=placement)
    response = HttpResponseRedirect(with_utm(es.target_url, campaign=es.event.slug, placement=placement or "link"))
    response["Cache-Control"] = "no-store"
    response["X-Robots-Tag"] = "noindex"
    return response


# 1x1 transparent GIF for the impression beacon.
_PIXEL = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00"
    b",\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
)


def impression_beacon(request, token):
    """``/s/<token>/view?p=<placement>``: count that a page showed the sponsor, answer a 1x1 GIF.

    Counts GETs for the event page, the live server's lobby and the live room (VisionCast's own waiting
    room counts its renders server-side), at most a few per visitor and link every 10 minutes. Unknown links still get the
    pixel, so the beacon can't be used to discover sponsors on draft events."""
    from webinars import sponsor_analytics

    if request.method not in ("GET", "HEAD"):
        response = HttpResponse(status=405)
        response["Allow"] = "GET, HEAD"
        return response
    placement = request.GET.get("p", "")
    if request.method == "GET" and _TOKEN_RE.match(token or "") and placement in ("event_page", "lobby", "live_room"):
        es_id = (
            EventSponsor.objects.filter(click_token=token, event__visibility__in=LISTED_VISIBILITIES)
            .values_list("pk", flat=True)
            .first()
        )
        if es_id is not None and ratelimit.hit(request, "sponsor_view", key_suffix=f"{token}|{placement}"):
            sponsor_analytics.count_impressions([es_id], placement)
    response = HttpResponse(_PIXEL, content_type="image/gif")
    response["Cache-Control"] = "no-store"
    response["X-Robots-Tag"] = "noindex"
    response["Cross-Origin-Resource-Policy"] = "cross-origin"
    return response
