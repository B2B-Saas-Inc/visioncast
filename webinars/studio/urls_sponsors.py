"""Studio sponsor routes. Namespace ("studio") comes from webinars/studio/urls.py."""
from django.urls import path

from webinars.studio import views_sponsors as v

urlpatterns = [
    path("sponsors/", v.sponsor_index, name="sponsors"),
    path("sponsors/tiers/<slug:slug>/", v.tier_edit, name="sponsor-tier-edit"),
    path("sponsors/tiers/<slug:slug>/delete/", v.tier_delete, name="sponsor-tier-delete"),
    path("sponsors/<slug:slug>/", v.sponsor_edit, name="sponsor-edit"),
    path("sponsors/<slug:slug>/delete/", v.sponsor_delete, name="sponsor-delete"),
    path("events/<uuid:pk>/sponsors/add", v.event_sponsor_add, name="event-sponsor-add"),
    path("event-sponsors/<uuid:pk>/", v.event_sponsor_edit, name="event-sponsor-edit"),
    path("event-sponsors/<uuid:pk>/delete", v.event_sponsor_delete, name="event-sponsor-delete"),
    path("event-sponsors/<uuid:pk>/metrics.csv", v.event_sponsor_metrics_csv, name="event-sponsor-metrics-csv"),
    path("event-sponsors/<uuid:pk>/leads.csv", v.event_sponsor_leads_csv, name="event-sponsor-leads-csv"),
    path("event-sponsors/<uuid:pk>/report-link/<str:action>", v.event_sponsor_report_link, name="event-sponsor-report-link"),
    path("event-sponsors/<uuid:pk>/contract", v.event_sponsor_contract, name="event-sponsor-contract"),
    path("event-sponsors/<uuid:pk>/deliverables", v.deliverable_add, name="sponsor-deliverable-add"),
    path("sponsor-deliverables/<uuid:pk>", v.deliverable_edit, name="sponsor-deliverable-edit"),
    path("event-sponsors/<uuid:pk>/invoices", v.invoice_create, name="sponsor-invoice-create"),
    path("sponsor-invoices/<uuid:pk>/<str:action>", v.invoice_action, name="sponsor-invoice-action"),
]
