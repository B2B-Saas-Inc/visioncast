"""Sponsor billing: Stripe invoices from the install's own Stripe account (docs/sponsors.md).

One ``PaymentAccount`` per install (webinars/payments.py) bills sponsors with Stripe Invoicing,
``collection_method=send_invoice``: Stripe emails the sponsor's contact a hosted invoice page and
the sponsor pays there (card or bank transfer, whatever the account offers). No Stripe Connect
and no platform fee: the install belongs to one organisation.

Sending is five idempotent Stripe calls: customer (reused per sponsor and mode), invoice
(``auto_advance=false``, ``pending_invoice_items_behavior=exclude`` so nothing else is swept in),
invoice item, finalize, send. Each step stores the id it got, so a retry skips finished steps.
Idempotency keys are ``sponsor-invoice-<id>-<attempt>-<step>``:

* an *unknown* outcome (timeout, 5xx, 409, 429) leaves the invoice ``needs_reconciliation``; a
  retry replays the same keys, so Stripe never creates a second invoice;
* a *definitive* failure (4xx) leaves it ``failed``; a staff retry bumps ``attempt``.

Paid, void and uncollectible come only from signed webhooks (``on_invoice_event``, called from
``payments.process_webhook``), matched by our metadata id *and* the Stripe invoice id, the mode
and the amount. Refunds and credits happen in Stripe; staff record them (``mark_refunded``).
"""
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from webinars import payments
from webinars.audit import audit
from webinars.models import EventSponsor, PaymentAccount, Sponsor, SponsorInvoice

STALE_SENDING = timedelta(minutes=5)
MAX_DAYS_UNTIL_DUE = 365
RETRYABLE = (SponsorInvoice.Status.DRAFT, SponsorInvoice.Status.FAILED, SponsorInvoice.Status.NEEDS_RECONCILIATION)


class BillingUnavailable(Exception):
    """No enabled, configured Stripe account: nothing is sent."""


def billing_problems():
    """Why invoices can't be sent right now (readiness messages, no secrets)."""
    account = payments.active_account()
    if account is None:
        return ["Set up and enable Stripe under Payments first."]
    problems = payments.account_problems(account)
    if not payments.payments_available(account):
        problems = problems or ["Stripe isn't ready to use."]
    return problems


def _account():
    account = payments.active_account()
    if not payments.payments_available(account):
        raise BillingUnavailable("Stripe isn't configured or enabled.")
    return account


# ---------------------------------------------------------------------------
# Amounts
# ---------------------------------------------------------------------------


def billed_minor(es):
    """What's been billed (sending, open, paid or awaiting a check) for ``es``, in its currency."""
    return SponsorInvoice.objects.filter(event_sponsor=es, status__in=SponsorInvoice.BILLED).aggregate(
        n=Sum("amount_minor"))["n"] or 0


def paid_minor(es):
    return SponsorInvoice.objects.filter(event_sponsor=es, status=SponsorInvoice.Status.PAID).aggregate(
        n=Sum("amount_minor"))["n"] or 0


def summary(es):
    billed, paid = billed_minor(es), paid_minor(es)
    remaining = max((es.price_minor or 0) - billed, 0) if es.price_minor is not None else None
    return {"agreedMinor": es.price_minor, "currency": es.currency, "billedMinor": billed, "paidMinor": paid,
            "remainingMinor": remaining}


def default_description(es):
    tier = f"{es.tier.name} sponsorship" if es.tier_id else "Sponsorship"
    return f"{tier}: {es.event.public_title}"[:200]


# ---------------------------------------------------------------------------
# Create and send
# ---------------------------------------------------------------------------


def create_invoice(es, *, amount_minor=None, currency=None, kind=SponsorInvoice.Kind.FULL, description="",
                   days_until_due=30, user=None, api_key=None):
    """Record an invoice for ``es`` (not yet sent). Defaults to what's left of the agreed price.

    Refuses amounts over what's left of the agreed price, so deposits and installments can't add
    up to more than the deal. Raises ``ValidationError`` (field names: amount_minor, currency,
    kind, description, days_until_due, contact_email) or ``BillingUnavailable``."""
    account = _account()
    with transaction.atomic():
        es = EventSponsor.objects.select_for_update().select_related("event", "sponsor", "tier").get(pk=es.pk)
        errors = {}
        if not es.sponsor.contact_email:
            errors["contact_email"] = "Add the sponsor's contact email first: Stripe sends the invoice there."
        if kind not in SponsorInvoice.Kind.values:
            errors["kind"] = "Choose full, deposit, installment or balance."
        if not isinstance(days_until_due, int) or isinstance(days_until_due, bool) or not 1 <= days_until_due <= MAX_DAYS_UNTIL_DUE:
            errors["days_until_due"] = f"Between 1 and {MAX_DAYS_UNTIL_DUE} days."
        description = (description or "").strip() or default_description(es)
        if len(description) > 200 or any(ord(c) < 32 for c in description):
            errors["description"] = "One line, at most 200 characters."
        currency = (currency or es.currency or "").lower()
        if amount_minor is None:
            amount_minor = max((es.price_minor or 0) - billed_minor(es), 0) if es.price_minor is not None else None
        if amount_minor is None:
            errors["amount_minor"] = "Enter an amount, or set the agreed price first."
        else:
            try:
                amount_minor, currency = payments.clean_price(amount_minor, currency)
            except ValidationError as exc:
                for key, msgs in exc.message_dict.items():
                    errors["currency" if key == "ticket_currency" else "amount_minor"] = msgs[0]
        if not errors and es.price_minor is not None:
            if currency != es.currency:
                errors["currency"] = f"The agreed price is in {es.currency.upper()}."
            elif amount_minor > es.price_minor - billed_minor(es):
                left = es.price_minor - billed_minor(es)
                errors["amount_minor"] = f"Only {payments.format_amount(max(left, 0), currency)} of the agreed price is left to bill."
        if errors:
            raise ValidationError(errors)
        invoice = SponsorInvoice.objects.create(
            event_sponsor=es, account=account, mode=account.mode, kind=kind, description=description,
            amount_minor=amount_minor, currency=currency, days_until_due=days_until_due,
            created_by=user if getattr(user, "is_authenticated", False) else None,
        )
        audit("sponsor_invoice.created", user=user, api_key=api_key, obj=invoice, event_sponsor_id=str(es.pk),
              amount_minor=amount_minor, currency=currency)
    return invoice


def _key(invoice, step):
    return f"sponsor-invoice-{invoice.pk}-{invoice.attempt}-{step}"


def _claim(invoice_id, *, retry):
    """Move an invoice to ``sending`` (one sender at a time). Returns the locked row or raises."""
    with transaction.atomic():
        invoice = SponsorInvoice.objects.select_for_update().select_related(
            "event_sponsor__sponsor", "event_sponsor__event", "account").get(pk=invoice_id)
        stale = invoice.status == SponsorInvoice.Status.SENDING and invoice.updated_at < timezone.now() - STALE_SENDING
        if invoice.status not in RETRYABLE and not stale:
            raise ValidationError(f"This invoice is {invoice.get_status_display().lower()}; it can't be sent again.")
        if retry and invoice.status == SponsorInvoice.Status.FAILED:
            invoice.attempt += 1  # definitive failure: Stripe must see new keys after the data was fixed
        invoice.status = SponsorInvoice.Status.SENDING
        invoice.last_error = ""
        invoice.save(update_fields=["status", "attempt", "last_error", "updated_at"])
    return invoice


def _fail(invoice, kind, data, step):
    status = SponsorInvoice.Status.NEEDS_RECONCILIATION if kind == "unknown" else SponsorInvoice.Status.FAILED
    error = str((data or {}).get("error") or "error")[:200]
    SponsorInvoice.objects.filter(pk=invoice.pk).update(status=status, last_error=f"{step}: {error}"[:300],
                                                        updated_at=timezone.now())
    audit("sponsor_invoice.send_failed", obj=invoice, step=step, outcome=kind)
    invoice.refresh_from_db()
    return invoice


def _id(data, prefix):
    value = (data or {}).get("id")
    return value if isinstance(value, str) and value.startswith(prefix) and len(value) <= 255 else None


def _customer(invoice, secret):
    sponsor = Sponsor.objects.get(pk=invoice.event_sponsor.sponsor_id)
    if sponsor.stripe_customer_id and sponsor.stripe_customer_mode == invoice.mode:
        return "ok", sponsor.stripe_customer_id
    form = {"name": sponsor.name[:200], "email": sponsor.contact_email, "metadata[sponsor_id]": str(sponsor.pk)}
    if sponsor.contact_name:
        form["metadata[contact_name]"] = sponsor.contact_name[:200]
    kind, data = payments.stripe_request("POST", "/v1/customers", secret=secret, form=form,
                                         idempotency_key=f"sponsor-customer-{sponsor.pk}-{invoice.mode}-{invoice.attempt}")
    customer = _id(data, "cus_") if kind == "ok" else None
    if customer is None:
        return (kind if kind != "ok" else "unknown"), data
    Sponsor.objects.filter(pk=sponsor.pk).update(stripe_customer_id=customer, stripe_customer_mode=invoice.mode)
    return "ok", customer


def send_invoice(invoice, *, retry=False, user=None, api_key=None):
    """Create, finalize and send ``invoice`` in Stripe. Returns the invoice (check ``status``)."""
    account = _account()
    invoice = _claim(invoice.pk, retry=retry)
    if invoice.account_id != account.pk or invoice.mode != account.mode:
        SponsorInvoice.objects.filter(pk=invoice.pk).update(
            status=SponsorInvoice.Status.FAILED, last_error="The Stripe account or mode changed; void this and create a new one.")
        invoice.refresh_from_db()
        return invoice
    secret = payments._secret(account)
    es = invoice.event_sponsor

    if not invoice.stripe_customer_id:
        kind, customer = _customer(invoice, secret)
        if kind != "ok":
            return _fail(invoice, kind, customer, "customer")
        invoice.stripe_customer_id = customer
        invoice.save(update_fields=["stripe_customer_id", "updated_at"])

    if not invoice.stripe_invoice_id:
        form = {
            "customer": invoice.stripe_customer_id,
            "collection_method": "send_invoice",
            "days_until_due": str(invoice.days_until_due),
            "currency": invoice.currency,
            "description": invoice.description,
            "auto_advance": "false",
            "pending_invoice_items_behavior": "exclude",
            "metadata[sponsor_invoice_id]": str(invoice.pk),
            "metadata[event_id]": str(es.event_id),
            "metadata[sponsor_id]": str(es.sponsor_id),
        }
        kind, data = payments.stripe_request("POST", "/v1/invoices", secret=secret, form=form,
                                             idempotency_key=_key(invoice, "invoice"))
        stripe_id = _id(data, "in_") if kind == "ok" else None
        if stripe_id is None:
            return _fail(invoice, kind if kind != "ok" else "unknown", data, "invoice")
        invoice.stripe_invoice_id = stripe_id
        invoice.save(update_fields=["stripe_invoice_id", "updated_at"])

    if not invoice.stripe_invoice_item_id:
        form = {"customer": invoice.stripe_customer_id, "invoice": invoice.stripe_invoice_id,
                "amount": str(invoice.amount_minor), "currency": invoice.currency, "description": invoice.description}
        kind, data = payments.stripe_request("POST", "/v1/invoiceitems", secret=secret, form=form,
                                             idempotency_key=_key(invoice, "item"))
        item = _id(data, "ii_") if kind == "ok" else None
        if item is None:
            return _fail(invoice, kind if kind != "ok" else "unknown", data, "item")
        invoice.stripe_invoice_item_id = item
        invoice.save(update_fields=["stripe_invoice_item_id", "updated_at"])

    for step, path in (("finalize", f"/v1/invoices/{invoice.stripe_invoice_id}/finalize"),
                       ("send", f"/v1/invoices/{invoice.stripe_invoice_id}/send")):
        form = {"auto_advance": "false"} if step == "finalize" else {}
        kind, data = payments.stripe_request("POST", path, secret=secret, form=form, idempotency_key=_key(invoice, step))
        if kind != "ok":
            return _fail(invoice, kind, data, step)
        if _amount_due(data) not in (None, invoice.amount_minor):
            return _fail(invoice, "unknown", {"error": "amount differs in Stripe"}, step)
    with transaction.atomic():
        locked = SponsorInvoice.objects.select_for_update().get(pk=invoice.pk)
        if locked.status == SponsorInvoice.Status.SENDING:  # a webhook may already have marked it paid
            locked.status = SponsorInvoice.Status.OPEN
        locked.sent_at = locked.sent_at or timezone.now()
        locked.number = str(data.get("number") or "")[:64]
        url = data.get("hosted_invoice_url")
        if isinstance(url, str) and url.startswith("https://") and len(url) <= 2000:
            locked.hosted_invoice_url = url
        locked.save()
    audit("sponsor_invoice.sent", user=user, api_key=api_key, obj=locked)
    return locked


def _amount_due(data):
    value = (data or {}).get("amount_due")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


# ---------------------------------------------------------------------------
# Void, refunds
# ---------------------------------------------------------------------------


def void_invoice(invoice, *, user=None, api_key=None):
    """Cancel an unpaid invoice. Never-sent invoices are voided here only; sent ones in Stripe too."""
    with transaction.atomic():
        invoice = SponsorInvoice.objects.select_for_update().get(pk=invoice.pk)
        if invoice.status in (SponsorInvoice.Status.DRAFT, SponsorInvoice.Status.FAILED) and not invoice.stripe_invoice_id:
            invoice.status, invoice.closed_at = SponsorInvoice.Status.VOID, timezone.now()
            invoice.save()
            audit("sponsor_invoice.voided", user=user, api_key=api_key, obj=invoice, source="local")
            return invoice
        if invoice.status not in (SponsorInvoice.Status.OPEN, SponsorInvoice.Status.FAILED,
                                  SponsorInvoice.Status.NEEDS_RECONCILIATION):
            raise ValidationError(f"A {invoice.get_status_display().lower()} invoice can't be voided.")
        if not invoice.stripe_invoice_id:
            # The create call's outcome is unknown: Stripe may hold an invoice we have no id for.
            raise ValidationError("Retry sending first, so we learn whether Stripe created the invoice.")
    account = _account()
    if invoice.account_id != account.pk:
        raise ValidationError("This invoice belongs to a different Stripe account. Void it in Stripe.")
    kind, data = payments.stripe_request("POST", f"/v1/invoices/{invoice.stripe_invoice_id}/void",
                                         secret=payments._secret(account), idempotency_key=f"sponsor-invoice-{invoice.pk}-void")
    source = "stripe"
    if kind == "failed" and invoice.sent_at is None:
        # Stripe only voids finalized invoices. One that never finalized is a draft nobody was sent
        # and that can't be paid (auto_advance is off), so it is closed here; staff may delete it in Stripe.
        source = "local_stripe_draft"
    elif kind != "ok":
        if kind == "failed":
            raise ValidationError("Stripe refused to void this invoice. Check it in the Stripe dashboard.")
        raise ValidationError("Stripe didn't confirm the void. Try again in a minute.")
    with transaction.atomic():
        invoice = SponsorInvoice.objects.select_for_update().get(pk=invoice.pk)
        if invoice.status != SponsorInvoice.Status.PAID:
            invoice.status, invoice.closed_at = SponsorInvoice.Status.VOID, timezone.now()
            invoice.save()
    audit("sponsor_invoice.voided", user=user, api_key=api_key, obj=invoice, source=source)
    return invoice


def mark_refunded(invoice, *, user=None, api_key=None):
    """Record a refund or credit note staff made in Stripe for a paid invoice. Moves no money."""
    with transaction.atomic():
        invoice = SponsorInvoice.objects.select_for_update().get(pk=invoice.pk)
        if invoice.status != SponsorInvoice.Status.PAID:
            raise ValidationError("Only paid invoices can be marked refunded.")
        invoice.status, invoice.closed_at = SponsorInvoice.Status.REFUNDED, timezone.now()
        invoice.save()
    audit("sponsor_invoice.refunded", user=user, api_key=api_key, obj=invoice)
    return invoice


def detach_problem(es):
    if SponsorInvoice.objects.filter(event_sponsor=es).exists():
        return "This sponsor has invoices for this event. Invoices are the billing record, so the sponsor stays on the event."
    return None


# ---------------------------------------------------------------------------
# Webhooks (called inside payments.process_webhook's transaction)
# ---------------------------------------------------------------------------

INVOICE_EVENTS = ("invoice.paid", "invoice.voided", "invoice.marked_uncollectible")


def on_invoice_event(event_type, obj, account):
    """Apply a signed ``invoice.*`` event to the sponsor invoice it names. Returns an outcome string."""
    metadata = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
    invoice_id, stripe_id = metadata.get("sponsor_invoice_id"), obj.get("id")
    if not invoice_id or not isinstance(stripe_id, str):
        return "ignored"
    try:
        import uuid

        uuid.UUID(str(invoice_id))
    except (TypeError, ValueError):
        return "ignored"
    invoice = SponsorInvoice.objects.select_for_update().filter(pk=invoice_id).first()
    if invoice is None:
        return "unknown_invoice"
    if invoice.account_id != account.pk or bool(obj.get("livemode")) != (account.mode == PaymentAccount.Mode.LIVE):
        return "mismatch"
    if invoice.stripe_invoice_id and invoice.stripe_invoice_id != stripe_id:
        return "mismatch"
    if obj.get("currency") not in (None, invoice.currency):
        return "mismatch"
    now = timezone.now()
    if event_type == "invoice.paid":
        paid = obj.get("amount_paid")
        if not isinstance(paid, int) or isinstance(paid, bool) or paid < invoice.amount_minor:
            invoice.last_error = "Stripe reported a payment below the invoice amount."
            invoice.save(update_fields=["last_error", "updated_at"])
            return "amount_mismatch"
        if invoice.status in (SponsorInvoice.Status.PAID, SponsorInvoice.Status.REFUNDED):
            return "duplicate"
        invoice.stripe_invoice_id = invoice.stripe_invoice_id or stripe_id
        invoice.status, invoice.paid_at = SponsorInvoice.Status.PAID, now
        invoice.last_error = ""
        invoice.save()
        audit("sponsor_invoice.paid", obj=invoice)
        return "paid"
    if invoice.status in (SponsorInvoice.Status.PAID, SponsorInvoice.Status.REFUNDED):
        return "ignored"
    invoice.status = SponsorInvoice.Status.VOID if event_type == "invoice.voided" else SponsorInvoice.Status.UNCOLLECTIBLE
    invoice.closed_at = now
    invoice.save()
    audit("sponsor_invoice." + ("voided" if event_type == "invoice.voided" else "uncollectible"), obj=invoice, source="stripe")
    return invoice.status


def serialize_invoice(invoice):
    return {
        "id": str(invoice.pk),
        "eventSponsorId": str(invoice.event_sponsor_id),
        "kind": invoice.kind,
        "description": invoice.description,
        "amountMinor": invoice.amount_minor,
        "currency": invoice.currency,
        "daysUntilDue": invoice.days_until_due,
        "status": invoice.status,
        "mode": invoice.mode,
        "number": invoice.number,
        "hostedInvoiceUrl": invoice.hosted_invoice_url or None,
        "stripeInvoiceId": invoice.stripe_invoice_id,
        "sentAt": payments._iso(invoice.sent_at),
        "paidAt": payments._iso(invoice.paid_at),
        "closedAt": payments._iso(invoice.closed_at),
        "lastError": invoice.last_error,
        "createdAt": payments._iso(invoice.created_at),
    }
