import uuid

from django.core.management.base import BaseCommand, CommandError

from webinars import linkedin
from webinars.models import Occurrence


class Command(BaseCommand):
    help = ("Sync the LinkedIn Events app (docs/linkedin.md): update every opted-in upcoming session's company page "
            "event and import new LinkedIn RSVPs. Run it on a schedule (e.g. every 15 minutes).")

    def add_arguments(self, parser):
        parser.add_argument("--occurrence", type=uuid.UUID, help="Only this session's event (preview unless --apply).")
        parser.add_argument("--apply", action="store_true", help="With --occurrence: contact LinkedIn and apply changes.")
        parser.add_argument("--confirm-remove", metavar="LINKEDIN_EVENT_ID", default="",
                            help="With --occurrence of a cancelled session: delete this exact event's post on LinkedIn.")
        parser.add_argument("--leads-only", action="store_true", help="Only import RSVPs.")
        parser.add_argument("--events-only", action="store_true", help="Only update events.")

    def handle(self, occurrence, apply, confirm_remove, leads_only, events_only, **options):
        try:
            if occurrence:
                return linkedin.sync_event(occurrence, apply=apply, confirm_remove=confirm_remove)
            app = linkedin.configured_app()
            lines = []
            if not leads_only and linkedin.ready(app, "events"):
                for occ_id, result in linkedin.sync_all_events().items():
                    lines.append(f"event {occ_id}: {result}")
            if not events_only:
                lines.append("rsvps: " + linkedin.sync_leads())
            return "\n".join(lines)
        except Occurrence.DoesNotExist:
            raise CommandError("Occurrence not found") from None
        except linkedin.LinkedInError as exc:
            raise CommandError(str(exc)) from None
