import uuid

from django.core.management.base import BaseCommand, CommandError

from webinars.luma import SyncError, sync
from webinars.models import Occurrence


class Command(BaseCommand):
    help = 'Preview (default) or reconcile one explicitly enabled occurrence with Luma.'

    def add_arguments(self, parser):
        parser.add_argument('occurrence_id', type=uuid.UUID)
        parser.add_argument('--apply', action='store_true', help='Contact the configured calendar and apply changes.')
        parser.add_argument('--confirm-cancel', metavar='LUMA_EVENT_ID', default='',
                            help='Organizer confirmation: permanently cancel this exact free Luma event and notify guests.')

    def handle(self, occurrence_id, apply, confirm_cancel, **options):
        try:
            return sync(occurrence_id, apply=apply, confirm_cancel=confirm_cancel)
        except Occurrence.DoesNotExist:
            raise CommandError('Occurrence not found') from None
        except SyncError as exc:
            raise CommandError(str(exc)) from None
