"""Studio: the sponsor library, tiers and sponsors on events (webinars/sponsors.py).

Editors keep the library and put sponsors on events; tiers (prices, inventory) and deleting a
saved sponsor are for Administrators (webinars/roles.py). Analysts read everything here.
"""
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone

from webinars import covers, payments, sponsor_analytics, sponsor_billing, sponsor_deliverables, sponsors
from webinars.audit import audit
from webinars.models import (
    CONTRACT_STATUSES,
    SPONSOR_PLACEMENTS,
    Event,
    EventSponsor,
    Sponsor,
    SponsorDeliverable,
    SponsorInvoice,
    SponsorTier,
)
from webinars.studio.access import can, forbidden, is_hosting_admin, render, studio_view

SPONSOR_TEXT_FIELDS = ("name", "slug", "tagline", "website_url", "logo_image_url", "logo_dark_image_url", "logo_alt",
                       "contact_name", "contact_email", "notes")
LOGO_SLOTS = (
    ("logo_upload", "remove_logo", "logo_image_url", "logo_image"),
    ("logo_dark_upload", "remove_logo_dark", "logo_dark_image_url", "logo_dark_image"),
)


def _sponsor_values(post):
    return {name: post.get(name, "").strip() for name in SPONSOR_TEXT_FIELDS}


def _sponsor_values_from(sponsor):
    return {name: getattr(sponsor, name) for name in SPONSOR_TEXT_FIELDS}


def _price_from_post(post, amount_field, currency_field):
    """Studio prices are typed in major units (25 or 25.00). Returns ``(minor|None, currency)``."""
    currency = post.get(currency_field, "").strip().lower()
    text = post.get(amount_field, "").strip()
    if not text:
        return None, ""
    try:
        return payments.parse_major_amount(text, currency), currency
    except ValidationError as exc:
        raise sponsors.SponsorErrors({
            (currency_field if key == "ticket_currency" else amount_field): messages
            for key, messages in exc.message_dict.items()
        })


def _major(amount, currency):
    if amount is None:
        return ""
    exponent = payments.CURRENCIES.get(currency, 2)
    return str(amount) if exponent == 0 else f"{amount / (10 ** exponent):.{exponent}f}"


def _placements(post):
    return [key for key, _label in SPONSOR_PLACEMENTS if key in post.getlist("placements")]


def _tier_values(post):
    return {
        "name": post.get("name", "").strip(),
        "slug": post.get("slug", "").strip(),
        "rank": post.get("rank", "").strip() or "10",
        "logo_size": post.get("logo_size", SponsorTier.LogoSize.MEDIUM),
        "placements": _placements(post),
        "max_per_event": post.get("max_per_event", "").strip() or None,
        "default_price": post.get("default_price", "").strip(),
        "currency": post.get("currency", "").strip().lower(),
    }


def _tier_data(values, post):
    price, currency = _price_from_post(post, "default_price", "currency")
    data = {k: v for k, v in values.items() if k != "default_price"}
    data["default_price_minor"], data["currency"] = price, currency or values["currency"]
    if price is None:
        data["currency"] = ""
    return data


def _tier_values_from(tier):
    return {
        "name": tier.name, "slug": tier.slug, "rank": tier.rank, "logo_size": tier.logo_size,
        "placements": list(tier.placements or []), "max_per_event": tier.max_per_event,
        "default_price": _major(tier.default_price_minor, tier.currency), "currency": tier.currency,
    }


def _common(request):
    user = request.user
    return {
        "placement_choices": SPONSOR_PLACEMENTS,
        "currencies": payments.CURRENCY_CHOICES,
        "logo_sizes": SponsorTier.LogoSize.choices,
        "cover_max_mb": covers.MAX_UPLOAD_BYTES // (1024 * 1024),
        "can_add_sponsor": can(user, "webinars.add_sponsor"),
        "can_change_sponsor": can(user, "webinars.change_sponsor"),
        "can_delete_sponsor": can(user, "webinars.delete_sponsor"),
        "can_add_tier": can(user, "webinars.add_sponsortier"),
        "can_change_tier": can(user, "webinars.change_sponsortier"),
        "can_delete_tier": can(user, "webinars.delete_sponsortier"),
    }


def _save_with_logos(request, values, instance=None):
    """Validate uploads, then save the sponsor and any new logo in one transaction."""
    too_large = getattr(request, "upload_too_large_field", "logo_upload") if getattr(request, "upload_too_large", False) else ""
    for upload_name, remove_name, url_name, _attr in LOGO_SLOTS:
        upload = request.FILES.get(upload_name)
        if too_large == upload_name:
            raise sponsors.SponsorErrors({upload_name: [f"Images must be {covers.MAX_UPLOAD_BYTES // (1024 * 1024)} MB or smaller."]})
        if upload and values[url_name]:
            raise sponsors.SponsorErrors({upload_name: ["Choose one: upload a logo or paste a logo URL."]})
        if upload and remove_name in request.POST:
            raise sponsors.SponsorErrors({upload_name: ["Choose one: upload a new logo or remove the current one."]})
    with transaction.atomic():
        images = {}
        for upload_name, remove_name, _url, attr in LOGO_SLOTS:
            upload = request.FILES.get(upload_name)
            images[attr] = sponsors.UNCHANGED
            if upload:
                try:
                    images[attr] = covers.create_cover(upload, user=request.user, allow_svg=True)
                except ValidationError as exc:
                    raise sponsors.SponsorErrors({upload_name: exc.messages})
            elif remove_name in request.POST:
                images[attr] = None
        return sponsors.save_sponsor(values, user=request.user, instance=instance,
                                     logo=images["logo_image"], logo_dark=images["logo_dark_image"])


# ---------------------------------------------------------------------------
# Library and tiers
# ---------------------------------------------------------------------------


@studio_view(perm="webinars.view_sponsor")
def sponsor_index(request):
    user = request.user
    sponsor_values, sponsor_errors = {}, {}
    tier_values, tier_errors = {"rank": 10, "logo_size": "medium", "placements": []}, {}
    status = 200
    if request.method == "POST":
        kind = request.POST.get("kind")
        if kind == "tier":
            if not can(user, "webinars.add_sponsortier"):
                return forbidden(request, "Only Administrators add sponsor tiers.")
            tier_values = _tier_values(request.POST)
            try:
                tier = sponsors.save_tier(_tier_data(tier_values, request.POST), user=user)
            except sponsors.SponsorErrors as exc:
                tier_errors, status = exc.errors, 400
            else:
                messages.success(request, f"Tier “{tier.name}” added.")
                return redirect(reverse("studio:sponsors") + "#tiers")
        else:
            if not can(user, "webinars.add_sponsor"):
                return forbidden(request, "Your role can't add sponsors.")
            sponsor_values = _sponsor_values(request.POST)
            try:
                sponsor, _ = _save_with_logos(request, sponsor_values)
            except sponsors.SponsorErrors as exc:
                sponsor_errors, status = exc.errors, 400
            else:
                messages.success(request, f"Sponsor “{sponsor.name}” saved. Add it to an event from the event's page.")
                return redirect("studio:sponsor-edit", slug=sponsor.slug)
    return render(request, "studio/sponsors/index.html", {
        **_common(request),
        "sponsors": Sponsor.objects.select_related("logo_image").annotate(event_count=Count("event_sponsors")),
        "tiers": SponsorTier.objects.annotate(event_count=Count("event_sponsors")),
        "values": sponsor_values, "errors": sponsor_errors,
        "tier_values": tier_values, "tier_errors": tier_errors,
    }, status=status)


@studio_view(perm="webinars.view_sponsor", write_perm="webinars.change_sponsor")
def sponsor_edit(request, slug):
    sponsor = get_object_or_404(Sponsor.objects.select_related("logo_image", "logo_dark_image"), slug=slug)
    values, errors, status = _sponsor_values_from(sponsor), {}, 200
    if request.method == "POST":
        values = _sponsor_values(request.POST)
        try:
            sponsor, changed = _save_with_logos(request, values, instance=sponsor)
        except sponsors.SponsorErrors as exc:
            errors, status = exc.errors, 400
        else:
            messages.success(request, "Sponsor saved." if changed else "No changes to save.")
            return redirect("studio:sponsor-edit", slug=sponsor.slug)
        sponsor.refresh_from_db()
    rows = sponsor.event_sponsors.select_related("event", "tier").order_by("-event__created_at")
    return render(request, "studio/sponsors/sponsor_edit.html", {
        **_common(request),
        "sponsor": sponsor, "values": values, "errors": errors,
        "readonly": not can(request.user, "webinars.change_sponsor"),
        "rows": rows, "delete_problem": sponsors.sponsor_delete_problem(sponsor),
    }, status=status)


@studio_view(perm=("webinars.view_sponsor", "webinars.delete_sponsor"), methods=("POST",))
def sponsor_delete(request, slug):
    sponsor = get_object_or_404(Sponsor, slug=slug)
    name = sponsor.name
    try:
        sponsors.delete_sponsor(sponsor, user=request.user)
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect("studio:sponsor-edit", slug=slug)
    messages.success(request, f"Deleted sponsor “{name}”.")
    return redirect("studio:sponsors")


@studio_view(perm="webinars.view_sponsortier", write_perm="webinars.change_sponsortier")
def tier_edit(request, slug):
    tier = get_object_or_404(SponsorTier, slug=slug)
    values, errors, status = _tier_values_from(tier), {}, 200
    if request.method == "POST":
        values = _tier_values(request.POST)
        try:
            tier = sponsors.save_tier(_tier_data(values, request.POST), user=request.user, instance=tier)
        except sponsors.SponsorErrors as exc:
            errors, status = exc.errors, 400
            tier.refresh_from_db()
        else:
            messages.success(request, "Tier saved.")
            return redirect("studio:sponsor-tier-edit", slug=tier.slug)
    return render(request, "studio/sponsors/tier_edit.html", {
        **_common(request), "tier": tier, "values": values, "errors": errors,
        "readonly": not can(request.user, "webinars.change_sponsortier"),
        "delete_problem": sponsors.tier_delete_problem(tier),
    }, status=status)


@studio_view(perm=("webinars.view_sponsortier", "webinars.delete_sponsortier"), methods=("POST",))
def tier_delete(request, slug):
    tier = get_object_or_404(SponsorTier, slug=slug)
    name = tier.name
    try:
        sponsors.delete_tier(tier, user=request.user)
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect("studio:sponsor-tier-edit", slug=slug)
    messages.success(request, f"Deleted tier “{name}”.")
    return redirect(reverse("studio:sponsors") + "#tiers")


# ---------------------------------------------------------------------------
# Sponsors on an event
# ---------------------------------------------------------------------------


def _event_sponsor_values(post):
    return {
        "sponsor": post.get("sponsor", "").strip(),
        "tier": post.get("tier", "").strip() or None,
        "position": post.get("position", "").strip() or "0",
        "placements": _placements(post),
        "link_url": post.get("link_url", "").strip(),
        "cta_label": post.get("cta_label", "").strip(),
        "lead_sharing": "lead_sharing" in post,
        "price": post.get("price", "").strip(),
        "currency": post.get("currency", "").strip().lower(),
    }


def _event_sponsor_data(values, post):
    data = {k: v for k, v in values.items() if k not in ("price",)}
    data["price_minor"], data["currency"] = _price_from_post(post, "price", "currency")
    return data


def event_panel(event, user):
    """Context for the Sponsors panel on the event editor."""
    rows = sponsors.event_sponsors(event)
    counts = sponsors.click_counts(event)
    attached = {es.sponsor_id for es in rows}
    return {
        "event_sponsors": [{"row": es, "clicks": counts.get(es.pk, 0),
                            "placements": [sponsors.PLACEMENT_LABELS[p] for p in es.effective_placements],
                            "price": payments.format_amount(es.price_minor, es.currency) if es.price_minor else ""}
                           for es in rows],
        "sponsor_choices": [s for s in Sponsor.objects.order_by("name") if s.pk not in attached],
        "tier_choices": list(SponsorTier.objects.all()),
        "can_add_event_sponsor": user.has_perm("webinars.add_eventsponsor"),
        "can_view_sponsors": user.has_perm("webinars.view_sponsor"),
        "placement_choices": SPONSOR_PLACEMENTS,
        "currencies": payments.CURRENCY_CHOICES,
    }


@studio_view(perm=("webinars.view_event", "webinars.add_eventsponsor"), methods=("POST",))
def event_sponsor_add(request, pk):
    event = get_object_or_404(Event, pk=pk)
    values = _event_sponsor_values(request.POST)
    try:
        es = sponsors.attach(event, _event_sponsor_data(values, request.POST), user=request.user)
    except sponsors.SponsorErrors as exc:
        for field, msgs in exc.errors.items():
            for m in msgs:
                messages.error(request, f"Sponsor not added: {m}")
        return redirect(reverse("studio:event-edit", args=[event.pk]) + "#sponsors-title")
    messages.success(request, f"{es.sponsor.name} added to this event.")
    return redirect(reverse("studio:event-edit", args=[event.pk]) + "#sponsors-title")


@studio_view(perm=("webinars.view_eventsponsor",), write_perm="webinars.change_eventsponsor")
def event_sponsor_edit(request, pk):
    es = get_object_or_404(EventSponsor.objects.select_related("event", "sponsor", "tier"), pk=pk)
    values = {
        "sponsor": es.sponsor_id, "tier": es.tier_id, "position": es.position, "placements": list(es.placements or []),
        "link_url": es.link_url, "cta_label": es.cta_label, "lead_sharing": es.lead_sharing,
        "price": _major(es.price_minor, es.currency), "currency": es.currency,
    }
    errors, status = {}, 200
    if request.method == "POST":
        values = _event_sponsor_values(request.POST)
        values["sponsor"] = es.sponsor_id
        try:
            es = sponsors.update_event_sponsor(es, _event_sponsor_data(values, request.POST), user=request.user)
        except sponsors.SponsorErrors as exc:
            errors, status = exc.errors, 400
        else:
            messages.success(request, "Sponsor placement saved.")
            return redirect("studio:event-sponsor-edit", pk=es.pk)
    return _event_sponsor_page(request, es, values, errors, status)


def _event_sponsor_page(request, es, values=None, errors=None, status=200, new_report_url=None, deliverable_errors=None):
    if values is None:
        values = {
            "sponsor": es.sponsor_id, "tier": es.tier_id, "position": es.position, "placements": list(es.placements or []),
            "link_url": es.link_url, "cta_label": es.cta_label, "lead_sharing": es.lead_sharing,
            "price": _major(es.price_minor, es.currency), "currency": es.currency,
        }
    return render(request, "studio/sponsors/event_sponsor_edit.html", {
        **_common(request), "es": es, "values": values, "errors": errors or {},
        "tier_choices": list(SponsorTier.objects.all()),
        "readonly": not can(request.user, "webinars.change_eventsponsor"),
        "can_remove": can(request.user, "webinars.delete_eventsponsor"),
        "click_url": sponsors.click_url(es),
        **_results_context(request, es, new_report_url),
        **_deliverables_context(request, es, deliverable_errors),
        **_billing_context(request, es),
    }, status=status)


# ---------------------------------------------------------------------------
# Results: metrics, leads and the sponsor report link (webinars/sponsor_analytics.py)
# ---------------------------------------------------------------------------


def _results_context(request, es, new_report_url=None):
    data = sponsor_analytics.report(es)
    rows = []
    for placement in sponsor_analytics.IMPRESSION_PLACEMENTS + ("emails",):
        ctr = data["ctr"].get(placement)
        rows.append((
            sponsors.PLACEMENT_LABELS.get(placement, placement),
            data["impressions"].get(placement),
            data["clicks"][placement],
            None if ctr is None else f"{ctr * 100:.1f}%",
        ))
    if data["clicks"]["link"]:
        rows.append(("Link without a placement", None, data["clicks"]["link"], None))
    return {
        "results": data,
        "result_rows": rows,
        "can_export_leads": es.lead_sharing and request.user.has_perm("webinars.view_person"),
        "can_manage_report_link": can(request.user, "webinars.change_eventsponsor"),
        "report_link_active": sponsor_analytics.report_link_active(es),
        "new_report_url": new_report_url,
    }


def _csv(body, filename):
    response = HttpResponse(body, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "no-store"
    return response


@studio_view(perm="webinars.view_eventsponsor", methods=("GET",))
def event_sponsor_metrics_csv(request, pk):
    es = get_object_or_404(EventSponsor.objects.select_related("event", "sponsor", "tier"), pk=pk)
    return _csv(sponsor_analytics.metrics_csv(es), sponsor_analytics.csv_filename(es, "metrics"))


@studio_view(perm=("webinars.view_eventsponsor", "webinars.view_person"), methods=("GET",))
def event_sponsor_leads_csv(request, pk):
    es = get_object_or_404(EventSponsor.objects.select_related("event", "sponsor", "tier"), pk=pk)
    if not es.lead_sharing:
        messages.error(request, "This sponsor doesn't have lead sharing on this event.")
        return redirect("studio:event-sponsor-edit", pk=es.pk)
    body, count = sponsor_analytics.leads_csv(es)
    audit("sponsor.leads_exported", user=request.user, obj=es, count=count, via="studio")
    return _csv(body, sponsor_analytics.csv_filename(es, "leads"))


@studio_view(perm="webinars.view_eventsponsor", write_perm="webinars.change_eventsponsor", methods=("POST",))
def event_sponsor_report_link(request, pk, action):
    es = get_object_or_404(EventSponsor.objects.select_related("event", "sponsor", "tier"), pk=pk)
    if action == "revoke":
        if sponsor_analytics.revoke_report_link(es, user=request.user):
            messages.success(request, "Report link turned off. The old link no longer works.")
        return redirect(reverse("studio:event-sponsor-edit", args=[es.pk]) + "#results-title")
    if action != "issue":
        return forbidden(request, "That action isn't available here.")
    url, _expires = sponsor_analytics.issue_report_link(es, user=request.user)
    # Rendered, not redirected: the link is shown once and never stored in a cookie or message.
    response = _event_sponsor_page(request, es, new_report_url=url)
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response


# ---------------------------------------------------------------------------
# Billing (Administrators and superusers; webinars/sponsor_billing.py)
# ---------------------------------------------------------------------------


def _billing_context(request, es, values=None, errors=None):
    user = request.user
    if not user.has_perm("webinars.view_sponsorinvoice"):
        return {"show_billing": False}
    summary = sponsor_billing.summary(es)
    currency = es.currency or ""
    return {
        "show_billing": True,
        "can_bill": is_hosting_admin(user),
        "billing_problems": sponsor_billing.billing_problems(),
        "invoices": list(es.invoices.all()),
        "billing": {k: payments.format_amount(v, currency) if (k.endswith("Minor") and v is not None and currency) else v
                    for k, v in summary.items()},
        "invoice_kinds": SponsorInvoice.Kind.choices,
        "invoice_values": values or {
            "amount": _major(summary["remainingMinor"], currency) if summary["remainingMinor"] else "",
            "currency": currency, "kind": "full" if not summary["billedMinor"] else "balance",
            "description": sponsor_billing.default_description(es), "days_until_due": 30,
        },
        "invoice_errors": errors or {},
        "has_contact_email": bool(es.sponsor.contact_email),
    }


def _bill_guard(request):
    if not is_hosting_admin(request.user):
        return forbidden(request, "Only Administrators send and change sponsor invoices.")
    return None


@studio_view(perm="webinars.view_eventsponsor", methods=("POST",))
def invoice_create(request, pk):
    denied = _bill_guard(request)
    if denied:
        return denied
    es = get_object_or_404(EventSponsor.objects.select_related("event", "sponsor", "tier"), pk=pk)
    post = request.POST
    currency = post.get("currency", "").strip().lower()
    try:
        days = int(post.get("days_until_due", "30"))
    except ValueError:
        days = 0
    try:
        amount = payments.parse_major_amount(post.get("amount", ""), currency) if post.get("amount", "").strip() else None
        invoice = sponsor_billing.create_invoice(
            es, amount_minor=amount, currency=currency, kind=post.get("kind", "full"),
            description=post.get("description", ""), days_until_due=days, user=request.user)
    except sponsor_billing.BillingUnavailable as exc:
        messages.error(request, str(exc))
        return redirect(reverse("studio:event-sponsor-edit", args=[es.pk]) + "#billing-title")
    except ValidationError as exc:
        for msgs in exc.message_dict.values():
            for m in msgs:
                messages.error(request, f"Invoice not created: {m}")
        return redirect(reverse("studio:event-sponsor-edit", args=[es.pk]) + "#billing-title")
    return _after_send(request, sponsor_billing.send_invoice(invoice, user=request.user))


def _after_send(request, invoice):
    if invoice.status == SponsorInvoice.Status.OPEN:
        messages.success(request, f"Invoice {invoice.number or ''} sent through Stripe.".replace("  ", " "))
    elif invoice.status == SponsorInvoice.Status.PAID:
        messages.success(request, "Invoice paid.")
    elif invoice.status == SponsorInvoice.Status.NEEDS_RECONCILIATION:
        messages.warning(request, "Stripe didn't answer clearly. Press Retry in a minute: it can't create a second invoice.")
    else:
        messages.error(request, f"Stripe refused the invoice ({invoice.last_error}). Fix the details, then press Retry.")
    return redirect(reverse("studio:event-sponsor-edit", args=[invoice.event_sponsor_id]) + "#billing-title")


@studio_view(perm="webinars.view_eventsponsor", methods=("POST",))
def invoice_action(request, pk, action):
    denied = _bill_guard(request)
    if denied:
        return denied
    invoice = get_object_or_404(SponsorInvoice, pk=pk)
    try:
        if action == "retry":
            return _after_send(request, sponsor_billing.send_invoice(invoice, retry=True, user=request.user))
        if action == "void":
            sponsor_billing.void_invoice(invoice, user=request.user)
            messages.success(request, "Invoice voided.")
        elif action == "refunded":
            sponsor_billing.mark_refunded(invoice, user=request.user)
            messages.success(request, "Recorded as refunded.")
        else:
            return forbidden(request, "That action isn't available here.")
    except sponsor_billing.BillingUnavailable as exc:
        messages.error(request, str(exc))
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    return redirect(reverse("studio:event-sponsor-edit", args=[invoice.event_sponsor_id]) + "#billing-title")


@studio_view(perm=("webinars.view_eventsponsor", "webinars.delete_eventsponsor"), methods=("POST",))
def event_sponsor_delete(request, pk):
    es = get_object_or_404(EventSponsor.objects.select_related("event", "sponsor"), pk=pk)
    event_pk, name = es.event_id, es.sponsor.name
    try:
        sponsors.detach(es, user=request.user)
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect("studio:event-sponsor-edit", pk=es.pk)
    messages.success(request, f"{name} removed from this event.")
    return redirect(reverse("studio:event-edit", args=[event_pk]) + "#sponsors-title")


# ---------------------------------------------------------------------------
# Contract and deliverables (webinars/sponsor_deliverables.py)
# ---------------------------------------------------------------------------


def _deliverables_context(request, es, errors=None):
    return {
        "deliverables": list(es.deliverables.all()),
        "deliverable_summary": sponsor_deliverables.summary(es),
        "deliverable_kinds": SponsorDeliverable.Kind.choices,
        "deliverable_statuses": SponsorDeliverable.Status.choices,
        "deliverable_errors": errors or {},
        "contract_statuses": CONTRACT_STATUSES,
        "can_edit_deliverables": can(request.user, "webinars.change_sponsordeliverable"),
        "today": timezone.localdate(),
    }


def _back(es, anchor="deliverables-title"):
    return redirect(reverse("studio:event-sponsor-edit", args=[es.pk]) + f"#{anchor}")


@studio_view(perm="webinars.view_eventsponsor", write_perm="webinars.change_eventsponsor", methods=("POST",))
def event_sponsor_contract(request, pk):
    es = get_object_or_404(EventSponsor.objects.select_related("event", "sponsor", "tier"), pk=pk)
    values = {
        "contract_status": request.POST.get("contract_status", "none"),
        "contract_signed_on": request.POST.get("contract_signed_on", "").strip() or None,
        "contract_url": request.POST.get("contract_url", "").strip(),
    }
    try:
        sponsors.update_event_sponsor(es, values, user=request.user)
    except sponsors.SponsorErrors as exc:
        for msgs in exc.errors.values():
            for m in msgs:
                messages.error(request, f"Contract not saved: {m}")
    else:
        messages.success(request, "Contract saved.")
    return _back(es)


def _deliverable_values(post):
    return {
        "title": post.get("title", "").strip(),
        "kind": post.get("kind", SponsorDeliverable.Kind.OTHER),
        "status": post.get("status", SponsorDeliverable.Status.PLANNED),
        "due_on": post.get("due_on", "").strip() or None,
        "proof_url": post.get("proof_url", "").strip(),
        "notes": post.get("notes", "").strip(),
    }


@studio_view(perm="webinars.view_eventsponsor", write_perm="webinars.add_sponsordeliverable", methods=("POST",))
def deliverable_add(request, pk):
    es = get_object_or_404(EventSponsor.objects.select_related("event", "sponsor", "tier"), pk=pk)
    try:
        sponsor_deliverables.save(es, _deliverable_values(request.POST), user=request.user)
    except sponsors.SponsorErrors as exc:
        return _event_sponsor_page(request, es, status=400, deliverable_errors=exc.errors)
    messages.success(request, "Deliverable added.")
    return _back(es)


@studio_view(perm="webinars.view_eventsponsor", write_perm="webinars.change_sponsordeliverable", methods=("POST",))
def deliverable_edit(request, pk):
    item = get_object_or_404(SponsorDeliverable.objects.select_related("event_sponsor"), pk=pk)
    es = item.event_sponsor
    if request.POST.get("action") == "delete":
        if not request.user.has_perm("webinars.delete_sponsordeliverable"):
            return forbidden(request, "Your role can't remove deliverables.")
        sponsor_deliverables.delete(item, user=request.user)
        messages.success(request, "Deliverable removed.")
        return _back(es)
    # The list's status menu sends only ``status``; the full edit form sends everything.
    values = {"status": request.POST["status"]} if set(request.POST) <= {"csrfmiddlewaretoken", "status"} else \
        _deliverable_values(request.POST)
    try:
        sponsor_deliverables.save(es, values, instance=item, user=request.user)
    except sponsors.SponsorErrors as exc:
        for msgs in exc.errors.values():
            for m in msgs:
                messages.error(request, f"Not saved: {m}")
    else:
        messages.success(request, "Deliverable saved.")
    return _back(es)
