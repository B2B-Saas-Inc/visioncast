"""Event sponsors (webinars/sponsors.py): library, tiers, sponsors on events, the public
projection, tracked links, the waiting room, attendee emails, the management API and roles."""
import io
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client

from tests.conftest import make_api_key, make_event, make_occurrence
from webinars import native_integrations as ni
from webinars import outbox, sponsors
from webinars.models import AuditLog, EventSponsor, Sponsor, SponsorClick, SponsorTier
from webinars.native_providers import _transactional_email as tx

pytestmark = pytest.mark.django_db

PASSWORD = "studio-pass-Quiet-Harbor-7"


def png_bytes(size=(120, 40), color=(200, 30, 30, 255)):
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGBA", size, color).save(out, "PNG")
    return out.getvalue()


def make_sponsor(slug="acme", **kw):
    data = {"name": kw.pop("name", "Acme Cloud"), "slug": slug, "website_url": "https://acme.example.org/",
            **kw}
    sponsor, _ = sponsors.save_sponsor(data)
    return sponsor


def make_tier(slug="gold", **kw):
    data = {"name": kw.pop("name", slug.title()), "slug": slug, "rank": kw.pop("rank", 10), "logo_size": "medium",
            "placements": kw.pop("placements", []), **kw}
    return sponsors.save_tier(data)


def user_with(django_user_model, username, role=None, superuser=False):
    if superuser:
        return django_user_model.objects.create_superuser(username, f"{username}@example.com", PASSWORD)
    user = django_user_model.objects.create_user(username, f"{username}@example.com", PASSWORD)
    user.groups.add(Group.objects.get(name=role))
    return user


def client_for(user):
    c = Client()
    c.force_login(user)
    return c


# --- services ---------------------------------------------------------------------------


def test_sponsor_urls_must_be_public_https():
    with pytest.raises(sponsors.SponsorErrors) as exc:
        sponsors.save_sponsor({"name": "X", "slug": "x", "website_url": "http://x.example.org/"})
    assert "website_url" in exc.value.errors
    with pytest.raises(sponsors.SponsorErrors) as exc:
        sponsors.save_sponsor({"name": "X", "slug": "x", "logo_image_url": "http://cdn.example.org/logo.png"})
    assert "logo_image_url" in exc.value.errors


def test_tier_rejects_unknown_placement_and_price_without_currency():
    with pytest.raises(sponsors.SponsorErrors) as exc:
        make_tier(placements=["billboard"])
    assert "placements" in exc.value.errors
    with pytest.raises(sponsors.SponsorErrors) as exc:
        make_tier(default_price_minor=50000, currency="")
    assert "currency" in exc.value.errors


def test_attach_uses_tier_price_and_placements(event):
    tier = make_tier(placements=["lobby", "event_page"], default_price_minor=250000, currency="usd")
    es = sponsors.attach(event, {"sponsor": make_sponsor().pk, "tier": tier.pk})
    assert (es.price_minor, es.currency) == (250000, "usd")
    assert es.effective_placements == ["event_page", "lobby"]
    assert len(es.click_token) >= 12
    assert AuditLog.objects.filter(action="event_sponsor.added").exists()


def test_attach_twice_and_tier_cap(event):
    tier = make_tier(slug="title", max_per_event=1)
    a, b = make_sponsor("a", name="A"), make_sponsor("b", name="B")
    sponsors.attach(event, {"sponsor": a.pk, "tier": tier.pk})
    with pytest.raises(sponsors.SponsorErrors) as exc:
        sponsors.attach(event, {"sponsor": a.pk})
    assert "sponsor" in exc.value.errors
    with pytest.raises(sponsors.SponsorErrors) as exc:
        sponsors.attach(event, {"sponsor": b.pk, "tier": tier.pk})
    assert "tier" in exc.value.errors
    es_b = sponsors.attach(event, {"sponsor": b.pk})
    with pytest.raises(sponsors.SponsorErrors):
        sponsors.update_event_sponsor(es_b, {"tier": tier.pk})


def test_sponsor_cannot_change_on_update(event):
    es = sponsors.attach(event, {"sponsor": make_sponsor().pk})
    other = make_sponsor("other", name="Other")
    with pytest.raises(sponsors.SponsorErrors):
        sponsors.update_event_sponsor(es, {"sponsor": other.pk})


def test_delete_protection(event):
    sponsor, tier = make_sponsor(), make_tier()
    sponsors.attach(event, {"sponsor": sponsor.pk, "tier": tier.pk})
    assert sponsors.sponsor_delete_problem(sponsor)
    assert sponsors.tier_delete_problem(tier)


# --- public projection ------------------------------------------------------------------


def test_public_event_lists_sponsors_in_tier_order_without_private_fields(client, form):
    event = make_event(form, slug="sponsored")
    gold, silver = make_tier("gold", rank=1, placements=["event_page"]), make_tier("silver", rank=5)
    s1 = make_sponsor("zeta", name="Zeta", contact_email="billing@zeta.example.org", notes="secret deal")
    s2 = make_sponsor("alpha", name="Alpha")
    sponsors.attach(event, {"sponsor": s1.pk, "tier": silver.pk, "price_minor": 9900, "currency": "usd",
                            "lead_sharing": True})
    sponsors.attach(event, {"sponsor": s2.pk, "tier": gold.pk, "cta_label": "Book a demo"})
    resp = client.get("/api/v1/events/sponsored")
    assert resp.status_code == 200
    rows = resp.json()["sponsors"]
    assert [r["slug"] for r in rows] == ["alpha", "zeta"]
    assert rows[0]["tier"] == {"name": "Gold", "slug": "gold", "rank": 1, "logoSize": "medium"}
    assert rows[0]["placements"] == ["event_page"]
    assert rows[0]["ctaLabel"] == "Book a demo"
    assert rows[1]["placements"] == ["event_page", "lobby", "live_room", "emails"]
    assert rows[0]["clickUrl"].startswith("https://webinars.example.com/s/")
    assert rows[0]["logo"] is None
    text = resp.content.decode()
    for private in ("billing@zeta.example.org", "secret deal", "9900", "leadSharing"):
        assert private not in text
    listing = client.get("/api/v1/events").json()["results"]
    assert listing[0]["sponsors"][0]["slug"] == "alpha"


def test_uploaded_logo_is_served_and_described(event):
    from webinars import covers

    upload = SimpleUploadedFile("logo.png", png_bytes(), content_type="image/png")
    image = covers.create_cover(upload)
    sponsor, changed = sponsors.save_sponsor({"name": "Acme", "slug": "acme", "logo_alt": "Acme"}, logo=image)
    assert "logo_image" in changed
    sponsors.attach(event, {"sponsor": sponsor.pk})
    logo = sponsors.public_sponsors(event)[0]["logo"]
    assert logo == {"url": image.public_url, "width": 120, "height": 40, "alt": "Acme"}
    with pytest.raises(sponsors.SponsorErrors):
        sponsors.save_sponsor({"name": "Acme", "slug": "acme", "logo_image_url": "https://cdn.example.org/l.png"},
                              instance=sponsor)


# --- tracked links ----------------------------------------------------------------------


def test_click_redirect_counts_and_adds_utm(client, event):
    es = sponsors.attach(event, {"sponsor": make_sponsor().pk, "link_url": "https://acme.example.org/demo?utm_source=ours"})
    resp = client.get(f"/s/{es.click_token}?p=lobby")
    assert resp.status_code == 302
    target = urlsplit(resp["Location"])
    assert target.netloc == "acme.example.org" and target.path == "/demo"
    query = parse_qs(target.query)
    assert query["utm_source"] == ["ours"]  # the planner's own parameter wins
    assert query["utm_medium"] == ["sponsorship"]
    assert query["utm_campaign"] == [event.slug]
    assert query["utm_content"] == ["lobby"]
    click = SponsorClick.objects.get()
    assert click.placement == "lobby" and click.event_sponsor_id == es.pk


def test_click_counting_is_rate_limited_but_still_redirects(client, event):
    es = sponsors.attach(event, {"sponsor": make_sponsor().pk})
    for _ in range(6):
        assert client.get(f"/s/{es.click_token}?p=bogus").status_code == 302
    assert SponsorClick.objects.count() == 3
    assert set(SponsorClick.objects.values_list("placement", flat=True)) == {""}


def test_click_redirect_hides_drafts_and_unknown_tokens(client, form):
    draft = make_event(form, visibility="draft")
    es = sponsors.attach(draft, {"sponsor": make_sponsor().pk})
    assert client.get(f"/s/{es.click_token}").status_code == 404
    assert client.get("/s/not-a-real-token").status_code == 404
    assert client.post(f"/s/{es.click_token}").status_code == 405
    assert not SponsorClick.objects.exists()


# --- waiting room -----------------------------------------------------------------------


def test_waiting_room_shows_lobby_sponsors_only(client, event):
    from webinars import waiting_room

    occ = make_occurrence(event)
    waiting_room.configure(occ, enabled=True)
    occ.refresh_from_db()
    lobby = make_sponsor("lobby-co", name="Lobby Co")
    page_only = make_sponsor("page-co", name="Page Only Co")
    sponsors.attach(event, {"sponsor": lobby.pk, "placements": ["lobby"]})
    sponsors.attach(event, {"sponsor": page_only.pk, "placements": ["event_page"]})
    html = client.get(f"/w/{occ.waiting_room_code}/").content.decode()
    assert "Brought to you by" in html and "Lobby Co" in html
    assert "Page Only Co" not in html
    assert "/s/" in html and 'rel="noopener sponsored"' in html


# --- emails and webhooks ----------------------------------------------------------------


def test_payload_carries_public_sponsors(event):
    from tests.conftest import make_destination

    occ = make_occurrence(event)
    sponsors.attach(event, {"sponsor": make_sponsor(contact_email="ap@acme.example.org").pk, "placements": ["emails"]})
    dest = make_destination()
    payload = outbox.build_full_payload("reminder.due", registration=None, occurrence=occ, destination=dest,
                                        delivery_id="d1")
    assert payload["event"]["sponsors"][0]["name"] == "Acme Cloud"
    assert "ap@acme.example.org" not in str(payload)


def _render(b, event_type="registration.created", cfg=None):
    facts = ni._facts(b, event_type, None)
    return tx.render({**_cfg(), **(cfg or {})}, facts, event_type, b)


def _cfg():
    from tests.test_transactional_email import CFG

    return CFG


def test_email_lists_sponsors_placed_in_emails(settings):
    from tests.test_transactional_email import mail_body

    settings.PUBLIC_BASE_URL = "https://webinars.example.com"
    b = mail_body()
    b["event"]["sponsors"] = [
        {"name": "Acme Cloud", "clickUrl": "https://webinars.example.com/s/tok123456789", "placements": ["emails"]},
        {"name": "Page Only", "clickUrl": "https://webinars.example.com/s/tok999999999", "placements": ["event_page"]},
    ]
    message = _render(b)
    assert "Brought to you by:\nAcme Cloud: https://webinars.example.com/s/tok123456789?p=emails" in message["text"]
    assert "Page Only" not in message["text"]
    assert not message["text"].endswith("\n")


def test_email_without_sponsors_has_no_gap():
    from tests.test_transactional_email import mail_body

    message = _render(mail_body())
    assert "Brought to you by" not in message["text"]
    assert "\n\n\n" not in message["text"] and message["text"] == message["text"].strip()


def test_sponsors_placeholder_is_body_only():
    assert tx.template_problem("Thanks {sponsors}", "registration_created", subject=True) == "placeholder"
    assert tx.template_problem("Hi\n\n{sponsors}", "registration_created", subject=False) is None


# --- management API ---------------------------------------------------------------------


def _api(client, method, path, key, body=None):
    kwargs = {"HTTP_AUTHORIZATION": f"Bearer {key}"}
    if body is not None:
        import json

        kwargs.update(data=json.dumps(body), content_type="application/json")
    return getattr(client, method)(path, **kwargs)


def test_management_api_round_trip(client, event):
    raw = make_api_key(scopes=("content_write",), name="content")
    resp = _api(client, "post", "/api/v1/manage/sponsor-tiers", raw,
                {"name": "Gold", "slug": "gold", "rank": 1, "placements": ["lobby"], "maxPerEvent": 2,
                 "defaultPriceMinor": 500000, "currency": "usd"})
    assert resp.status_code == 201, resp.content
    resp = _api(client, "post", "/api/v1/manage/sponsors", raw,
                {"name": "Acme", "slug": "acme", "websiteUrl": "https://acme.example.org/", "contactEmail": "ap@acme.example.org"})
    assert resp.status_code == 201, resp.content
    resp = _api(client, "post", f"/api/v1/manage/events/{event.pk}/sponsors", raw, {"sponsor": "acme", "tier": "gold"})
    assert resp.status_code == 201, resp.content
    es = resp.json()
    assert es["priceMinor"] == 500000 and es["effectivePlacements"] == ["lobby"]
    resp = _api(client, "patch", f"/api/v1/manage/event-sponsors/{es['id']}", raw, {"leadSharing": True, "tier": None})
    assert resp.status_code == 200 and resp.json()["leadSharing"] is True and resp.json()["tier"] is None
    resp = _api(client, "post", f"/api/v1/manage/events/{event.pk}/sponsors", raw, {"sponsor": "acme"})
    assert resp.status_code == 400 and "sponsor" in resp.json()["error"]["fields"]
    assert _api(client, "delete", "/api/v1/manage/sponsors/acme", raw).status_code == 409
    assert _api(client, "delete", f"/api/v1/manage/event-sponsors/{es['id']}", raw).status_code == 204
    assert _api(client, "delete", "/api/v1/manage/sponsors/acme", raw).status_code == 204
    assert _api(client, "get", "/api/v1/manage/sponsors/acme", raw).status_code == 404


def test_management_api_validation_and_scopes(client, event):
    raw = make_api_key(scopes=("content_write",), name="content")
    resp = _api(client, "post", "/api/v1/manage/sponsors", raw, {"name": "X", "slug": "x", "websiteUrl": "http://x.example.org"})
    assert resp.status_code == 400 and "websiteUrl" in resp.json()["error"]["fields"]
    resp = _api(client, "post", "/api/v1/manage/sponsors", raw, {"name": "X", "slug": "x", "bogus": 1})
    assert resp.status_code == 400
    make_sponsor(contact_email="ap@acme.example.org", notes="private")
    read = make_api_key(scopes=("config_read",), name="reader")
    resp = _api(client, "get", "/api/v1/manage/sponsors", read)
    assert resp.status_code == 200
    row = resp.json()["results"][0]
    assert row["contactEmail"] is None and row["notes"] is None and row["name"] == "Acme Cloud"
    assert _api(client, "post", "/api/v1/manage/sponsors", read, {"name": "Y", "slug": "y"}).status_code == 403
    proxy = make_api_key(scopes=("proxy",), name="proxy2")
    assert _api(client, "get", "/api/v1/manage/sponsors", proxy).status_code == 403


def test_openapi_documents_sponsor_routes(client):
    spec = client.get("/api/v1/openapi.json").json()
    for path in ("/api/v1/manage/sponsors", "/api/v1/manage/sponsors/{slug}", "/api/v1/manage/sponsor-tiers",
                 "/api/v1/manage/sponsor-tiers/{slug}", "/api/v1/manage/events/{id}/sponsors",
                 "/api/v1/manage/event-sponsors/{id}", "/s/{token}"):
        assert path in spec["paths"], path
    assert "sponsors" in spec["components"]["schemas"]["PublicEvent"]["properties"]


# --- studio -----------------------------------------------------------------------------


def test_editor_builds_library_and_adds_sponsor_to_event(django_user_model, event):
    editor = client_for(user_with(django_user_model, "ed", "Editor"))
    upload = SimpleUploadedFile("logo.png", png_bytes(), content_type="image/png")
    resp = editor.post("/studio/sponsors/", {"kind": "sponsor", "name": "Acme", "slug": "acme",
                                             "website_url": "https://acme.example.org/", "logo_upload": upload})
    assert resp.status_code == 302, resp.content.decode()[:2000]
    sponsor = Sponsor.objects.get(slug="acme")
    assert sponsor.logo_image is not None
    # Editors can't create tiers (prices and inventory).
    assert editor.post("/studio/sponsors/", {"kind": "tier", "name": "Gold", "slug": "gold"}).status_code == 403
    tier = make_tier()
    resp = editor.post(f"/studio/events/{event.pk}/sponsors/add", {
        "sponsor": str(sponsor.pk), "tier": str(tier.pk), "placements": ["lobby", "emails"], "price": "1500.00",
        "currency": "usd",
    })
    assert resp.status_code == 302
    es = EventSponsor.objects.get()
    assert es.placements == ["lobby", "emails"] and es.price_minor == 150000
    page = editor.get(f"/studio/events/{event.pk}/").content.decode()
    assert "Acme" in page and "Sponsors" in page
    assert editor.get(f"/studio/event-sponsors/{es.pk}/").status_code == 200
    resp = editor.post(f"/studio/event-sponsors/{es.pk}/", {"tier": "", "position": "2", "link_url": "",
                                                           "cta_label": "Visit", "price": "", "currency": ""})
    assert resp.status_code == 302
    es.refresh_from_db()
    assert es.tier_id is None and es.position == 2 and es.price_minor is None and es.placements == []
    # Editors may not delete saved sponsors; they may remove one from an event.
    assert editor.post("/studio/sponsors/acme/delete/").status_code == 403
    assert editor.post(f"/studio/event-sponsors/{es.pk}/delete").status_code == 302
    assert not EventSponsor.objects.exists()


def test_administrator_manages_tiers(django_user_model):
    admin = client_for(user_with(django_user_model, "adm", "Administrator"))
    resp = admin.post("/studio/sponsors/", {"kind": "tier", "name": "Gold", "slug": "gold", "rank": "1",
                                            "logo_size": "large", "placements": ["event_page"], "max_per_event": "2",
                                            "default_price": "5000", "currency": "eur"})
    assert resp.status_code == 302
    tier = SponsorTier.objects.get()
    assert (tier.default_price_minor, tier.currency, tier.max_per_event) == (500000, "eur", 2)
    assert admin.get("/studio/sponsors/tiers/gold/").status_code == 200
    assert admin.post("/studio/sponsors/tiers/gold/delete/").status_code == 302
    assert not SponsorTier.objects.exists()


def test_analyst_reads_but_cannot_write(django_user_model, event):
    analyst = client_for(user_with(django_user_model, "an", "Analyst"))
    sponsor = make_sponsor()
    es = sponsors.attach(event, {"sponsor": sponsor.pk})
    assert analyst.get("/studio/sponsors/").status_code == 200
    assert analyst.get("/studio/sponsors/acme/").status_code == 200
    assert analyst.get(f"/studio/event-sponsors/{es.pk}/").status_code == 200
    assert analyst.post("/studio/sponsors/", {"kind": "sponsor", "name": "B", "slug": "b"}).status_code == 403
    assert analyst.post("/studio/sponsors/acme/", {"name": "Changed", "slug": "acme"}).status_code == 403
    assert analyst.post(f"/studio/events/{event.pk}/sponsors/add", {"sponsor": str(sponsor.pk)}).status_code == 403
