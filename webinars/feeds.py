"""RSS feeds of public events (docs/api-reference.md, "RSS feeds").

``/feeds/upcoming.xml``: sessions that haven't ended yet, soonest first (one that's on now is
still upcoming until it ends). ``/feeds/past.xml``: sessions that have ended, newest first, with
the recording once it's published. ``/feeds/events.xml``: both. ``?topic=`` and ``?host=`` narrow
any of them to one topic or host, by slug.

One item per session, so an event that runs twice appears twice, each with its own date. Only
public events are listed: unlisted and draft events never are, and cancelled sessions aren't.
Items link to the event's page from ``PUBLIC_EVENT_URL_TEMPLATE`` (``calendar_links``), so readers
land on your website. The RSS event module (``ev:startdate``, ``ev:enddate``) carries the times
for readers and calendars that understand it, and Media RSS the card image.

Nothing here touches registrations or private links.
"""
import hashlib
import re
from datetime import timezone as dt_timezone
from email.utils import format_datetime
from xml.sax.saxutils import escape, quoteattr
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse, HttpResponseNotAllowed
from django.utils import timezone

from webinars import brand, calendar_links
from webinars.models import Event, Occurrence

KINDS = ("upcoming", "past", "events")
UPCOMING_LIMIT = 100
PAST_LIMIT = 50
CACHE_SECONDS = 60
MAX_AGE = 300
_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,159}$")
_BUILT = re.compile(r"<lastBuildDate>[^<]*</lastBuildDate>")


def _sessions(kind, *, topic="", host="", now=None):
    now = now or timezone.now()
    qs = (
        Occurrence.objects.select_related("event", "event__cover_image", "event__card_image")
        .prefetch_related("event__hosts", "event__topics")
        .filter(event__visibility=Event.Visibility.PUBLIC)
        .exclude(status=Occurrence.Status.CANCELLED)
    )
    if topic:
        qs = qs.filter(event__topics__slug=topic)
    if host:
        qs = qs.filter(event__hosts__slug=host)
    upcoming = list(qs.filter(status=Occurrence.Status.SCHEDULED, ends_at__gt=now).order_by("starts_at", "pk")[:UPCOMING_LIMIT])
    past = list(qs.filter(ends_at__lte=now).order_by("-starts_at", "pk")[:PAST_LIMIT])
    if kind == "upcoming":
        return upcoming
    if kind == "past":
        return past
    return upcoming + past


def events_page_url():
    """Where your events are listed: ``PUBLIC_EVENTS_URL``, else the event page template up to
    ``/{slug}``, else this server's events API."""
    explicit = (getattr(settings, "PUBLIC_EVENTS_URL", "") or "").strip()
    if explicit.startswith("https://"):
        return explicit
    template = (getattr(settings, "PUBLIC_EVENT_URL_TEMPLATE", "") or "").strip()
    if template.startswith("https://") and template.endswith("/{slug}") and template.count("{") == 1:
        return template[: -len("/{slug}")]
    return (getattr(settings, "PUBLIC_BASE_URL", "") or "").rstrip("/") + "/api/v1/events"


def _when(occ):
    """``Tuesday 18 November 2026, 6:00 pm EST, 60 minutes``, in the session's own time zone."""
    try:
        zone = ZoneInfo(occ.timezone)
    except Exception:  # an unknown zone falls back to UTC rather than failing the feed
        zone = ZoneInfo("UTC")
    start = occ.starts_at.astimezone(zone)
    hour = start.hour % 12 or 12
    minutes = round((occ.ends_at - occ.starts_at).total_seconds() / 60)
    length = f"{minutes} minutes" if minutes < 120 or minutes % 60 else f"{minutes // 60} hours"
    return f"{start:%A} {start.day} {start:%B %Y}, {hour}:{start:%M} {'am' if start.hour < 12 else 'pm'} {start.tzname()}, {length}"


def _description(occ, past):
    event = occ.event
    parts = []
    if event.summary:
        parts.append(f"<p>{escape(event.summary)}</p>")
    parts.append(f"<p>{'Took place' if past else 'When'}: {escape(_when(occ))}</p>")
    hosts = [h.name for h in event.hosts.all() if h.name]
    if hosts:
        parts.append(f"<p>With {escape(', '.join(hosts))}</p>")
    recording = occ.recording_url if occ.recording_published_at and occ.recording_url else ""
    if recording:
        parts.append(f'<p><a href={quoteattr(recording)}>Watch the recording</a></p>')
    return "".join(parts)


def _rfc822(moment):
    return format_datetime(moment.astimezone(dt_timezone.utc), usegmt=True)


def _iso(moment):
    return moment.astimezone(ZoneInfo("UTC")).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _item(occ, now):
    event = occ.event
    past = occ.ends_at <= now
    published = (occ.recording_published_at if past and occ.recording_published_at else None) or (occ.ends_at if past else occ.created_at)
    lines = [
        "<item>",
        f"<title>{escape(event.public_title)}</title>",
        f"<link>{escape(calendar_links.public_event_url(event, occ))}</link>",
        f'<guid isPermaLink="false">urn:uuid:{occ.pk}</guid>',
        f"<pubDate>{_rfc822(published)}</pubDate>",
        f"<description>{escape(_description(occ, past))}</description>",
        f"<ev:startdate>{_iso(occ.starts_at)}</ev:startdate>",
        f"<ev:enddate>{_iso(occ.ends_at)}</ev:enddate>",
        "<ev:type>webinar</ev:type>",
    ]
    lines += [f"<category>{escape(t.name)}</category>" for t in event.topics.all() if t.name]
    lines += [f"<dc:creator>{escape(h.name)}</dc:creator>" for h in event.hosts.all() if h.name]
    image = event.card_url or event.hero_url
    if image and image.startswith("https://"):
        lines.append(f"<media:thumbnail url={quoteattr(image)} />")
    lines.append("</item>")
    return "".join(lines)


_TITLES = {"upcoming": "upcoming events", "past": "past events", "events": "events"}
_DESCRIPTIONS = {
    "upcoming": "Sessions coming up from {name}, soonest first.",
    "past": "Sessions {name} has run, newest first, with recordings once they're published.",
    "events": "Sessions coming up from {name}, and ones that have run, with recordings once they're published.",
}


def build(kind, *, topic="", host="", now=None):
    """The feed's XML for ``kind`` (``upcoming``, ``past`` or ``events``)."""
    now = now or timezone.now()
    name = brand.current()["name"]
    base = (getattr(settings, "PUBLIC_BASE_URL", "") or "").rstrip("/")
    query = "&".join(f"{k}={v}" for k, v in (("topic", topic), ("host", host)) if v)
    self_url = f"{base}/feeds/{kind}.xml" + (f"?{query}" if query else "")
    items = "".join(_item(occ, now) for occ in _sessions(kind, topic=topic, host=host, now=now))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/elements/1.1/"'
        ' xmlns:ev="http://purl.org/rss/1.0/modules/event/" xmlns:media="http://search.yahoo.com/mrss/">'
        "<channel>"
        f"<title>{escape(f'{name} {_TITLES[kind]}')}</title>"
        f"<link>{escape(events_page_url())}</link>"
        f"<description>{escape(_DESCRIPTIONS[kind].format(name=name))}</description>"
        f'<atom:link href={quoteattr(self_url)} rel="self" type="application/rss+xml" />'
        f"<lastBuildDate>{_rfc822(now)}</lastBuildDate>"
        "<generator>VisionCast</generator>"
        "<ttl>30</ttl>"
        f"{items}"
        "</channel></rss>\n"
    )


def feed(request, kind):
    """``GET /feeds/{upcoming,past,events}.xml``: public, cacheable, answers ``If-None-Match``."""
    if request.method not in ("GET", "HEAD"):
        return HttpResponseNotAllowed(["GET", "HEAD"])
    topic = (request.GET.get("topic") or "").strip()
    host = (request.GET.get("host") or "").strip()
    if (topic and not _SLUG.match(topic)) or (host and not _SLUG.match(host)):
        return HttpResponse("Unknown topic or host.", status=400, content_type="text/plain; charset=utf-8")
    key = f"feeds:{kind}:{topic}:{host}"
    body = cache.get(key)
    if body is None:
        body = build(kind, topic=topic, host=host)
        cache.set(key, body, CACHE_SECONDS)
    # The build time changes every minute; what's in the feed is what readers need to compare.
    etag = '"' + hashlib.sha256(_BUILT.sub("", body).encode()).hexdigest()[:32] + '"'
    if etag in [t.strip() for t in request.headers.get("If-None-Match", "").split(",")]:
        response = HttpResponse(status=304)
    else:
        response = HttpResponse(body, content_type="application/rss+xml; charset=utf-8")
    response["ETag"] = etag
    response["Cache-Control"] = f"public, max-age={MAX_AGE}"
    return response
