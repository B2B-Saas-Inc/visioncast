"""Sponsor contract and deliverables (webinars/sponsor_deliverables.py) and sponsors in a
self-hosted live room (webinars/sponsors.live_room_payload, webinars/hosting/room_status.push_sponsors)."""
import json
from datetime import timedelta

import pytest
from django.utils import timezone

from tests.conftest import make_api_key
from tests.test_sponsors import client_for, make_sponsor, make_tier, user_with
from webinars import sponsor_analytics, sponsor_deliverables, sponsors
from webinars.models import AuditLog, SponsorDeliverable

pytestmark = pytest.mark.django_db


def _manage(client, method, path, key, body=None):
    kwargs = {"headers": {"Authorization": f"Bearer {key}"}}
    if body is not None:
        kwargs.update(data=json.dumps(body), content_type="application/json")
    return getattr(client, method)(path, **kwargs)


# --- deliverables -----------------------------------------------------------------------


def test_delivered_stamps_and_clears_delivered_at(event):
    es = sponsors.attach(event, {"sponsor": make_sponsor().pk})
    item = sponsor_deliverables.save(es, {"title": "Spoken mention at the start", "kind": "mention"})
    assert item.status == "planned" and item.delivered_at is None
    item = sponsor_deliverables.save(es, {"status": "delivered"}, instance=item)
    assert item.delivered_at is not None
    item = sponsor_deliverables.save(es, {"status": "in_progress"}, instance=item)
    assert item.delivered_at is None
    assert AuditLog.objects.filter(action="sponsor_deliverable.saved").count() == 2


def test_deliverable_validation(event):
    es = sponsors.attach(event, {"sponsor": make_sponsor().pk})
    with pytest.raises(sponsors.SponsorErrors) as exc:
        sponsor_deliverables.save(es, {"title": "   "})
    assert "title" in exc.value.errors
    with pytest.raises(sponsors.SponsorErrors) as exc:
        sponsor_deliverables.save(es, {"title": "Post", "proof_url": "http://insecure.example.org/post"})
    assert "proof_url" in exc.value.errors
    with pytest.raises(sponsors.SponsorErrors) as exc:
        sponsor_deliverables.save(es, {"title": "Post", "status": "lost"})
    assert "status" in exc.value.errors


def test_summary_counts_overdue(event):
    es = sponsors.attach(event, {"sponsor": make_sponsor().pk})
    yesterday = timezone.localdate() - timedelta(days=1)
    sponsor_deliverables.save(es, {"title": "Late", "due_on": yesterday})
    sponsor_deliverables.save(es, {"title": "Done", "status": "delivered", "due_on": yesterday})
    sponsor_deliverables.save(es, {"title": "Dropped", "status": "waived"})
    assert sponsor_deliverables.summary(es) == {"total": 3, "delivered": 1, "waived": 1, "open": 1, "overdue": 1}


def test_contract_fields(event):
    es = sponsors.attach(event, {"sponsor": make_sponsor().pk})
    es = sponsors.update_event_sponsor(es, {"contract_status": "signed", "contract_url": "https://sign.example.org/c/1"})
    assert es.contract_signed_on == timezone.localdate()
    es = sponsors.update_event_sponsor(es, {"contract_status": "sent"})
    assert es.contract_signed_on is None
    with pytest.raises(sponsors.SponsorErrors):
        sponsors.update_event_sponsor(es, {"contract_url": "http://sign.example.org/c/1"})


def test_deliverables_api(client, event):
    es = sponsors.attach(event, {"sponsor": make_sponsor().pk})
    content = make_api_key(("content_write",), "content")
    read = make_api_key(("config_read",), "read")
    resp = _manage(client, "post", f"/api/v1/manage/event-sponsors/{es.pk}/deliverables", content,
                   {"title": "Dedicated email", "kind": "email", "dueOn": "2030-01-15"})
    assert resp.status_code == 201, resp.content
    item_id = resp.json()["id"]
    assert resp.json()["dueOn"] == "2030-01-15"
    assert _manage(client, "post", f"/api/v1/manage/event-sponsors/{es.pk}/deliverables", read, {"title": "x"}).status_code == 403
    listing = _manage(client, "get", f"/api/v1/manage/event-sponsors/{es.pk}/deliverables", read)
    assert listing.status_code == 200 and listing.json()["summary"]["total"] == 1
    resp = _manage(client, "patch", f"/api/v1/manage/sponsor-deliverables/{item_id}", content,
                   {"status": "delivered", "proofUrl": "https://mail.example.org/archive/1"})
    assert resp.status_code == 200 and resp.json()["deliveredAt"]
    assert _manage(client, "patch", f"/api/v1/manage/sponsor-deliverables/{item_id}", content, {"status": "nope"}).status_code == 400
    detail = _manage(client, "get", f"/api/v1/manage/event-sponsors/{es.pk}", content).json()
    assert detail["deliverables"]["delivered"] == 1 and detail["contractStatus"] == "none"
    resp = _manage(client, "patch", f"/api/v1/manage/event-sponsors/{es.pk}", content,
                   {"contractStatus": "signed", "contractSignedOn": "2026-11-30"})
    assert resp.status_code == 200 and resp.json()["contractSignedOn"] == "2026-11-30"
    assert _manage(client, "delete", f"/api/v1/manage/sponsor-deliverables/{item_id}", content).status_code == 204
    assert not SponsorDeliverable.objects.exists()


def test_report_page_shows_deliverables_without_notes(client, event):
    es = sponsors.attach(event, {"sponsor": make_sponsor().pk})
    sponsor_deliverables.save(es, {"title": "Logo on the closing slide", "status": "delivered",
                                   "notes": "internal: they asked twice", "proof_url": "https://rec.example.org/t=3600"})
    url, _ = sponsor_analytics.issue_report_link(es)
    html = client.get("/sponsor-report/" + url.rsplit("/", 1)[1]).content.decode()
    assert "Logo on the closing slide" in html and "https://rec.example.org/t=3600" in html
    assert "internal" not in html
    data = sponsor_analytics.report(es)
    assert data["deliverables"][0]["status"] == "delivered" and "notes" not in data["deliverables"][0]


def test_studio_deliverables_by_role(django_user_model, event):
    es = sponsors.attach(event, {"sponsor": make_sponsor().pk})
    editor = client_for(user_with(django_user_model, "editor", "Editor"))
    analyst = client_for(user_with(django_user_model, "analyst", "Analyst"))
    page = editor.get(f"/studio/event-sponsors/{es.pk}/").content.decode()
    assert "Contract and deliverables" in page and "Add a deliverable" in page
    assert "Add a deliverable" not in analyst.get(f"/studio/event-sponsors/{es.pk}/").content.decode()
    assert analyst.post(f"/studio/event-sponsors/{es.pk}/deliverables", {"title": "x"}).status_code == 403
    resp = editor.post(f"/studio/event-sponsors/{es.pk}/deliverables", {"title": "Speaking slot", "kind": "session"})
    assert resp.status_code == 302
    item = SponsorDeliverable.objects.get()
    assert editor.post(f"/studio/sponsor-deliverables/{item.pk}", {"status": "delivered"}).status_code == 302
    item.refresh_from_db()
    assert item.status == "delivered" and item.title == "Speaking slot"
    resp = editor.post(f"/studio/event-sponsors/{es.pk}/deliverables", {"title": ""})
    assert resp.status_code == 400
    editor.post(f"/studio/event-sponsors/{es.pk}/contract", {"contract_status": "signed", "contract_signed_on": "2026-12-01"})
    es.refresh_from_db()
    assert es.contract_status == "signed" and str(es.contract_signed_on) == "2026-12-01"
    assert editor.post(f"/studio/sponsor-deliverables/{item.pk}", {"action": "delete"}).status_code == 302
    assert not SponsorDeliverable.objects.exists()


# --- live room --------------------------------------------------------------------------


def test_live_room_payload_only_lobby_and_live_room_with_https(event, settings):
    settings.PUBLIC_BASE_URL = "https://webinars.example.com"
    tier = make_tier("gold", logo_size="large")
    sponsors.attach(event, {"sponsor": make_sponsor("acme", name="Acme", logo_image_url="https://cdn.example.org/a.png").pk,
                            "tier": tier.pk, "placements": ["lobby", "live_room", "emails"]})
    sponsors.attach(event, {"sponsor": make_sponsor("page", name="Page Only").pk, "placements": ["event_page"]})
    payload = sponsors.live_room_payload(event)
    assert [p["name"] for p in payload] == ["Acme"]
    item = payload[0]
    assert item["placements"] == ["lobby", "live_room"] and item["size"] == "large"
    assert item["logoUrl"] == "https://cdn.example.org/a.png"
    assert item["clickUrl"].startswith("https://webinars.example.com/s/")
    assert item["impressionUrl"].endswith("/view")


def test_sweep_sends_sponsors_to_the_live_room_only_when_they_change(settings):
    from tests.test_hosting_live_room_sync import HOST, Live, _session
    from webinars.hosting import room_status

    settings.WEBHOOK_HOST_ALLOWLIST = [HOST]
    settings.PUBLIC_BASE_URL = "https://webinars.example.com"
    room_status._deleted_next.clear()
    occ, session = _session(starts_in=timedelta(hours=2))
    live = Live()
    sent = []

    def transport(method, url, body, headers, *, allowed_hosts):
        if url.endswith("/sponsors"):
            sent.append((method, url, json.loads(body) if isinstance(body, (str, bytes)) else body))
            return 200, b'{"sponsors": 1}', None, False
        return live(method, url, body, headers, allowed_hosts=allowed_hosts)

    def sweep():
        from webinars.models import HostedSession

        HostedSession.objects.filter(pk=session.pk).update(room_phase_next_at=None)
        room_status.sweep(transport=transport)

    sweep()
    assert sent and sent[-1][2] == {"sponsors": []}
    sponsors.attach(occ.event, {"sponsor": make_sponsor().pk, "placements": ["lobby"]})
    sweep()
    assert len(sent) == 2 and sent[-1][0] == "PUT" and sent[-1][1].endswith(f"/rooms/{session.external_id}/sponsors")
    assert sent[-1][2]["sponsors"][0]["name"] == "Acme Cloud"
    sweep()
    assert len(sent) == 2, "unchanged sponsors aren't sent again"


def test_sponsor_push_uses_one_account_snapshot(settings, monkeypatch):
    from tests.test_hosting_live_room_sync import HOST, _session
    from webinars.hosting import room_status, service
    from webinars.models import HostedSession

    settings.WEBHOOK_HOST_ALLOWLIST = [HOST]
    occ, session = _session()
    read = service.session_for
    reads = []

    def once(occurrence):
        reads.append(occurrence.pk)
        assert len(reads) == 1
        return read(occurrence)

    monkeypatch.setattr(service, "session_for", once)

    def relink(method, url, body, headers, **kwargs):
        HostedSession.objects.filter(pk=session.pk).update(external_id="replacement")
        return 200, b'{}', None, False

    room_status.push_sponsors(session, transport=relink)
    session.refresh_from_db()
    assert reads == [occ.pk] and not session.sponsors_synced_hash


def test_a_live_server_without_sponsors_keeps_its_status_sync(settings):
    from tests.test_hosting_live_room_sync import HOST, Live, _session
    from webinars.hosting import room_status
    from webinars.models import HostedSession

    settings.WEBHOOK_HOST_ALLOWLIST = [HOST]
    room_status._deleted_next.clear()
    occ, session = _session(starts_in=timedelta(hours=2))
    sponsors.attach(occ.event, {"sponsor": make_sponsor().pk, "placements": ["lobby"]})
    live = Live()

    def transport(method, url, body, headers, *, allowed_hosts):
        if url.endswith("/sponsors"):
            return 404, b'{"error":"not_found"}', None, False
        return live(method, url, body, headers, allowed_hosts=allowed_hosts)

    room_status.sweep(transport=transport)
    session = HostedSession.objects.get(pk=session.pk)
    assert session.room_phase == "not_live" and session.room_phase_attempts == 0
    assert session.sponsors_synced_hash == ""
