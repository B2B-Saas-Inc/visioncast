"""Management API for sponsors (docs/sponsors.md, docs/management-api.md).

``content_write`` creates and changes saved sponsors, tiers and sponsors on events;
``config_read`` may read them, without the sponsor's contact details and notes, which only
``content_write`` keys see. Logos over the API are https URLs; uploads happen in the studio.
"""
from django.core.exceptions import ValidationError

from webinars import sponsor_deliverables, sponsors
from webinars.api.auth import has_scope
from webinars.api.management import (
    CONTENT,
    CONTENT_READ,
    _endpoint,
    _Invalid,
    _conflict,
    _iso,
    _parse,
    input_schema,
)
from webinars.models import (
    CONTRACT_STATUSES,
    SPONSOR_PLACEMENT_KEYS,
    ApiKey,
    Event,
    EventSponsor,
    Sponsor,
    SponsorDeliverable,
    SponsorTier,
)

SPONSOR_FIELDS = {
    "name": ("name", "str"),
    "slug": ("slug", "str"),
    "tagline": ("tagline", "str"),
    "websiteUrl": ("website_url", "str"),
    "logoUrl": ("logo_image_url", "str"),
    "logoDarkUrl": ("logo_dark_image_url", "str"),
    "logoAlt": ("logo_alt", "str"),
    "contactName": ("contact_name", "str"),
    "contactEmail": ("contact_email", "str"),
    "notes": ("notes", "str"),
}
PRIVATE_SPONSOR_KEYS = ("contactName", "contactEmail", "notes")

TIER_FIELDS = {
    "name": ("name", "str"),
    "slug": ("slug", "str"),
    "rank": ("rank", "int"),
    "logoSize": ("logo_size", "str"),
    "placements": ("placements", "strlist"),
    "maxPerEvent": ("max_per_event", "int_or_null"),
    "defaultPriceMinor": ("default_price_minor", "int_or_null"),
    "currency": ("currency", "str"),
}

EVENT_SPONSOR_FIELDS = {
    "sponsor": ("sponsor", "str"),
    "tier": ("tier", "str_or_null"),
    "position": ("position", "int"),
    "placements": ("placements", "strlist"),
    "linkUrl": ("link_url", "str"),
    "ctaLabel": ("cta_label", "str"),
    "leadSharing": ("lead_sharing", "bool"),
    "priceMinor": ("price_minor", "int_or_null"),
    "currency": ("currency", "str"),
    "contractStatus": ("contract_status", "str"),
    "contractSignedOn": ("contract_signed_on", "str_or_null"),
    "contractUrl": ("contract_url", "str"),
}

DELIVERABLE_FIELDS = {
    "title": ("title", "str"),
    "kind": ("kind", "str"),
    "status": ("status", "str"),
    "dueOn": ("due_on", "str_or_null"),
    "proofUrl": ("proof_url", "str"),
    "notes": ("notes", "str"),
    "position": ("position", "int"),
}

_PLACEMENTS_SCHEMA = {"items": {"type": "string", "enum": list(SPONSOR_PLACEMENT_KEYS)},
                      "description": "Where the sponsor appears. Empty: the tier's placements, or all."}


def sponsor_input_schema(*, create=False):
    return input_schema(SPONSOR_FIELDS, Sponsor, required=("name", "slug") if create else ())


def tier_input_schema(*, create=False):
    return input_schema(TIER_FIELDS, SponsorTier, required=("name", "slug") if create else (), extra={
        "logoSize": {"enum": [c for c, _ in SponsorTier.LogoSize.choices]},
        "placements": _PLACEMENTS_SCHEMA,
        "defaultPriceMinor": {"description": "Minor units (e.g. cents). Needs currency."},
    })


def event_sponsor_input_schema(*, create=False):
    return input_schema(EVENT_SPONSOR_FIELDS, EventSponsor, required=("sponsor",) if create else (), extra={
        "sponsor": {"description": "Saved sponsor slug. Can't change after adding."},
        "tier": {"description": "Tier slug, or null."},
        "placements": _PLACEMENTS_SCHEMA,
        "priceMinor": {"description": "Agreed price in minor units. Defaults to the tier's price."},
        "contractStatus": {"enum": [c for c, _ in CONTRACT_STATUSES]},
        "contractSignedOn": {"description": "YYYY-MM-DD. Only kept when signed; defaults to today."},
        "contractUrl": {"description": "https link to the contract wherever you keep it."},
    })


def deliverable_input_schema(*, create=False):
    return input_schema(DELIVERABLE_FIELDS, SponsorDeliverable, required=("title",) if create else (), extra={
        "kind": {"enum": [c for c, _ in SponsorDeliverable.Kind.choices]},
        "status": {"enum": [c for c, _ in SponsorDeliverable.Status.choices]},
        "dueOn": {"description": "YYYY-MM-DD, or null."},
    })


# ---------------------------------------------------------------------------
# Projections
# ---------------------------------------------------------------------------


def serialize_sponsor(sponsor, *, private=True):
    data = {
        "id": str(sponsor.pk),
        "slug": sponsor.slug,
        "name": sponsor.name,
        "tagline": sponsor.tagline,
        "websiteUrl": sponsor.website_url,
        "logoUrl": sponsor.logo_image_url,
        "logoDarkUrl": sponsor.logo_dark_image_url,
        "logoAlt": sponsor.logo_alt,
        "uploadedLogo": bool(sponsor.logo_image_id),
        "uploadedLogoDark": bool(sponsor.logo_dark_image_id),
        "effectiveLogoUrl": sponsor.logo_src or None,
        "effectiveLogoDarkUrl": sponsor.logo_dark_src or None,
        "contactName": sponsor.contact_name,
        "contactEmail": sponsor.contact_email,
        "notes": sponsor.notes,
        "createdAt": _iso(sponsor.created_at),
        "updatedAt": _iso(sponsor.updated_at),
    }
    if not private:
        for key in PRIVATE_SPONSOR_KEYS:
            data[key] = None
    return data


def serialize_tier(tier):
    return {
        "slug": tier.slug,
        "name": tier.name,
        "rank": tier.rank,
        "logoSize": tier.logo_size,
        "placements": list(tier.placements or []),
        "maxPerEvent": tier.max_per_event,
        "defaultPriceMinor": tier.default_price_minor,
        "currency": tier.currency,
    }


def serialize_event_sponsor(es, clicks=0):
    return {
        "id": str(es.pk),
        "eventId": str(es.event_id),
        "sponsor": es.sponsor.slug,
        "sponsorName": es.sponsor.name,
        "tier": es.tier.slug if es.tier_id else None,
        "position": es.position,
        "placements": list(es.placements or []),
        "effectivePlacements": es.effective_placements,
        "linkUrl": es.link_url,
        "ctaLabel": es.cta_label,
        "leadSharing": es.lead_sharing,
        "priceMinor": es.price_minor,
        "currency": es.currency,
        "contractStatus": es.contract_status,
        "contractSignedOn": es.contract_signed_on.isoformat() if es.contract_signed_on else None,
        "contractUrl": es.contract_url,
        "deliverables": sponsor_deliverables.summary(es),
        "clickUrl": sponsors.click_url(es),
        "clicks": clicks,
        "createdAt": _iso(es.created_at),
    }


def _model_values(values, field_map):
    return {field_map[camel][0]: value for camel, value in values.items()}


def _invalid(exc, field_map):
    reverse = {model: camel for camel, (model, _kind) in field_map.items()}
    fields = {}
    for name, messages in exc.errors.items():
        fields[reverse.get(name, "_" if name == "__all__" else name)] = messages[0] if messages else "Invalid value."
    return _Invalid(fields)


def _private(key):
    return has_scope(key, ApiKey.Scope.CONTENT_WRITE)


# ---------------------------------------------------------------------------
# Saved sponsors
# ---------------------------------------------------------------------------


@_endpoint(CONTENT, ("GET", "POST"), read_scopes=CONTENT_READ)
def sponsor_list(request, key, body):
    if request.method == "GET":
        private = _private(key)
        rows = Sponsor.objects.select_related("logo_image", "logo_dark_image").order_by("name")[:500]
        return 200, {"results": [serialize_sponsor(s, private=private) for s in rows]}
    values = _parse(body, SPONSOR_FIELDS, required=("name", "slug"))
    try:
        sponsor, _ = sponsors.save_sponsor(_model_values(values, SPONSOR_FIELDS), api_key=key)
    except sponsors.SponsorErrors as exc:
        raise _invalid(exc, SPONSOR_FIELDS)
    return 201, serialize_sponsor(sponsor)


@_endpoint(CONTENT, ("GET", "PATCH", "DELETE"), read_scopes=CONTENT_READ)
def sponsor_detail(request, key, body, slug):
    sponsor = Sponsor.objects.filter(slug=slug).first()
    if sponsor is None:
        raise _Invalid({}, "Not found.", status=404, code="not_found")
    if request.method == "GET":
        return 200, serialize_sponsor(sponsor, private=_private(key))
    if request.method == "DELETE":
        try:
            sponsors.delete_sponsor(sponsor, api_key=key)
        except ValidationError as exc:
            raise _conflict(exc.messages[0])
        return 204, None
    values = _parse(body, SPONSOR_FIELDS)
    data = {model: getattr(sponsor, model) for _camel, (model, _kind) in SPONSOR_FIELDS.items()}
    data.update(_model_values(values, SPONSOR_FIELDS))
    try:
        sponsor, _ = sponsors.save_sponsor(data, api_key=key, instance=sponsor)
    except sponsors.SponsorErrors as exc:
        raise _invalid(exc, SPONSOR_FIELDS)
    return 200, serialize_sponsor(Sponsor.objects.get(pk=sponsor.pk))


# ---------------------------------------------------------------------------
# Tiers
# ---------------------------------------------------------------------------


@_endpoint(CONTENT, ("GET", "POST"), read_scopes=CONTENT_READ)
def tier_list(request, key, body):
    if request.method == "GET":
        return 200, {"results": [serialize_tier(t) for t in SponsorTier.objects.all()]}
    values = _parse(body, TIER_FIELDS, required=("name", "slug"))
    data = {"rank": 10, "logo_size": SponsorTier.LogoSize.MEDIUM, "placements": [], **_model_values(values, TIER_FIELDS)}
    try:
        tier = sponsors.save_tier(data, api_key=key)
    except sponsors.SponsorErrors as exc:
        raise _invalid(exc, TIER_FIELDS)
    return 201, serialize_tier(tier)


@_endpoint(CONTENT, ("GET", "PATCH", "DELETE"), read_scopes=CONTENT_READ)
def tier_detail(request, key, body, slug):
    tier = SponsorTier.objects.filter(slug=slug).first()
    if tier is None:
        raise _Invalid({}, "Not found.", status=404, code="not_found")
    if request.method == "GET":
        return 200, serialize_tier(tier)
    if request.method == "DELETE":
        try:
            sponsors.delete_tier(tier, api_key=key)
        except ValidationError as exc:
            raise _conflict(exc.messages[0])
        return 204, None
    values = _parse(body, TIER_FIELDS)
    data = {model: getattr(tier, model) for _camel, (model, _kind) in TIER_FIELDS.items()}
    data.update(_model_values(values, TIER_FIELDS))
    try:
        tier = sponsors.save_tier(data, api_key=key, instance=tier)
    except sponsors.SponsorErrors as exc:
        raise _invalid(exc, TIER_FIELDS)
    return 200, serialize_tier(tier)


# ---------------------------------------------------------------------------
# Sponsors on events
# ---------------------------------------------------------------------------


def _resolve_refs(values):
    """Slugs in the input -> primary keys for the form."""
    data = _model_values(values, EVENT_SPONSOR_FIELDS)
    if "sponsor" in values:
        sponsor = Sponsor.objects.filter(slug=values["sponsor"]).first()
        if sponsor is None:
            raise _Invalid({"sponsor": "Unknown sponsor slug."})
        data["sponsor"] = sponsor.pk
    if "tier" in values:
        if values["tier"] in (None, ""):
            data["tier"] = None
        else:
            tier = SponsorTier.objects.filter(slug=values["tier"]).first()
            if tier is None:
                raise _Invalid({"tier": "Unknown tier slug."})
            data["tier"] = tier.pk
    return data


@_endpoint(CONTENT, ("GET", "POST"), read_scopes=CONTENT_READ)
def event_sponsor_list(request, key, body, pk):
    event = Event.objects.get(pk=pk)
    if request.method == "GET":
        counts = sponsors.click_counts(event)
        return 200, {"results": [serialize_event_sponsor(es, counts.get(es.pk, 0)) for es in sponsors.event_sponsors(event)]}
    values = _parse(body, EVENT_SPONSOR_FIELDS, required=("sponsor",))
    try:
        es = sponsors.attach(event, _resolve_refs(values), api_key=key)
    except sponsors.SponsorErrors as exc:
        raise _invalid(exc, EVENT_SPONSOR_FIELDS)
    return 201, serialize_event_sponsor(es)


@_endpoint(CONTENT, ("GET", "PATCH", "DELETE"), read_scopes=CONTENT_READ)
def event_sponsor_detail(request, key, body, pk):
    es = EventSponsor.objects.select_related("event", "sponsor", "tier").filter(pk=pk).first()
    if es is None:
        raise _Invalid({}, "Not found.", status=404, code="not_found")
    if request.method == "GET":
        return 200, serialize_event_sponsor(es, sponsors.click_counts(es.event).get(es.pk, 0))
    if request.method == "DELETE":
        try:
            sponsors.detach(es, api_key=key)
        except ValidationError as exc:
            raise _conflict(exc.messages[0])
        return 204, None
    values = _parse(body, EVENT_SPONSOR_FIELDS)
    try:
        es = sponsors.update_event_sponsor(es, _resolve_refs(values), api_key=key)
    except sponsors.SponsorErrors as exc:
        raise _invalid(exc, EVENT_SPONSOR_FIELDS)
    return 200, serialize_event_sponsor(es, sponsors.click_counts(es.event).get(es.pk, 0))


# ---------------------------------------------------------------------------
# Billing (payments_admin): Stripe invoices from the install's account
# ---------------------------------------------------------------------------

PAYMENTS = (ApiKey.Scope.PAYMENTS_ADMIN,)
INVOICE_FIELDS = {
    "amountMinor": ("amount_minor", "int_or_null"),
    "currency": ("currency", "str"),
    "kind": ("kind", "str"),
    "description": ("description", "str"),
    "daysUntilDue": ("days_until_due", "int"),
    "send": ("send", "bool"),
}
_INVOICE_KEYS = {"amount_minor": "amountMinor", "currency": "currency", "kind": "kind", "description": "description",
                 "days_until_due": "daysUntilDue", "contact_email": "sponsor.contactEmail"}


def invoice_input_schema():
    from webinars.models import SponsorInvoice

    return input_schema(INVOICE_FIELDS, None, extra={
        "amountMinor": {"description": "Minor units. Default: what's left of the agreed price."},
        "kind": {"enum": list(SponsorInvoice.Kind.values)},
        "daysUntilDue": {"minimum": 1, "maximum": 365},
        "send": {"description": "Send it through Stripe now (default true)."},
    })


def _billing_error(exc):
    from webinars.sponsor_billing import BillingUnavailable

    if isinstance(exc, BillingUnavailable):
        return _Invalid({}, "Stripe isn't configured or enabled.", status=503, code="payments_unavailable")
    if hasattr(exc, "message_dict"):
        return _Invalid({_INVOICE_KEYS.get(k, k): v[0] for k, v in exc.message_dict.items()})
    return _conflict(exc.messages[0])


@_endpoint(PAYMENTS, ("GET", "POST"))
def event_sponsor_invoices(request, key, body, pk):
    from webinars import sponsor_billing as billing

    es = EventSponsor.objects.select_related("event", "sponsor", "tier").filter(pk=pk).first()
    if es is None:
        raise _Invalid({}, "Not found.", status=404, code="not_found")
    if request.method == "GET":
        return 200, {"summary": billing.summary(es),
                     "results": [billing.serialize_invoice(i) for i in es.invoices.all()]}
    values = _parse(body, INVOICE_FIELDS)
    send = values.pop("send", True)
    kwargs = {INVOICE_FIELDS[k][0]: v for k, v in values.items()}
    try:
        invoice = billing.create_invoice(es, api_key=key, **kwargs)
        if send:
            invoice = billing.send_invoice(invoice, api_key=key)
    except (ValidationError, billing.BillingUnavailable) as exc:
        raise _billing_error(exc)
    return 201, billing.serialize_invoice(invoice)


INVOICE_ACTION_INPUT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["confirm"],
    "properties": {"confirm": {"const": True, "description": "Explicit acknowledgement of the Stripe action."}},
}


def _invoice_action(key, body, pk, action):
    from webinars import sponsor_billing as billing
    from webinars.models import SponsorInvoice

    if not isinstance(body, dict) or body.get("confirm") is not True or set(body) - {"confirm"}:
        raise _Invalid({"confirm": "Send {\"confirm\": true}."})

    invoice = SponsorInvoice.objects.filter(pk=pk).first()
    if invoice is None:
        raise _Invalid({}, "Not found.", status=404, code="not_found")
    try:
        if action == "send":
            invoice = billing.send_invoice(invoice, retry=True, api_key=key)
        elif action == "void":
            invoice = billing.void_invoice(invoice, api_key=key)
        else:
            invoice = billing.mark_refunded(invoice, api_key=key)
    except billing.BillingUnavailable as exc:
        raise _billing_error(exc)
    except ValidationError as exc:
        raise _conflict(exc.messages[0])
    return 200, billing.serialize_invoice(invoice)


@_endpoint(PAYMENTS, ("POST",))
def invoice_send(request, key, body, pk):
    return _invoice_action(key, body, pk, "send")


@_endpoint(PAYMENTS, ("POST",))
def invoice_void(request, key, body, pk):
    return _invoice_action(key, body, pk, "void")


@_endpoint(PAYMENTS, ("POST",))
def invoice_mark_refunded(request, key, body, pk):
    return _invoice_action(key, body, pk, "refunded")


# ---------------------------------------------------------------------------
# Analytics, leads and the sponsor report link (webinars/sponsor_analytics.py)
# ---------------------------------------------------------------------------

REPORT_READ = CONTENT_READ + (ApiKey.Scope.REPORTING,)
LEADS = (ApiKey.Scope.REPORTING,)
REPORT_LINK_INPUT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"days": {"type": "integer", "minimum": 1, "maximum": 365,
                            "description": "Days until the link expires. Default: 90 days after the event's last session ends."}},
}


def _event_sponsor_or_404(pk):
    es = EventSponsor.objects.select_related("event", "sponsor", "tier").filter(pk=pk).first()
    if es is None:
        raise _Invalid({}, "Not found.", status=404, code="not_found")
    return es


@_endpoint(REPORT_READ, ("GET",))
def event_sponsor_report(request, key, body, pk):
    from webinars import sponsor_analytics

    es = _event_sponsor_or_404(pk)
    data = sponsor_analytics.report(es)
    data["reportLink"] = {"active": sponsor_analytics.report_link_active(es), "expiresAt": _iso(es.report_expires_at)}
    return 200, data


@_endpoint(LEADS, ("GET",))
def event_sponsor_leads(request, key, body, pk):
    from webinars import sponsor_analytics
    from webinars.audit import audit

    es = _event_sponsor_or_404(pk)
    if not es.lead_sharing:
        raise _conflict("This sponsor doesn't have lead sharing on this event.")
    rows = sponsor_analytics.leads(es)
    audit("sponsor.leads_exported", api_key=key, obj=es, count=len(rows), via="api")
    return 200, {"count": len(rows), "results": rows}


@_endpoint(CONTENT, ("POST", "DELETE"))
def event_sponsor_report_link(request, key, body, pk):
    from webinars import sponsor_analytics

    es = _event_sponsor_or_404(pk)
    if request.method == "DELETE":
        sponsor_analytics.revoke_report_link(es, api_key=key)
        return 204, None
    body = body if body is not None else {}
    if not isinstance(body, dict) or set(body) - {"days"}:
        raise _Invalid({"days": "Only days may be sent."})
    days = body.get("days")
    if days is not None and (isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 365):
        raise _Invalid({"days": "A whole number from 1 to 365."})
    url, expires = sponsor_analytics.issue_report_link(es, days=days, api_key=key)
    return 201, {"url": url, "expiresAt": _iso(expires)}


# ---------------------------------------------------------------------------
# Deliverables (content_write; config_read may read)
# ---------------------------------------------------------------------------


def _deliverable_values(body, *, create=False):
    values = _parse(body, DELIVERABLE_FIELDS, required=("title",) if create else ())
    data = _model_values(values, DELIVERABLE_FIELDS)
    if "due_on" in data and data["due_on"] in ("", None):
        data["due_on"] = None
    return data


@_endpoint(CONTENT, ("GET", "POST"), read_scopes=CONTENT_READ)
def event_sponsor_deliverables(request, key, body, pk):
    es = _event_sponsor_or_404(pk)
    if request.method == "GET":
        return 200, {"summary": sponsor_deliverables.summary(es),
                     "results": [sponsor_deliverables.serialize(d) for d in es.deliverables.all()]}
    try:
        item = sponsor_deliverables.save(es, _deliverable_values(body, create=True), api_key=key)
    except sponsors.SponsorErrors as exc:
        raise _invalid(exc, DELIVERABLE_FIELDS)
    return 201, sponsor_deliverables.serialize(item)


@_endpoint(CONTENT, ("GET", "PATCH", "DELETE"), read_scopes=CONTENT_READ)
def deliverable_detail(request, key, body, pk):
    item = SponsorDeliverable.objects.select_related("event_sponsor").filter(pk=pk).first()
    if item is None:
        raise _Invalid({}, "Not found.", status=404, code="not_found")
    if request.method == "GET":
        return 200, sponsor_deliverables.serialize(item)
    if request.method == "DELETE":
        sponsor_deliverables.delete(item, api_key=key)
        return 204, None
    try:
        item = sponsor_deliverables.save(item.event_sponsor, _deliverable_values(body), instance=item, api_key=key)
    except sponsors.SponsorErrors as exc:
        raise _invalid(exc, DELIVERABLE_FIELDS)
    return 200, sponsor_deliverables.serialize(item)
