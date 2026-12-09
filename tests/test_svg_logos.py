"""SVG sponsor logos: accepted, sanitized, served safely; event covers stay raster-only."""
import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile

from tests.test_sponsors import client_for, user_with
from webinars import covers, svg
from webinars.models import Sponsor

LOGO = b"""<?xml version="1.0" encoding="UTF-8"?>
<!-- Generator: Adobe Illustrator -->
<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"
     xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" viewBox="0 0 240 80" onload="alert(1)">
  <defs>
    <style>.cls-1{fill:#e4572e}</style>
    <linearGradient id="g"><stop offset="0" stop-color="#000"/></linearGradient>
  </defs>
  <script>alert(document.cookie)</script>
  <inkscape:grid/>
  <foreignObject><iframe xmlns="http://www.w3.org/1999/xhtml" src="https://evil.example"/></foreignObject>
  <image href="https://tracker.example/pixel.png" width="1" height="1"/>
  <a href="javascript:alert(1)"><rect width="5" height="5"/></a>
  <path class="cls-1" d="M0 0h240v80H0z" onclick="steal()" style="fill:url(#g)"/>
  <rect width="10" height="10" fill="url(https://evil.example/x)" style="background:url(//evil.example)"/>
  <use xlink:href="#g"/><use href="https://evil.example/sprite.svg#a"/>
  <text x="10" y="40" font-family="Inter">Acme</text>
  <set attributeName="href" to="javascript:alert(1)"/>
</svg>"""


def test_sanitize_keeps_drawing_and_strips_active_content():
    clean, width, height = svg.sanitize(LOGO)
    text = clean.decode()
    assert (width, height) == (240, 80)
    assert text.startswith("<svg") and 'xmlns="http://www.w3.org/2000/svg"' in text
    for kept in (".cls-1{fill:#e4572e}", 'd="M0 0h240v80H0z"', "fill:url(#g)", 'xlink:href="#g"', ">Acme</text>",
                 "linearGradient"):
        assert kept in text, kept
    for gone in ("script", "onload", "onclick", "alert", "evil.example", "tracker", "foreignObject", "iframe",
                 "inkscape", "<image", "<a ", "<set", "Generator", "javascript"):
        assert gone not in text, gone


@pytest.mark.parametrize("data, message", [
    (b'<!DOCTYPE svg [<!ENTITY a "aaaa">]><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1">&a;</svg>',
     "DOCTYPE"),
    (b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="1" height="1"/></svg>', "viewBox"),
    (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"><rect></svg>', "valid SVG"),
    (b'<html><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"/></html>', "valid SVG"),
    (b'<svg viewBox="0 0 1 1"/>', "valid SVG"),  # no SVG namespace
    (b'\xff\xfe<\x00s\x00v\x00g\x00', "UTF-8"),
])
def test_sanitize_rejects(data, message):
    with pytest.raises(ValidationError) as exc:
        svg.sanitize(data)
    assert message in " ".join(exc.value.messages)


def test_style_element_with_external_reference_is_dropped():
    data = (b'<svg xmlns="http://www.w3.org/2000/svg" width="32px" height="16">'
            b'<style>@import url(https://evil.example/x.css);</style><circle r="4"/></svg>')
    clean, width, height = svg.sanitize(data)
    assert (width, height) == (32, 16)
    assert b"evil" not in clean and b"<style" not in clean and b'viewBox="0 0 32 16"' in clean


@pytest.mark.django_db
def test_covers_stay_raster_only_but_sponsor_logos_accept_svg(client):
    upload = SimpleUploadedFile("logo.svg", LOGO, content_type="image/svg+xml")
    with pytest.raises(ValidationError):
        covers.create_cover(upload)
    image = covers.create_cover(upload, allow_svg=True)
    assert image.content_type == "image/svg+xml" and image.path.endswith(".svg")
    assert (image.width, image.height) == (240, 80)
    resp = client.get(image.path)
    assert resp.status_code == 200 and resp["Content-Type"] == "image/svg+xml"
    assert resp["Content-Security-Policy"] == "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    assert resp["X-Content-Type-Options"] == "nosniff"
    assert b"script" not in resp.content
    assert client.get(image.path[:-3] + "png").status_code == 404
    with pytest.raises(ValidationError) as exc:
        covers.create_cover(SimpleUploadedFile("x.gif", b"GIF89a....", content_type="image/gif"), allow_svg=True)
    assert "SVG" in exc.value.messages[0]


@pytest.mark.django_db
def test_studio_sponsor_form_accepts_svg_logo(django_user_model):
    editor = client_for(user_with(django_user_model, "ed", "Editor"))
    page = editor.get("/studio/sponsors/").content.decode()
    assert "image/svg+xml" in page
    upload = SimpleUploadedFile("logo.svg", LOGO, content_type="image/svg+xml")
    resp = editor.post("/studio/sponsors/", {"kind": "sponsor", "name": "Acme", "slug": "acme", "logo_dark_upload": upload})
    assert resp.status_code == 302, resp.content.decode()[:2000]
    sponsor = Sponsor.objects.get(slug="acme")
    assert sponsor.logo_dark_image.content_type == "image/svg+xml"
    bad = SimpleUploadedFile("logo.svg", b'<svg xmlns="http://www.w3.org/2000/svg"/>', content_type="image/svg+xml")
    resp = editor.post("/studio/sponsors/", {"kind": "sponsor", "name": "Beta", "slug": "beta", "logo_upload": bad})
    assert resp.status_code == 400 and "viewBox" in resp.content.decode()
    assert not Sponsor.objects.filter(slug="beta").exists()
