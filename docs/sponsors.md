# Sponsors

Put one or more sponsors on an event. Sponsors are saved once in a library and reused on any event. Each event shows its sponsors through the public API, the hosted waiting room and the attendee emails, and every sponsor link is a tracked link that counts clicks and adds UTM parameters.

This page covers the library, tiers, sponsors on events, placements, logos, tracked links, billing through Stripe invoices, results with CSV export, attendee consent for lead sharing, the sponsor report link, contract and deliverables tracking, and sponsors in the live add-on's lobby and live room.

## Concepts

| Thing | What it is | Code |
|---|---|---|
| **Sponsor** | A saved company: name, slug, tagline, website, logo for light backgrounds, logo for dark backgrounds, alt text, and a private contact and notes. | `Sponsor` |
| **Tier** | A level such as Title, Gold or Partner. Sets the order (`rank`, lower first), the logo size (`large`, `medium`, `small`), the default placements, a cap on sponsors per event (`maxPerEvent`) and a default price. Optional. | `SponsorTier` |
| **Sponsor on an event** | One sponsor on one event, with its tier, order inside the tier, placements, a link for this event, a button label, the agreed price and whether lead sharing was negotiated. | `EventSponsor` |
| **Click** | One counted visit through a tracked link: the placement and the time, nothing about the visitor. | `SponsorClick` |

**Placements** are where a sponsor appears: `event_page`, `lobby` (the waiting room), `live_room` and `emails`. A sponsor on an event uses its own placements when any are set, else its tier's, else all four.

**Logos** follow the event cover rules: PNG, JPEG or WebP uploaded in the studio (validated, re-encoded, metadata stripped, served from `/media/covers/<id>.<ext>`), or an https URL, never both. Logos may also be **SVG**. An uploaded SVG is parsed and rebuilt against an allowlist (`webinars/svg.py`): DOCTYPEs and entities are refused, and scripts, event handlers, `foreignObject`, embedded images, links, animation and every non-local reference (`href`, `url(...)`, `@import`) are removed. It needs a `viewBox` or a width and height. It is served as `image/svg+xml` with `nosniff` and `CSP: default-src 'none'; style-src 'unsafe-inline'; sandbox`. Many email clients don't show SVG, so if your own email templates use `logo.url` from webhooks or the API, upload a PNG there. Without a logo, pages show the sponsor's name.

**Private fields.** The contact name, contact email, notes, agreed price and the lead-sharing flag never appear in the public API, webhooks or emails. Read-only (`config_read`) management keys get the contact fields and notes as `null`.

## Public API

`GET /api/v1/events` and `GET /api/v1/events/<slug>` include `sponsors`, in display order (tier rank, then order inside the tier, sponsors without a tier last):

```json
"sponsors": [
  {
    "name": "Acme Cloud",
    "slug": "acme-cloud",
    "tagline": "Cloud for builders",
    "tier": {"name": "Gold", "slug": "gold", "rank": 1, "logoSize": "large"},
    "logo": {"url": "https://webinars.example.com/media/covers/….png", "width": 600, "height": 200, "alt": "Acme Cloud logo"},
    "logoDark": null,
    "websiteUrl": "https://acme.example.org/",
    "clickUrl": "https://webinars.example.com/s/Xc9…",
    "impressionUrl": "https://webinars.example.com/s/Xc9…/view",
    "ctaLabel": "Book a demo",
    "placements": ["event_page", "lobby", "emails"]
  }
]
```

Render the sponsors whose `placements` include the place you're drawing. Link the logo to `clickUrl` with `?p=<placement>` added (for example `?p=event_page`) so the click is counted for that placement, and use `rel="sponsored"`. Use `logoDark` on dark backgrounds when it isn't null. `width` and `height` are null for logos given as URLs.

To count views, load `impressionUrl` with `?p=event_page` (or `?p=lobby` / `?p=live_room` on your own lobby or live page) where the logo is shown, for example as `<img src="…/view?p=event_page" alt="" width="1" height="1">`. It answers a 1x1 GIF and counts at most 3 views per visitor address and link every 10 minutes. Pages that don't load it simply show no views for that placement.

Webhook payloads carry the same list in `event.sponsors`.

When at least one sponsor on the event has lead sharing, the event also has `sponsorLeadSharing` (otherwise `null`):

```json
"sponsorLeadSharing": {
  "disclosureVersion": "9b1c0e7d2a4f6e11",
  "disclosureText": "Share my name, email address, company and job title with this event's sponsors (Acme Cloud) so they can contact me about their products and services. I can withdraw this at any time.",
  "sponsors": ["Acme Cloud"]
}
```

Show `disclosureText` next to an unticked checkbox on the registration form. See [Leads](#leads).

## Tracked links

`GET /s/<token>?p=<placement>` counts one click and redirects (302) to the sponsor's link for the event, or its website. It adds `utm_source=visioncast`, `utm_medium=sponsorship`, `utm_campaign=<event slug>` and `utm_content=<placement>` (`link` when none), but never replaces a UTM parameter that's already on the link. Clicks are counted at most 3 times per visitor address and link every 10 minutes; past that, the visitor is still redirected. Links only work while the event is public or unlisted; anything else is a 404.

## Live room

When an event's session runs on the [live add-on](../live/README.md), sponsors placed in `lobby` or `live_room` are sent to the live room and shown in a strip under the stage: `lobby` ones before the session starts, `live_room` ones while it's live. Each logo links through the tracked link (`p=lobby` or `p=live_room`, `rel="sponsored"`) and counts one view per placement per page load.

* The list goes out with the room status sync (about once a minute, from 24 hours before the session until it ends) and only when it changed. At most 12 sponsors, https logos only.
* The live page allows images from exactly those sponsors' origins in its Content-Security-Policy.
* A live server that predates sponsors answers 404 to the sponsor list; the room's status sync carries on and the error is logged.

## Waiting room and emails

* The hosted waiting room (`/w/<code>/`) shows a "Brought to you by" row with the logos of sponsors placed in `lobby`, sized by tier.
* Transactional attendee emails (Resend, Amazon SES, PostHog email) get a `{sponsors}` placeholder, filled with a "Brought to you by:" block listing each sponsor placed in `emails` with its tracked link (`p=emails`). The built-in confirmation, reminder, thank-you, no-show, recording and follow-up messages end with it. It's empty when there are no such sponsors, and it can't be used in a subject.

## Contract and deliverables

Each sponsor on an event has a **contract** status (`none`, `sent`, `signed`, `cancelled`), the date it was signed (set to today when marked signed without one, cleared otherwise) and an optional https link to the signed document.

**Deliverables** are what was promised: a title, a kind (`mention`, `session`, `email`, `social`, `content`, `booth`, `leads`, `other`), a status (`planned`, `in_progress`, `delivered`, `waived`), a due date, an https proof link and internal notes. Marking one delivered stamps `deliveredAt`; moving it back clears it. At most 50 per sponsor on an event. The summary counts total, delivered, waived, open and overdue (open and past due).

The [report link](#report-link) shows a "What we agreed" table with each deliverable's title, kind, status, due date and proof link, never the notes.

## Leads

A sponsor with **lead sharing** on an event receives the details of registrants who agreed to share them, and nobody else.

* **Asking.** The registration form shows `sponsorLeadSharing.disclosureText` next to an unticked checkbox and sends `consents.sponsors: {"granted": true|false, "disclosureVersion": "<sponsorLeadSharing.disclosureVersion>"}`. With the browser SDK, name the checkbox `consents.sponsors` and put the version in `data-disclosure-version`. The hosted waiting room's registration form asks on its own.
* **Version.** The version is a hash of the lead-sharing sponsors and the text. A grant with any other version is refused with 400 (`consents.sponsors.disclosureVersion`), so nobody agrees to a list they weren't shown. A paid registration whose sponsor list changed during checkout is registered with nothing shared.
* **Evidence.** Each answer is stored per registration (`SponsorLeadConsent`): granted or not, the text shown, its version, the sponsors it named, the time and the source. Answering no after yes records a withdrawal. Unverified submissions (an unknown browser using a known email) record nothing.
* **Who is a lead.** A registration whose latest answer is yes and named this sponsor, that is still registered, verified, and whose person hasn't been erased. A sponsor added after someone agreed never gets that person.
* **What's shared.** First and last name, email, company, job title, the session time, attendance, and when they registered and agreed. Never the phone number or answers to custom questions.
* **Webhook.** `sponsor_lead.shared` goes to destinations subscribed to it when someone agrees, with `registration.sponsorLeadSharing` naming the sponsors. Use it to push leads to a CRM. It's cancelled before sending if they withdrew in the meantime.

## Results

Each sponsor on an event has these numbers (studio page, `GET …/report`, the report link and the metrics CSV):

| Metric | Meaning |
|---|---|
| `audience` | Registered, cancelled, attended and no-show registrations on the event's sessions. Attendance as recorded; an RSVP is never counted as attendance. |
| `impressions` | Times shown, per placement: the waiting room counts its own page loads, the event page and live room count through `impressionUrl`. At most 3 per visitor and link every 10 minutes. Emails aren't counted. |
| `clicks` | Counted tracked-link clicks per placement, plus `link` for clicks without a placement. |
| `ctr` | Clicks ÷ impressions per placement; `null` where nothing was counted as shown. The total uses only placements that count views. |
| `leads` | Current leads ([Leads](#leads)); `null` without lead sharing. |
| `daily` | Impressions and clicks per UTC day. |

The metrics CSV has one row per number (`section,name,metric,value`). The leads CSV has `first_name, last_name, email, company, job_title, session_starts_at, attendance, registered_at, consented_at`. Cells that a spreadsheet would run as a formula start with `'`.

## Report link

A read-only page for the sponsor, without a studio login: `/sponsor-report/<token>`. It shows the audience, views, clicks and click rate per placement, with the metrics CSV, and the leads CSV when the sponsor has lead sharing.

* Editors make it on the sponsor's page on the event (or `POST …/report-link`). The link is shown once; only its SHA-256 is stored. Making a new one stops the old one. **Turn off** (or `DELETE …/report-link`) ends it.
* It expires 90 days after the event's last session ends, or after `days` (1 to 365) when given over the API.
* Unknown, expired and revoked links are all 404. Pages are never cached or indexed and send no referrer. At most 60 requests per visitor address every 10 minutes.
* Every leads download is audited (`sponsor.leads_exported`, `via: report_link`).

## Studio

**Content → Sponsors** holds the library and the tiers. On an event's page, the **Sponsors** panel lists the event's sponsors with their click counts and adds a saved sponsor. Each sponsor on an event has its own page with its settings, contract and deliverables, its results (views, clicks and click rate per placement, the audience and leads), CSV downloads, the report link, its tracked link and a remove button.

| | Superuser / Administrator | Editor | Analyst |
|---|---|---|---|
| See sponsors, tiers, clicks | Yes | Yes | Yes |
| Add and edit saved sponsors | Yes | Yes | No |
| Delete a saved sponsor (only when on no event) | Yes | No | No |
| Add, change and delete tiers | Yes | No | No |
| Add, change and remove sponsors on events | Yes | Yes | No |
| Contract, add, change and remove deliverables | Yes | Yes | No |
| Results and the metrics CSV | Yes | Yes | Yes |
| Make or turn off a sponsor's report link | Yes | Yes | No |
| Download leads (personal data) | Yes | No | No |

A tier's `maxPerEvent` is checked when a sponsor is added or moved to that tier, under the event's row lock.

## Management API

All need `content_write`; `GET` also accepts `config_read` (without contact fields and notes).

| Method | Path | Body / notes |
|---|---|---|
| GET, POST | `/api/v1/manage/sponsors` | `name`*, `slug`*, `tagline`, `websiteUrl`, `logoUrl`, `logoDarkUrl`, `logoAlt`, `contactName`, `contactEmail`, `notes`. URLs must be https. |
| GET, PATCH, DELETE | `/api/v1/manage/sponsors/<slug>` | DELETE is 409 while the sponsor is on an event. |
| GET, POST | `/api/v1/manage/sponsor-tiers` | `name`*, `slug`*, `rank`, `logoSize`, `placements`, `maxPerEvent`, `defaultPriceMinor`, `currency` |
| GET, PATCH, DELETE | `/api/v1/manage/sponsor-tiers/<slug>` | DELETE is 409 while an event uses the tier. |
| GET, POST | `/api/v1/manage/events/<id>/sponsors` | `sponsor`* (slug), `tier` (slug or null), `position`, `placements`, `linkUrl`, `ctaLabel`, `leadSharing`, `priceMinor`, `currency`, `contractStatus`, `contractSignedOn`, `contractUrl` (https). Without `priceMinor`, the tier's default price is copied. |
| GET, PATCH, DELETE | `/api/v1/manage/event-sponsors/<id>` | The sponsor itself can't change; remove it and add the other one. |
| GET | `/api/v1/manage/event-sponsors/<id>/report` | [Results](#results). Also accepts `reporting` keys. |
| GET | `/api/v1/manage/event-sponsors/<id>/leads` | `reporting` only (personal data). 409 without lead sharing. Audited. |
| POST, DELETE | `/api/v1/manage/event-sponsors/<id>/report-link` | POST `{"days"?: 1–365}` returns `{url, expiresAt}` once; DELETE turns it off. |
| GET, POST | `/api/v1/manage/event-sponsors/<id>/deliverables` | `title`*, `kind`, `status`, `dueOn`, `proofUrl` (https), `notes`, `position` |
| GET, PATCH, DELETE | `/api/v1/manage/sponsor-deliverables/<id>` | |

Prices are integer minor units in one of the ticket currencies (`payments.CURRENCIES`), between 50 and 99,999,999. Logo uploads happen in the studio only.

## Billing

Sponsors are billed with **Stripe invoices from the install's own Stripe account**, the one set up under **Payments** ([tickets.md](tickets.md#stripe-account)). There's no Stripe Connect and no platform fee: one install serves one organisation (`webinars/sponsor_billing.py`).

**What happens when you send an invoice.** VisionCast makes five idempotent Stripe calls:

1. It creates a customer for the sponsor, with the sponsor's name and contact email. The customer is reused for later invoices in the same mode.
2. It creates an invoice with `collection_method=send_invoice`, `auto_advance=false`, `pending_invoice_items_behavior=exclude` and our ids in `metadata`.
3. It adds one invoice item.
4. It finalizes the invoice.
5. It sends it.

Stripe then emails the sponsor's contact a hosted invoice page, where they pay with whatever methods your Stripe account offers, such as card or bank transfer.

**Deposits and installments.** Each one is its own invoice, typed as full, deposit, installment or balance. The amount defaults to what's left of the agreed price. Invoices that aren't void, uncollectible or refunded can't add up to more than the agreed price, and they use its currency.

**Statuses.**

| Status | Meaning |
|---|---|
| `draft` | Recorded, not sent yet. |
| `sending` | A send is running. |
| `failed` | Stripe refused a step. Fix the cause, such as a bad email, then Retry. A retry after a failure uses new idempotency keys. |
| `needs_reconciliation` | Stripe didn't answer clearly (timeout, 5xx, 409, 429). Retry replays the same keys, so Stripe never creates a second invoice. |
| `open` | Sent, unpaid. |
| `paid` | Set only by a signed `invoice.paid` webhook. The webhook must match our invoice id, the Stripe invoice id, the mode, the currency and at least the full amount. |
| `void` | Voided here, or by a signed `invoice.voided` webhook. |
| `uncollectible` | Set by a signed `invoice.marked_uncollectible` webhook. |
| `refunded` | Staff recorded a refund or credit note made in Stripe. No money moves from VisionCast. |

**Voiding.** Voiding an invoice that was never sent closes it here. Voiding a sent one voids it in Stripe too. An invoice whose create call had an unknown outcome must be retried before it can be voided, so VisionCast learns whether Stripe holds it.

**Cancelled events.** Nothing changes automatically. Void the open invoices, and refund paid ones in Stripe, then record the refunds here.

**Records stay.** A sponsor with invoices can't be removed from its event, and an event with sponsor invoices can't be deleted.

**Operator setup.** Stripe must be configured and enabled under Payments, with `api.stripe.com` on `WEBHOOK_HOST_ALLOWLIST`. The sponsor needs a contact email. In Stripe, add `invoice.paid`, `invoice.voided` and `invoice.marked_uncollectible` to the webhook endpoint's events.

**Who can bill.** In the studio, Administrators and superusers create, send, retry, void and mark invoices refunded, from the **Billing** panel on a sponsor's page for the event. Editors and Analysts see the invoices only. Over the API, every billing call needs `payments_admin`:

| Method | Path | Body / notes |
|---|---|---|
| GET | `/api/v1/manage/event-sponsors/<id>/invoices` | Invoices, plus a summary of the agreed, billed, paid and remaining amounts. |
| POST | `/api/v1/manage/event-sponsors/<id>/invoices` | `amountMinor`, `currency`, `kind`, `description`, `daysUntilDue` (1–365), `send` (default true). Returns 503 `payments_unavailable` without Stripe. |
| POST | `/api/v1/manage/sponsor-invoices/<id>/send` | `{"confirm": true}`. Retries a draft, failed or unclear invoice. |
| POST | `/api/v1/manage/sponsor-invoices/<id>/void` | `{"confirm": true}` |
| POST | `/api/v1/manage/sponsor-invoices/<id>/mark-refunded` | `{"confirm": true}`. Bookkeeping only. |

Stripe calls are mocked in the tests. Like the paid ticket flow (R12 in [remaining-gaps.md](remaining-gaps.md)), invoicing has not been run against a Stripe test account yet.

## Audit

`sponsor.saved`, `sponsor.deleted`, `sponsor.report_link_issued`, `sponsor.report_link_revoked`, `sponsor.leads_exported` (with the count and `via`: studio, api or report_link), `sponsor.lead_consent_withdrawn`, `sponsor_tier.saved`, `sponsor_tier.deleted`, `event_sponsor.added`, `event_sponsor.saved`, `event_sponsor.removed`, `sponsor_deliverable.added`, `.saved`, `.removed`, `sponsor_invoice.created`, `.sent`, `.send_failed`, `.paid`, `.voided`, `.uncollectible`, `.refunded`. No contact details are logged.
