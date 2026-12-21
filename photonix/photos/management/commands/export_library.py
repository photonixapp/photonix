from django.core.management.base import BaseCommand, CommandError

from photonix.storage.crypto import AgeError, StorageNotConfigured
from photonix.storage.integrity import SHOW_FIRST, export_library
from photonix.storage.library import StorageError, is_remote_library

from ._storage_helpers import NoAbbrevMixin, get_library


class Command(NoAbbrevMixin, BaseCommand):
    help = ('Fetch and decrypt every original of a remote library into a directory, checking each '
            'against its sha256. Resumable; never deletes or overwrites anything.')

    def add_arguments(self, parser):
        parser.add_argument('library', help='Library id or name')
        parser.add_argument('--to', required=True, help='Directory to write into')

    def handle(self, *args, **options):
        library = get_library(options['library'])
        if not is_remote_library(library):
            raise CommandError(f'Library {library.name!r} has no object storage attached')
        try:
            report = export_library(library, options['to'], progress=lambda m: self.stdout.write(m))
        except (StorageNotConfigured, AgeError, StorageError) as e:
            raise CommandError(f'Export failed: {e}')
        except OSError as e:
            raise CommandError(f'Export failed: {e}')
        self.stdout.write(f'Exported {report.written} file(s) ({report.bytes} bytes), '
                          f'{report.skipped} already present and matching'
                          + (f', {report.redirected} with an unsafe stored path placed under _unsafe-paths/'
                             if report.redirected else '')
                          + (f', {report.local_copied} local file(s) copied under _local/' if report.local_copied else '')
                          + (f', {report.collisions} name collision(s) placed under _collisions/' if report.collisions else ''))
        if report.failures:
            self.stdout.write(f'Failures: {len(report.failures)}')
            for item in report.failures[:SHOW_FIRST]:
                self.stdout.write(f'  {item}')
            if len(report.failures) > SHOW_FIRST:
                self.stdout.write(f'  ... and {len(report.failures) - SHOW_FIRST} more')
            raise CommandError(f'{len(report.failures)} file(s) could not be exported')
