"""Studio pages for Luma sync (docs/luma.md).

* Connect > Luma: the calendar ID and its API key (set-only), a read-only connection check and
  the sessions being synced. Administrators and the owner only.
* Each session's Luma panel: switch sync on, sync now, stop syncing, cancel the Luma event after the
  session is cancelled (with the Luma event ID typed as confirmation), and unlock an interrupted run.
"""
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect

from webinars import luma
from webinars.models import LumaEventLink, LumaGuestLink, Occurrence

from .access import can, forbidden, is_hosting_admin, render, studio_view

ADMIN_ONLY = "Only Administrators set up Luma."


@studio_view()
def settings_page(request):
    if not is_hosting_admin(request.user):
        return forbidden(request, ADMIN_ONLY)
    errors, posted = {}, None
    if request.method == "POST":
        posted = request.POST.get("calendar_id", "")
        try:
            luma.save_calendar(calendar_id=posted, api_key=request.POST.get("api_key", ""), user=request.user)
        except ValidationError as exc:
            errors = {k: " ".join(v) for k, v in exc.message_dict.items()}
        else:
            messages.success(request, "Luma settings saved. Check the connection before syncing a session.")
            return redirect("studio:luma")
    row = luma.configured_calendar()
    key, calendar, source = luma.credentials()
    links = (LumaEventLink.objects.filter(enabled=True).select_related("occurrence__event")
             .order_by("-occurrence__starts_at")[:30])
    return render(request, "studio/settings/luma.html", {
        "errors": errors,
        "calendar_id": posted if posted is not None else (row.calendar_id if row else ""),
        "key_set": bool(row and row.api_key_encrypted),
        "row": row,
        "source": source,
        "ready": bool(key and calendar),
        "env_sessions": len(settings.LUMA_OCCURRENCE_IDS),
        "links": links,
    }, status=400 if errors else 200)


@studio_view(methods=("POST",))
def check(request):
    if not is_hosting_admin(request.user):
        return forbidden(request, ADMIN_ONLY)
    try:
        result = luma.check_connection()
    except luma.SyncError as exc:
        messages.error(request, f"Luma: {exc}.")
    else:
        (messages.success if result.startswith("Connected") else messages.error)(request, f"Luma: {result}")
    return redirect("studio:luma")


@studio_view(methods=("POST",))
def remove(request):
    if not is_hosting_admin(request.user):
        return forbidden(request, ADMIN_ONLY)
    luma.forget_calendar(user=request.user)
    messages.success(request, "Luma calendar and key removed. Events and guests already on Luma stay there.")
    return redirect("studio:luma")


def session_panel(occ, user):
    """Context for the session page's Luma panel, or None when Luma isn't set up."""
    key, calendar, _source = luma.credentials()
    link = LumaEventLink.objects.filter(pk=occ.pk).first()
    if not (key and calendar) and link is None:
        return None
    return {
        "ready": bool(key and calendar),
        "link": link,
        "enabled": luma.is_enabled(occ.pk),
        "problem": luma.problem(occ),
        "last_result": luma.describe(link.last_result) if link else "",
        "guests": LumaGuestLink.objects.filter(event_link_id=occ.pk).count() if link else 0,
        "can_manage": can(user, "webinars.change_occurrence"),
        "is_admin": is_hosting_admin(user),
    }


@studio_view(perm="webinars.view_occurrence", write_perm="webinars.change_occurrence", methods=("POST",))
def session_luma(request, pk):
    occ = get_object_or_404(Occurrence.objects.select_related("event"), pk=pk)
    action = request.POST.get("action", "")
    try:
        if action == "disable":
            luma.enable(occ, False, user=request.user)
            messages.success(request, "This session won't sync to Luma any more. The Luma event and its guests stay there.")
        elif action in ("enable", "sync"):
            if action == "enable":
                luma.enable(occ, True, user=request.user)
            messages.success(request, f"Luma: {luma.describe(luma.run(occ.pk, apply=True))}.")
        elif action == "cancel":
            result = luma.run(occ.pk, apply=True, confirm_cancel=request.POST.get("confirm", "").strip())
            messages.success(request, f"Luma: {result}.")
        elif action == "unlock":
            if not is_hosting_admin(request.user):
                return forbidden(request, "Only Administrators unlock a Luma sync.")
            LumaEventLink.objects.filter(pk=occ.pk).update(busy=False)
            messages.success(request, "Unlocked. Check the Luma calendar first so nothing is created or added twice.")
    except luma.SyncError as exc:
        messages.error(request, f"Luma: {exc}.")
    return redirect("studio:session", pk=occ.pk)
