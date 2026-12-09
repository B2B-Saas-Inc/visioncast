"""Sponsor analytics, lead-sharing consent and the sponsor report link
(webinars/sponsor_analytics.py, webinars/sponsor_report_views.py, docs/sponsors.md)."""
import json
from datetime import timedelta

import pytest
from django.utils import timezone

from tests.conftest import (
    COOKIE,
    make_api_key,
    make_destination,
    make_occurrence,
    payload,
    post_registration,
    register_with_cookie,
)
from tests.test_sponsors import client_for, make_sponsor, user_with
from webinars import delivery, sponsor_analytics, sponsors
from webinars.models import (
    AuditLog,
    OutboxMessage,
    Registration,
    SponsorClick,
    SponsorImpression,
    SponsorLeadConsent,
)

pytestmark = pytest.mark.django_db


def _lead_sponsor(event, slug="acme", name="Acme Cloud", lead_sharing=True, **kw):
    return sponsors.attach(event, {"sponsor": make_sponsor(slug, name=name).pk, "lead_sharing": lead_sharing, **kw})


def _consent(event, granted=True, version=None):
    current = sponsor_analytics.disclosure(event)
    return {"sponsors": {"granted": granted, "disclosureVersion": version or (current or {}).get("version")}}


def _manage(client, method, path, key, body=None):
    kwargs = {"headers": {"Authorization": f"Bearer {key}"}}
    if body is not None:
        kwargs.update(data=json.dumps(body), content_type="application/json")
    return getattr(client, method)(path, **kwargs)


# --- disclosure and the event API -------------------------------------------------------


def test_event_api_offers_disclosure_only_for_lead_sharing_sponsors(client, event, occurrence):
    sponsors.attach(event, {"sponsor": make_sponsor("plain", name="Plain Co").pk})
    body = client.get(f"/api/v1/events/{event.slug}").json()
    assert body["sponsorLeadSharing"] is None
    _lead_sponsor(event)
    body = client.get(f"/api/v1/events/{event.slug}").json()
    sharing = body["sponsorLeadSharing"]
    assert sharing["sponsors"] == ["Acme Cloud"]
    assert "Acme Cloud" in sharing["disclosureText"] and "Plain Co" not in sharing["disclosureText"]
    assert len(sharing["disclosureVersion"]) == 16
    assert body["sponsors"][0]["impressionUrl"].endswith("/view")


def test_disclosure_version_changes_with_the_sponsor_list(event):
    _lead_sponsor(event)
    first = sponsor_analytics.disclosure(event)["version"]
    _lead_sponsor(event, "beta", name="Beta Ltd")
    assert sponsor_analytics.disclosure(event)["version"] != first


# --- consent at registration ------------------------------------------------------------


def test_granted_consent_makes_a_lead_and_sends_sponsor_lead_shared(client, event, occurrence, proxy_key, settings):
    settings.WEBHOOK_HOST_ALLOWLIST = ["hooks.example.org"]
    es = _lead_sponsor(event)
    other = sponsors.attach(event, {"sponsor": make_sponsor("nolead", name="No Lead").pk})
    make_destination(event_types=["sponsor_lead.shared"], url="https://hooks.example.org/leads",
                     allowed_groups=["identity", "profile", "registration", "event"])
    register_with_cookie(client, occurrence, proxy_key, consents=_consent(event),
                         profile={"email": "lead@example.com", "firstName": "Lia", "company": "Initech"})
    record = SponsorLeadConsent.objects.get()
    assert record.granted and record.event_sponsor_ids == [str(es.pk)]
    assert "Acme Cloud" in record.disclosure_text_snapshot
    rows = sponsor_analytics.leads(es)
    assert [(r["email"], r["company"]) for r in rows] == [("lead@example.com", "Initech")]
    assert sponsor_analytics.leads(other) == []
    message = OutboxMessage.objects.get(event_type="sponsor_lead.shared")
    sharing = message.payload["registration"]["sponsorLeadSharing"]
    assert sharing["granted"] is True and [s["name"] for s in sharing["sponsors"]] == ["Acme Cloud"]
    assert message.payload["profile"]["email"] == "lead@example.com"


def test_stale_disclosure_is_refused(client, event, occurrence, proxy_key):
    _lead_sponsor(event)
    resp = post_registration(client, payload(occurrence, consents=_consent(event, version="0000000000000000")), proxy_key)
    assert resp.status_code == 400
    assert "consents.sponsors.disclosureVersion" in json.dumps(resp.json())
    assert not Registration.objects.exists()


def test_malformed_sponsor_consent_is_a_validation_error(client, event, occurrence, proxy_key):
    _lead_sponsor(event)
    resp = post_registration(client, payload(occurrence, consents={"sponsors": {"granted": "yes"}}), proxy_key)
    assert resp.status_code == 400


def test_declining_records_nothing_and_shares_nothing(client, event, occurrence, proxy_key):
    es = _lead_sponsor(event)
    register_with_cookie(client, occurrence, proxy_key, consents=_consent(event, granted=False))
    assert not SponsorLeadConsent.objects.exists()
    assert sponsor_analytics.lead_count(es) == 0


def test_unverified_submission_is_never_a_lead(client, event, occurrence, proxy_key):
    es = _lead_sponsor(event)
    register_with_cookie(client, occurrence, proxy_key)  # Ada, no consent
    # Someone else's browser re-submits Ada's email and ticks the box.
    resp = post_registration(client, payload(occurrence, consents=_consent(event)), proxy_key)
    assert resp.status_code == 201
    assert not SponsorLeadConsent.objects.exists()
    assert sponsor_analytics.lead_count(es) == 0


def test_withdrawal_removes_the_lead_and_blocks_queued_delivery(client, event, occurrence, proxy_key, settings):
    settings.WEBHOOK_HOST_ALLOWLIST = ["hooks.example.org"]
    es = _lead_sponsor(event)
    dest = make_destination(event_types=["sponsor_lead.shared"], url="https://hooks.example.org/leads")
    _resp, token = register_with_cookie(client, occurrence, proxy_key, consents=_consent(event))
    assert sponsor_analytics.lead_count(es) == 1
    message = OutboxMessage.objects.get(event_type="sponsor_lead.shared")
    assert delivery.send_time_block_reason(message, dest) is None
    resp = post_registration(client, payload(occurrence, consents=_consent(event, granted=False)), proxy_key, cookie=token)
    assert resp.status_code in (200, 201)
    latest = sponsor_analytics.latest_consent(Registration.objects.get())
    assert latest.granted is False and latest.withdrawn_at is not None
    assert sponsor_analytics.lead_count(es) == 0
    assert delivery.send_time_block_reason(message, dest) == "consent_not_granted"


def test_sponsor_added_after_consent_does_not_get_the_lead(client, event, occurrence, proxy_key):
    first = _lead_sponsor(event)
    register_with_cookie(client, occurrence, proxy_key, consents=_consent(event))
    later = _lead_sponsor(event, "later", name="Later Inc")
    assert sponsor_analytics.lead_count(first) == 1
    assert sponsor_analytics.lead_count(later) == 0


def test_cancelled_and_erased_registrants_are_not_leads(client, event, occurrence, proxy_key):
    es = _lead_sponsor(event)
    register_with_cookie(client, occurrence, proxy_key, consents=_consent(event))
    reg = Registration.objects.get()
    reg.status = Registration.Status.CANCELLED
    reg.save(update_fields=["status"])
    assert sponsor_analytics.lead_count(es) == 0
    reg.status = Registration.Status.REGISTERED
    reg.save(update_fields=["status"])
    reg.person.erased_at = timezone.now()
    reg.person.save(update_fields=["erased_at"])
    assert sponsor_analytics.lead_count(es) == 0


def test_waiting_room_form_asks_for_sponsor_consent(client, event, proxy_key):
    from webinars import waiting_room

    other = make_occurrence(event, days=20)
    _resp, token = register_with_cookie(client, other, proxy_key)  # a recognised browser
    occ = make_occurrence(event)
    waiting_room.configure(occ, enabled=True)
    occ.refresh_from_db()
    es = _lead_sponsor(event, placements=["lobby"])
    client.cookies[COOKIE] = token
    html = client.get(f"/w/{occ.waiting_room_code}/").content.decode()
    version = sponsor_analytics.disclosure(event)["version"]
    assert 'name="sponsor_consent"' in html and version in html
    resp = client.post(f"/w/{occ.waiting_room_code}/register", {
        "idempotency_key": "wr-test-sponsor-consent", "sponsor_consent": "on", "sponsor_disclosure_version": version,
    })
    assert resp.status_code == 303, resp.content
    assert sponsor_analytics.lead_count(es) == 1


# --- impressions ------------------------------------------------------------------------


def test_beacon_counts_listed_events_only_and_always_answers_a_pixel(client, event, form):
    from tests.conftest import make_event

    es = _lead_sponsor(event)
    resp = client.get(f"/s/{es.click_token}/view?p=event_page")
    assert resp.status_code == 200 and resp["Content-Type"] == "image/gif" and resp.content.startswith(b"GIF89a")
    assert resp["Cache-Control"] == "no-store"
    for _ in range(5):
        client.get(f"/s/{es.click_token}/view?p=event_page")
    row = SponsorImpression.objects.get(event_sponsor=es, placement="event_page")
    assert row.count == 3  # a few per visitor and link
    client.get(f"/s/{es.click_token}/view?p=lobby")  # the waiting room counts its own renders
    client.get(f"/s/{es.click_token}/view")
    assert SponsorImpression.objects.filter(event_sponsor=es).count() == 1
    draft = make_event(form, visibility="draft")
    hidden = sponsors.attach(draft, {"sponsor": make_sponsor("hidden", name="Hidden").pk})
    resp = client.get(f"/s/{hidden.click_token}/view?p=event_page")
    assert resp.status_code == 200
    assert not SponsorImpression.objects.filter(event_sponsor=hidden).exists()
    assert client.post(f"/s/{es.click_token}/view").status_code == 405


def test_waiting_room_counts_lobby_impressions(client, event):
    from webinars import waiting_room

    occ = make_occurrence(event)
    waiting_room.configure(occ, enabled=True)
    occ.refresh_from_db()
    es = sponsors.attach(event, {"sponsor": make_sponsor().pk, "placements": ["lobby"]})
    client.get(f"/w/{occ.waiting_room_code}/")
    client.get(f"/w/{occ.waiting_room_code}/")
    assert SponsorImpression.objects.get(event_sponsor=es, placement="lobby").count == 2


# --- report -----------------------------------------------------------------------------


def test_report_metrics(client, event, occurrence, proxy_key):
    es = _lead_sponsor(event)
    sponsor_analytics.count_impressions([es.pk], "event_page")
    sponsor_analytics.count_impressions([es.pk], "event_page")
    sponsor_analytics.count_impressions([es.pk], "lobby")
    SponsorClick.objects.create(event_sponsor=es, placement="event_page")
    SponsorClick.objects.create(event_sponsor=es, placement="emails")
    SponsorClick.objects.create(event_sponsor=es, placement="")
    register_with_cookie(client, occurrence, proxy_key, consents=_consent(event))
    data = sponsor_analytics.report(es)
    assert data["impressions"]["event_page"] == 2 and data["impressions"]["total"] == 3
    assert data["clicks"] == {"event_page": 1, "lobby": 0, "live_room": 0, "emails": 1, "link": 1, "total": 3}
    assert data["ctr"]["event_page"] == 0.5 and data["ctr"]["live_room"] is None
    assert data["ctr"]["total"] == round(1 / 3, 4)  # only clicks on placements that count views
    assert data["audience"]["registered"] == 1 and data["leads"] == 1
    assert data["daily"][0]["impressions"] == 3 and data["daily"][0]["clicks"] == 3
    text = sponsor_analytics.metrics_csv(es)
    assert text.splitlines()[0] == "section,name,metric,value"
    assert "placement,event_page,ctr,0.5" in text


def test_leads_csv_neutralises_formulas(client, event, occurrence, proxy_key):
    es = _lead_sponsor(event)
    register_with_cookie(client, occurrence, proxy_key, consents=_consent(event),
                         profile={"email": "x@example.com", "firstName": "=HYPERLINK(\"http://evil\")", "company": "+Corp"})
    body, count = sponsor_analytics.leads_csv(es)
    assert count == 1
    assert "'=HYPERLINK" in body and "'+Corp" in body


# --- management API ---------------------------------------------------------------------


def test_report_and_leads_endpoints_scopes(client, event, occurrence, proxy_key):
    es = _lead_sponsor(event)
    register_with_cookie(client, occurrence, proxy_key, consents=_consent(event))
    content = make_api_key(("content_write",), "content")
    reporting = make_api_key(("reporting",), "reporting")
    resp = _manage(client, "get", f"/api/v1/manage/event-sponsors/{es.pk}/report", content)
    assert resp.status_code == 200 and resp.json()["leads"] == 1
    assert _manage(client, "get", f"/api/v1/manage/event-sponsors/{es.pk}/report", reporting).status_code == 200
    assert _manage(client, "get", f"/api/v1/manage/event-sponsors/{es.pk}/leads", content).status_code == 403
    resp = _manage(client, "get", f"/api/v1/manage/event-sponsors/{es.pk}/leads", reporting)
    assert resp.status_code == 200 and resp.json()["count"] == 1
    assert resp.json()["results"][0]["email"].lower().startswith("ada.lovelace")
    assert AuditLog.objects.filter(action="sponsor.leads_exported", object_id=str(es.pk)).exists()
    plain = sponsors.attach(event, {"sponsor": make_sponsor("plain", name="Plain").pk})
    assert _manage(client, "get", f"/api/v1/manage/event-sponsors/{plain.pk}/leads", reporting).status_code == 409


def test_report_link_lifecycle(client, event, occurrence, proxy_key):
    es = _lead_sponsor(event)
    register_with_cookie(client, occurrence, proxy_key, consents=_consent(event))
    content = make_api_key(("content_write",), "content")
    resp = _manage(client, "post", f"/api/v1/manage/event-sponsors/{es.pk}/report-link", content, {})
    assert resp.status_code == 201
    url = resp.json()["url"]
    token = url.rsplit("/", 1)[1]
    es.refresh_from_db()
    assert token not in es.report_token_hash and len(es.report_token_hash) == 64
    assert es.report_expires_at > occurrence.ends_at + timedelta(days=89)

    client.cookies.pop(COOKIE, None)
    page = client.get(f"/sponsor-report/{token}")
    assert page.status_code == 200
    assert page["Referrer-Policy"] == "no-referrer" and page["Cache-Control"] == "no-store"
    html = page.content.decode()
    assert "Acme Cloud" in html and "Leads (CSV)" in html
    assert "ada" not in html.lower()  # the page itself shows counts, not people
    leads = client.get(f"/sponsor-report/{token}/leads.csv")
    assert leads.status_code == 200 and "attachment" in leads["Content-Disposition"]
    assert "first_name,last_name,email" in leads.content.decode()
    assert AuditLog.objects.filter(action="sponsor.leads_exported", metadata__via="report_link").exists()
    assert client.get(f"/sponsor-report/{token}/metrics.csv").status_code == 200

    # Replacing the link kills the old one.
    resp = _manage(client, "post", f"/api/v1/manage/event-sponsors/{es.pk}/report-link", content, {"days": 7})
    new_token = resp.json()["url"].rsplit("/", 1)[1]
    assert client.get(f"/sponsor-report/{token}").status_code == 404
    assert client.get(f"/sponsor-report/{new_token}").status_code == 200
    assert _manage(client, "post", f"/api/v1/manage/event-sponsors/{es.pk}/report-link", content, {"days": 0}).status_code == 400

    # Expired and revoked links are 404.
    es.refresh_from_db()
    es.report_expires_at = timezone.now() - timedelta(seconds=1)
    es.save(update_fields=["report_expires_at"])
    assert client.get(f"/sponsor-report/{new_token}").status_code == 404
    assert _manage(client, "delete", f"/api/v1/manage/event-sponsors/{es.pk}/report-link", content).status_code == 204
    es.refresh_from_db()
    assert es.report_token_hash == ""


def test_report_link_without_lead_sharing_has_no_leads(client, event):
    es = sponsors.attach(event, {"sponsor": make_sponsor().pk})
    url, _ = sponsor_analytics.issue_report_link(es)
    token = url.rsplit("/", 1)[1]
    assert "Leads (CSV)" not in client.get(f"/sponsor-report/{token}").content.decode()
    assert client.get(f"/sponsor-report/{token}/leads.csv").status_code == 404


def test_unknown_report_token_is_404(client):
    assert client.get("/sponsor-report/not-a-real-token").status_code == 404


# --- studio -----------------------------------------------------------------------------


def test_studio_results_panel_and_exports_by_role(django_user_model, event, occurrence, client, proxy_key):
    es = _lead_sponsor(event)
    register_with_cookie(client, occurrence, proxy_key, consents=_consent(event))
    admin = client_for(user_with(django_user_model, "admin", "Administrator"))
    editor = client_for(user_with(django_user_model, "editor", "Editor"))
    analyst = client_for(user_with(django_user_model, "analyst", "Analyst"))

    page = admin.get(f"/studio/event-sponsors/{es.pk}/")
    assert page.status_code == 200 and "Leads CSV" in page.content.decode()
    assert "Leads CSV" not in editor.get(f"/studio/event-sponsors/{es.pk}/").content.decode()
    assert analyst.get(f"/studio/event-sponsors/{es.pk}/metrics.csv").status_code == 200
    assert editor.get(f"/studio/event-sponsors/{es.pk}/leads.csv").status_code == 403
    leads = admin.get(f"/studio/event-sponsors/{es.pk}/leads.csv")
    assert leads.status_code == 200 and "ada.lovelace" in leads.content.decode().lower()

    # Editors make the link; it's shown once, then only "active until".
    assert analyst.post(f"/studio/event-sponsors/{es.pk}/report-link/issue").status_code == 403
    resp = editor.post(f"/studio/event-sponsors/{es.pk}/report-link/issue")
    assert resp.status_code == 200
    assert "/sponsor-report/" in resp.content.decode()
    again = editor.get(f"/studio/event-sponsors/{es.pk}/").content.decode()
    assert "/sponsor-report/" not in again and "A link is active until" in again
    resp = editor.post(f"/studio/event-sponsors/{es.pk}/report-link/revoke")
    assert resp.status_code == 302
    es.refresh_from_db()
    assert es.report_token_hash == ""
