from botocore.exceptions import BotoCoreError, ClientError
from django.core.management.base import BaseCommand, CommandError

from photonix.storage.crypto import AgeError, StorageNotConfigured
from photonix.storage.integrity import SHOW_FIRST
from photonix.storage.library import StorageError
from photonix.storage.migrate import MigrationAborted, Migrator

from ._storage_helpers import NoAbbrevMixin, get_library, get_location


class Command(NoAbbrevMixin, BaseCommand):
    help = (
        'Move a library\'s files to object storage, to a local directory (--to local:/dir), or to another '
        'storage location; --to local alone backs out files this command moved but did not finish. '
        'File by file and resumable: run it again after an interruption. Nothing is removed unless '
        '--delete-source is given, and then each source only after its copy is verified and durable; '
        'bucket objects are moved to the library\'s quarantine, not deleted, and stay recoverable until '
        'storage_fsck --purge-quarantine-older-than removes them. '
        'Tags and analysis are not touched.'
    )

    def add_arguments(self, parser):
        parser.add_argument('library', help='Library id or name')
        parser.add_argument('--to', required=True, dest='to',
                            help='A storage location id or name, local:/absolute/directory, or local '
                                 '(back out unfinished local-to-remote moves)')
        parser.add_argument('--delete-source', action='store_true',
                            help='Remove each source file once its copy is verified; bucket objects go to the '
                                 'quarantine (recoverable until storage_fsck --purge-quarantine-older-than)')
        parser.add_argument('--abandon-old-location', action='store_true',
                            help='Forget the old storage location an unfinished remote to remote move recorded (it is '
                                 'gone or cannot be reached). Nothing is deleted there and the old copies are never '
                                 'moved to quarantine; needs --yes')
        parser.add_argument('--yes', action='store_true', help='Confirm --abandon-old-location')
        parser.add_argument('--dry-run', action='store_true',
                            help='Print counts and bytes and change nothing')

    def handle(self, *args, **options):
        library = get_library(options['library'])
        to = options['to']
        if options['yes'] and not options['abandon_old_location']:
            raise CommandError('--yes only applies with --abandon-old-location')
        if options['abandon_old_location'] and not options['yes']:
            raise CommandError('--abandon-old-location forgets where the old copies are; add --yes to confirm')
        say = lambda m: self.stdout.write(m)  # noqa: E731
        if to == 'local':
            migrator = Migrator(library, backout=True, delete_source=options['delete_source'], say=say,
                                abandon_old_location=options['abandon_old_location'])
        elif to.startswith('local:'):
            directory = to[len('local:'):]
            if not directory.startswith('/'):
                raise CommandError('local: needs an absolute directory, e.g. local:/data/photos')
            migrator = Migrator(library, target_dir=directory, delete_source=options['delete_source'], say=say,
                                abandon_old_location=options['abandon_old_location'])
        else:
            migrator = Migrator(library, target_location=get_location(to), delete_source=options['delete_source'],
                                say=say, abandon_old_location=options['abandon_old_location'])

        if options['dry_run']:
            self.stdout.write('Dry run: nothing will be changed')
            for line in migrator.plan():
                self.stdout.write(line)
            return

        try:
            report = migrator.run()
        except MigrationAborted as e:
            if e.report is not None:
                self._summary(e.report, options)
            raise CommandError(f'Migration stopped: {e}')
        except (StorageNotConfigured, AgeError, StorageError) as e:
            raise CommandError(f'Migration stopped: {e}')
        except (ClientError, BotoCoreError) as e:
            raise CommandError(f'Migration stopped: the storage provider answered with an error '
                               f'({type(e).__name__}: {str(e)[:300]}). Fix the cause and run the same command again')
        except OSError as e:
            raise CommandError(f'Migration stopped: {type(e).__name__}: {e}')

        self._summary(report, options)
        if report.failures:
            raise CommandError(f'{len(report.failures)} problem(s); fix them and run the command again')

    def _summary(self, report, options):
        self.stdout.write(f'Moved {report.moved} file(s) ({report.bytes} bytes); '
                          f'{report.already} already at the destination')
        if report.backed_out:
            self.stdout.write(f'Backed out to local files: {report.backed_out}')
        if options['delete_source']:
            self.stdout.write(f'Sources removed: {report.sources_deleted}; kept: {report.sources_kept}')
        for text in report.collisions[:SHOW_FIRST]:
            self.stdout.write(f'Name collision: {text}')
        if len(report.collisions) > SHOW_FIRST:
            self.stdout.write(f'  ... and {len(report.collisions) - SHOW_FIRST} more collision(s)')
        for note in report.notes[:SHOW_FIRST]:
            self.stdout.write(f'Note: {note}')
        for item in report.pending[:SHOW_FIRST]:
            self.stdout.write(f'Pending: {item}')
        if report.failures:
            self.stdout.write(f'Failures: {len(report.failures)}')
            for item in report.failures[:SHOW_FIRST]:
                self.stdout.write(f'  {item}')
            if len(report.failures) > SHOW_FIRST:
                self.stdout.write(f'  ... and {len(report.failures) - SHOW_FIRST} more')
