"""Public LinkedIn pages: Sign in with LinkedIn for the registration form, Share on LinkedIn,
and the single OAuth callback the deployer registers on their app (docs/linkedin.md).

No LinkedIn member token is kept: sign-in reads the profile once and hands the browser a
single-use ticket; a share posts once, right after the member approves it.
"""
import logging
import uuid

from django.conf import settings
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods

from webinars import linkedin
from webinars.audit import audit
from webinars.models import Event
from webinars.studio.access import is_hosting_admin

logger = logging.getLogger(__name__)
SHARE_TEXT_LIMIT = 1300  # it travels in the signed state cookie


def _message(request, title, message, *, status=200, link=None, link_label=""):
    return render(request, "linkedin/message.html",
                  {"title": title, "message": message, "link": link, "link_label": link_label}, status=status)


def _with_state(response, cookie):
    response.set_cookie(linkedin.STATE_COOKIE, cookie, max_age=linkedin.STATE_MAX_AGE, path="/linkedin/",
                        secure=bool(getattr(settings, "SESSION_COOKIE_SECURE", True)), httponly=True, samesite="Lax")
    return response


def _no_store(response):
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response


@require_GET
def sign_in(request):
    """``/linkedin/sign-in?occurrenceId=<uuid>&return=<form page>``: start Sign in with LinkedIn."""
    app = linkedin.configured_app()
    if not linkedin.ready(app, "sso"):
        return _message(request, "Not available", "Sign in with LinkedIn isn't switched on for this site.", status=404)
    try:
        occ = linkedin.sso_occurrence(str(uuid.UUID(request.GET.get("occurrenceId", ""))))
    except ValueError:
        occ = None
    if occ is None:
        return _message(request, "Not found", "That session isn't open for registration.", status=404)
    try:
        back = linkedin.safe_return_url(request.GET.get("return"))
    except linkedin.LinkedInError as exc:
        return _message(request, "Can't continue", str(exc), status=400)
    url, cookie = linkedin.authorize_redirect(app, "sso", linkedin.SSO_SCOPES, {"o": str(occ.pk), "r": back})
    return _no_store(_with_state(HttpResponseRedirect(url), cookie))


def _public_event(slug):
    return Event.objects.filter(slug=slug, visibility__in=[Event.Visibility.PUBLIC, Event.Visibility.UNLISTED]).first()


@require_http_methods(["GET", "POST"])
def share(request, slug):
    """``/linkedin/share/<event slug>``: share the event (or its share page) on LinkedIn.

    With Share on LinkedIn on, the member edits the post here, approves on LinkedIn and it's
    posted from their account; otherwise this opens LinkedIn's own share dialog."""
    event = _public_event(slug)
    if event is None:
        return _message(request, "Not found", "That event isn't available.", status=404)
    target = linkedin.share_target(event)
    app = linkedin.configured_app()
    if not linkedin.ready(app, "share"):
        return HttpResponseRedirect(linkedin.offsite_url(target))
    text = linkedin.default_share_text(event)
    if request.method == "POST":
        text = (request.POST.get("text") or "").strip()[:SHARE_TEXT_LIMIT]
        if text:
            url, cookie = linkedin.authorize_redirect(app, "share", linkedin.SHARE_SCOPES, {"e": str(event.pk), "t": text})
            return _no_store(_with_state(HttpResponseRedirect(url), cookie))
    return render(request, "linkedin/share.html", {
        "event": event, "target": target, "text": text, "limit": SHARE_TEXT_LIMIT,
        "offsite": linkedin.offsite_url(target), "error": request.method == "POST",
    }, status=400 if request.method == "POST" else 200)


@require_GET
def callback(request):
    """The one redirect URL registered on the LinkedIn app, for every flow."""
    try:
        purpose, data = linkedin.read_state(request.COOKIES.get(linkedin.STATE_COOKIE), request.GET.get("state"))
    except linkedin.LinkedInError as exc:
        return _message(request, "Sign-in expired", str(exc), status=400)
    handler = {"sso": _sso_done, "share": _share_done, "connect": _connect_done}.get(purpose)
    if handler is None:
        return _message(request, "Sign-in expired", "Start again from the page you came from.", status=400)
    response = handler(request, data, request.GET.get("error"), request.GET.get("code"))
    response.delete_cookie(linkedin.STATE_COOKIE, path="/linkedin/")
    return _no_store(response)


def _sso_done(request, data, error, code):
    back = data.get("r")
    try:
        back = linkedin.safe_return_url(back)
    except linkedin.LinkedInError:
        return _message(request, "Can't continue", "Go back to the registration page and try again.", status=400)
    if error:
        return HttpResponseRedirect(linkedin.with_fragment(back, linkedin.HANDOFF_ERROR_FRAGMENT, "cancelled"))
    app = linkedin.configured_app()
    occ = linkedin.sso_occurrence(data.get("o")) if linkedin.ready(app, "sso") else None
    if occ is None:
        return HttpResponseRedirect(linkedin.with_fragment(back, linkedin.HANDOFF_ERROR_FRAGMENT, "unavailable"))
    try:
        token = linkedin.exchange_code(app, code)
        info = linkedin.userinfo(token["access_token"])
        ticket = linkedin.sign_in(info, occ)
    except linkedin.LinkedInError as exc:
        logger.warning("LinkedIn sign-in failed: %s", exc)
        reason = "no_email" if "email" in str(exc) else "failed"
        return HttpResponseRedirect(linkedin.with_fragment(back, linkedin.HANDOFF_ERROR_FRAGMENT, reason))
    return HttpResponseRedirect(linkedin.with_fragment(back, linkedin.HANDOFF_FRAGMENT, ticket))


def _share_done(request, data, error, code):
    event = Event.objects.filter(pk=data.get("e")).first() if data.get("e") else None
    if event is None or event.visibility == Event.Visibility.DRAFT:
        return _message(request, "Not found", "That event isn't available.", status=404)
    target = linkedin.share_target(event)
    if error:
        return _message(request, "Nothing was posted", "You cancelled on LinkedIn, so nothing was shared.",
                        link=target, link_label="Back to the event")
    app = linkedin.configured_app()
    if not linkedin.ready(app, "share"):
        return HttpResponseRedirect(linkedin.offsite_url(target))
    try:
        token = linkedin.exchange_code(app, code)
        info = linkedin.userinfo(token["access_token"])
        linkedin.post_share(app, token["access_token"], info["sub"], data.get("t") or linkedin.default_share_text(event),
                            target, event.public_title)
    except linkedin.Uncertain as exc:
        logger.warning("LinkedIn share uncertain: %s", exc)
        return _message(request, "Check your LinkedIn feed", "LinkedIn didn't confirm the post. Check your feed before "
                        "sharing again.", link=target, link_label="Back to the event")
    except linkedin.LinkedInError as exc:
        logger.warning("LinkedIn share failed: %s", exc)
        return _message(request, "Couldn't post", "LinkedIn didn't accept the post. You can share it with LinkedIn's "
                        "own dialog instead.", status=502, link=linkedin.offsite_url(target), link_label="Share on LinkedIn")
    audit("linkedin.shared", obj=event)
    return _message(request, "Shared on LinkedIn", "Thanks for spreading the word. The post is on your LinkedIn feed.",
                    link=target, link_label="Back to the event")


def _connect_done(request, data, error, code):
    studio = reverse("studio:linkedin")
    user = request.user
    if not getattr(user, "is_authenticated", False) or not is_hosting_admin(user) or str(user.pk) != str(data.get("u")):
        return _message(request, "Not allowed", "Sign in to the studio as the person who started the connection.", status=403)
    if error:
        return HttpResponseRedirect(studio + "?connect=cancelled")
    app = linkedin.configured_app()
    if app is None or not app.client_id:
        return HttpResponseRedirect(studio)
    try:
        token = linkedin.exchange_code(app, code)
        linkedin.store_org_token(app, token, user=user)
    except linkedin.LinkedInError as exc:
        app.last_error = str(exc)[:300]
        app.save(update_fields=["last_error"])
        return HttpResponseRedirect(studio + "?connect=failed")
    return HttpResponseRedirect(studio + "?connect=ok")
