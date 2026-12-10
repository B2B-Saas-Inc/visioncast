# Sync a VisionCast occurrence with Luma

VisionCast owns event details; guests can join on either side. Each enabled VisionCast occurrence gets its own Luma event, including each date of a recurring series. The integration starts **off**. It syncs when someone chooses **Sync now** in the studio or the `sync_luma` management command runs; there is no webhook, installed schedule, or dependency on Luma in the registration request path.

## Set up in the studio

1. An Administrator opens **Connect › Luma**, enters the calendar ID (`cal-…`) and a calendar API key, and saves. The key is encrypted with `INTEGRATION_MASTER_KEY`, never shown again, and a new calendar ID needs its own key. Organization-wide keys are not supported.
2. **Check connection** asks Luma which calendar the key belongs to. It changes nothing on Luma.
3. On a session's page, the **Luma event** panel offers **Sync to Luma**. That switches the session on and runs the first sync: it creates the Luma event and exchanges guests. **Sync now** runs it again; **Stop syncing** switches it off and leaves the Luma event and its guests in place. Editors and Administrators can do this; Analysts only see it.
4. The panel and the Luma settings page show each session's last result or error. If a run is interrupted, the session is locked until an Administrator checks Luma and chooses **Unlock**.
5. After a session is cancelled in VisionCast, the panel asks for the Luma event ID before cancelling it on Luma.

The `LUMA_API_KEY`, `LUMA_CALENDAR_ID` and `LUMA_OCCURRENCE_IDS` settings below still work. A calendar saved in the studio takes their place; sessions listed in `LUMA_OCCURRENCE_IDS` stay switched on alongside those switched on in the studio.

## Try it without a key

Use the normal VisionCast test environment. `python -m pytest tests/test_luma.py` uses an in-memory fake calendar. To preview an existing occurrence, apply the normal Django migrations to your local database, put its UUID in `LUMA_OCCURRENCE_IDS`, and run:

```sh
python manage.py sync_luma <occurrence-uuid>
```

Without `--apply`, the command does not contact Luma or change either system. It describes the planned operation, not a live guest diff. An occurrence outside the allowlist returns `disabled` even with `--apply`.

## First live check, once a key is available

1. Use a **test calendar** with Luma API access, an unlisted free occurrence without a seat limit, and synthetic attendees. Use a form that accepts email and name without additional required answers. Review both calendars’ notification and data-retention settings before using real guests.
2. Configure `LUMA_API_KEY` via the server's secret store, `LUMA_CALENDAR_ID` to the expected `cal-…` ID, and `LUMA_OCCURRENCE_IDS` to a comma-separated list of approved UUIDs. Do not put the key in a URL, client app, command line, or checked-in env file. Organization-wide keys are not supported. If native vendor hosts require an explicit allowlist, permit `public-api.luma.com`.
3. Preview, then run `python manage.py sync_luma <occurrence-uuid> --apply` when authorized. The first run creates a new Luma event; it does not adopt an existing event by title. Use an interval scheduler **only after** the calendar and guest round-trip are verified. Schedule one command per occurrence; do not overlap runs or put a cancellation confirmation in a scheduled job.
4. Change the title or date in VisionCast; join once on each side. Run again and verify one registration per attendee on each side. Luma processes guest adds asynchronously: `exported` means submitted, not confirmed. On a subsequent poll, verify the guest appears. Watch `needs_review` for refused registrations or provider-skipped adds. Remove the occurrence UUID to stop future runs; disabling does not delete events, guests, or stored links.

## What moves

| Direction | Behaviour |
| --- | --- |
| VisionCast → Luma event | Creates and updates public title, summary, start/end, timezone, registration-open flag, visibility, and the managed waiting-room entrance when enabled. Unlisted maps to private. Raw conference URLs, identity tokens, and private notes are not sent. An unchanged event is not rewritten. Make edits on VisionCast: there is no inbound event-edit sync or remote drift repair. |
| Luma → VisionCast guest | Imports approved guests via normal registration checks. Sends email and available names through the normalizer; does not invent form answers, consent, or payment. Existing registrations are matched, not overwritten or reactivated. Normal VisionCast registration outbox behaviour applies. |
| VisionCast → Luma guest | Adds registered guests using email and available name. No phone, consent history, or custom profile fields. Does not promote pending, waitlisted or declined Luma guests, and does not request a guest-add email. Luma calendar reminders and push notifications are separate. |
| Cancellation | Cancel the occurrence in VisionCast first. A normal run reports the linked event ID without cancelling it. After organizer review, `python manage.py sync_luma <occurrence-uuid> --apply --confirm-cancel <exact-luma-event-id>` requests a fresh token and cancels that free Luma event. **Luma notifies guests and cancellation cannot be undone.** Paid cancellations are refused. |

This is a join sync, not a two-way guest status, deletion, consent, or profile-edit sync. No paid tickets, shared capacity, or existing-event migration. Do not add pricing or capacity in either system while linked. Switching an already-published event to draft stops sync; it does not unpublish the existing Luma event. Handle privacy requests in both systems.

## Interrupted or uncertain writes

A durable busy flag prevents two runs from creating duplicates. If the command asks for reconciliation, stop scheduling it. Check that no process is still running, compare the linked occurrence and calendar against the actual event and guest list, and resolve any ambiguous creation, addition, or cancellation before an operator repairs the local binding and releases the flag. Do not clear it or repeat a POST on timeout alone. If someone was erased before an asynchronous export was matched, resolve the Luma privacy request and the pending link before resuming imports.

**API sources:** [Luma developer documentation](https://docs.luma.com/), [published OpenAPI contract](https://public-api.luma.com/openapi.json). Contract reviewed 2026-12-07 UTC: calendar key scope; event create/update; cancellation request and confirmation; paginated guest list and asynchronous guest add. Offline tests do not establish live calendar permissions, delivery timing, notification behaviour, or rate limits.
