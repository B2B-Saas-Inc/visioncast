"""LinkedIn "Events" app (docs/linkedin.md). Offline: only a fake LinkedIn receives requests."""
import json
from datetime import timedelta
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.utils import timezone

from tests.conftest import COOKIE, ORIGIN, make_event, make_occurrence, make_person, make_registration
from webinars import linkedin
from webinars.models import LinkedInApp, LinkedInEventLink, LinkedInIdentity, LinkedInLead, Registration

SECRET = "li-client-secret-123"


class FakeLinkedIn:
    """Routes the requests the integration makes; records them for assertions."""

    def __init__(self):
        self.calls = []
        self.event_id = 7249812147952566272
        self.leads = []
        self.questions = [
            {"questionId": 1, "predefinedField": "FIRST_NAME"},
            {"questionId": 2, "predefinedField": "LAST_NAME"},
            {"questionId": 3, "predefinedField": "EMAIL"},
            {"questionId": 4, "predefinedField": "LINKEDIN_PROFILE_LINK"},
            {"questionId": 5, "predefinedField": "COMPANY_NAME"},
        ]
        self.userinfo = {"sub": "782bbtaQ", "name": "Ada Lovelace", "given_name": "Ada", "family_name": "Lovelace",
                         "email": "ada@example.org", "email_verified": True}
        self.fail = {}

    def __call__(self, method, url, body, headers, *, allowed_hosts):
        parts = urlsplit(url)
        assert parts.scheme == "https" and parts.hostname in allowed_hosts
        assert allowed_hosts == {"api.linkedin.com", "www.linkedin.com"}
        data = json.loads(body) if body and headers.get("Content-Type", "").startswith("application/json") else body
        self.calls.append(dict(method=method, url=url, path=parts.path, query=parts.query, body=data, headers=headers))
        key = (method, parts.path)
        if key in self.fail:
            return self.fail[key], b"{}", None, False
        if parts.path == "/oauth/v2/accessToken":
            form = parse_qs(body.decode())
            assert form["client_secret"] == [SECRET] and form["client_id"] == ["86abcdefgh"]
            return 200, json.dumps({"access_token": "tok-" + form["grant_type"][0], "expires_in": 5184000,
                                    "scope": "r_events,rw_events,w_organization_social,r_marketing_leadgen_automation"}).encode(), None, False
        if parts.path == "/v2/userinfo":
            return 200, json.dumps(self.userinfo).encode(), None, False
        assert parts.path.startswith("/rest/")
        assert headers["LinkedIn-Version"] == "202611" and headers["X-Restli-Protocol-Version"] == "2.0.0"
        assert headers["Authorization"].startswith("Bearer tok-")
        if key == ("POST", "/rest/events"):
            return 201, json.dumps({"id": self.event_id}).encode(), None, False
        if key == ("POST", "/rest/posts"):
            return 201, b"", None, False
        if key == ("GET", f"/rest/events/{self.event_id}"):
            return 200, json.dumps({"id": self.event_id, "ugcPost": "urn:li:ugcPost:99"}).encode(), None, False
        if key == ("POST", f"/rest/events/{self.event_id}"):
            assert headers["X-RestLi-Method"] == "PARTIAL_UPDATE"
            return 200, b"", None, False
        if method == "DELETE" and parts.path.startswith("/rest/posts/"):
            return 204, b"", None, False
        if key == ("GET", "/rest/leadFormResponses"):
            return 200, json.dumps({"elements": self.leads, "paging": {"start": 0, "count": 100}}).encode(), None, False
        if key == ("GET", "/rest/leadForms/3162"):
            return 200, json.dumps({"id": 3162, "content": {"questions": self.questions}}).encode(), None, False
        raise AssertionError(f"unexpected {method} {url}")

    def find(self, method, path):
        return [c for c in self.calls if c["method"] == method and c["path"] == path]


@pytest.fixture
def fake(monkeypatch):
    from webinars.hosting import base

    f = FakeLinkedIn()
    monkeypatch.setattr(base, "default_transport", f)
    return f


def configure(**flags):
    app = linkedin.save_app(client_id="86abcdefgh", client_secret=SECRET, organization_id="5509810",
                            privacy_policy_url="https://www.example.com/privacy", **flags)
    return app


def connect(app, fake):
    linkedin.store_org_token(app, linkedin.exchange_code(app, "code"))
    return app


@pytest.fixture
def connected(db, fake):
    app = configure(events=True, leads=True, sso=True, share=True)
    return connect(app, fake)


@pytest.fixture
def admin_client(client, django_user_model):
    user = django_user_model.objects.create_superuser("root", "root@example.com", "x" * 20)
    client.force_login(user)
    client.user = user
    return client


# ---- settings


def test_save_app_validates_and_keeps_the_secret_set_only(db):
    with pytest.raises(ValidationError) as exc:
        linkedin.save_app(client_id="bad id!", organization_id="acme", api_version="2026-11", events=True)
    assert {"client_id", "organization_id", "api_version"} <= set(exc.value.message_dict)
    with pytest.raises(ValidationError) as exc:
        linkedin.save_app(client_id="86abcdefgh", client_secret=SECRET, organization_id="5509810", leads=True)
    assert "privacy_policy_url" in exc.value.message_dict
    app = configure(sso=True)
    assert app.client_secret_encrypted and SECRET not in app.client_secret_encrypted
    app = linkedin.save_app(client_id="86abcdefgh", organization_id="5509810", sso=True)
    assert linkedin._secret(app.client_secret_encrypted) == SECRET  # blank keeps it
    data = linkedin.serialize_app(app)
    assert SECRET not in json.dumps(data, default=str)
    assert data["clientSecretSet"] and data["ssoReady"] and not data["eventsReady"]
    assert data["redirectUri"] == "https://webinars.example.com/linkedin/callback"


def test_changing_the_client_or_page_forgets_the_connection(connected):
    assert connected.access_token_encrypted
    app = linkedin.save_app(client_id="86abcdefgh", organization_id="1234", events=True)
    assert not app.access_token_encrypted and not app.granted_scopes
    assert "Connect LinkedIn with a company page administrator account." in linkedin.problems(app)


def test_studio_page_is_administrators_only_and_never_renders_the_secret(admin_client, client, django_user_model, db):
    from webinars.roles import EDITOR

    editor = django_user_model.objects.create_user("ed", "ed@example.com", "x" * 20)
    editor.groups.add(Group.objects.get_or_create(name=EDITOR)[0])
    other = client.__class__()
    other.force_login(editor)
    assert other.get("/studio/linkedin/").status_code == 403
    r = admin_client.post("/studio/linkedin/", {"client_id": "86abcdefgh", "client_secret": SECRET, "organization_id": "5509810",
                                                "privacy_policy_url": "https://www.example.com/privacy", "sso": "on", "leads": "on"})
    assert r.status_code == 302
    page = admin_client.get("/studio/linkedin/").content.decode()
    assert SECRET not in page and "86abcdefgh" in page and "/linkedin/callback" in page
    assert LinkedInApp.objects.get().sso_enabled


def test_connect_round_trip_stores_an_encrypted_token(admin_client, fake, db):
    configure(events=True)
    r = admin_client.post("/studio/linkedin/connect")
    assert r.status_code == 302
    auth = urlsplit(r["Location"])
    q = parse_qs(auth.query)
    assert auth.netloc == "www.linkedin.com" and auth.path == "/oauth/v2/authorization"
    assert q["redirect_uri"] == ["https://webinars.example.com/linkedin/callback"]
    assert "rw_events" in q["scope"][0].split()
    # A forged state is refused; the real one completes.
    assert admin_client.get("/linkedin/callback", {"state": "forged", "code": "c"}).status_code == 400
    r = admin_client.get("/linkedin/callback", {"state": q["state"][0], "code": "c"})
    assert r.status_code == 302 and r["Location"].endswith("/studio/linkedin/?connect=ok")
    app = LinkedInApp.objects.get()
    assert linkedin._secret(app.access_token_encrypted) == "tok-authorization_code"
    assert "tok-" not in app.access_token_encrypted
    assert "rw_events" in app.granted_scopes.split() and app.connected_by_id == admin_client.user.pk
    assert linkedin.ready(app, "events")


def test_expired_token_without_refresh_needs_reconnecting(connected):
    connected.access_token_expires_at = timezone.now() - timedelta(minutes=1)
    connected.save()
    assert not linkedin.ready(connected, "events")
    with pytest.raises(linkedin.LinkedInError, match="expired"):
        linkedin.org_token(connected)


# ---- events


def test_publish_creates_posts_and_updates_the_company_page_event(connected, fake, occurrence):
    assert linkedin.sync_event(occurrence.pk, apply=True) == "disabled for this session"
    linkedin.enable_event(occurrence, True)
    assert linkedin.sync_event(occurrence.pk).startswith("dry run")
    assert fake.find("POST", "/rest/events") == []
    assert linkedin.sync_event(occurrence.pk, apply=True) == "created, posted"
    create = fake.find("POST", "/rest/events")[0]["body"]
    assert create["organizer"] == "urn:li:organization:5509810"
    assert create["leadGenFormSpec"] == {"privacyPolicyUrl": "https://www.example.com/privacy"}
    external = create["type"]["online"]["format"]["external"]
    assert external["url"] == "https://webinars.example.com/api/v1/events/public-webinar"
    assert create["startsAt"] == int(occurrence.starts_at.timestamp() * 1000)
    assert external["endsAt"] == int(occurrence.ends_at.timestamp() * 1000)
    assert create["discoveryMode"] == "LISTED"
    assert JOIN_URL_NOT_IN(create)
    post = fake.find("POST", "/rest/posts")[0]["body"]
    assert post["author"] == "urn:li:organization:5509810"
    assert post["content"] == {"reference": {"id": f"urn:li:event:{fake.event_id}"}}
    link = LinkedInEventLink.objects.get(pk=occurrence.pk)
    assert link.event_id == str(fake.event_id) and link.post_urn == "urn:li:ugcPost:99" and not link.busy
    assert link.event_url == f"https://www.linkedin.com/events/{fake.event_id}/"

    assert linkedin.sync_event(occurrence.pk, apply=True) == "up to date"
    occurrence.event.public_title = "A much better title"
    occurrence.event.save()
    assert linkedin.sync_event(occurrence.pk, apply=True) == "updated"
    patch = fake.find("POST", f"/rest/events/{fake.event_id}")[0]["body"]
    assert patch["patch"]["$set"]["name"] == {"localized": {"en_US": "A much better title"}}
    assert "organizer" not in patch["patch"]["$set"] and "leadGenFormSpec" not in patch["patch"]["$set"]
    assert len(fake.find("POST", "/rest/events")) == 1 and len(fake.find("POST", "/rest/posts")) == 1


def JOIN_URL_NOT_IN(body):
    from tests.conftest import JOIN_URL, WAITING_URL

    text = json.dumps(body)
    return JOIN_URL not in text and WAITING_URL not in text


def test_uncertain_create_stays_locked_until_unlocked(connected, fake, occurrence):
    linkedin.enable_event(occurrence, True)
    fake.fail[("POST", "/rest/events")] = 503
    with pytest.raises(linkedin.Uncertain):
        linkedin.sync_event(occurrence.pk, apply=True)
    assert LinkedInEventLink.objects.get(pk=occurrence.pk).busy
    with pytest.raises(linkedin.LinkedInError, match="interrupted"):
        linkedin.sync_event(occurrence.pk, apply=True)
    # A definitive failure unlocks.
    LinkedInEventLink.objects.filter(pk=occurrence.pk).update(busy=False)
    fake.fail[("POST", "/rest/events")] = 422
    with pytest.raises(linkedin.LinkedInError):
        linkedin.sync_event(occurrence.pk, apply=True)
    assert not LinkedInEventLink.objects.get(pk=occurrence.pk).busy


def test_drafts_started_and_unlisted_sessions(connected, fake, form):
    draft = make_occurrence(make_event(form, visibility="draft"))
    linkedin.enable_event(draft, True)
    assert linkedin.sync_event(draft.pk, apply=True).startswith("skipped")
    started = make_occurrence(make_event(form), starts_at=timezone.now() - timedelta(minutes=5))
    linkedin.enable_event(started, True)
    assert "started" in linkedin.sync_event(started.pk, apply=True)
    unlisted = make_occurrence(make_event(form, visibility="unlisted"))
    linkedin.enable_event(unlisted, True)
    linkedin.sync_event(unlisted.pk, apply=True)
    assert fake.find("POST", "/rest/events")[-1]["body"]["discoveryMode"] == "URL_ONLY"


def test_cancelled_session_is_removed_only_with_the_event_id(connected, fake, occurrence):
    linkedin.enable_event(occurrence, True)
    linkedin.sync_event(occurrence.pk, apply=True)
    occurrence.status = "cancelled"
    occurrence.save()
    assert "confirmation" in linkedin.sync_event(occurrence.pk, apply=True)
    assert "confirmation" in linkedin.sync_event(occurrence.pk, apply=True, confirm_remove="123")
    assert linkedin.sync_event(occurrence.pk, apply=True, confirm_remove=str(fake.event_id)) == "removed from LinkedIn"
    deleted = [c for c in fake.calls if c["method"] == "DELETE"]
    assert len(deleted) == 1 and unquote(deleted[0]["path"]) == "/rest/posts/urn:li:ugcPost:99"
    assert linkedin.sync_event(occurrence.pk, apply=True, confirm_remove=str(fake.event_id)) == "already removed from LinkedIn"


def test_session_panel_publishes_and_syncs(admin_client, connected, fake, occurrence):
    page = admin_client.get(f"/studio/sessions/{occurrence.pk}/").content.decode()
    assert "Publish on LinkedIn" in page
    r = admin_client.post(f"/studio/sessions/{occurrence.pk}/linkedin", {"action": "enable"})
    assert r.status_code == 302
    assert LinkedInEventLink.objects.get(pk=occurrence.pk).event_id == str(fake.event_id)
    page = admin_client.get(f"/studio/sessions/{occurrence.pk}/").content.decode()
    assert "Open the event on LinkedIn" in page


def test_session_panel_hidden_when_events_are_off(admin_client, db, occurrence):
    configure(sso=True)
    assert "Publish on LinkedIn" not in admin_client.get(f"/studio/sessions/{occurrence.pk}/").content.decode()


# ---- RSVPs from LinkedIn's registration form


def lead(response_id, email="lin@example.org", first="Lin", test=False, extra=()):
    answers = [{"questionId": 1, "answerDetails": {"textQuestionAnswer": {"answer": first}}},
               {"questionId": 3, "answerDetails": {"textQuestionAnswer": {"answer": email}}}] if email else []
    answers += list(extra)
    return {"id": response_id, "leadType": "EVENT", "testLead": test, "submittedAt": 1765300000000,
            "versionedLeadGenFormUrn": "urn:li:versionedLeadGenForm:(urn:li:leadGenForm:3162,1)",
            "associatedEntity": {"event": "urn:li:event:7249812147952566272"},
            "formResponse": {"answers": answers}}


def test_leads_become_registrations_once(connected, fake, occurrence):
    linkedin.enable_event(occurrence, True)
    linkedin.sync_event(occurrence.pk, apply=True)
    existing = make_registration(occurrence, make_person(email="already@example.org"))
    fake.leads = [
        lead("r-1", extra=[{"questionId": 4, "answerDetails": {"textQuestionAnswer": {"answer": "linkedin.com/in/lin-x"}}},
                           {"questionId": 5, "answerDetails": {"textQuestionAnswer": {"answer": "Acme"}}}]),
        lead("r-2", email="already@example.org"),
        lead("r-3", email=None),
        lead("r-4", email="test@example.org", test=True),
    ]
    assert linkedin.sync_leads() == "imported=1, matched=1, needs_review=1, events=1"
    query = fake.find("GET", "/rest/leadFormResponses")[0]["query"]
    assert "owner=(organization:urn%3Ali%3Aorganization%3A5509810)" in query
    assert "leadType=(leadType:EVENT)" in query
    assert f"associatedEntity=(event:urn%3Ali%3Aevent%3A{fake.event_id})" in query
    reg = Registration.objects.get(occurrence=occurrence, person__email_key="lin@example.org")
    assert reg.person.first_name == "Lin" and reg.person.company == "Acme"
    assert reg.person.linkedin_url == "https://www.linkedin.com/in/lin-x/"
    assert LinkedInLead.objects.get(response_id="r-2").registration == existing
    assert not LinkedInLead.objects.filter(response_id="r-4").exists()
    # A second run skips what it has seen and asks only for recent responses.
    assert linkedin.sync_leads() == "imported=0, matched=0, needs_review=0, events=1"
    assert "submittedAtTimeRange=(start:" in fake.find("GET", "/rest/leadFormResponses")[-1]["query"]
    assert Registration.objects.filter(occurrence=occurrence).count() == 2


def test_erased_lead_is_not_reimported(connected, fake, occurrence):
    from webinars.management.commands.purge_personal_data import erase_person

    linkedin.enable_event(occurrence, True)
    linkedin.sync_event(occurrence.pk, apply=True)
    fake.leads = [lead("r-1")]
    linkedin.sync_leads()
    reg = Registration.objects.get(occurrence=occurrence)
    erase_person(reg.person_id)
    LinkedInLead.objects.update(submitted_at=None)  # forces a full re-read
    linkedin.sync_leads()
    assert Registration.objects.filter(occurrence=occurrence).count() == 1


def test_sync_command(connected, fake, occurrence):
    linkedin.enable_event(occurrence, True)
    out = call_command("sync_linkedin")
    assert "created, posted" in out and "rsvps: imported=0" in out


def test_leads_off_does_nothing(db, fake):
    configure(sso=True)
    assert linkedin.sync_leads() == "disabled"
    assert fake.calls == []


# ---- Sign in with LinkedIn


def start_sign_in(client, occurrence, back="https://www.example.com/events/x?y=1#old"):
    r = client.get("/linkedin/sign-in", {"occurrenceId": str(occurrence.pk), "return": back})
    assert r.status_code == 302, r.content
    q = parse_qs(urlsplit(r["Location"]).query)
    assert q["scope"] == ["openid profile email"]
    return q["state"][0]


def finish_sign_in(client, state):
    r = client.get("/linkedin/callback", {"state": state, "code": "c"})
    assert r.status_code == 302
    return r["Location"]


def handoff(client, occurrence, ticket):
    return client.post("/webinar-api/linkedin-handoff", data=json.dumps({"schemaVersion": "1", "ticket": ticket,
                                                                         "occurrenceId": str(occurrence.pk)}),
                       content_type="application/json", headers={"Origin": ORIGIN, "X-Webinar-Request": "1"})


def test_sign_in_fills_known_fields_and_asks_for_the_rest(client, connected, fake, occurrence):
    state = start_sign_in(client, occurrence)
    back = finish_sign_in(client, state)
    assert back.startswith("https://www.example.com/events/x?y=1#vc_linkedin=")
    ticket = back.split("#vc_linkedin=")[1]
    r = handoff(client, occurrence, ticket)
    assert r.status_code == 200
    body = r.json()
    assert body["recognized"] is True
    assert "email" not in body["missingFields"] and "firstName" not in body["missingFields"]
    assert "company" in body["missingFields"]
    assert body["linkedin"]["signedIn"] is True and body["linkedin"]["askProfileUrl"] is True
    assert r.cookies[COOKIE].value
    assert "ada@example.org" not in r.content.decode()
    identity = LinkedInIdentity.objects.get(member_id="782bbtaQ")
    assert identity.person.email == "ada@example.org" and identity.person.last_name == "Lovelace"
    # Single use.
    client.cookies.pop(COOKIE, None)
    assert handoff(client, occurrence, ticket).status_code == 400
    # No LinkedIn token is kept.
    assert not LinkedInApp.objects.filter(access_token_encrypted__contains="tok-authorization_code").exists()


def test_signed_in_person_registers_with_only_the_missing_fields(client, connected, fake, occurrence, proxy_key):
    ticket = finish_sign_in(client, start_sign_in(client, occurrence)).split("#vc_linkedin=")[1]
    assert handoff(client, occurrence, ticket).status_code == 200
    body = {"schemaVersion": "1", "occurrenceId": str(occurrence.pk), "formVersion": "f1", "idempotencyKey": "idem-li-0001",
            "profile": {"linkedinUrl": "https://uk.linkedin.com/in/ada-l?trk=x"}}
    r = client.post("/webinar-api/registrations", data=json.dumps(body), content_type="application/json",
                    headers={"Origin": ORIGIN, "X-Webinar-Request": "1"})
    assert r.status_code == 201, r.content
    reg = Registration.objects.get(occurrence=occurrence)
    assert reg.identity_verified and reg.person.email == "ada@example.org"
    assert reg.person.linkedin_url == "https://www.linkedin.com/in/ada-l/"


def test_sign_in_never_overwrites_an_existing_profile(client, connected, fake, occurrence):
    person = make_person(email="ada@example.org", first_name="Augusta")
    ticket = finish_sign_in(client, start_sign_in(client, occurrence)).split("#vc_linkedin=")[1]
    handoff(client, occurrence, ticket)
    person.refresh_from_db()
    assert person.first_name == "Augusta" and person.last_name == "Lovelace"
    assert LinkedInIdentity.objects.get().person == person


def test_unverified_email_and_cancel_go_back_with_an_error(client, connected, fake, occurrence):
    fake.userinfo["email_verified"] = False
    assert finish_sign_in(client, start_sign_in(client, occurrence)).endswith("#vc_linkedin_error=no_email")
    state = start_sign_in(client, occurrence)
    r = client.get("/linkedin/callback", {"state": state, "error": "user_cancelled_login"})
    assert r["Location"].endswith("#vc_linkedin_error=cancelled")
    assert not LinkedInIdentity.objects.exists()


def test_sign_in_return_page_must_be_allowlisted_and_feature_on(client, connected, occurrence):
    r = client.get("/linkedin/sign-in", {"occurrenceId": str(occurrence.pk), "return": "https://evil.example/x"})
    assert r.status_code == 400
    assert client.get("/linkedin/sign-in", {"occurrenceId": "nope", "return": "https://www.example.com/"}).status_code == 404
    LinkedInApp.objects.update(sso_enabled=False)
    r = client.get("/linkedin/sign-in", {"occurrenceId": str(occurrence.pk), "return": "https://www.example.com/"})
    assert r.status_code == 404


def test_profile_offers_sign_in_only_when_on(client, connected, occurrence, proxy_key):
    from tests.conftest import get_profile

    body = get_profile(client, occurrence, proxy_key).json()
    assert body["linkedin"] == {"signInUrl": f"https://webinars.example.com/linkedin/sign-in?occurrenceId={occurrence.pk}",
                                "signedIn": False, "askProfileUrl": False}
    LinkedInApp.objects.update(sso_enabled=False)
    assert "linkedin" not in get_profile(client, occurrence, proxy_key).json()


def test_erasure_forgets_the_linkedin_link(client, connected, fake, occurrence):
    from webinars.management.commands.purge_personal_data import erase_person

    ticket = finish_sign_in(client, start_sign_in(client, occurrence)).split("#vc_linkedin=")[1]
    handoff(client, occurrence, ticket)
    person = LinkedInIdentity.objects.get().person
    person.linkedin_url = "https://www.linkedin.com/in/ada/"
    person.save()
    erase_person(person.pk)
    person.refresh_from_db()
    assert person.linkedin_url == "" and not LinkedInIdentity.objects.exists()


# ---- Share on LinkedIn


def test_share_falls_back_to_linkedins_dialog_when_off(client, db, event):
    r = client.get(f"/linkedin/share/{event.slug}")
    assert r.status_code == 302
    assert r["Location"].startswith("https://www.linkedin.com/sharing/share-offsite/?url=")
    assert "api%2Fv1%2Fevents%2Fpublic-webinar" in r["Location"]
    assert client.get("/linkedin/share/nope").status_code == 404


def test_share_posts_from_the_members_account(client, connected, fake, event):
    event.share_url = "https://www.example.com/giveaway/"
    event.save()
    page = client.get(f"/linkedin/share/{event.slug}")
    assert page.status_code == 200 and b"I&#x27;m attending" in page.content
    r = client.post(f"/linkedin/share/{event.slug}", {"text": "Join me!"})
    q = parse_qs(urlsplit(r["Location"]).query)
    assert q["scope"] == ["openid profile w_member_social"]
    done = client.get("/linkedin/callback", {"state": q["state"][0], "code": "c"})
    assert done.status_code == 200 and b"Shared on LinkedIn" in done.content
    post = fake.find("POST", "/rest/posts")[0]["body"]
    assert post["author"] == "urn:li:person:782bbtaQ" and post["commentary"] == "Join me!"
    assert post["content"]["article"]["source"] == "https://www.example.com/giveaway/"


def test_share_buttons_in_the_registration_response_and_email(client, connected, occurrence, proxy_key):
    from tests.conftest import payload, post_registration
    from webinars.native_providers._transactional_email import confirmation_context, share_block

    body = post_registration(client, payload(occurrence), proxy_key).json()
    assert body["share"] == {"linkedinUrl": "https://webinars.example.com/linkedin/share/public-webinar"}
    block = share_block({"slug": "public-webinar", "share": None})
    assert block["linkedin"] == "https://webinars.example.com/linkedin/share/public-webinar" and block["url"] is None
    from webinars import email_layout

    html = email_layout._share(block, email_layout.palette())
    assert "Share on LinkedIn" in html and "/linkedin/share/public-webinar" in html
    LinkedInApp.objects.update(share_enabled=False)
    assert share_block({"slug": "public-webinar", "share": None}) is None
    assert "share" not in post_registration(client, payload(occurrence), proxy_key).json()
    assert confirmation_context  # imported for the email path


# ---- profile URL field


@pytest.mark.parametrize("raw,expected", [
    ("https://www.linkedin.com/in/ada-lovelace/", "https://www.linkedin.com/in/ada-lovelace/"),
    ("linkedin.com/in/ada", "https://www.linkedin.com/in/ada/"),
    ("http://uk.linkedin.com/in/ada-l?trk=1#x", "https://www.linkedin.com/in/ada-l/"),
])
def test_linkedin_url_normalises(raw, expected):
    from webinars.normalization import normalize_linkedin_url

    assert normalize_linkedin_url(raw) == expected


@pytest.mark.parametrize("raw", ["https://www.linkedin.com/company/acme/", "https://evil.example/in/ada", "ada", "javascript:alert(1)"])
def test_linkedin_url_rejects_other_urls(raw):
    from webinars.normalization import FieldError, normalize_linkedin_url

    with pytest.raises(FieldError):
        normalize_linkedin_url(raw)
