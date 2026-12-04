"""RSS feeds of public events (webinars/feeds.py)."""
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

import pytest
from django.core.cache import cache
from django.utils import timezone

from tests.conftest import JOIN_URL, WAITING_URL, make_event, make_occurrence
from webinars.models import Host, Occurrence, Topic

pytestmark = pytest.mark.django_db

NS = {"ev": "http://purl.org/rss/1.0/modules/event/", "media": "http://search.yahoo.com/mrss/",
      "atom": "http://www.w3.org/2005/Atom", "dc": "http://purl.org/dc/elements/1.1/"}


@pytest.fixture(autouse=True)
def fresh(settings):
    settings.PUBLIC_EVENT_URL_TEMPLATE = "https://www.example.com/webinars/{slug}"
    settings.PUBLIC_BASE_URL = "https://events.example.com"
    cache.clear()


@pytest.fixture
def sessions(form):
    now = timezone.now()
    ai = Topic.objects.create(name="AI", slug="ai")
    alice = Host.objects.create(name="Alice Lee", slug="alice")
    soon = make_event(form, slug="soon", public_title="Pricing & packaging <live>", summary="How to price.",
                      card_image_url="https://cdn.example.com/card.jpg")
    soon.topics.add(ai)
    soon.hosts.add(alice)
    make_occurrence(soon, starts_at=now + timedelta(days=2), tz="America/New_York")
    make_occurrence(soon, starts_at=now + timedelta(days=9), tz="America/New_York")
    on_now = make_event(form, slug="on-now", public_title="On the air")
    make_occurrence(on_now, starts_at=now - timedelta(minutes=10))
    done = make_event(form, slug="done", public_title="Last month's keynote")
    make_occurrence(done, starts_at=now - timedelta(days=30), status=Occurrence.Status.COMPLETED,
                    recording_url="https://media.example.com/rec/1", recording_published_at=now - timedelta(days=29))
    old = make_event(form, slug="old", public_title="An older one")
    make_occurrence(old, starts_at=now - timedelta(days=60))
    cancelled = make_event(form, slug="cancelled", public_title="Called off")
    make_occurrence(cancelled, starts_at=now + timedelta(days=3), status=Occurrence.Status.CANCELLED)
    hidden = make_event(form, slug="hidden", public_title="Unlisted one", visibility="unlisted")
    make_occurrence(hidden)
    draft = make_event(form, slug="draft", public_title="Draft one", visibility="draft")
    make_occurrence(draft)
    return locals()


def _feed(client, path):
    response = client.get(path)
    assert response.status_code == 200, response.content
    assert response["Content-Type"] == "application/rss+xml; charset=utf-8"
    return response, ET.fromstring(response.content)


def _titles(root):
    return [i.findtext("title") for i in root.iter("item")]


def test_upcoming_lists_public_sessions_soonest_first_including_one_on_now(client, sessions):
    _, root = _feed(client, "/feeds/upcoming.xml")
    assert _titles(root) == ["On the air", "Pricing & packaging <live>", "Pricing & packaging <live>"]
    channel = root.find("channel")
    assert channel.findtext("title") == "VisionCast upcoming events"
    assert channel.findtext("link") == "https://www.example.com/webinars"
    assert channel.find("atom:link", NS).get("href") == "https://events.example.com/feeds/upcoming.xml"


def test_past_lists_ended_sessions_newest_first_with_the_recording(client, sessions):
    _, root = _feed(client, "/feeds/past.xml")
    assert _titles(root) == ["Last month's keynote", "An older one"]
    keynote = next(root.iter("item"))
    assert "Watch the recording" in keynote.findtext("description")
    assert "https://media.example.com/rec/1" in keynote.findtext("description")
    assert "Took place:" in keynote.findtext("description")
    # A past session's date is when its recording went out.
    published = datetime.strptime(keynote.findtext("pubDate"), "%a, %d %b %Y %H:%M:%S GMT").replace(tzinfo=dt_timezone.utc)
    assert abs((timezone.now() - timedelta(days=29)) - published) < timedelta(minutes=1)


def test_events_feed_has_both_and_never_drafts_unlisted_or_cancelled(client, sessions):
    _, root = _feed(client, "/feeds/events.xml")
    titles = _titles(root)
    assert len(titles) == 5
    for hidden in ("Called off", "Unlisted one", "Draft one"):
        assert hidden not in titles
    text = ET.tostring(root, encoding="unicode")
    assert JOIN_URL not in text and WAITING_URL not in text


def test_an_item_links_to_the_event_page_and_carries_times_topics_hosts_and_image(client, sessions):
    _, root = _feed(client, "/feeds/upcoming.xml")
    item = [i for i in root.iter("item") if i.findtext("title").startswith("Pricing")][0]
    occ = sessions["soon"].occurrences.order_by("starts_at").first()
    assert item.findtext("link") == "https://www.example.com/webinars/soon"
    assert item.find("guid").get("isPermaLink") == "false" and item.findtext("guid") == f"urn:uuid:{occ.pk}"
    assert item.findtext("ev:startdate", namespaces=NS) == occ.starts_at.astimezone(dt_timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    assert item.findtext("category") == "AI"
    assert item.findtext("dc:creator", namespaces=NS) == "Alice Lee"
    assert item.find("media:thumbnail", NS).get("url") == "https://cdn.example.com/card.jpg"
    description = item.findtext("description")
    assert "How to price." in description and "With Alice Lee" in description
    assert " EST, 60 minutes" in description or " EDT, 60 minutes" in description


def test_topic_and_host_narrow_a_feed_and_bad_values_are_refused(client, sessions):
    _, root = _feed(client, "/feeds/events.xml?topic=ai")
    assert set(_titles(root)) == {"Pricing & packaging <live>"}
    _, root = _feed(client, "/feeds/upcoming.xml?host=alice")
    assert len(_titles(root)) == 2
    assert client.get("/feeds/events.xml?topic=../etc").status_code == 400
    assert client.get("/feeds/everything.xml").status_code == 404


def test_feeds_are_cacheable_and_answer_if_none_match(client, sessions):
    response, _ = _feed(client, "/feeds/events.xml")
    assert response["Cache-Control"] == "public, max-age=300"
    etag = response["ETag"]
    assert client.get("/feeds/events.xml", HTTP_IF_NONE_MATCH=etag).status_code == 304
    cache.clear()  # rebuilt a moment later, with a new build time but the same sessions
    assert client.get("/feeds/events.xml", HTTP_IF_NONE_MATCH=etag).status_code == 304
    assert client.post("/feeds/events.xml").status_code == 405


def test_channel_link_falls_back_when_the_template_isnt_a_plain_slug_page(client, sessions, settings):
    settings.PUBLIC_EVENT_URL_TEMPLATE = "https://www.example.com/webinars/{slug}?session={occurrence_id}"
    settings.PUBLIC_EVENTS_URL = ""
    _, root = _feed(client, "/feeds/past.xml")
    assert root.find("channel").findtext("link") == "https://events.example.com/api/v1/events"
    cache.clear()
    settings.PUBLIC_EVENTS_URL = "https://www.example.com/events"
    _, root = _feed(client, "/feeds/past.xml")
    assert root.find("channel").findtext("link") == "https://www.example.com/events"


def test_an_empty_feed_is_still_valid(client, form):
    _, root = _feed(client, "/feeds/upcoming.xml")
    assert _titles(root) == []
    assert root.find("channel").findtext("description").startswith("Sessions coming up from")
