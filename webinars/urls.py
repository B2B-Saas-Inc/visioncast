from django.urls import include, path

from django.views.decorators.http import require_safe
from django.views.generic import RedirectView

from webinars import brand, covers, developers, feeds, linkedin_views, mcp, sponsor_report_views, sponsors, waiting_room_views
from webinars.api import management, urls_hosting, urls_tickets, views
from webinars.api import sponsors as sponsor_api

urlpatterns = urls_tickets.urlpatterns + urls_hosting.urlpatterns + [
    # The bare domain goes to the studio, which sends anyone signed out to its sign-in page.
    path("", require_safe(RedirectView.as_view(pattern_name="studio:dashboard")), name="home"),
    # Marketer studio (session auth, Django permissions; webinars/studio/)
    path("studio/", include("webinars.studio.urls")),
    # Hosted waiting room (public; docs/waiting-room.md)
    path("w/<str:code>/", waiting_room_views.room, name="wr-room"),
    path("w/<str:code>/status", waiting_room_views.room_status, name="wr-status"),
    path("w/<str:code>/identify", waiting_room_views.room_identify, name="wr-identify"),
    path("w/<str:code>/verify", waiting_room_views.room_verify, name="wr-verify"),
    path("w/<str:code>/verify/<str:token>", waiting_room_views.room_verify_link, name="wr-verify-link"),
    path("w/<str:code>/register", waiting_room_views.room_register, name="wr-register"),
    path("w/<str:code>/enter", waiting_room_views.room_enter, name="wr-enter"),
    path("w/<str:code>/reset", waiting_room_views.room_reset, name="wr-reset"),
    # Developers: OpenAPI 3.1, human-readable docs, MCP (streamable HTTP, stateless)
    path("api/v1/openapi.json", developers.openapi_json, name="openapi-json"),
    path("developers/", developers.docs_index, name="developers"),
    path("developers/api/", developers.api_reference, name="developers-api"),
    path("developers/mcp/", developers.mcp_guide, name="developers-mcp"),
    path("mcp", mcp.endpoint, name="mcp"),
    path("api/v1/forms/<str:version>", views.form_schema, name="form-schema"),
    # Management API (content_write / attendance_write keys; docs/management-api.md)
    path("api/v1/manage/events", management.events, name="manage-events"),
    path("api/v1/manage/events/<uuid:pk>", management.event_detail, name="manage-event"),
    path("api/v1/manage/events/<uuid:pk>/occurrences", management.event_occurrences, name="manage-event-occurrences"),
    path("api/v1/manage/occurrences/<uuid:pk>", management.occurrence_detail, name="manage-occurrence"),
    path("api/v1/manage/occurrences/<uuid:pk>/cancel", management.occurrence_cancel, name="manage-occurrence-cancel"),
    path(
        "api/v1/manage/occurrences/<uuid:pk>/recording",
        management.occurrence_recording,
        name="manage-occurrence-recording",
    ),
    path(
        "api/v1/manage/occurrences/<uuid:pk>/waiting-room",
        management.occurrence_waiting_room,
        name="manage-occurrence-waiting-room",
    ),
    path(
        "api/v1/manage/registrations/<uuid:pk>/attendance",
        management.registration_attendance,
        name="manage-registration-attendance",
    ),
    path("api/v1/manage/sponsors", sponsor_api.sponsor_list, name="manage-sponsors"),
    path("api/v1/manage/sponsors/<slug:slug>", sponsor_api.sponsor_detail, name="manage-sponsor"),
    path("api/v1/manage/sponsor-tiers", sponsor_api.tier_list, name="manage-sponsor-tiers"),
    path("api/v1/manage/sponsor-tiers/<slug:slug>", sponsor_api.tier_detail, name="manage-sponsor-tier"),
    path("api/v1/manage/events/<uuid:pk>/sponsors", sponsor_api.event_sponsor_list, name="manage-event-sponsors"),
    path("api/v1/manage/event-sponsors/<uuid:pk>", sponsor_api.event_sponsor_detail, name="manage-event-sponsor"),
    path("api/v1/manage/event-sponsors/<uuid:pk>/report", sponsor_api.event_sponsor_report, name="manage-event-sponsor-report"),
    path("api/v1/manage/event-sponsors/<uuid:pk>/leads", sponsor_api.event_sponsor_leads, name="manage-event-sponsor-leads"),
    path("api/v1/manage/event-sponsors/<uuid:pk>/report-link", sponsor_api.event_sponsor_report_link,
         name="manage-event-sponsor-report-link"),
    path("api/v1/manage/event-sponsors/<uuid:pk>/deliverables", sponsor_api.event_sponsor_deliverables,
         name="manage-event-sponsor-deliverables"),
    path("api/v1/manage/sponsor-deliverables/<uuid:pk>", sponsor_api.deliverable_detail, name="manage-sponsor-deliverable"),
    path("api/v1/manage/event-sponsors/<uuid:pk>/invoices", sponsor_api.event_sponsor_invoices,
         name="manage-event-sponsor-invoices"),
    path("api/v1/manage/sponsor-invoices/<uuid:pk>/send", sponsor_api.invoice_send, name="manage-sponsor-invoice-send"),
    path("api/v1/manage/sponsor-invoices/<uuid:pk>/void", sponsor_api.invoice_void, name="manage-sponsor-invoice-void"),
    path("api/v1/manage/sponsor-invoices/<uuid:pk>/mark-refunded", sponsor_api.invoice_mark_refunded,
         name="manage-sponsor-invoice-refunded"),
    path("api/v1/manage/hosts", management.hosts, name="manage-hosts"),
    path("api/v1/manage/hosts/<slug:slug>", management.host_detail, name="manage-host"),
    path("api/v1/manage/topics", management.topics, name="manage-topics"),
    path("api/v1/manage/topics/<slug:slug>", management.topic_detail, name="manage-topic"),
    path("api/v1/manage/forms", management.form_versions, name="manage-forms"),
    path("api/v1/manage/forms/<str:version>", management.form_version_detail, name="manage-form"),
    # Public
    path("api/v1/events", views.events_list, name="events-list"),
    path("api/v1/events/<slug:slug>", views.event_detail, name="event-detail"),
    path("api/v1/occurrences/<uuid:pk>/calendar.ics", views.occurrence_ics, name="occurrence-ics"),
    # Uploaded event covers (database-stored, immutable; webinars/covers.py)
    path("media/covers/<uuid:pk>.<str:ext>", require_safe(covers.cover_response), name="cover-image"),
    path("brand/logo.png", require_safe(brand.logo_response), name="brand-logo"),
    path("brand/brand.css", require_safe(brand.css_response), name="brand-css"),
    path("brand/font", require_safe(brand.font_response), name="brand-font"),
    # Registration (register/proxy/trusted key) and proxy-target (proxy key)
    path("api/v1/registrations", views.api_registrations, name="api-registrations"),
    path("api/v1/profile", views.api_profile, name="api-profile"),
    path("api/v1/reset", views.api_reset, name="api-reset"),
    path("api/v1/linkedin-handoff", views.api_linkedin_handoff, name="api-linkedin-handoff"),
    path("api/v1/my-registration", views.api_my_registration, name="api-my-registration"),
    # Same-origin direct proxy (no API key; origin/header CSRF defence)
    path("webinar-api/profile", views.direct_profile, name="direct-profile"),
    path("webinar-api/registrations", views.direct_registrations, name="direct-registrations"),
    path("webinar-api/reset", views.direct_reset, name="direct-reset"),
    path("webinar-api/linkedin-handoff", views.direct_linkedin_handoff, name="direct-linkedin-handoff"),
    path("webinar-api/my-registration", views.direct_my_registration, name="direct-my-registration"),
    # Public ICS for direct mode (no cookie, key or origin check; docs/continuation-api.md)
    path("webinar-api/calendar.ics", views.direct_calendar, name="direct-calendar"),
    # Health
    path("feeds/upcoming.xml", feeds.feed, {"kind": "upcoming"}, name="feed-upcoming"),
    path("feeds/past.xml", feeds.feed, {"kind": "past"}, name="feed-past"),
    path("feeds/events.xml", feeds.feed, {"kind": "events"}, name="feed-events"),
    path("healthz", views.healthz, name="healthz"),
    # LinkedIn (docs/linkedin.md): Sign in with LinkedIn, Share on LinkedIn, the OAuth callback.
    path("linkedin/sign-in", linkedin_views.sign_in, name="linkedin-sign-in"),
    path("linkedin/share/<slug:slug>", linkedin_views.share, name="linkedin-share"),
    path("linkedin/callback", linkedin_views.callback, name="linkedin-callback"),
    # Tracked sponsor links (webinars/sponsors.py): counts the click, adds UTM parameters, redirects.
    path("s/<str:token>", sponsors.click_redirect, name="sponsor-click"),
    path("s/<str:token>/view", sponsors.impression_beacon, name="sponsor-impression"),
    path("sponsor-report/<str:token>", sponsor_report_views.report, name="sponsor-report"),
    path("sponsor-report/<str:token>/metrics.csv", sponsor_report_views.metrics_csv, name="sponsor-report-metrics"),
    path("sponsor-report/<str:token>/leads.csv", sponsor_report_views.leads_csv, name="sponsor-report-leads"),
]
