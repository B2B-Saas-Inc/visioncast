# Security notes

These notes cover the identity and delivery hardening. See `docs/architecture.md` for the module contracts and `docs/threat-model.md` for threats and residual risks. The platform is a preview and is not production-certified.

## Required at the edge before internet exposure
The application has no built-in TLS termination, rate limiting or admin MFA. Before exposing it to the internet:
- terminate TLS at a reverse proxy that always overwrites `X-Forwarded-Proto`, then set `DJANGO_TRUST_X_FORWARDED_PROTO=1`;
- rate-limit registration, profile, reset and `/admin/login/` per client;
- put `/admin/` behind MFA (an identity-aware proxy, SSO or VPN).

`docker/nginx.conf.example` is an untested starting point.

## Identity without email verification
- Email addresses are never verified. A browser is recognised only by the capability cookie issued to the browser that created the person. There is **no account recovery and no cross-device recognition**.
- An existing email submitted from a browser without that person's capability is an *unverified submission*. It never updates the person's profile or consent records (neither grants nor withdrawals). It never reactivates or changes an existing registration, and never yields a capability. The submission is kept on the registration only.
- A recognised browser cannot correct its email. Submitting a different email registers someone else, and the cookie is not rebound.
- **"Not you?" reset does not recover an identity.** It revokes the capability. Afterwards the browser is anonymous, and submitting an existing email is unverified.

## Admin users
Only superusers can create or change users, groups and role membership. The Administrator role can view them but not change them. After upgrading a deployment created before this change, run `manage.py sync_roles` (migration `0002` does not re-run).

## Idempotent retries and capabilities
- A retry with the same `idempotencyKey` and the same payload replays the stored response body. The body is uniform: it holds no profile, identity, join links or waiting-room links.
- **A replay never issues a real capability.** Knowing the key and the payload does not prove that the caller owns the person. An attacker can submit the victim's email (even onto the victim's own registration) and then replay their own key, so no timing or key-length rule can tell the two cases apart.
  - A cookie-less replay gets an unbound decoy `Set-Cookie`, the same as any cookie-less response.
  - **Accepted consequence:** if the response that carried a new person's capability is lost, that browser stays unrecognised. It recovers by registering again or using "Not you?". Later submissions with that email are treated as unverified until then.
- A retry that carries a capability replays when either:
  - `IdempotencyRecord.caller_capability_id` equals that capability's id. This covers the same browser retrying after registering someone else (rule 6). The field stores an id, never a token.
  - Or the stored registration belongs to the capability's person (an anonymous request succeeded and the retry carries the issued cookie).

  Any other capability gets `409 idempotency_conflict`.

## Webhook delivery
- **SSRF:** the URL policy, DNS vetting of every address, the pinned connection with SNI and certificate verification, and the ban on redirects are unchanged (`webinars/ssrf.py`).
- **Total deadline:**
  - Each send runs DNS and the HTTP exchange in a spawned child process (no threads), so a slow resolver or a receiver that drips its response cannot outlive the lease.
  - At `min(WEBHOOK_TOTAL_TIMEOUT_SECONDS (default 30), remaining lease - 9s)` the child is terminated, then killed, then joined. This is recorded as a `timeout` and retried with backoff. `WEBHOOK_TOTAL_TIMEOUT_SECONDS` is configurable through the environment (5–600 seconds); the lease cap still applies. See [operational settings](operational-settings.md).
  - The receiver may still have received the request, so delivery stays at-least-once: dedupe on `Webinar-Delivery-Id`.
  - `OUTBOX_LEASE_SECONDS` must comfortably exceed about 10s.
- **Send-time consent gate:** when a destination has `required_consents`, delivery cancels and purges the message if any of these hold:
  - the payload marks the identity as unverified;
  - the source registration cannot be found;
  - the registration is unverified;
  - the required consent is no longer granted.

  This catches messages queued before enqueue applied the unverified-registration rule.
- **Unverified payloads:** an unverified registration's webhook carries only the submitted profile and org IDs, reports every consent as not granted and sets `firstTouch` to null. `identity.personId` and the submitted email are still present, and `identity.verified=false` is the signal.
- **Receiver obligations:**
  - Never merge `verified=false` payloads into verified CRM records.
  - Never send SMS unless the payload is verified, `consents.sms.granted` is true and the number is that payload's `profile.phone`. The consented phone snapshot is not in the payload.
  - Dedupe on `Webinar-Delivery-Id`.
- **Deletion:** `OutboxMessage.person` is `CASCADE` (migration 0004). Deleting a Person deletes their queued and historical messages, so no personal-data payload outlives the Person row. Erasure (`erase_person`) still marks rather than deletes.

## Sponsors

Details in [sponsors.md](sponsors.md).

- **Tracked links** (`/s/<token>`): the token is random per sponsor on an event, and the redirect goes only to the https link an Editor saved for it (or the sponsor's website), checked as a public https URL on save. Drafts and private events answer 404, so tokens don't reveal unpublished events. Clicks and views are counted per address with a cap, and nothing about the visitor is stored.
- **Report links** (`/sponsor-report/<token>`): only the token's SHA-256 is stored, and the link is shown once. Unknown, expired and revoked links get the same 404. Pages are `no-store`, `noindex` and `no-referrer`, rate-limited per address, and every leads download is audited.
- **Leads** are only registrants who ticked a consent whose version matches the sponsors and text they were shown; unverified submissions record nothing, and a later "no" withdraws. Lead consents and the leads export are Administrator-only in the studio and `reporting`-only over the API. CSV cells a spreadsheet would run as a formula are prefixed with `'`.
- **Private fields** (contact, notes, price, lead-sharing flag) never reach the public API, webhooks or emails, and `config_read` keys get the contact fields as `null`.
- **SVG logos** are parsed and rebuilt against an allowlist (`webinars/svg.py`): no DOCTYPE or entities, scripts, event handlers, `foreignObject`, embedded images, links, animation or external references. They're served with `nosniff` and a sandboxing CSP. Event covers, card images and the brand logo stay raster.
- **Invoices** move no money through VisionCast. `paid`, `void` and `uncollectible` are set only by signed Stripe webhooks that match the invoice, mode, currency and amount; refunds are recorded, not made.

## LinkedIn Events app

Details in [linkedin.md](linkedin.md).

- **Credentials**: the deployer brings their own LinkedIn app. The client secret and the company page's access and refresh tokens are Fernet-encrypted with `INTEGRATION_MASTER_KEY`, set-only in the studio, and never returned by any page or API. Changing the client or organization, or **Disconnect**, forgets the tokens. Settings are Administrator or superuser only.
- **Egress** goes only to `www.linkedin.com` and `api.linkedin.com`, pinned in code, through the same SSRF-checked transport as hosting providers. Errors are stored without response bodies.
- **OAuth**: `state` lives in a signed, 10-minute, `HttpOnly` cookie and is checked on `/linkedin/callback`; one redirect URL serves connect, sign-in and share, told apart by the signed state. Connecting requires a logged-in Administrator at callback time as well as at start.
- **Sign in with LinkedIn**: only a LinkedIn-verified email is accepted; existing details are never overwritten. The return page must be https on `THANK_YOU_REDIRECT_HOSTS`. The browser gets a single-use, 10-minute ticket in a URL fragment (not sent to servers or in referrers); only its SHA-256 is stored, and redeeming it through the proxy or same-origin route binds the usual capability cookie and returns missing field keys only. Redemption is rate-limited. No member token is kept.
- **Share on LinkedIn**: posting uses a one-off member token with `w_member_social`, after the person edits and confirms the text on a `no-store` page; the token is discarded.
- **RSVP import** goes through `registration.register` like any registration. Responses without an email, for paid or full sessions, or missing required fields are held for review, not registered. Imported response IDs are kept after erasure so a person isn't re-imported.
- **Removal** of a LinkedIn event is never automatic: an Administrator types the event ID to confirm.

## Your own live server

The LiveKit add-on ([live/README.md](../live/README.md)) runs on a separate server.

* **Who can see or hear what is enforced by LiveKit,** not the page. The green room is a separate room that attendees never get a credential for, and attendees get no stage credential until the session is live. A producer's stage credential can't publish a microphone or camera.
* **Engagement is server-side.** Chat, questions and polls go through the service, and attendees are never sent crew chat, held messages, pending questions, draft polls or unpublished results.
* **Links:** signed per person: each registrant and each crew member has their own. They reach the page in the URL fragment, which isn't sent to servers or in referrers, and are removed from the address bar. Anyone with someone's link can act as them, so a crew link can be replaced or removed, which puts that person out of the room at once.
* **Taking access away:** credentials last 15 minutes. Removing someone or replacing their link ends their connection and event stream at once, and arrivals and publishing are checked against who's allowed now ([live/README.md](../live/README.md#the-studio)). Attendees get a smaller view of the state than the crew, and guests don't get draft polls, unshared files or moderation.
* **`/admin`:** per-person accounts with Argon2 password hashes. Sign-ins are limited per address and per place, counted before the check so a burst gets no more guesses, with at most four being checked at once, and the same answer and the same work whether or not the account exists. There's no two-factor sign-in, so put a VPN or SSO proxy in front if you can. Sessions are random tokens, stored only as hashes, in HttpOnly, SameSite=Strict cookies for 8 hours, and removed on sign-out, password change or account removal. Links to set a password or sign in work once and expire. Owners manage people. Activity records who did what, and never a secret.
* **Stream keys:** encrypted at rest with a key derived from `LIVE_TICKET_KEY`, and never returned by any API or sent to a browser. Changing that key means entering them again. VisionCast doesn't hold them.
* **Platform accounts** (going live through YouTube's, LinkedIn's or X's own API): each app's client secret and the account's tokens are encrypted like stream keys and never returned or sent to a browser. A sign-in is tied to whoever started it by a random, single-use `state` that expires in 10 minutes (X also uses PKCE), because the `/admin` cookie is SameSite=Strict and isn't sent on the way back from the platform. Links back from a platform are only ever shown if they're `https://`.
* **Broadcast addresses:** `rtmp://` or `rtmps://` only, refused if they resolve to a private address, because the recorder runs inside your network. `rtmps://` certificates are checked.
* **Uploads:** only hosts and producers. Stage files are checked by their first bytes and never SVG or HTML. Resources always download as attachments, under a sandboxing CSP. Big files go up in pieces that only their uploader can see or add to; a piece for the wrong place is refused, nothing goes past the size declared at the start, the type is checked when the last piece arrives, and an upload that wouldn't leave 2 GB free is refused before it starts.
* **Video links:** https only, without credentials in them, and refused if the name resolves to a private address, when added and again when played, because LiveKit's ingress fetches them from inside your network. The room and recorder pages allow video from any https address for this (`media-src https:`), and nothing else from elsewhere.
* **Videos for the media server:** the ingress fetches an uploaded video from this service on a signed link that names the room and file and expires, on the service's internal address.
* **Captions:** speech is transcribed on your server and doesn't leave it. Names and what people said are personal data, kept with the room until `LIVE_RETENTION_DAYS`. Files in your bucket are yours to manage and aren't removed for you. The green room and rehearsal are never transcribed. Check whether your jurisdiction requires telling speakers; attendees invited on stage are told.
* **Slides:** documents are converted by LibreOffice in a container with no network, a read-only disk, no privileges and a memory limit, which only sees a shared folder. Decks waiting there can be read by that container, so a hostile deck that broke LibreOffice could read another deck in the queue, but could send it nowhere. Its output is checked to be real images before it's served. Attendees can only fetch the page on stage.
* **Breakouts:** assignments aren't in the state everyone receives, and the server refuses a room you weren't assigned. Removing someone takes them out of breakouts too.
* **Backgrounds:** WebAssembly and the model are served from this origin. The room's CSP allows `wasm-unsafe-eval` for it, and nothing from another origin.
* **Fonts and logos:** checked by their first bytes. The studio's logo is rebuilt from its pixels. SVG is refused.
* **Engagement:** what people said is personal data. It goes only to destinations that list the `engagement` group, is erased with the person, and never appears in REST or MCP, which return counts. An anonymous question isn't sent at all.
* **Personal links in URLs:** a link is the whole credential, and every API path contains it, so a proxy's access log sees it, and copying a file's download link hands over that person's access. Keep access logs short-lived and private.
* **Review:** see [validation.md](validation.md) for the adversarial review and what it found. It isn't a third-party audit.

