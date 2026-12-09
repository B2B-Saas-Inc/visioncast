"""The sponsor-facing report link: ``/sponsor-report/<token>`` (docs/sponsors.md, "Report link").

Read-only, no login: the token is the credential. Only its SHA-256 is stored, it expires, and
staff can replace or revoke it. Responses are never cached, never indexed and never send the
token on as a referrer. Unknown, expired and revoked links get the same 404. The leads export
exists only for sponsors with lead sharing, holds only registrants who agreed, and every
download is audited.
"""
from django.http import Http404, HttpResponse
from django.template.response import TemplateResponse
from django.views.decorators.http import require_safe

from webinars import ratelimit, sponsor_analytics
from webinars.audit import audit
from webinars.sponsors import PLACEMENT_LABELS


def _private(response):
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _limited(request):
    if not ratelimit.hit(request, "sponsor_report"):
        response = HttpResponse("Too many requests. Try again in a few minutes.", status=429, content_type="text/plain")
        response["Retry-After"] = "600"
        return _private(response)
    return None


def _event_sponsor(token):
    es = sponsor_analytics.for_report_token(token)
    if es is None:
        raise Http404("No such report")
    return es


@require_safe
def report(request, token):
    limited = _limited(request)
    if limited:
        return limited
    es = _event_sponsor(token)
    data = sponsor_analytics.report(es)
    rows = []
    for placement in sponsor_analytics.IMPRESSION_PLACEMENTS:
        ctr = data["ctr"][placement]
        rows.append({
            "label": PLACEMENT_LABELS.get(placement, placement),
            "impressions": data["impressions"][placement],
            "clicks": data["clicks"][placement],
            "ctr": None if ctr is None else f"{ctr * 100:.1f}%",
        })
    rows.append({"label": PLACEMENT_LABELS.get("emails", "Emails"), "impressions": None, "clicks": data["clicks"]["emails"],
                 "ctr": None})
    if data["clicks"]["link"]:
        rows.append({"label": "Shared link", "impressions": None, "clicks": data["clicks"]["link"], "ctr": None})
    ctx = {
        "es": es,
        "data": data,
        "rows": rows,
        "token": token,
        "total_ctr": None if data["ctr"]["total"] is None else f"{data['ctr']['total'] * 100:.1f}%",
        "occurrences": list(es.event.occurrences.order_by("starts_at")),
        "deliverables": list(es.deliverables.all()),
    }
    return _private(TemplateResponse(request, "sponsor_report/report.html", ctx))


def _csv_response(body, filename):
    response = HttpResponse(body, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return _private(response)


@require_safe
def metrics_csv(request, token):
    limited = _limited(request)
    if limited:
        return limited
    es = _event_sponsor(token)
    return _csv_response(sponsor_analytics.metrics_csv(es), sponsor_analytics.csv_filename(es, "metrics"))


@require_safe
def leads_csv(request, token):
    limited = _limited(request)
    if limited:
        return limited
    es = _event_sponsor(token)
    if not es.lead_sharing:
        raise Http404("No such report")
    body, count = sponsor_analytics.leads_csv(es)
    if request.method == "GET":
        audit("sponsor.leads_exported", obj=es, count=count, via="report_link")
    return _csv_response(body, sponsor_analytics.csv_filename(es, "leads"))
