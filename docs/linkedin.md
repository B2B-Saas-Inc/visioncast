# LinkedIn Events app

Connect your own LinkedIn developer app to VisionCast to do four things, each switched on separately in the studio under **Connect › LinkedIn**:

| Feature | What it does | LinkedIn product on your app |
| --- | --- | --- |
| **Company page events** | Publishes a session as an online event on your company page, linking to the session's public event page, and keeps it up to date until it starts. | Events Management API (`r_events`, `rw_events`) and Community Management API (`w_organization_social`, to post the event on the page) |
| **LinkedIn RSVPs** | Imports answers to the event's LinkedIn registration form as registrations here. | Lead Sync API (`r_marketing_leadgen_automation`) |
| **Sign in with LinkedIn** | Adds *Continue with LinkedIn* to the registration form. Name and email come from LinkedIn, so people only fill in what's left, and they're asked for their LinkedIn profile URL. | Sign In with LinkedIn using OpenID Connect (`openid profile email`) |
| **Share on LinkedIn** | Adds *Share on LinkedIn* to the confirmation email and the form's thank-you message. People edit the post, approve it on LinkedIn and it's posted from their own account. | Share on LinkedIn (`w_member_social`) |

This is the "Events" app. Streaming a session live to LinkedIn is a separate app and a separate integration.

**API access is yours to get.** VisionCast doesn't ship a LinkedIn app or keys. Whoever deploys it creates their own app on LinkedIn, applies for the products they need and agrees to LinkedIn's terms for that app. Some products (Events Management, Lead Sync, Community Management) are reviewed by LinkedIn; Sign in with LinkedIn and Share on LinkedIn are self-serve. Until LinkedIn grants a product, leave that feature off.

## Set up

1. Create an app at [developer.linkedin.com](https://developer.linkedin.com/) and verify it with your company page.
2. On the app's **Products** tab, request the products for the features you want (table above).
3. On the **Auth** tab, add the redirect URL shown in the studio: `https://<PUBLIC_BASE_URL host>/linkedin/callback`. It's the only one you need for every feature.
4. In the studio, open **Connect › LinkedIn** (Administrators and the owner only) and enter:
   - the **Client ID** and **Client secret** from the Auth tab (the secret is encrypted with `INTEGRATION_MASTER_KEY` and never shown again);
   - the company page's **organization ID**, the number in `linkedin.com/company/<id>/admin`;
   - a **privacy policy URL**, which LinkedIn shows on the event's registration form.
5. Switch on the features, save, then **Connect LinkedIn** with an account that is an **Administrator** or **Content administrator** of the page. Events and RSVP sync act as that account. Sign in and share don't need this step.
6. Schedule `python manage.py sync_linkedin` (every 15 minutes is plenty). It updates every opted-in upcoming event and imports new RSVPs. **Sync now** in the studio does the same once.

The operator needs `PUBLIC_BASE_URL` (https), `INTEGRATION_MASTER_KEY` and, for Sign in with LinkedIn, the form pages' hosts on `THANK_YOU_REDIRECT_HOSTS`. No new environment variables.

**Advanced:** the LinkedIn API version (`YYYYMM`, default `202611`) and the scopes requested when connecting are editable. LinkedIn supports each version for about a year; move it forward when LinkedIn announces a sunset. Remove a scope if your app doesn't have that product yet.

**Token lifetime.** LinkedIn's access tokens last 60 days. Refresh tokens are only issued to some approved partners; when one is issued, VisionCast refreshes on its own. Otherwise the studio says when to connect again.

## Company page events

On a session's page, **Publish on LinkedIn** opts it in and syncs straight away. Each session (each date of a series) is its own LinkedIn event.

- **Created** as an online event with the *external* format: name (LinkedIn allows 75 characters), summary as the description, start and end, and the session's public event page (`PUBLIC_EVENT_URL_TEMPLATE`, else the events API URL) as the link. Public events are `LISTED`; unlisted ones `URL_ONLY`. The join link, waiting-room link and private notes are never sent.
- **Posted** on the company page feed straight after, because LinkedIn only shows (and lets apps read) an event once it's posted.
- **Registration form.** With a privacy policy URL set, LinkedIn attaches its own registration form when the event is created. LinkedIn only allows that at creation, so set the URL before the first sync.
- **Updated** when the title, summary, time or visibility changes. LinkedIn refuses changes once an event has started, so syncing stops then.
- **Removed** only by hand: cancel the session, then type the LinkedIn event ID on the session page (or run `sync_linkedin --occurrence <uuid> --apply --confirm-remove <event id>`). LinkedIn has no event delete; this deletes the event's post. Tell people who registered on LinkedIn first.
- **Stop syncing** leaves whatever is on LinkedIn as it is.
- No cover image is uploaded yet; LinkedIn uses its default background.

**Interrupted runs.** If LinkedIn doesn't give a definite answer to a create or post (a timeout or a 5xx), the session stays locked so nothing is created twice. Check the company page, then **Unlock** on the session page and sync again.

## LinkedIn RSVPs

Each run reads the registration form responses for every linked event (`leadFormResponses`, `leadType=EVENT`, filtered to the event) and looks up the form's questions (`leadForms`) to map answers:

| LinkedIn field | VisionCast field |
| --- | --- |
| `FIRST_NAME`, `LAST_NAME` | first and last name |
| `EMAIL` (else `WORK_EMAIL`) | email |
| `PHONE_NUMBER` (else `WORK_PHONE_NUMBER`) | phone |
| `COMPANY_NAME`, `JOB_TITLE` | company, job title |
| `LINKEDIN_PROFILE_LINK` | LinkedIn profile URL |

- Each response goes through normal registration (`registration.register`): confirmation email, reminders, webhooks and integrations behave as for any registration. Someone already registered is matched, not changed.
- Counted as **needs review** and not registered: no email, a paid session, a full session, or a required form field LinkedIn's form doesn't ask. The session page shows the counts.
- Test leads are skipped. Each response is imported once, even after the person is erased here.
- LinkedIn keeps responses for 90 days; sessions that ended longer ago aren't read.

## Sign in with LinkedIn

When it's on, `/profile` (and so the SDK and the proxy) carries a `linkedin` block with the sign-in link. The flow:

1. *Continue with LinkedIn* goes to `/linkedin/sign-in?occurrenceId=…&return=<form page>`. The return page must be https on `THANK_YOU_REDIRECT_HOSTS`.
2. LinkedIn asks the person to approve, then returns to `/linkedin/callback`. VisionCast reads their profile once (OpenID userinfo) and keeps no LinkedIn token.
3. Only a **LinkedIn-verified** email is accepted. It matches an existing person or creates one; existing details are never overwritten, only blanks filled.
4. The browser goes back to the form page with `#vc_linkedin=<ticket>` (a fragment, so it isn't sent to servers or in referrers). The ticket is single-use and lasts 10 minutes.
5. The form redeems it through `POST /webinar-api/linkedin-handoff`, which binds this browser (the usual capability cookie) and answers like `/profile`: missing field keys only, never values. The form then shows only what's left, plus a **LinkedIn profile URL** field (`linkedinUrl`), because LinkedIn doesn't share it.

Errors come back as `#vc_linkedin_error=cancelled|no_email|failed|unavailable` and the form stays usable.

`linkedinUrl` is a regular profile field now, so any form can include it. It's stored as `https://www.linkedin.com/in/<handle>/` and only member profile URLs are accepted.

**SDK.** The form adds a *Continue with LinkedIn* button at the top (or uses your element marked `data-webinar-linkedin`). Elements marked `data-webinar-linkedin-only` (for example the wrapper of your `linkedinUrl` input) are shown only after a LinkedIn sign-in; if your form has no `linkedinUrl` input, one is added then. Texts are in `messages` (`linkedinSignIn`, `linkedinSignedIn`, `linkedinProfileUrl`, `shareOnLinkedIn`, …).

**Node proxy.** Add nothing: `/webinar-api/linkedin-handoff` is a fixed route with the same CSRF and cookie handling as registrations. Update the proxy to this version.

## Share on LinkedIn

Share buttons go to `/linkedin/share/<event slug>`, which shares the event's share page (when set) or its public page.

- **On:** a short page to edit the post, then LinkedIn approval (`openid profile w_member_social`), and it's posted once from the person's account as a link post. No token is kept.
- **Off:** the button opens LinkedIn's own share dialog.

The registration response carries `share.linkedinUrl` while it's on; the SDK and the demo site show it next to the calendar links. The confirmation email shows *Share on LinkedIn* in its share panel, next to the event's own share button when there is one.

## Privacy

- Stored: the LinkedIn member ID of people who signed in (to recognise them next time), their profile URL if they give it, and the IDs of imported responses. Erasing a person deletes the member ID and profile URL; imported response IDs stay, without personal data, so they aren't imported again.
- Not stored: LinkedIn tokens of members (sign-in and sharing are one-off), profile photos.
- The company page token is encrypted; disconnecting forgets it.

## Contract

References fetched 2026-12-10 UTC:

- [Sign In with LinkedIn using OpenID Connect](https://learn.microsoft.com/en-us/linkedin/consumer/integrations/self-serve/sign-in-with-linkedin-v2): authorization `https://www.linkedin.com/oauth/v2/authorization`, token `https://www.linkedin.com/oauth/v2/accessToken`, userinfo `https://api.linkedin.com/v2/userinfo` (`sub`, `given_name`, `family_name`, `name`, optional `email` and `email_verified`).
- [LinkedIn Event APIs](https://learn.microsoft.com/en-us/linkedin/marketing/event-management/events): `POST /rest/events` (organizer, `type.online.format.external`, `startsAt`, `leadGenFormSpec` at creation only), posting with `POST /rest/posts` (`content.reference.id = urn:li:event:{id}`), `POST /rest/events/{id}` with `X-RestLi-Method: PARTIAL_UPDATE`, no updates after the start, deletion by deleting the post.
- [Lead Sync API](https://learn.microsoft.com/en-us/linkedin/marketing/lead-sync/leadsync) and [schema](https://learn.microsoft.com/en-us/linkedin/marketing/lead-sync/lead-sync-schema): `GET /rest/leadFormResponses?q=owner&owner=(organization:…)&leadType=(leadType:EVENT)`, optional `associatedEntity` and `submittedAtTimeRange`; `GET /rest/leadForms/{id}` for `content.questions[].predefinedField`.
- All versioned calls send `LinkedIn-Version: YYYYMM` and `X-Restli-Protocol-Version: 2.0.0`.

The tests (`tests/test_linkedin.py`) use a fake LinkedIn. Not verified against a live app: the exact event and lead payloads LinkedIn returns for your page, paging of lead responses, LinkedIn's rate limits, and whether your app is granted each product. Try it first with a test session and a test company page.
