"""Designed HTML for the registration confirmation email (built-in body only).

Email-safe by construction: nested ``role="presentation"`` tables, inline styles, no scripts,
no SVG and no web fonts. Icons are 48px PNGs served from the backend's own static files
(``webinars/static/email/icons``, Lucide, ISC) and shown at 18px. Buttons are padded table
cells, so Outlook on Windows still draws the coloured box; every link is a button with a
label, never a bare URL.

Inputs come from ``_transactional_email.confirmation_context``: every URL there has already
passed ``validate_public_https_url`` and every text value is one clean line. This module still
escapes everything it writes (``html.escape(..., quote=True)``), text and attributes alike, so
a value from the CMS can never become markup.

Two outputs:

* ``fragment(ctx)``: the content block alone, for providers whose template supplies the page,
  brand header and footer (PostHog's ``{{ variables.html | raw }}``).
* ``document(ctx)``: a complete HTML document (Resend, Amazon SES) with the same block on a
  page background, plus the dark-mode hints a ``<head>`` allows.
"""
import html

from django.conf import settings
from django.templatetags.static import static

# Brand (GrowthCast's attendee template): coral accents on near-black text, warm page background.
CORAL = "#AD543D"
CORAL_TINT = "#F8ECE7"
INK = "#161616"
MUTED = "#5F5B55"
RULE = "#E6E1D8"
PAGE = "#F3F1EA"
FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif"

ICON_DIR = "email/icons"
ICONS = ("join", "calendar", "download", "details", "share", "sponsor")
ICON_SIZE = 18
LOGO_HEIGHT = 28
LOGO_MAX_WIDTH = 160
IMAGE_WIDTH = 552


def _e(value):
    return html.escape(str(value or ""), quote=True)


def icon_url(name, tone):
    """Absolute URL of a hosted icon (``tone``: ``white`` on coral, ``coral`` on white), or ``""``."""
    if name not in ICONS or tone not in ("white", "coral"):
        return ""
    base = (getattr(settings, "PUBLIC_BASE_URL", "") or "").rstrip("/")
    if not base.startswith("https://"):
        return ""
    try:
        path = static(f"{ICON_DIR}/{name}-{tone}.png")
    except ValueError:  # manifest storage without the file: leave the icon out, keep the button
        return ""
    return path if path.startswith("https://") else base + path


def _icon(name, tone):
    src = icon_url(name, tone)
    if not src:
        return ""
    return (
        f'<img src="{_e(src)}" width="{ICON_SIZE}" height="{ICON_SIZE}" alt="" '
        f'style="display:inline-block;width:{ICON_SIZE}px;height:{ICON_SIZE}px;border:0;outline:none;'
        f'vertical-align:-4px;margin-right:8px">'
    )


def button(href, label, icon, *, primary=True):
    """A bulletproof-ish button: the padded, coloured cell is the target area in Outlook too."""
    if primary:
        cell = f'bgcolor="{CORAL}" style="background-color:{CORAL};border-radius:8px;padding:13px 22px"'
        link = f"color:#FFFFFF;font:600 16px/20px {FONT};text-decoration:none;display:inline-block"
        tone = "white"
    else:
        cell = f'style="border:1.5px solid {CORAL};border-radius:8px;padding:10px 16px"'
        link = f"color:{CORAL};font:600 14px/18px {FONT};text-decoration:none;display:inline-block"
        tone = "coral"
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="border-collapse:separate">'
        f'<tr><td class="vc-btn{"" if primary else "-2"}" {cell}>'
        f'<a href="{_e(href)}" target="_blank" rel="noopener" style="{link}">{_icon(icon, tone)}{_e(label)}</a>'
        "</td></tr></table>"
    )


def _button_row(buttons):
    """Secondary buttons side by side that wrap on narrow screens (left-aligned tables)."""
    cells = "".join(
        '<table role="presentation" align="left" cellpadding="0" cellspacing="0" border="0" '
        'style="margin:0 10px 10px 0"><tr><td>' + b + "</td></tr></table>"
        for b in buttons
    )
    return f'<tr><td style="padding:0">{cells}</td></tr>'


def _row(inner, padding="0 0 24px 0"):
    return f'<tr><td style="padding:{padding}">{inner}</td></tr>'


def _label(text):
    return (
        f'<p class="vc-muted" style="margin:0 0 10px 0;font:700 11px/16px {FONT};letter-spacing:0.08em;'
        f'text-transform:uppercase;color:{MUTED}">{_e(text)}</p>'
    )


def _logo(sponsor):
    """The sponsor's raster logo (light, plus dark for clients that honour the media query),
    or its name as text when it has no logo an email client can show (SVG, http, none)."""
    logo, dark = sponsor.get("logo"), sponsor.get("logoDark")
    name = sponsor["name"]
    if not logo:
        return f'<span style="font:700 18px/28px {FONT};color:{INK}">{_e(name)}</span>'

    def img(item, css_class, extra=""):
        width, height = item.get("width"), item.get("height") or LOGO_HEIGHT
        attrs = f'height="{height}"'
        if width:
            attrs = f'width="{width}" ' + attrs
            size = f"width:{width}px;height:{height}px"
        else:
            size = f"height:{height}px;width:auto"
        return (
            f'<img class="{css_class}" src="{_e(item["url"])}" {attrs} alt="{_e(name)}" '
            f'style="display:block;{size};max-width:{LOGO_MAX_WIDTH}px;border:0;outline:none{extra}">'
        )

    out = img(logo, "vc-logo-light")
    if dark:
        # Hidden unless the client applies the dark-mode media query (Apple Mail, iOS Mail).
        out += "<!--[if !mso]><!-->" + img(dark, "vc-logo-dark", ";display:none;mso-hide:all;max-height:0;overflow:hidden") + "<!--<![endif]-->"
    return out


def _presented_by(sponsors):
    if not sponsors:
        return ""
    cells = []
    for sponsor in sponsors:
        inner = _logo(sponsor)
        if sponsor.get("href"):
            inner = (f'<a href="{_e(sponsor["href"])}" target="_blank" rel="noopener" '
                     f'style="text-decoration:none;color:{INK}">{inner}</a>')
        cells.append(f'<td style="padding:0 20px 0 0;vertical-align:middle">{inner}</td>')
    return _row(
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>'
        f'<td class="vc-muted" style="padding:0 14px 0 0;vertical-align:middle;font:700 11px/16px {FONT};letter-spacing:0.08em;'
        f'text-transform:uppercase;color:{MUTED};white-space:nowrap">Presented by</td>'
        + "".join(cells) + "</tr></table>",
        "0 0 20px 0",
    )


def _image(ctx):
    image = ctx.get("image")
    if not image:
        return ""
    img = (
        f'<img src="{_e(image)}" width="{IMAGE_WIDTH}" alt="{_e(ctx["title"])}" '
        f'style="display:block;width:100%;max-width:{IMAGE_WIDTH}px;height:auto;border:0;outline:none;border-radius:12px">'
    )
    return _row(f'<a href="{_e(ctx["event_url"])}" target="_blank" rel="noopener" style="text-decoration:none">{img}</a>')


def _share(share):
    if not share:
        return ""
    message = ""
    if share.get("message"):
        message = (f'<p class="vc-ink" style="margin:0 0 14px 0;font:600 16px/22px {FONT};color:{INK}">'
                   f'{_e(share["message"])}</p>')
    panel = (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" class="vc-panel" '
        f'bgcolor="{CORAL_TINT}" style="background-color:{CORAL_TINT};border-radius:12px">'
        f'<tr><td style="padding:20px 22px">{message}{button(share["url"], share["label"], "share")}</td></tr></table>'
    )
    return _row(panel, "4px 0 28px 0")


def _sponsor_footer(sponsors):
    linked = [s for s in sponsors if s.get("href")]
    if not linked:
        return ""
    rows = []
    for sponsor in linked:
        tagline = ""
        if sponsor.get("tagline"):
            tagline = (f'<p class="vc-muted" style="margin:0 0 12px 0;font:400 14px/20px {FONT};color:{MUTED}">'
                       f'{_e(sponsor["tagline"])}</p>')
        rows.append(tagline + button(sponsor["href"], sponsor["cta"], "sponsor", primary=False))
    intro = "Thanks to our sponsor" if len(linked) == 1 else "Thanks to our sponsors"
    return _row(
        f'<div style="border-top:1px solid {RULE};padding-top:22px">{_label(intro)}'
        + '<div style="height:10px;line-height:10px;font-size:0">&#8203;</div>'.join(rows) + "</div>",
        "8px 0 0 0",
    )


def fragment(ctx):
    """The confirmation content block (no page, header or footer)."""
    when = _e(ctx["when"])
    if ctx.get("duration"):
        when += f' <span class="vc-muted" style="color:{MUTED};font-weight:400">· {_e(ctx["duration"])} min</span>'
    calendar = [button(ctx["calendar"]["ics"], "Apple / iCal (.ics)", "download", primary=False)]
    if ctx["calendar"].get("google"):
        calendar.insert(0, button(ctx["calendar"]["google"], "Google Calendar", "calendar", primary=False))
    if ctx["calendar"].get("outlook"):
        calendar.insert(1, button(ctx["calendar"]["outlook"], "Outlook", "calendar", primary=False))
    parts = [
        _style(),
        # Inbox preview text; hidden in the message itself.
        f'<div style="display:none;max-height:0;overflow:hidden;mso-hide:all;font-size:1px;line-height:1px;color:transparent">'
        f'{_e(ctx["preheader"])}</div>',
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" class="vc-email" '
        f'style="border-collapse:collapse;max-width:600px;font-family:{FONT};color:{INK}">',
        _presented_by(ctx["sponsors"]),
        _image(ctx),
        _row(f'<h1 class="vc-ink" style="margin:0;font:700 26px/32px {FONT};color:{INK}">{_e(ctx["title"])}</h1>', "0 0 12px 0"),
        _row(f'<p class="vc-ink" style="margin:0;font:400 16px/24px {FONT};color:{INK}">Hi {_e(ctx["first_name"])}, you&#8217;re registered. '
             "Here&#8217;s everything you need for the day.</p>", "0 0 18px 0"),
        _row(
            f'{_label("When")}<p class="vc-ink" style="margin:0;font:600 17px/24px {FONT};color:{INK}">{when}</p>'
            f'<p class="vc-muted" style="margin:2px 0 0 0;font:400 14px/20px {FONT};color:{MUTED}">{_e(ctx["timezone"])}</p>',
            "0 0 22px 0",
        ),
        _row(button(ctx["join_url"], "Join the session", "join")
             + f'<p class="vc-muted" style="margin:10px 0 0 0;font:400 13px/18px {FONT};color:{MUTED}">'
               "Keep this email: the button takes you in on the day.</p>", "0 0 26px 0"),
        _row(_label("Add to your calendar"), "0"),
        _button_row(calendar),
        _row("", "0 0 16px 0"),
        _share(ctx.get("share")),
        _row(button(ctx["event_url"], "Event details", "details", primary=False), "0 0 26px 0"),
        _sponsor_footer(ctx["sponsors"]),
        "</table>",
    ]
    return "\n".join(p for p in parts if p)


def _style():
    """Dark-mode touches for clients that read ``<style>`` (Apple Mail, iOS, Outlook for Mac).

    Scoped to ``.vc-doc``, the page ``document`` owns: there the backgrounds turn dark with the
    text. Inside a provider's template (PostHog) the page around the block is the template's, so
    nothing changes and the inline light colours stay; clients that invert whole messages (Gmail,
    Outlook apps) do that themselves. Everything is legible without this block."""
    return (
        "<style>"
        "@media (prefers-color-scheme: dark){"
        ".vc-page{background-color:#1B1A18 !important}"
        ".vc-doc{background-color:#262421 !important}"
        ".vc-doc .vc-ink{color:#F2EFE9 !important}"
        ".vc-doc .vc-muted{color:#B9B3A9 !important}"
        ".vc-doc .vc-panel{background-color:#3A2A24 !important}"
        ".vc-doc .vc-logo-dark{display:block !important;max-height:none !important;overflow:visible !important}"
        ".vc-doc .vc-logo-light{display:none !important}"
        "}"
        "</style>"
    )


def document(ctx):
    """A complete HTML document around ``fragment`` (Resend, Amazon SES)."""
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark"><meta name="supported-color-schemes" content="light dark">'
        f"<title>{_e(ctx['title'])}</title></head>\n"
        f'<body class="vc-page" style="margin:0;padding:0;background-color:{PAGE}">\n'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" class="vc-page" bgcolor="{PAGE}" style="background-color:{PAGE}">'
        '<tr><td align="center" style="padding:24px 12px">'
        '<table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" class="vc-doc" bgcolor="#FFFFFF" '
        'style="width:100%;max-width:600px;background-color:#FFFFFF;border-radius:12px">'
        '<tr><td style="padding:32px 24px">\n'
        + fragment(ctx)
        + "\n</td></tr></table></td></tr></table>\n</body></html>\n"
    )
