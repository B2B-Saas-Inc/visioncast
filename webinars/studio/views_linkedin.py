"""Studio pages for the LinkedIn "Events" app (docs/linkedin.md).

* Connect > LinkedIn: the deployer's own client ID and secret, the company page and which
  features are on. Administrators and the owner only; the secret is set-only.
* Each session's LinkedIn panel: publish it as a company page event, sync now, and remove it
  from LinkedIn after it's cancelled (with the event id typed as confirmation).
"""
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect

from webinars import linkedin
from webinars.models import LinkedInEventLink, LinkedInLead, Occurrence

from .access import can, forbidden, is_hosting_admin, render, studio_view

ON = ("on", "1", "true", "yes")


def _errors(exc):
    if hasattr(exc, "message_dict"):
        return {k: " ".join(v) for k, v in exc.message_dict.items()}
    return {"__all__": " ".join(exc.messages)}


@studio_view()
def settings_page(request):
    if not is_hosting_admin(request.user):
        return forbidden(request, "Only Administrators connect LinkedIn.")
    errors, values = {}, None
    if request.method == "POST":
        values = {k: request.POST.get(k, "") for k in ("client_id", "organization_id", "api_version", "org_scopes", "privacy_policy_url")}
        flags = {f: request.POST.get(f) in ON for f in linkedin.FEATURES}
        try:
            linkedin.save_app(client_secret=request.POST.get("client_secret", ""), user=request.user, **values, **flags)
        except ValidationError as exc:
            errors = _errors(exc)
        else:
            messages.success(request, "LinkedIn settings saved.")
            return redirect("studio:linkedin")
    app = linkedin.configured_app()
    data = linkedin.serialize_app(app)
    if values is not None:
        data.update(clientId=values["client_id"], organizationId=values["organization_id"], apiVersion=values["api_version"],
                    orgScopes=values["org_scopes"], privacyPolicyUrl=values["privacy_policy_url"],
                    **{f"{f}Enabled": request.POST.get(f) in ON for f in linkedin.FEATURES})
    notice = {"ok": "LinkedIn is connected.", "cancelled": "The connection was cancelled on LinkedIn.",
              "failed": "LinkedIn didn't complete the connection."}.get(request.GET.get("connect", ""))
    links = (LinkedInEventLink.objects.filter(enabled=True).select_related("occurrence__event")
             .order_by("-occurrence__starts_at")[:20])
    return render(request, "studio/settings/linkedin.html", {
        "app": data, "errors": errors, "notice": notice, "links": links,
        "features": linkedin.FEATURES,
    }, status=400 if errors else 200)


@studio_view(methods=("POST",))
def connect(request):
    if not is_hosting_admin(request.user):
        return forbidden(request, "Only Administrators connect LinkedIn.")
    app = linkedin.configured_app()
    if app is None or not app.client_id or not app.client_secret_encrypted or not app.organization_id:
        messages.error(request, "Save the client ID, secret and organization ID first.")
        return redirect("studio:linkedin")
    url, cookie = linkedin.authorize_redirect(app, "connect", app.org_scopes, {"u": str(request.user.pk)})
    from webinars.linkedin_views import _with_state

    return _with_state(HttpResponseRedirect(url), cookie)


@studio_view(methods=("POST",))
def disconnect(request):
    if not is_hosting_admin(request.user):
        return forbidden(request, "Only Administrators connect LinkedIn.")
    app = linkedin.configured_app()
    if app is not None:
        linkedin.disconnect(app, user=request.user)
    messages.success(request, "LinkedIn is disconnected. Events already on LinkedIn stay there.")
    return redirect("studio:linkedin")


@studio_view(methods=("POST",))
def sync_now(request):
    if not is_hosting_admin(request.user):
        return forbidden(request, "Only Administrators run the LinkedIn sync.")
    app = linkedin.configured_app()
    results = []
    if linkedin.ready(app, "events"):
        failed = [r for r in linkedin.sync_all_events().values() if r.startswith("error:")]
        results.append(f"Events: {len(failed)} failed." if failed else "Events are up to date.")
    if linkedin.ready(app, "leads"):
        try:
            results.append("RSVPs: " + linkedin.sync_leads())
        except linkedin.LinkedInError as exc:
            messages.error(request, f"RSVP sync failed: {exc}")
    if results:
        messages.success(request, " ".join(results))
    elif not messages.get_messages(request):
        messages.error(request, "Nothing to sync: switch on events or RSVP sync and connect LinkedIn first.")
    return redirect("studio:linkedin")


def session_panel(occ, user):
    """Context for the session page's LinkedIn panel, or None when event sync is off."""
    app = linkedin.configured_app()
    if app is None or not app.events_enabled:
        return None
    link = LinkedInEventLink.objects.filter(pk=occ.pk).first()
    counts = {}
    if link is not None:
        for status in LinkedInLead.objects.filter(event_link=link).values_list("status", flat=True):
            counts[status] = counts.get(status, 0) + 1
    return {
        "ready": linkedin.ready(app, "events"),
        "link": link,
        "leads": counts,
        "can_manage": can(user, "webinars.change_occurrence"),
    }


@studio_view(perm="webinars.view_occurrence", write_perm="webinars.change_occurrence", methods=("POST",))
def session_linkedin(request, pk):
    occ = get_object_or_404(Occurrence.objects.select_related("event"), pk=pk)
    action = request.POST.get("action", "")
    try:
        if action in ("enable", "disable"):
            linkedin.enable_event(occ, action == "enable", user=request.user)
            if action == "disable":
                messages.success(request, "This session won't be synced to LinkedIn. Anything already there stays.")
                return redirect("studio:session", pk=occ.pk)
            action = "sync"
        if action == "sync":
            result = linkedin.sync_event(occ.pk, apply=True)
            messages.success(request, f"LinkedIn: {result}.")
        elif action == "remove":
            result = linkedin.sync_event(occ.pk, apply=True, confirm_remove=request.POST.get("confirm", "").strip())
            messages.success(request, f"LinkedIn: {result}.")
        elif action == "unlock":
            if not is_hosting_admin(request.user):
                return forbidden(request, "Only Administrators unlock a LinkedIn sync.")
            LinkedInEventLink.objects.filter(pk=occ.pk).update(busy=False)
            messages.success(request, "Unlocked. Check the company page first so nothing is posted twice.")
    except linkedin.LinkedInError as exc:
        messages.error(request, f"LinkedIn: {exc}")
    return redirect("studio:session", pk=occ.pk)
