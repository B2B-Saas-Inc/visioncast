"""The designed registration confirmation (webinars/email_layout.py via _transactional_email.render)
and the per-event share button (``Event.share_url`` / ``share_label`` / ``share_message``).

Pure rendering from payload dicts, plus the model/API path for the share settings. No network.
"""
import datetime
import re
import socket
from pathlib import Path

import pytest
from django.core.exceptions import ValidationError

from tests.conftest import make_event, make_occurrence
from tests.test_transactional_email import BASE_URL, mail_body, render
from webinars import email_layout
from webinars.native_providers import _transactional_email as tx

pytestmark = pytest.mark.django_db

EVENT_URL = f"{BASE_URL}/api/v1/events/sample-webinar"
ROOM = f"{BASE_URL}/w/ROOMCODE/"
CLICK = f"{BASE_URL}/s/qhanK_elveEgKET6"
LOGO = {"url": f"{BASE_URL}/media/covers/logo.png", "width": 400, "height": 100, "alt": "Dub"}
SVG_LOGO = {"url": f"{BASE_URL}/media/covers/logo.svg", "width": 120, "height": 30, "alt": "Dub"}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(autouse=True)
def public_urls(settings):
    settings.PUBLIC_BASE_URL = BASE_URL
    settings.PUBLIC_EVENT_URL_TEMPLATE = ""


def sponsor(**kw):
    return {"name": "Dub.co", "slug": "dub", "tagline": "Links that convert.", "logo": dict(LOGO), "logoDark": None,
            "clickUrl": CLICK, "impressionUrl": None, "ctaLabel": None, "placements": ["emails"], **kw}


def future_body(**event):
    """A scheduled session two weeks out, with the managed room on, the cover, a share page and a sponsor."""
    b = mail_body()
    start = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0) + datetime.timedelta(days=14)
    b["event"]["occurrence"].update({
        "startsAt": start.isoformat().replace("+00:00", "Z"),
        "endsAt": (start + datetime.timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "timezone": "America/New_York", "status": "scheduled", "managedRoomUrl": ROOM,
    })
    b["event"].update({
        "title": "Unlocking Scalable Growth with Partnerships",
        "summary": "How partner programs compound.",
        "heroImageUrl": f"{BASE_URL}/media/covers/hero.jpg",
        "cardImageUrl": f"{BASE_URL}/media/covers/card.jpg",
        "share": {"url": "https://www.example.com/events/sample/share/", "label": "Get your giveaway link",
                  "message": "Share your link for extra entries in the giveaway."},
        "sponsors": [sponsor()],
    })
    b["event"].update(event)
    return b


def anchors(html):
    """``[(href, inner_html)]`` for every link in the HTML."""
    return re.findall(r'<a href="([^"]*)"[^>]*>(.*?)</a>', html, flags=re.S)


def unescape(value):
    import html

    return html.unescape(value)


# --- layout -----------------------------------------------------------------------


def test_designed_confirmation_has_every_section_in_order():
    m = render(b=future_body())
    html = m["html"]
    html = html[html.index('class="vc-email"'):]  # past the preview text, which repeats the title
    order = ["Presented by", "hero.jpg", "<h1", "you&#8217;re registered",
             ">When<", "Join the session", "Add to your calendar", "Google Calendar", "Outlook", "Apple / iCal (.ics)",
             "Share your link for extra entries", "Get your giveaway link", "Event details", "Thanks to our sponsor", "Visit Dub.co"]
    positions = [html.index(marker) for marker in order]
    assert positions == sorted(positions)
    assert "card.jpg" not in html  # the cover wins over the card image


def test_every_link_is_a_labelled_https_button_never_a_raw_url():
    html = render(b=future_body())["html"]
    links = anchors(html)
    assert len(links) >= 8
    for href, inner in links:
        assert href.startswith("https://"), href
        text = re.sub(r"<[^>]+>", "", inner).strip()
        assert "https://" not in inner.replace(href, "") or "<img" in inner
        assert "http" not in text, text  # visible text is a label (or the logo/image alt), not a URL
    assert "<svg" not in html.lower() and "<script" not in html.lower() and "@font-face" not in html


def test_icons_are_hosted_pngs_from_the_backend_origin():
    html = render(b=future_body())["html"]
    icons = re.findall(r'<img src="([^"]+/email/icons/[^"]+)"', html)
    assert {Path(i).name for i in icons} >= {"join-white.png", "calendar-coral.png", "download-coral.png",
                                            "share-white.png", "details-coral.png", "sponsor-coral.png"}
    assert all(i.startswith(BASE_URL + "/static/email/icons/") for i in icons)
    static = Path(email_layout.__file__).parent / "static" / "email" / "icons"
    for name in email_layout.ICONS:
        for tone in ("white", "coral"):
            assert (static / f"{name}-{tone}.png").is_file()


def test_icons_dropped_without_an_https_origin(settings):
    settings.PUBLIC_BASE_URL = "http://localhost:8000"
    assert email_layout.icon_url("join", "white") == ""
    assert email_layout.icon_url("nope", "white") == "" and email_layout.icon_url("join", "red") == ""


def test_join_button_uses_the_managed_room_never_the_provider_link():
    b = future_body()
    b["event"]["occurrence"]["joinUrl"] = "https://zoom.example/j/PRIVATE"
    m = render(b=b)
    assert (ROOM, ) == tuple(h for h, inner in anchors(m["html"]) if "Join the session" in inner)
    assert "PRIVATE" not in m["html"] and "PRIVATE" not in m["text"]
    google = next(h for h, inner in anchors(m["html"]) if "Google Calendar" in inner)
    assert "location=" + "https%3A%2F%2Fwebinars.example.com%2Fw%2FROOMCODE%2F" in unescape(google)


def test_web_calendar_buttons_only_while_the_session_can_be_added():
    m = render(b=mail_body())  # 2026-11-03: already over
    assert "Google Calendar" not in m["html"] and "Google Calendar" not in m["text"]
    assert "Apple / iCal (.ics)" in m["html"] and "/calendar.ics" in m["text"]
    b = future_body()
    b["event"]["occurrence"]["status"] = "cancelled"
    assert "Google Calendar" not in render(b=b)["html"]
    links = dict((re.sub(r"<[^>]+>", "", inner), h) for h, inner in anchors(render(b=future_body())["html"]))
    assert links["Google Calendar"].startswith("https://calendar.google.com/calendar/render?")
    assert links["Outlook"].startswith("https://outlook.live.com/calendar/0/deeplink/compose?")
    assert links["Apple / iCal (.ics)"].endswith("/calendar.ics")


# --- sponsors ---------------------------------------------------------------------


def test_presented_by_logo_links_through_the_tracked_email_link():
    m = render(b=future_body())
    html = m["html"]
    tracked = f"{CLICK}?p=emails"
    top = html[html.index("Presented by"):html.index("hero.jpg")]
    assert f'href="{tracked}"' in top and f'src="{LOGO["url"]}"' in top
    assert 'width="112" height="28"' in top  # 400x100 scaled to the 28px row
    assert f'href="{tracked}"' in html[html.index("Thanks to our sponsor"):]
    assert m["text"].startswith("Presented by Dub.co\n\nHi Sample,")
    assert m["text"].endswith(f"Brought to you by:\nDub.co: {tracked}")


def test_svg_logo_falls_back_to_the_sponsor_name():
    m = render(b=future_body(sponsors=[sponsor(logo=dict(SVG_LOGO))]))
    top = m["html"][m["html"].index("Presented by"):m["html"].index("media/covers/hero.jpg")]
    assert ".svg" not in m["html"] and "covers/logo" not in m["html"] and ">Dub.co</span>" in top


def test_dark_logo_rendered_hidden_for_dark_mode_clients():
    dark = {**LOGO, "url": f"{BASE_URL}/media/covers/logo-dark.png"}
    html = render(b=future_body(sponsors=[sponsor(logoDark=dark)]))["html"]
    assert 'class="vc-logo-dark"' in html and "logo-dark.png" in html and "display:none" in html
    assert ".vc-doc .vc-logo-dark{display:block !important" in html and 'class="vc-doc"' in html
    # Dark text only where the document owns the background, never inside a provider's light template.
    assert re.search(r"[{}]\.vc-(ink|muted|panel|logo)", html) is None


def test_sponsors_outside_the_emails_placement_and_without_links():
    m = render(b=future_body(sponsors=[sponsor(placements=["event_page"])]))
    assert "Presented by" not in m["html"] and "Presented by" not in m["text"] and "Thanks to our sponsor" not in m["html"]
    m = render(b=future_body(sponsors=[sponsor(clickUrl="http://insecure.example/x", ctaLabel="Try it")]))
    assert "Presented by" in m["html"] and "Thanks to our sponsor" not in m["html"]  # no link, no button
    assert "insecure" not in m["html"]
    m = render(b=future_body(sponsors=[sponsor(ctaLabel="Start free")]))
    assert ">Start free</a>" in m["html"]


def test_no_sponsors_no_presented_by_and_no_gap_in_the_text():
    m = render(b=future_body(sponsors=[]))
    assert "Presented by" not in m["html"] and m["text"].startswith("Hi Sample,") and "\n\n\n" not in m["text"]


# --- share ------------------------------------------------------------------------


def test_share_block_only_when_the_event_sets_a_share_url():
    m = render(b=future_body(share=None))
    assert "Get your" not in m["html"] and "share" not in m["text"].lower() and "\n\n\n" not in m["text"]
    m = render(b=future_body(share={"url": "javascript:alert(1)", "label": "x", "message": "y"}))
    assert "javascript" not in m["html"] and "x: " not in m["text"]


def test_share_block_text_and_html_in_step_and_default_label():
    m = render(b=future_body(share={"url": "https://www.example.com/share/", "label": "", "message": ""}))
    assert ">Get your share link</a>" in m["html"] and 'href="https://www.example.com/share/"' in m["html"]
    assert "Get your share link: https://www.example.com/share/" in m["text"]
    m = render(b=future_body())
    assert "Share your link for extra entries in the giveaway.\nGet your giveaway link: https://www.example.com/events/sample/share/" in m["text"]


def test_text_carries_every_link_the_html_does():
    m = render(b=future_body())
    hrefs = {unescape(h) for h, _ in anchors(m["html"])}
    missing = {h for h in hrefs if h not in m["text"]}
    assert not missing, missing


# --- escaping and fallbacks --------------------------------------------------------


def test_every_cms_field_is_escaped():
    evil = '<script>alert("x")</script>&"'
    b = future_body(title=f"Growth {evil}",
                    share={"url": "https://www.example.com/s/?a=1&b=2", "label": f"Go {evil}", "message": f"Win {evil}"},
                    sponsors=[sponsor(name=f"Dub {evil}", tagline=f"Tag {evil}", ctaLabel=f"Visit {evil}")])
    b["profile"]["firstName"] = f"Ann {evil}"
    html = render(b=b)["html"]
    assert "<script" not in html and "alert(&quot;x&quot;)" in html
    assert 'href="https://www.example.com/s/?a=1&amp;b=2"' in html
    for attribute in re.findall(r'(?:alt|href|src)="([^"]*)"', html):
        assert "<" not in attribute and '"' not in attribute


def test_image_falls_back_to_the_card_and_skips_svg_or_http():
    html = render(b=future_body(heroImageUrl=f"{BASE_URL}/media/covers/hero.svg"))["html"]
    assert "card.jpg" in html and "hero.svg" not in html
    html = render(b=future_body(heroImageUrl="http://insecure.example/a.jpg", cardImageUrl=None))["html"]
    assert "insecure" not in html and 'width="552"' not in html


def test_operator_body_override_keeps_the_plain_layout():
    m = render(b=future_body(), cfg={"body_registration_created": "Hello {first_name}. Join: {join_link}"})
    assert m["fragment"] is None and "<p>Hello Sample. Join: <a href=" in m["html"] and "vc-email" not in m["html"]


def test_new_placeholders_are_allowed_in_bodies_only_where_multiline():
    assert tx.template_problem("{presented_by}", "reminder_due", subject=True) is None
    assert tx.template_problem("{share}", "reminder_due", subject=True) == "placeholder"
    assert tx.template_problem("{calendar_options}", "registration_created", subject=True) == "placeholder"
    assert tx.template_problem("{share}\n{calendar_options}", "reminder_due", subject=False) is None


def test_full_document_and_fragment_share_the_same_block():
    m = render(b=future_body())
    assert m["html"].startswith("<!DOCTYPE html>") and m["fragment"] in m["html"]
    assert '<meta name="color-scheme" content="light dark">' in m["html"]
    assert "<html" not in m["fragment"] and "<body" not in m["fragment"]
    assert len(m["html"].encode()) < 40_000


# --- the per-event share settings ---------------------------------------------------


def test_share_url_must_be_https_on_the_redirect_allowlist(form):
    event = make_event(form, share_url="https://www.example.com/events/x/share/")
    event.full_clean()
    event.share_url = "https://evil.example.net/share/"
    with pytest.raises(ValidationError) as exc:
        event.full_clean()
    assert "share_url" in exc.value.message_dict


def test_event_share_projection_and_payload(form):
    from webinars.outbox import _event_group

    event = make_event(form)
    occ = make_occurrence(event)
    assert event.share is None and _event_group(occ, False)["share"] is None
    event.share_url, event.share_message = "https://www.example.com/events/x/share/", "Win a watch."
    event.save()
    occ.refresh_from_db()
    assert _event_group(occ, False)["share"] == {
        "url": "https://www.example.com/events/x/share/", "label": "Get your share link", "message": "Win a watch."}


def test_share_settings_through_the_studio_form(form):
    from webinars.admin import EventForm
    from webinars.services import FormErrors, event_form_data, save_event

    event = make_event(form)
    data = {**event_form_data(event), "share_url": "https://www.example.com/s/", "share_label": "Get my link",
            "share_message": "Extra entries for every friend."}
    event, changed = save_event(data, instance=event)
    assert {"share_url", "share_label", "share_message"} <= set(changed)
    assert event.share == {"url": "https://www.example.com/s/", "label": "Get my link", "message": "Extra entries for every friend."}
    for field, value in (("share_message", "Two\nlines"), ("share_label", "<b>"), ("share_url", "http://www.example.com/s/")):
        with pytest.raises(FormErrors):
            save_event({**event_form_data(event), field: value}, instance=event)
    assert {"share_url", "share_label", "share_message"} <= set(EventForm().fields)
