"""LinkedIn "Events" integration: the deployer's own LinkedIn developer app (docs/linkedin.md).

Four features, each off until switched on in the studio (Connect > LinkedIn):

* **Events**: an opted-in occurrence is created as an online event on the company page
  (``POST /rest/events``, external format pointing at the public event page), posted to the page
  feed (``POST /rest/posts``) and kept up to date (``partial_update``) until it starts. Removing
  it from LinkedIn deletes its post (LinkedIn has no event delete), and only with confirmation.
* **Leads**: responses to the event's LinkedIn registration form (``leadFormResponses`` with
  ``leadType=EVENT``) become registrations here, through ``registration.register``.
* **Sign in with LinkedIn** (OpenID Connect) on the registration form: the visitor signs in, the
  form only asks for what LinkedIn didn't provide, plus their LinkedIn profile URL.
* **Share on LinkedIn**: share buttons post through the member's own account
  (``w_member_social``) after a preview they can edit; when that's off, the button opens
  LinkedIn's share dialog.

Contract (official references fetched 2026-12-10, see docs/linkedin.md):

* OAuth 2.0 authorization code flow: ``https://www.linkedin.com/oauth/v2/authorization`` and
  ``/oauth/v2/accessToken``; OpenID userinfo at ``https://api.linkedin.com/v2/userinfo``
  (``sub``, ``given_name``, ``family_name``, ``name``, optional ``email`` and ``email_verified``).
* Versioned REST API at ``https://api.linkedin.com/rest/`` with ``LinkedIn-Version: YYYYMM`` and
  ``X-Restli-Protocol-Version: 2.0.0``. Scopes: ``rw_events`` / ``r_events`` (company page
  ADMINISTRATOR or CONTENT_ADMINISTRATOR), ``w_organization_social`` (post the event),
  ``r_marketing_leadgen_automation`` (Lead Sync; EVENT leads need ADMINISTRATOR or
  CONTENT_ADMINISTRATOR), ``w_member_social`` (members' shares). Each is a separate LinkedIn
  product the deployer applies for on their own app.

Secrets are read only here, never logged and never part of an error. Errors are safe for the
studio: no response bodies, personal data or credentials.
"""
import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from webinars.crypto import DecryptionError, decrypt_secret, encrypt_secret
from webinars.hosting import base
from webinars.models import (
    LINKEDIN_DEFAULT_ORG_SCOPES,
    Event,
    LinkedInApp,
    LinkedInEventLink,
    LinkedInHandoff,
    LinkedInIdentity,
    LinkedInLead,
    Occurrence,
    Person,
    Registration,
)
from webinars.normalization import FieldError, email_key, normalize_email, normalize_linkedin_url, normalize_phone

API_HOST = "api.linkedin.com"
WWW_HOST = "www.linkedin.com"
HOSTS = frozenset({API_HOST, WWW_HOST})
AUTHORIZE_URL = f"https://{WWW_HOST}/oauth/v2/authorization"
TOKEN_URL = f"https://{WWW_HOST}/oauth/v2/accessToken"
USERINFO_URL = f"https://{API_HOST}/v2/userinfo"
SHARE_OFFSITE_URL = f"https://{WWW_HOST}/sharing/share-offsite/"
SSO_SCOPES = "openid profile email"
SHARE_SCOPES = "openid profile w_member_social"

STATE_COOKIE = "vc_linkedin_oauth"
STATE_SALT = "webinars.linkedin.oauth"
STATE_MAX_AGE = 600
HANDOFF_TTL = timedelta(minutes=10)
HANDOFF_FRAGMENT = "vc_linkedin"
HANDOFF_ERROR_FRAGMENT = "vc_linkedin_error"
# Refresh a little early so a token never expires mid-run.
TOKEN_SLACK = timedelta(minutes=5)

# LinkedIn's own limits for event fields (its event form): name 75 characters, description 5,000.
MAX_EVENT_NAME = 75
MAX_EVENT_DESCRIPTION = 5000
MAX_POST_COMMENTARY = 3000
MAX_SHARE_TEXT = 3000
LEAD_PAGE_SIZE = 100
MAX_LEAD_PAGES = 50

_CLIENT_ID = re.compile(r"^[A-Za-z0-9]{6,64}$")
_SECRET = re.compile(r"^[\x21-\x7e]{6,256}$")
_ORG_ID = re.compile(r"^[0-9]{1,20}$")
_VERSION = re.compile(r"^20[0-9]{2}(0[1-9]|1[0-2])$")
_SCOPE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_EVENT_ID = re.compile(r"^[0-9]{1,30}$")
_POST_URN = re.compile(r"^urn:li:(ugcPost|share):[0-9]{1,30}$")
_MEMBER_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_FORM_URN = re.compile(r"^urn:li:versionedLeadGenForm:\(urn:li:leadGenForm:([0-9]{1,30}),[0-9]{1,10}\)$")
_RESPONSE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

# Lead form predefined fields -> canonical registration fields (text answers only).
LEAD_FIELDS = {
    "FIRST_NAME": "firstName",
    "LAST_NAME": "lastName",
    "EMAIL": "email",
    "WORK_EMAIL": "email",
    "PHONE_NUMBER": "phone",
    "WORK_PHONE_NUMBER": "phone",
    "COMPANY_NAME": "company",
    "JOB_TITLE": "jobTitle",
    "LINKEDIN_PROFILE_LINK": "linkedinUrl",
}
FEATURES = ("events", "leads", "sso", "share")


class LinkedInError(Exception):
    """Safe for studio and operator output; never includes response bodies, PII or credentials."""


class Uncertain(LinkedInError):
    """May have written to LinkedIn. The event stays locked until someone checks the company page."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def configured_app():
    return LinkedInApp.objects.order_by("created_at").first()


def _base_url():
    return (getattr(settings, "PUBLIC_BASE_URL", "") or "").rstrip("/")


def redirect_uri():
    return _base_url() + "/linkedin/callback"


def _secret(value):
    if not value:
        return ""
    try:
        return decrypt_secret(value)
    except DecryptionError:
        return ""


def _scopes(text):
    return [s for s in (text or "").split() if s]


def org_connected(app):
    return bool(app and app.access_token_encrypted and app.organization_id)


def problems(app):
    """Readiness messages for the studio (no secrets)."""
    out = []
    if not _base_url().startswith("https://") and not getattr(settings, "DEBUG", False):
        out.append("The operator must set PUBLIC_BASE_URL to an https URL (LinkedIn's redirect URL).")
    if not getattr(settings, "INTEGRATION_MASTER_KEY", None):
        out.append("The operator must set INTEGRATION_MASTER_KEY.")
    if app is None:
        return out + ["Add your LinkedIn app's client ID and secret."]
    if not app.client_id or not app.client_secret_encrypted:
        out.append("Add your LinkedIn app's client ID and secret.")
    if (app.events_enabled or app.leads_enabled) and not app.organization_id:
        out.append("Add the company page's organization ID.")
    if (app.events_enabled or app.leads_enabled) and not app.access_token_encrypted:
        out.append("Connect LinkedIn with a company page administrator account.")
    elif (app.events_enabled or app.leads_enabled) and not refreshable(app) and _expired(app.access_token_expires_at):
        out.append("The LinkedIn connection has expired. Connect again.")
    if app.leads_enabled and not app.privacy_policy_url:
        out.append("Add a privacy policy URL: LinkedIn shows it on the event's registration form.")
    granted = set(_scopes(app.granted_scopes))
    if app.access_token_encrypted and granted:
        needed = set()
        if app.events_enabled:
            needed |= {"rw_events", "w_organization_social"}
        if app.leads_enabled:
            needed |= {"r_marketing_leadgen_automation"}
        missing = sorted(needed - granted)
        if missing:
            out.append("The connection wasn't granted " + ", ".join(missing) + ". Check the app's products, then connect again.")
    return out


def ready(app, feature):
    """Whether ``feature`` (events, leads, sso, share) can run now."""
    if app is None or not getattr(app, f"{feature}_enabled") or not app.client_id or not app.client_secret_encrypted:
        return False
    if not getattr(settings, "INTEGRATION_MASTER_KEY", None):
        return False
    if feature in ("events", "leads"):
        return org_connected(app) and (refreshable(app) or not _expired(app.access_token_expires_at))
    return _base_url().startswith("https://") or bool(getattr(settings, "DEBUG", False))


def _expired(when):
    return when is not None and when <= timezone.now() + TOKEN_SLACK


def refreshable(app):
    return bool(app.refresh_token_encrypted) and not _expired(app.refresh_token_expires_at)


def serialize_app(app):
    data = {
        "configured": app is not None,
        "clientId": "",
        "clientSecretSet": False,
        "organizationId": "",
        "apiVersion": LinkedInApp._meta.get_field("api_version").default,
        "orgScopes": LINKEDIN_DEFAULT_ORG_SCOPES,
        "privacyPolicyUrl": "",
        "connected": False,
        "connectedAt": None,
        "tokenExpiresAt": None,
        "grantedScopes": "",
        "lastSyncAt": None,
        "lastError": "",
        "redirectUri": redirect_uri(),
        "problems": problems(app),
        **{f"{f}Enabled": False for f in FEATURES},
        **{f"{f}Ready": False for f in FEATURES},
    }
    if app is None:
        return data
    data.update(
        clientId=app.client_id,
        clientSecretSet=bool(app.client_secret_encrypted),
        organizationId=app.organization_id,
        apiVersion=app.api_version,
        orgScopes=app.org_scopes,
        privacyPolicyUrl=app.privacy_policy_url,
        connected=bool(app.access_token_encrypted),
        connectedAt=app.connected_at,
        tokenExpiresAt=app.access_token_expires_at,
        grantedScopes=app.granted_scopes,
        lastSyncAt=app.last_sync_at,
        lastError=app.last_error,
    )
    for f in FEATURES:
        data[f"{f}Enabled"] = getattr(app, f"{f}_enabled")
        data[f"{f}Ready"] = ready(app, f)
    return data


def save_app(*, client_id="", client_secret="", organization_id="", api_version="", org_scopes="", privacy_policy_url="",
             events=False, leads=False, sso=False, share=False, user=None):
    """Create/update the single LinkedIn app. The secret is set-only: blank keeps the stored one.

    Changing the client ID or the organization forgets the company page connection."""
    from webinars.audit import audit
    from webinars.validation import validate_public_https_url

    errors = {}
    client_id = (client_id or "").strip()
    organization_id = (organization_id or "").strip()
    api_version = (api_version or "").strip() or LinkedInApp._meta.get_field("api_version").default
    org_scopes = " ".join(_scopes(org_scopes)) or LINKEDIN_DEFAULT_ORG_SCOPES
    privacy_policy_url = (privacy_policy_url or "").strip()
    if client_id and not _CLIENT_ID.match(client_id):
        errors["client_id"] = "Use the Client ID from the app's Auth tab (letters and digits)."
    if client_secret and not _SECRET.match(client_secret):
        errors["client_secret"] = "That doesn't look like a client secret."
    if organization_id and not _ORG_ID.match(organization_id):
        errors["organization_id"] = "Use the number from the company page's admin URL (linkedin.com/company/<number>/admin)."
    if not _VERSION.match(api_version):
        errors["api_version"] = "Use a LinkedIn API version like 202611 (YYYYMM)."
    if not all(_SCOPE.match(s) for s in org_scopes.split()) or len(org_scopes) > 500:
        errors["org_scopes"] = "Scopes are space-separated names like rw_events."
    if privacy_policy_url:
        try:
            validate_public_https_url(privacy_policy_url)
        except ValidationError as exc:
            errors["privacy_policy_url"] = exc.messages[0]
    with transaction.atomic():
        app = LinkedInApp.objects.select_for_update().order_by("created_at").first()
        if app is None:
            app = LinkedInApp()
        has_secret = bool(client_secret) or bool(app.client_secret_encrypted)
        enabling = events or leads or sso or share
        if enabling and not (client_id and has_secret):
            errors.setdefault("client_id", "Add the client ID and secret before switching anything on.")
        if (events or leads) and not organization_id:
            errors.setdefault("organization_id", "Events and RSVP sync need the company page's organization ID.")
        if leads and not privacy_policy_url:
            errors.setdefault("privacy_policy_url", "LinkedIn needs a privacy policy URL for its registration form.")
        if errors:
            raise ValidationError(errors)
        if app.pk and (client_id != app.client_id or organization_id != app.organization_id):
            _forget_connection(app)
        if client_id != app.client_id and not client_secret:
            app.client_secret_encrypted = ""  # a secret belongs to its client ID
            if enabling:
                raise ValidationError({"client_secret": "Enter the secret for the new client ID."})
        app.client_id = client_id
        if client_secret:
            app.client_secret_encrypted = encrypt_secret(client_secret)
        app.organization_id = organization_id
        app.api_version = api_version
        app.org_scopes = org_scopes
        app.privacy_policy_url = privacy_policy_url
        app.events_enabled, app.leads_enabled, app.sso_enabled, app.share_enabled = bool(events), bool(leads), bool(sso), bool(share)
        app.save()
    audit("linkedin.app_saved", user=user, obj=app, events=app.events_enabled, leads=app.leads_enabled,
          sso=app.sso_enabled, share=app.share_enabled, secret_changed=bool(client_secret))
    return app


def _forget_connection(app):
    app.access_token_encrypted = app.refresh_token_encrypted = ""
    app.access_token_expires_at = app.refresh_token_expires_at = None
    app.granted_scopes = ""
    app.connected_at = None
    app.connected_by = None


def disconnect(app, user=None):
    from webinars.audit import audit

    _forget_connection(app)
    app.save()
    audit("linkedin.disconnected", user=user, obj=app)


# ---------------------------------------------------------------------------
# OAuth
# ---------------------------------------------------------------------------


def authorize_redirect(app, purpose, scopes, data):
    """``(url, cookie value)`` to start the authorization code flow for ``purpose``.

    ``state`` is random and also kept in a signed, short-lived cookie with ``purpose`` and its
    data, so the callback can't be replayed or pointed at another flow."""
    state = secrets.token_urlsafe(24)
    cookie = signing.dumps({"s": state, "p": purpose, "d": data}, salt=STATE_SALT, compress=True)
    query = urlencode({"response_type": "code", "client_id": app.client_id, "redirect_uri": redirect_uri(),
                       "state": state, "scope": scopes})
    return f"{AUTHORIZE_URL}?{query}", cookie


def read_state(cookie, state):
    """``(purpose, data)`` when ``state`` matches the signed cookie, else raise ``LinkedInError``."""
    try:
        value = signing.loads(cookie or "", salt=STATE_SALT, max_age=STATE_MAX_AGE)
    except signing.BadSignature:
        raise LinkedInError("The LinkedIn sign-in expired or was started in another browser. Try again.") from None
    if not isinstance(value, dict) or not isinstance(state, str) or not secrets.compare_digest(str(value.get("s", "")), state):
        raise LinkedInError("The LinkedIn sign-in expired or was started in another browser. Try again.")
    return value.get("p"), value.get("d") or {}


def _send(transport, step, method, url, **kw):
    try:
        return base.send(transport or base.default_transport, HOSTS, step, method, url, **kw)
    except base._Stop as exc:
        error = Uncertain if exc.outcome.kind == "unknown" else LinkedInError
        raise error(exc.outcome.error) from None


def exchange_code(app, code, transport=None):
    """Token response for an authorization code (``access_token``, ``expires_in`` and, for
    approved partners, ``refresh_token`` / ``refresh_token_expires_in``)."""
    if not isinstance(code, str) or not code or len(code) > 2048:
        raise LinkedInError("LinkedIn didn't return an authorization code.")
    data = _send(transport, "token", "POST", TOKEN_URL, side_effect=False, form={
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(),
        "client_id": app.client_id, "client_secret": _secret(app.client_secret_encrypted),
    })
    if not isinstance(data.get("access_token"), str) or not data["access_token"]:
        raise LinkedInError("token: no access token")
    return data


def userinfo(token, transport=None):
    data = _send(transport, "userinfo", "GET", USERINFO_URL, side_effect=False, headers={"Authorization": f"Bearer {token}"})
    if not isinstance(data.get("sub"), str) or not _MEMBER_ID.match(data["sub"]):
        raise LinkedInError("userinfo: no member id")
    return data


def _seconds(value):
    return value if isinstance(value, int) and 0 < value < 10 * 365 * 86400 else None


def store_org_token(app, token, user=None):
    from webinars.audit import audit

    now = timezone.now()
    app.access_token_encrypted = encrypt_secret(token["access_token"])
    expires = _seconds(token.get("expires_in"))
    app.access_token_expires_at = now + timedelta(seconds=expires) if expires else None
    if isinstance(token.get("refresh_token"), str) and token["refresh_token"]:
        app.refresh_token_encrypted = encrypt_secret(token["refresh_token"])
        refresh = _seconds(token.get("refresh_token_expires_in"))
        app.refresh_token_expires_at = now + timedelta(seconds=refresh) if refresh else None
    scope = token.get("scope") if isinstance(token.get("scope"), str) else ""
    app.granted_scopes = " ".join(s for s in re.split(r"[\s,]+", scope) if _SCOPE.match(s))[:500]
    if user is not None:
        app.connected_at = now
        app.connected_by = user if getattr(user, "is_authenticated", False) else None
    app.save()
    if user is not None:
        audit("linkedin.connected", user=user, obj=app, scopes=app.granted_scopes)


def org_token(app, transport=None):
    """A current company page token, refreshed when LinkedIn issued a refresh token."""
    if not org_connected(app):
        raise LinkedInError("Connect LinkedIn in the studio first.")
    if not _expired(app.access_token_expires_at):
        token = _secret(app.access_token_encrypted)
        if token:
            return token
    if not refreshable(app):
        raise LinkedInError("The LinkedIn connection has expired. Connect again in the studio.")
    data = _send(transport, "refresh", "POST", TOKEN_URL, side_effect=False, form={
        "grant_type": "refresh_token", "refresh_token": _secret(app.refresh_token_encrypted),
        "client_id": app.client_id, "client_secret": _secret(app.client_secret_encrypted),
    })
    if not isinstance(data.get("access_token"), str) or not data["access_token"]:
        raise LinkedInError("refresh: no access token")
    store_org_token(app, data)
    return data["access_token"]


def _rest(app, token, method, path, *, query="", body=None, side_effect, transport=None, partial_update=False):
    headers = {
        "Authorization": f"Bearer {token}",
        "LinkedIn-Version": app.api_version,
        "X-Restli-Protocol-Version": "2.0.0",
    }
    if partial_update:
        headers["X-RestLi-Method"] = "PARTIAL_UPDATE"
    url = f"https://{API_HOST}/rest/{path}" + (f"?{query}" if query else "")
    return _send(transport, path.split("/")[0].split("?")[0], method, url, json_body=body, headers=headers, side_effect=side_effect)


def _urn(value):
    """A URN inside a Rest.li 2.0 query value, e.g. ``(organization:urn%3Ali%3Aorganization%3A1)``."""
    return quote(value, safe="")


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


def _ms(dt):
    return int(dt.timestamp() * 1000)


def _clip(text, limit):
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def event_fields(occ, app):
    """The updatable event fields, from the occurrence (public fields only)."""
    from webinars.calendar_links import public_event_url

    event = occ.event
    fields = {
        "name": {"localized": {"en_US": _clip(event.public_title, MAX_EVENT_NAME)}},
        "startsAt": _ms(occ.starts_at),
        "discoveryMode": "LISTED" if event.visibility == Event.Visibility.PUBLIC else "URL_ONLY",
        "type": {"online": {"format": {"external": {"endsAt": _ms(occ.ends_at), "url": public_event_url(event, occ)}}}},
    }
    if (event.summary or "").strip():
        fields["description"] = {"localized": {"en_US": {"rawText": _clip(event.summary, MAX_EVENT_DESCRIPTION)}}}
    return fields


def _eligible(occ):
    if occ.status != Occurrence.Status.SCHEDULED or occ.event.visibility == Event.Visibility.DRAFT:
        return "skipped: not a published, scheduled session"
    if occ.starts_at <= timezone.now():
        return "skipped: LinkedIn events can't change once they've started"
    return None


def enable_event(occ, enabled, user=None):
    """Opt an occurrence in or out of event sync (opting out keeps anything already on LinkedIn)."""
    from webinars.audit import audit

    link = LinkedInEventLink.objects.filter(pk=occ.pk).first()
    if link is None and not enabled:
        return None
    if link is None:
        link = LinkedInEventLink.objects.create(occurrence=occ, enabled=True)
    elif link.enabled != enabled:
        link.enabled = enabled
        link.save(update_fields=["enabled"])
    audit("linkedin.event_opt_in" if enabled else "linkedin.event_opt_out", user=user, obj=occ)
    return link


def sync_event(occurrence_id, *, apply=False, confirm_remove="", transport=None):
    """Create, update or (with confirmation) remove the occurrence's LinkedIn event. Returns a summary."""
    app = configured_app()
    occ = Occurrence.objects.select_related("event").get(pk=occurrence_id)
    link = LinkedInEventLink.objects.filter(pk=occ.pk).first()
    if link is None or not link.enabled:
        return "disabled for this session"
    if link.busy:
        raise LinkedInError("A sync is running or was interrupted. Check the event on the company page, then unlock it.")
    if link.removed:
        return "already removed from LinkedIn"
    removing = occ.status == Occurrence.Status.CANCELLED
    if removing:
        if not link.event_id:
            return "cancelled here; nothing on LinkedIn"
        if confirm_remove != link.event_id:
            return f"removing needs confirmation for LinkedIn event {link.event_id}"
    else:
        skip = _eligible(occ)
        if skip:
            return skip
    if not apply:
        if removing:
            return "dry run: delete the event's post"
        return "dry run: " + ("update the linked event" if link.event_id else "create and post the event")
    if not ready(app, "events"):
        raise LinkedInError("LinkedIn events aren't set up: " + ("; ".join(problems(app)) or "switch them on in the studio."))
    if link.organization_id and link.organization_id != app.organization_id:
        raise LinkedInError("This event belongs to another company page.")
    if not LinkedInEventLink.objects.filter(pk=link.pk, busy=False).update(busy=True, organization_id=app.organization_id):
        raise LinkedInError("A sync is already running.")
    try:
        link.refresh_from_db()
        token = org_token(app, transport)
        result = _run_locked(app, token, link, occ, confirm_remove, transport)
    except Uncertain as exc:
        # Leave it locked: LinkedIn may have created or posted it. Someone checks before retrying.
        LinkedInEventLink.objects.filter(pk=link.pk).update(last_error=str(exc)[:300])
        raise
    except LinkedInError as exc:
        LinkedInEventLink.objects.filter(pk=link.pk).update(busy=False, last_error=str(exc)[:300])
        raise
    LinkedInEventLink.objects.filter(pk=link.pk).update(busy=False, last_error="", synced_at=timezone.now())
    return result


def _run_locked(app, token, link, occ, confirm_remove, transport):
    org = f"urn:li:organization:{app.organization_id}"
    if occ.status == Occurrence.Status.CANCELLED:
        if confirm_remove != link.event_id:
            return "removing needs confirmation"
        if not link.post_urn:
            raise LinkedInError("The event has no post to delete. Remove it on the company page.")
        _rest(app, token, "DELETE", f"posts/{_urn(link.post_urn)}", side_effect=True, transport=transport)
        link.removed = True
        link.save(update_fields=["removed"])
        return "removed from LinkedIn"
    occ.refresh_from_db()
    if _eligible(occ):
        raise LinkedInError("The session is no longer eligible.")
    fields = event_fields(occ, app)
    digest = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
    done = []
    if not link.event_id:
        body = {**fields, "organizer": org}
        if app.privacy_policy_url:
            # Attaches LinkedIn's registration (lead gen) form; it can only be set at creation.
            body["leadGenFormSpec"] = {"privacyPolicyUrl": app.privacy_policy_url}
        created = _rest(app, token, "POST", "events", body=body, side_effect=True, transport=transport)
        event_id = str(created.get("id", ""))
        if not _EVENT_ID.match(event_id):
            raise Uncertain("events: no event id in the response; check the company page before retrying")
        link.event_id = event_id
        link.details_hash = digest
        link.save(update_fields=["event_id", "details_hash"])
        done.append("created")
    elif digest != link.details_hash:
        _rest(app, token, "POST", f"events/{link.event_id}", body={"patch": {"$set": fields}}, side_effect=False,
              transport=transport, partial_update=True)
        link.details_hash = digest
        link.save(update_fields=["details_hash"])
        done.append("updated")
    if not link.post_urn:
        # An event is only visible (and fetchable) once it's posted on the page.
        _rest(app, token, "POST", "posts", side_effect=True, transport=transport, body={
            "author": org,
            "commentary": _clip(occ.event.summary, MAX_POST_COMMENTARY),
            "visibility": "PUBLIC",
            "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [], "thirdPartyDistributionChannels": []},
            "content": {"reference": {"id": f"urn:li:event:{link.event_id}"}},
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        })
        try:
            remote = _rest(app, token, "GET", f"events/{link.event_id}", side_effect=False, transport=transport)
        except LinkedInError:
            raise Uncertain("posts: posted, but the event couldn't be read back; check the company page") from None
        post = remote.get("ugcPost")
        if not isinstance(post, str) or not _POST_URN.match(post):
            raise Uncertain("posts: posted, but LinkedIn returned no post id; check the company page")
        link.post_urn = post
        link.save(update_fields=["post_urn"])
        done.append("posted")
    return ", ".join(done) or "up to date"


def sync_all_events(*, transport=None):
    """Every opted-in, upcoming occurrence. Returns ``{occurrence id: summary}``."""
    results = {}
    links = LinkedInEventLink.objects.filter(enabled=True, removed=False, busy=False).select_related("occurrence")
    for link in links.filter(occurrence__starts_at__gt=timezone.now()):
        try:
            results[str(link.pk)] = sync_event(link.pk, apply=True, transport=transport)
        except LinkedInError as exc:
            results[str(link.pk)] = f"error: {exc}"
    return results


# ---------------------------------------------------------------------------
# Leads (LinkedIn registration form -> registrations)
# ---------------------------------------------------------------------------


def _form_questions(app, token, form_urn, cache, transport):
    match = _FORM_URN.match(form_urn or "")
    if match is None:
        raise LinkedInError("Lead response without a recognisable form")
    form_id = match.group(1)
    if form_id not in cache:
        form = _rest(app, token, "GET", f"leadForms/{form_id}", side_effect=False, transport=transport)
        questions = ((form.get("content") or {}).get("questions")) if isinstance(form.get("content"), dict) else None
        if not isinstance(questions, list):
            raise LinkedInError("leadForms: no questions")
        cache[form_id] = {q["questionId"]: q.get("predefinedField") for q in questions
                          if isinstance(q, dict) and isinstance(q.get("questionId"), int)}
    return cache[form_id]


def lead_profile(response, questions):
    """Canonical profile fields from one lead response; values that don't normalise are dropped."""
    profile = {}
    answers = (response.get("formResponse") or {}).get("answers") if isinstance(response.get("formResponse"), dict) else None
    for answer in answers if isinstance(answers, list) else []:
        if not isinstance(answer, dict):
            continue
        field = LEAD_FIELDS.get(questions.get(answer.get("questionId")))
        text = ((answer.get("answerDetails") or {}).get("textQuestionAnswer") or {}).get("answer") \
            if isinstance(answer.get("answerDetails"), dict) else None
        if not field or not isinstance(text, str) or not text.strip() or field in profile:
            continue
        try:
            if field == "email":
                text = normalize_email(text)
            elif field == "phone":
                text = normalize_phone(text, None)
            elif field == "linkedinUrl":
                text = normalize_linkedin_url(text)
        except FieldError:
            continue
        profile[field] = text.strip()[:300]
    return profile


def _responses(app, token, link, since_ms, transport):
    org = _urn(f"urn:li:organization:{app.organization_id}")
    event = _urn(f"urn:li:event:{link.event_id}")
    base_query = f"q=owner&owner=(organization:{org})&leadType=(leadType:EVENT)&associatedEntity=(event:{event})"
    if since_ms:
        base_query += f"&submittedAtTimeRange=(start:{since_ms},end:{_ms(timezone.now()) + 60_000})"
    seen = set()
    for page in range(MAX_LEAD_PAGES):
        data = _rest(app, token, "GET", "leadFormResponses", side_effect=False, transport=transport,
                     query=f"{base_query}&start={page * LEAD_PAGE_SIZE}&count={LEAD_PAGE_SIZE}")
        elements = data.get("elements")
        if not isinstance(elements, list):
            raise LinkedInError("leadFormResponses: unexpected response")
        fresh = 0
        for row in elements:
            if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"] not in seen:
                seen.add(row["id"])
                fresh += 1
                yield row
        if len(elements) < LEAD_PAGE_SIZE or not fresh:
            return
    raise LinkedInError("leadFormResponses: page limit exceeded")


def _import_lead(link, row, questions):
    from webinars.payments import effective_price
    from webinars.registration import register

    response_id = row["id"]
    if not _RESPONSE_ID.match(response_id):
        return None
    submitted = row.get("submittedAt")
    submitted_at = (datetime.fromtimestamp(submitted / 1000, tz=dt_timezone.utc)
                    if isinstance(submitted, int) and submitted > 0 else None)
    if LinkedInLead.objects.filter(event_link=link, response_id=response_id).exists():
        return None
    profile = lead_profile(row, questions)

    def record(status, registration=None):
        try:
            with transaction.atomic():
                LinkedInLead.objects.create(event_link=link, response_id=response_id, registration=registration,
                                            status=status, submitted_at=submitted_at)
        except IntegrityError:
            return None
        return status

    if "email" not in profile:
        return record(LinkedInLead.Status.NEEDS_REVIEW)
    occ = Occurrence.objects.select_related("event", "event__form_version").get(pk=link.pk)
    key = email_key(profile["email"])
    existing = Registration.objects.filter(occurrence=occ, person__email_key=key).first()
    if existing is not None:
        return record(LinkedInLead.Status.MATCHED, existing)
    if effective_price(occ) or occ.status != Occurrence.Status.SCHEDULED:
        return record(LinkedInLead.Status.NEEDS_REVIEW)
    idem = hashlib.sha256(f"{link.event_id}:{response_id}".encode()).hexdigest()[:64]
    result = register(payload=dict(
        schemaVersion="1", occurrenceId=str(occ.pk), formVersion=occ.event.form_version.version,
        idempotencyKey=f"linkedin:{idem}", profile=profile,
    ), capability=None, api_key=None)
    # Anything else (a required field LinkedIn's form doesn't ask, a full session) is for review.
    if result.status_code not in (200, 201):
        return record(LinkedInLead.Status.NEEDS_REVIEW)
    reg = Registration.objects.filter(occurrence=occ, person__email_key=key).first()
    return record(LinkedInLead.Status.IMPORTED, reg)


def sync_leads(*, transport=None):
    """Import new LinkedIn registrations for every linked event. Returns a summary string."""
    app = configured_app()
    if not ready(app, "leads"):
        return "disabled"
    counts = dict(imported=0, matched=0, needs_review=0, events=0)
    try:
        token = org_token(app, transport)
        cache = {}
        links = LinkedInEventLink.objects.filter(organization_id=app.organization_id).exclude(event_id=None)
        for link in links.select_related("occurrence"):
            if link.occurrence.ends_at < timezone.now() - timedelta(days=90):
                continue  # LinkedIn keeps leads for 90 days
            counts["events"] += 1
            newest = link.leads.aggregate(m=Max("submitted_at"))["m"]
            # Overlap by a day: late-indexed responses are caught, duplicates are skipped by id.
            since = _ms(newest - timedelta(days=1)) if newest else None
            for row in _responses(app, token, link, since, transport):
                if row.get("testLead") is True:
                    continue
                questions = _form_questions(app, token, row.get("versionedLeadGenFormUrn") or row.get("form"), cache, transport)
                status = _import_lead(link, row, questions)
                if status:
                    counts[status] += 1
    except LinkedInError as exc:
        LinkedInApp.objects.filter(pk=app.pk).update(last_error=str(exc)[:300], last_sync_at=timezone.now())
        raise
    LinkedInApp.objects.filter(pk=app.pk).update(last_error="", last_sync_at=timezone.now())
    return ", ".join(f"{k}={v}" for k, v in counts.items())


# ---------------------------------------------------------------------------
# Sign in with LinkedIn (registration form)
# ---------------------------------------------------------------------------


def safe_return_url(url):
    """The form page to come back to: https on THANK_YOU_REDIRECT_HOSTS, without a fragment."""
    from webinars.validation import validate_thank_you_url

    if not isinstance(url, str):
        raise LinkedInError("Missing return page.")
    try:
        validate_thank_you_url(url)
    except ValidationError:
        raise LinkedInError("The return page isn't on THANK_YOU_REDIRECT_HOSTS.") from None
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def with_fragment(url, key, value):
    return f"{url}#{urlencode({key: value})}"


def sso_occurrence(occurrence_id):
    return (
        Occurrence.objects.select_related("event__form_version")
        .filter(pk=occurrence_id, event__visibility__in=[Event.Visibility.PUBLIC, Event.Visibility.UNLISTED])
        .first()
    )


@transaction.atomic
def sign_in(info, occurrence):
    """Find or create the person for a LinkedIn member and return a raw single-use handoff ticket.

    Only a LinkedIn-verified email can match an existing person, and existing profile values are
    never overwritten (only blanks are filled)."""
    member = info["sub"]
    email = info.get("email")
    if not isinstance(email, str) or info.get("email_verified") is not True:
        raise LinkedInError("Your LinkedIn account has no verified email address.")
    try:
        email = normalize_email(email)
    except FieldError:
        raise LinkedInError("Your LinkedIn account has no usable email address.") from None
    linked = LinkedInIdentity.objects.select_related("person").filter(member_id=member).first()
    person = linked.person if linked is not None and linked.person.erased_at is None else None
    if person is None:
        person = Person.objects.select_for_update().filter(email_key=email_key(email), erased_at=None).first()
    if person is None:
        person = Person(email=email, email_key=email_key(email))
    names = {"first_name": info.get("given_name"), "last_name": info.get("family_name"), "name": info.get("name")}
    for attr, value in names.items():
        limit = Person._meta.get_field(attr).max_length
        if isinstance(value, str) and value.strip() and not getattr(person, attr):
            setattr(person, attr, value.strip()[:limit])
    if not person.email:
        person.email, person.email_key = email, email_key(email)
    person.save()
    if linked is None or linked.person_id != person.pk:
        LinkedInIdentity.objects.filter(member_id=member).delete()
        LinkedInIdentity.objects.update_or_create(person=person, defaults={"member_id": member})
    token = secrets.token_urlsafe(32)
    LinkedInHandoff.objects.create(token_hash=hashlib.sha256(token.encode()).hexdigest(), person=person,
                                   occurrence=occurrence, expires_at=timezone.now() + HANDOFF_TTL)
    return token


def redeem(ticket):
    """The person for an unused, unexpired ticket (marking it used), else None."""
    if not isinstance(ticket, str) or not 20 <= len(ticket) <= 128:
        return None
    digest = hashlib.sha256(ticket.encode()).hexdigest()
    now = timezone.now()
    with transaction.atomic():
        handoff = LinkedInHandoff.objects.select_for_update().select_related("person").filter(token_hash=digest).first()
        if handoff is None or handoff.used_at is not None or handoff.expires_at <= now or handoff.person.erased_at:
            return None
        handoff.used_at = now
        handoff.save(update_fields=["used_at"])
    LinkedInHandoff.objects.filter(expires_at__lt=now - timedelta(days=1)).delete()
    return handoff.person


# ---------------------------------------------------------------------------
# Share on LinkedIn
# ---------------------------------------------------------------------------


def share_target(event):
    """What a share button shares: the event's share page, else its public page."""
    from webinars.calendar_links import public_event_url

    return event.share_url or public_event_url(event)


def share_button_url(event):
    """The "Share on LinkedIn" link for share CTAs (emails, the form's thank-you state)."""
    return f"{_base_url()}/linkedin/share/{event.slug}"


def offsite_url(target):
    return f"{SHARE_OFFSITE_URL}?{urlencode({'url': target})}"


def default_share_text(event):
    return _clip(f"I'm attending {event.public_title}. Join me:", 280)


def post_share(app, token, member_id, text, target, title, transport=None):
    """Post ``text`` with ``target`` as an article, as the member (``w_member_social``)."""
    body = {
        "author": f"urn:li:person:{member_id}",
        "commentary": _clip(text, MAX_SHARE_TEXT),
        "visibility": "PUBLIC",
        "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [], "thirdPartyDistributionChannels": []},
        "content": {"article": {"source": target, "title": _clip(title, 200)}},
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }
    _rest(app, token, "POST", "posts", body=body, side_effect=True, transport=transport)


def share_enabled():
    app = configured_app()
    return ready(app, "share")


def sign_in_enabled():
    app = configured_app()
    return ready(app, "sso")


def erase(person):
    """Erasure hook (purge_personal_data): forget the LinkedIn link and any open handoff."""
    LinkedInIdentity.objects.filter(person=person).delete()
    LinkedInHandoff.objects.filter(person=person).delete()
