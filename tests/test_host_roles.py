"""Speakers labelled as hosts or guests: studio, management API, public API, webhooks and MCP."""
import pytest
from django.contrib.auth.models import Group
from django.test import Client

from tests.conftest import make_api_key, make_event, make_form, make_occurrence
from tests.test_management_api import BASE, call
from tests.test_mcp import rpc
from webinars import outbox
from webinars.models import Host

pytestmark = pytest.mark.django_db


def _studio(django_user_model, role="Administrator"):
    user = django_user_model.objects.create_user(role.lower(), f"{role}@example.com", "pw-Quiet-Harbor-7")
    user.groups.add(Group.objects.get(name=role))
    c = Client()
    c.force_login(user)
    return c


def test_new_speakers_default_to_host():
    assert Host.objects.create(name="Ada", slug="ada").role == "host"


def test_studio_adds_a_guest_and_changes_them_to_host(django_user_model):
    c = _studio(django_user_model)
    page = c.get("/studio/hosts/")
    assert b'name="host-role"' in page.content
    resp = c.post("/studio/hosts/", {"kind": "host", "host-name": "Grace Hopper", "host-slug": "grace", "host-role": "guest"})
    assert resp.status_code == 302
    assert Host.objects.get(slug="grace").role == "guest"
    listing = c.get("/studio/hosts/").content.decode()
    assert "Grace Hopper" in listing and ">Guest</span>" in listing

    edit = c.get("/studio/hosts/grace/").content.decode()
    assert '<option value="guest" selected>' in edit
    resp = c.post("/studio/hosts/grace/", {"host-name": "Grace Hopper", "host-slug": "grace", "host-role": "host"})
    assert resp.status_code == 302 and Host.objects.get(slug="grace").role == "host"


def test_studio_rejects_an_unknown_role(django_user_model):
    c = _studio(django_user_model)
    resp = c.post("/studio/hosts/", {"kind": "host", "host-name": "X", "host-slug": "x", "host-role": "producer"})
    assert resp.status_code == 400 and not Host.objects.filter(slug="x").exists()


def test_event_editor_labels_guests(django_user_model):
    Host.objects.create(name="Grace Hopper", slug="grace", role="guest")
    event = make_event(make_form(), slug="ev")
    page = _studio(django_user_model).get(f"/studio/events/{event.pk}/").content.decode()
    assert "Hosts and guests" in page and ">Guest</span>" in page


def test_management_api_reads_and_writes_role(client):
    key = make_api_key(("content_write",), name="cms")
    created = call(client, "POST", f"{BASE}/hosts", key, {"name": "Ada", "slug": "ada"})
    assert created.status_code == 201 and created.json()["role"] == "host"
    guest = call(client, "POST", f"{BASE}/hosts", key, {"name": "Grace", "slug": "grace", "role": "guest"})
    assert guest.status_code == 201 and guest.json()["role"] == "guest"
    patched = call(client, "PATCH", f"{BASE}/hosts/ada", key, {"role": "guest"})
    assert patched.status_code == 200 and patched.json()["role"] == "guest"
    # A PATCH that leaves the role out keeps it.
    assert call(client, "PATCH", f"{BASE}/hosts/ada", key, {"title": "Analyst"}).json()["role"] == "guest"
    bad = call(client, "PATCH", f"{BASE}/hosts/ada", key, {"role": "producer"})
    assert bad.status_code == 400 and Host.objects.get(slug="ada").role == "guest"


def test_public_event_lists_each_speaker_role(client):
    event = make_event(make_form(), slug="pub")
    event.hosts.add(Host.objects.create(name="Ada", slug="ada"), Host.objects.create(name="Grace", slug="grace", role="guest"))
    hosts = {h["slug"]: h["role"] for h in client.get("/api/v1/events/pub").json()["hosts"]}
    assert hosts == {"ada": "host", "grace": "guest"}


def test_webhook_snapshot_carries_role():
    event = make_event(make_form(), slug="hook")
    event.hosts.add(Host.objects.create(name="Grace", slug="grace", role="guest"))
    occ = make_occurrence(event)
    group = outbox._event_group(occ, include_private_links=False)
    assert group["hosts"][0]["role"] == "guest"


def test_mcp_create_host_takes_role(client):
    key = make_api_key(("public_read", "content_write"), name="agent")
    tools = rpc(client, key, "tools/list", {}).json()["result"]["tools"]
    schema = next(t for t in tools if t["name"] == "create_host")["inputSchema"]
    assert schema["properties"]["role"]["enum"] == ["host", "guest"]
    resp = rpc(client, key, "tools/call", {"name": "create_host",
                                          "arguments": {"name": "Grace", "slug": "grace", "role": "guest"}})
    assert resp.status_code == 200 and Host.objects.get(slug="grace").role == "guest"


def test_openapi_documents_role(client):
    spec = client.get("/api/v1/openapi.json").json()
    schemas = spec["components"]["schemas"]
    assert schemas["Host"]["properties"]["role"]["enum"] == ["host", "guest"]
    assert schemas["HostInput"]["properties"]["role"]["enum"] == ["host", "guest"]
    assert schemas["PublicHost"]["properties"]["role"]["enum"] == ["host", "guest"]
