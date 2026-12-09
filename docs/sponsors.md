# Sponsors

Put one or more sponsors on an event. Sponsors are saved once in a library and reused on any event. Each event shows its sponsors through the public API, the hosted waiting room and the attendee emails, and every sponsor link is a tracked link that counts clicks and adds UTM parameters.

This page covers the first release (library, tiers, sponsors on events, placements, logos, tracked links). Billing through Stripe invoices, analytics reports with CSV export, attendee consent for lead sharing, a sponsor report link, deliverables tracking and the live add-on's lobby and live room come in later releases.

## Concepts

| Thing | What it is | Code |
|---|---|---|
| **Sponsor** | A saved company: name, slug, tagline, website, logo for light backgrounds, logo for dark backgrounds, alt text, and a private contact and notes. | `Sponsor` |
| **Tier** | A level such as Title, Gold or Partner. Sets the order (`rank`, lower first), the logo size (`large`, `medium`, `small`), the default placements, a cap on sponsors per event (`maxPerEvent`) and a default price. Optional. | `SponsorTier` |
| **Sponsor on an event** | One sponsor on one event, with its tier, order inside the tier, placements, a link for this event, a button label, the agreed price and whether lead sharing was negotiated. | `EventSponsor` |
| **Click** | One counted visit through a tracked link: the placement and the time, nothing about the visitor. | `SponsorClick` |

**Placements** are where a sponsor appears: `event_page`, `lobby` (the waiting room), `live_room` and `emails`. A sponsor on an event uses its own placements when any are set, else its tier's, else all four.

**Logos** follow the event cover rules: PNG, JPEG or WebP uploaded in the studio (validated, re-encoded, metadata stripped, served from `/media/covers/<id>.<ext>`), or an https URL, never both. SVG isn't accepted. Without a logo, pages show the sponsor's name.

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
    "ctaLabel": "Book a demo",
    "placements": ["event_page", "lobby", "emails"]
  }
]
```

Render the sponsors whose `placements` include the place you're drawing. Link the logo to `clickUrl` with `?p=<placement>` added (for example `?p=event_page`) so the click is counted for that placement, and use `rel="sponsored"`. Use `logoDark` on dark backgrounds when it isn't null. `width` and `height` are null for logos given as URLs.

Webhook payloads carry the same list in `event.sponsors`.

## Tracked links

`GET /s/<token>?p=<placement>` counts one click and redirects (302) to the sponsor's link for the event, or its website. It adds `utm_source=visioncast`, `utm_medium=sponsorship`, `utm_campaign=<event slug>` and `utm_content=<placement>` (`link` when none), but never replaces a UTM parameter that's already on the link. Clicks are counted at most 3 times per visitor address and link every 10 minutes; past that, the visitor is still redirected. Links only work while the event is public or unlisted; anything else is a 404.

## Waiting room and emails

* The hosted waiting room (`/w/<code>/`) shows a "Brought to you by" row with the logos of sponsors placed in `lobby`, sized by tier.
* Transactional attendee emails (Resend, Amazon SES, PostHog email) get a `{sponsors}` placeholder, filled with a "Brought to you by:" block listing each sponsor placed in `emails` with its tracked link (`p=emails`). The built-in confirmation, reminder, thank-you, no-show, recording and follow-up messages end with it. It's empty when there are no such sponsors, and it can't be used in a subject.

## Studio

**Content → Sponsors** holds the library and the tiers. On an event's page, the **Sponsors** panel lists the event's sponsors with their click counts and adds a saved sponsor. Each sponsor on an event has its own page with its settings, clicks by placement, its tracked link and a remove button.

| | Superuser / Administrator | Editor | Analyst |
|---|---|---|---|
| See sponsors, tiers, clicks | Yes | Yes | Yes |
| Add and edit saved sponsors | Yes | Yes | No |
| Delete a saved sponsor (only when on no event) | Yes | No | No |
| Add, change and delete tiers | Yes | No | No |
| Add, change and remove sponsors on events | Yes | Yes | No |

A tier's `maxPerEvent` is checked when a sponsor is added or moved to that tier, under the event's row lock.

## Management API

All need `content_write`; `GET` also accepts `config_read` (without contact fields and notes).

| Method | Path | Body / notes |
|---|---|---|
| GET, POST | `/api/v1/manage/sponsors` | `name`*, `slug`*, `tagline`, `websiteUrl`, `logoUrl`, `logoDarkUrl`, `logoAlt`, `contactName`, `contactEmail`, `notes`. URLs must be https. |
| GET, PATCH, DELETE | `/api/v1/manage/sponsors/<slug>` | DELETE is 409 while the sponsor is on an event. |
| GET, POST | `/api/v1/manage/sponsor-tiers` | `name`*, `slug`*, `rank`, `logoSize`, `placements`, `maxPerEvent`, `defaultPriceMinor`, `currency` |
| GET, PATCH, DELETE | `/api/v1/manage/sponsor-tiers/<slug>` | DELETE is 409 while an event uses the tier. |
| GET, POST | `/api/v1/manage/events/<id>/sponsors` | `sponsor`* (slug), `tier` (slug or null), `position`, `placements`, `linkUrl`, `ctaLabel`, `leadSharing`, `priceMinor`, `currency`. Without `priceMinor`, the tier's default price is copied. |
| GET, PATCH, DELETE | `/api/v1/manage/event-sponsors/<id>` | The sponsor itself can't change; remove it and add the other one. |

Prices are integer minor units in one of the ticket currencies (`payments.CURRENCIES`), between 50 and 99,999,999. Logo uploads happen in the studio only.

## Audit

`sponsor.saved`, `sponsor.deleted`, `sponsor_tier.saved`, `sponsor_tier.deleted`, `event_sponsor.added`, `event_sponsor.saved`, `event_sponsor.removed`. No contact details are logged.
