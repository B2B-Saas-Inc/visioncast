"""Reconcile one explicitly enabled occurrence against its calendar. No background activation."""
import hashlib
import json
import re
from urllib.parse import urlencode

from django.conf import settings
from django.db import transaction

from webinars.calendar_links import room_link
from webinars.hosting import base
from webinars.models import LumaEventLink, LumaGuestLink, Occurrence, Registration
from webinars.normalization import FieldError, email_key, normalize_email
from webinars.payments import effective_price
from webinars.registration import register

HOST = 'public-api.luma.com'


class SyncError(Exception):
    """Safe for operator output; never includes response bodies, PII or credentials."""


class Uncertain(SyncError):
    """May have written to Luma. Keep the durable single-run guard until reviewed."""


def _event_fields(occ):
    fields = dict(name=occ.event.public_title, description_md=occ.event.summary,
                  start_at=occ.starts_at.isoformat(), end_at=occ.ends_at.isoformat(), timezone=occ.timezone,
                  registration_open=occ.registration_open,
                  visibility='public' if occ.event.visibility == 'public' else 'private')
    # Only the managed attendee entrance, never the underlying private conference URL.
    fields['meeting_url'] = room_link(occ) or ''
    return fields


def _guests(call, event_id):
    # Finish pagination before making any absence-based decisions about whom to export.
    query = {'event_id': event_id, 'pagination_limit': 50}
    cursors, guests = set(), {}
    for _ in range(200):
        page = call('events/guests/list', query=query)
        if not isinstance(page.get('entries'), list) or type(page.get('has_more')) is not bool:
            raise SyncError('Invalid guest list')
        for row in page['entries']:
            if not isinstance(row, dict) or not _id(row.get('id')) or not row.get('approval_status'):
                raise SyncError('Invalid guest entry')
            try:
                key = email_key(normalize_email(row.get('user_email')))
            except FieldError:
                raise SyncError('Guest list contains an invalid email; no guest sync performed') from None
            if key in guests and guests[key]['id'] != row['id']:
                raise SyncError('Ambiguous guest identity')
            guests[key] = row
        if not page['has_more']:
            return guests
        cursor = page.get('next_cursor')
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise SyncError('Invalid guest pagination cursor')
        cursors.add(cursor)
        query['pagination_cursor'] = cursor
    raise SyncError('Guest list page limit exceeded')


def _id(value):
    return isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', value)


@transaction.atomic
def _import(link, key, guest):
    if LumaGuestLink.objects.filter(event_link=link, guest_id=guest['id']).exists():
        return 'matched'
    # Serialize with normal registrations and price changes before using the free path.
    occ = Occurrence.objects.select_related('event', 'event__form_version').select_for_update().get(pk=link.pk)
    if effective_price(occ):
        raise SyncError('Paid events are not supported')
    reg = occ.registrations.filter(person__email_key=key).first()
    imported = reg is None
    if imported:
        profile = {'email': guest['user_email'], 'firstName': guest.get('user_first_name'),
                   'lastName': guest.get('user_last_name'), 'name': guest.get('user_name')}
        idem = hashlib.sha256(f'{link.event_id}:{guest["id"]}'.encode()).hexdigest()
        result = register(payload=dict(schemaVersion='1', occurrenceId=str(occ.pk),
                                       formVersion=occ.event.form_version.version, idempotencyKey=f'luma:{idem}',
                                       profile=profile), capability=None, api_key=None)
        if result.status_code not in (200, 201):
            return 'needs_review'
        reg = occ.registrations.get(person__email_key=key)
    record, created = LumaGuestLink.objects.get_or_create(registration=reg, defaults=dict(event_link=link, guest_id=guest['id']))
    if not created and not record.guest_id:
        record.guest_id = guest['id']
        record.save(update_fields=['guest_id'])
    return 'imported' if imported else 'matched'


def _sync_guests(link, call):
    if LumaGuestLink.objects.filter(event_link=link, guest_id=None, registration__person__erased_at__isnull=False).exists():
        raise SyncError('Unresolved Luma export for an erased person; reconcile before importing guests')
    remote = _guests(call, link.event_id)
    counts = dict(imported=0, exported=0, needs_review=0, matched=0)
    for key, guest in remote.items():
        if guest['approval_status'] == 'approved':
            counts[_import(link, key, guest)] += 1
    regs = Registration.objects.filter(occurrence_id=link.pk, status='registered', person__erased_at=None,
                                       lumaguestlink__isnull=True).select_related('person')
    for reg in regs.iterator():
        person = reg.person
        if not person.email_key or person.email_key in remote:
            continue  # includes waitlisted, declined and pending guests; never promote them
        profile = reg.submitted_profile or {}
        name = (person.name or ' '.join(filter(None, [person.first_name, person.last_name]))) if reg.identity_verified else profile.get('name')
        result = call('events/guests/add', dict(event_id=link.event_id, send_email=False,
                                               guests=[dict(email=person.email, name=name or None)]))
        if not isinstance(result.get('skipped'), list):
            raise Uncertain('Unknown guest-add result; reconcile before retry')
        LumaGuestLink.objects.create(registration=reg, event_link=link)
        counts['needs_review' if result['skipped'] else 'exported'] += 1
    return ', '.join(f'{k}={v}' for k, v in counts.items())


def sync(occurrence_id, *, apply=False, confirm_cancel='', transport=None):
    if str(occurrence_id) not in settings.LUMA_OCCURRENCE_IDS:
        return 'disabled'
    occ = Occurrence.objects.select_related('event').get(pk=occurrence_id)
    link = LumaEventLink.objects.filter(pk=occ.pk).first()
    if link and link.busy:
        raise SyncError('Sync already running or interrupted: reconcile before retry')
    if link and link.cancelled:
        return 'already cancelled'
    if occ.status == 'cancelled':
        if not link or not link.event_id:
            return 'cancelled locally; no Luma event'
        if confirm_cancel != link.event_id:
            return f'cancellation requires organizer confirmation for {link.event_id}'
    elif occ.status != 'scheduled' or occ.event.visibility == 'draft':
        return 'skipped: not a published, scheduled occurrence'
    elif effective_price(occ) or occ.capacity is not None:
        raise SyncError('Only free events without a seat limit are supported')
    if not apply:
        return 'dry run: ' + ('cancel' if occ.status == 'cancelled' else 'sync linked event and guests' if link and link.event_id else 'create event and sync guests')
    if not settings.LUMA_API_KEY or not settings.LUMA_CALENDAR_ID:
        raise SyncError('Luma configuration missing: calendar ID and API key required')

    def call(path, data=None, *, query=None):
        url = f'https://{HOST}/v1/{path}' + ('?' + urlencode(query) if query else '')
        try:
            return base.send(transport or base.default_transport, {HOST}, path, 'POST' if data is not None else 'GET',
                             url, json_body=data, headers={'x-luma-api-key': settings.LUMA_API_KEY}, side_effect=data is not None)
        except base._Stop as exc:
            error = Uncertain if exc.outcome.kind == 'unknown' else SyncError
            raise error(exc.outcome.error) from None

    calendar = settings.LUMA_CALENDAR_ID
    scope = call('api-keys/get-self').get('scope') or {}
    if scope.get('type') != 'calendar' or (scope.get('calendar') or {}).get('id') != calendar:
        raise SyncError('Calendar key scope does not match configuration')
    link, _ = LumaEventLink.objects.get_or_create(occurrence=occ, defaults={'calendar_id': calendar})
    if link.calendar_id != calendar:
        raise SyncError('Linked event belongs to another calendar')
    if not LumaEventLink.objects.filter(pk=link.pk, busy=False).update(busy=True):
        raise SyncError('Sync already running: reconcile before retry')
    try:
        link.refresh_from_db()
        occ.refresh_from_db()
        result = _run_locked(link, occ, call, confirm_cancel)
    except Uncertain:
        raise  # Also leave guarded on process death or unexpected local persistence failure.
    except SyncError:
        LumaEventLink.objects.filter(pk=link.pk).update(busy=False)
        raise
    LumaEventLink.objects.filter(pk=link.pk).update(busy=False)
    return result


def _run_locked(link, occ, call, confirm_cancel):
    if link.cancelled:
        return 'already cancelled'
    if occ.status == 'cancelled':
        if not link.event_id or confirm_cancel != link.event_id:
            return 'cancellation requires organizer confirmation'
        check = call('events/cancel/request', dict(event_id=link.event_id))
        if check.get('is_paid') is not False or not check.get('cancellation_token'):
            raise SyncError('Paid or unverified cancellation must be reviewed in Luma')
        call('events/cancel', dict(event_id=link.event_id, cancellation_token=check['cancellation_token']))
        link.cancelled = True
        link.save(update_fields=['cancelled'])
        return 'cancelled'
    if occ.status != 'scheduled' or occ.event.visibility == 'draft' or effective_price(occ) or occ.capacity is not None:
        raise SyncError('Occurrence is no longer eligible')
    fields = _event_fields(occ)
    digest = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
    if not link.event_id:
        create = {k: v for k, v in fields.items() if k != 'meeting_url' or v}
        result = call('events/create', {**create, 'show_guest_list': False})
        if not _id(result.get('id')):
            raise Uncertain('Missing created event ID; reconcile before retry')
        link.event_id = result['id']
    elif digest != link.details_hash:
        call('events/update', dict(event_id=link.event_id, suppress_email=True, **fields))
    if digest != link.details_hash:
        link.details_hash = digest
        link.save(update_fields=['event_id', 'details_hash'])
    return _sync_guests(link, call)
