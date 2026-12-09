"""What was promised to a sponsor on an event, and whether it happened (docs/sponsors.md).

Studio and management API writes both go through ``save`` and ``delete`` here, so they share the
validation and the audit entries. ``delivered_at`` is set when a deliverable becomes delivered and
cleared when it stops being delivered. The sponsor's report shows each deliverable's title, kind,
status, due date, delivery date and proof link; never the notes.
"""
from django import forms
from django.utils import timezone

from webinars.audit import audit
from webinars.models import SponsorDeliverable
from webinars.sponsors import SponsorErrors, _check_https, _errors

MAX_PER_SPONSOR = 50


class DeliverableForm(forms.ModelForm):
    class Meta:
        model = SponsorDeliverable
        fields = ("title", "kind", "status", "due_on", "proof_url", "notes", "position")

    def clean(self):
        data = super().clean()
        _check_https(self, "proof_url")
        if "title" in data:
            data["title"] = (data["title"] or "").strip()
            if not data["title"]:
                self.add_error("title", "Give it a short title.")
        return data


def _data(item):
    return {"title": item.title, "kind": item.kind, "status": item.status, "due_on": item.due_on,
            "proof_url": item.proof_url, "notes": item.notes, "position": item.position}


def save(es, values, *, instance=None, user=None, api_key=None):
    """Create (``instance`` None) or change a deliverable. ``values`` uses model field names and may
    be partial when changing. Raises ``SponsorErrors``."""
    if instance is None:
        if es.deliverables.count() >= MAX_PER_SPONSOR:
            raise SponsorErrors({"title": [f"A sponsor can have at most {MAX_PER_SPONSOR} deliverables per event."]})
        data = {"kind": SponsorDeliverable.Kind.OTHER, "status": SponsorDeliverable.Status.PLANNED, "position": 0,
                "proof_url": "", "notes": "", **values}
        form = DeliverableForm(data=data, instance=SponsorDeliverable(event_sponsor=es))
    else:
        form = DeliverableForm(data={**_data(instance), **values}, instance=instance)
    if not form.is_valid():
        raise SponsorErrors(_errors(form))
    item = form.save(commit=False)
    delivered = item.status == SponsorDeliverable.Status.DELIVERED
    if delivered and item.delivered_at is None:
        item.delivered_at = timezone.now()
    elif not delivered:
        item.delivered_at = None
    created = item._state.adding
    item.save()
    audit("sponsor_deliverable.added" if created else "sponsor_deliverable.saved", user=user, api_key=api_key, obj=item,
          event_sponsor_id=str(es.pk), status=item.status)
    return item


def delete(item, *, user=None, api_key=None):
    pk, es_id = item.pk, item.event_sponsor_id
    item.delete()
    audit("sponsor_deliverable.removed", user=user, api_key=api_key, deliverable_id=str(pk), event_sponsor_id=str(es_id))


def summary(es):
    """``{"total", "delivered", "waived", "open", "overdue"}`` for one sponsor on an event."""
    today = timezone.localdate()
    out = {"total": 0, "delivered": 0, "waived": 0, "open": 0, "overdue": 0}
    for item in es.deliverables.all():
        out["total"] += 1
        if item.status == SponsorDeliverable.Status.DELIVERED:
            out["delivered"] += 1
        elif item.status == SponsorDeliverable.Status.WAIVED:
            out["waived"] += 1
        else:
            out["open"] += 1
            if item.due_on and item.due_on < today:
                out["overdue"] += 1
    return out


def _iso(dt):
    return dt.astimezone(timezone.get_fixed_timezone(0)).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def serialize(item, *, private=True):
    data = {
        "id": str(item.pk),
        "title": item.title,
        "kind": item.kind,
        "status": item.status,
        "dueOn": item.due_on.isoformat() if item.due_on else None,
        "deliveredAt": _iso(item.delivered_at),
        "proofUrl": item.proof_url or None,
        "position": item.position,
    }
    if private:
        data["eventSponsorId"] = str(item.event_sponsor_id)
        data["notes"] = item.notes
    return data
