from django.core.management.base import BaseCommand, CommandError

from photonix.storage.backends import BucketUnreachable
from photonix.storage.crypto import AgeError, StorageNotConfigured
from photonix.storage.integrity import (ORPHAN_GRACE, QUARANTINE_MIN_DAYS, SHOW_FIRST, STUCK_AFTER, QuarantineError, fsck,
                                        purge_quarantine)
from photonix.storage.library import StorageError, is_remote_library

from ._storage_helpers import NoAbbrevMixin, get_library, get_location


TITLES = {
    'missing': 'Objects missing from the bucket',
    'missing_derivative': 'Derivatives missing from the bucket',
    'size_mismatch': 'Objects whose size differs from the database',
    'stuck': 'Rows stuck in S or U',
    'orphan': 'Orphan objects (no database row refers to them)',
    'in_manifest': 'Objects in a manifest but not in the database (the database may have been restored; never quarantined)',
    'unrecognised': 'Unrecognised objects under the library prefix',
    'corrupt': 'Originals that fail the deep check',
    'unreadable': 'Originals that could not be read',
}


class Command(NoAbbrevMixin, BaseCommand):
    help = ('Compare a remote library\'s bucket with the database and report problems. '
            'Never changes the database. Exits non-zero when anything is wrong.')

    def add_arguments(self, parser):
        parser.add_argument('library', help='Library id or name')
        parser.add_argument('--deep', action='store_true',
                            help='Download, decrypt and hash every original against its sha256')
        parser.add_argument('--delete-orphans', action='store_true',
                            help='Quarantine (move to <library id>/quarantine/<date>/, recoverable until purged) orphan objects older than 24 hours that no manifest lists and that an earlier usable manifest proves orphaned (dry run unless --yes; every manifest must be readable)')
        parser.add_argument('--include-manifest-listed', action='store_true',
                            help='With --delete-orphans: also quarantine objects a retained manifest lists but no database row refers to (they otherwise never go, and keep their manifests from rotating). Use after deliberately deleting remote photos (delete_all_photos --include-remote). Still needs --yes and the 24 hour grace; reversible until purged. UNSAFE right after a database restore: check the list first')
        parser.add_argument('--purge-quarantine-older-than', type=int, metavar='DAYS',
                            help=f'Permanently delete quarantined objects whose date folder is more than DAYS old (minimum {QUARANTINE_MIN_DAYS}; dry run unless --yes). Check _quarantine of a recovery first after any database restore')
        parser.add_argument('--location', metavar='ID_OR_NAME',
                            help='With --purge-quarantine-older-than: purge the quarantine of this storage location only, '
                                 'whether or not the library still uses it (what migrate_library_storage --delete-source left '
                                 'in the old location after a move to local disk or to another location)')
        parser.add_argument('--yes', action='store_true', help='Really quarantine the orphans listed, or purge the quarantine')
        parser.add_argument('--resume-after', metavar='PHOTOFILE_ID',
                            help='Skip rows up to this photofile id (rows are checked in id order); continues an aborted run')
        parser.add_argument('--stuck-minutes', type=int, default=int(STUCK_AFTER.total_seconds() // 60),
                            help='Report S/U rows not updated for this long (default 60)')

    def handle(self, *args, **options):
        library = get_library(options['library'])
        purge_location = None
        if options['location']:
            if options['purge_quarantine_older_than'] is None:
                raise CommandError('--location only applies with --purge-quarantine-older-than')
            purge_location = get_location(options['location'])
        if purge_location is None and not is_remote_library(library):
            raise CommandError(f'Library {library.name!r} has no object storage attached')
        purge_days = options['purge_quarantine_older_than']
        if purge_days is not None:
            if options['delete_orphans'] or options['deep'] or options['resume_after']:
                raise CommandError('--purge-quarantine-older-than cannot be combined with --delete-orphans, --deep or --resume-after')
            if purge_days < QUARANTINE_MIN_DAYS:
                raise CommandError(f'--purge-quarantine-older-than must be at least {QUARANTINE_MIN_DAYS} days')
            try:
                would, purged, failed = purge_quarantine(library, purge_days, confirm=options['yes'], location=purge_location)
            except QuarantineError as e:
                raise CommandError(str(e))
            except Exception as e:
                raise CommandError(f'Could not purge the quarantine: {type(e).__name__}: {e}')
            if options['yes']:
                self.stdout.write(f'Permanently deleted {len(purged)} quarantined object(s) older than {purge_days} days.')
                if failed:
                    for item in failed[:SHOW_FIRST]:
                        self.stdout.write(f'  failed: {item}')
                    raise CommandError(f'{len(failed)} object(s) could not be deleted')
            else:
                self.stdout.write(f'Dry run: would permanently delete {len(would)} quarantined object(s) older than {purge_days} days:')
                for key in would[:SHOW_FIRST]:
                    self.stdout.write(f'  {key}')
                if would:
                    self.stdout.write('Run again with --yes to delete them for good.')
            return
        if options['include_manifest_listed'] and not options['delete_orphans']:
            raise CommandError('--include-manifest-listed only applies with --delete-orphans')
        if options['yes'] and not options['delete_orphans']:
            raise CommandError('--yes only applies with --delete-orphans or --purge-quarantine-older-than')
        from datetime import timedelta
        try:
            report = fsck(
                library, deep=options['deep'], delete_orphans=options['delete_orphans'],
                confirm=options['yes'], include_manifest_listed=options['include_manifest_listed'], resume_after=options['resume_after'], stuck_after=timedelta(minutes=options['stuck_minutes']),
                orphan_grace=ORPHAN_GRACE, progress=lambda m: self.stdout.write(m))
        except (BucketUnreachable, StorageNotConfigured, AgeError, StorageError) as e:
            raise CommandError(f'Could not check the library: {e}')
        except Exception as e:
            raise CommandError(f'Could not read the bucket: {type(e).__name__}: {e}')

        self.stdout.write(f'Library {library.name} ({library.id}): {report.checked_rows} remote files checked'
                          + (f', {report.deep_checked} originals deep-checked' if options['deep'] else ''))
        for note in report.notes:
            self.stdout.write(f'  note: {note}')
        if report.changed_during:
            self.stdout.write(f'  ({len(report.changed_during)} files changed during the check and were not judged)')
        if report.local_rows:
            self.stdout.write(f'  ({report.local_rows} local files not checked)')
        for kind, title in TITLES.items():
            items = report.found[kind]
            if not items:
                continue
            self.stdout.write(f'{title}: {len(items)}')
            for item in items[:SHOW_FIRST]:
                self.stdout.write(f'  {item}')
            if len(items) > SHOW_FIRST:
                self.stdout.write(f'  ... and {len(items) - SHOW_FIRST} more')
        if report.quarantine:
            self.stdout.write('Quarantine (recoverable; not a problem):')
            for day, (count, size) in sorted(report.quarantine.items()):
                self.stdout.write(f'  {day}: {count} object(s), {size} bytes')
        if report.quarantine_failed:
            self.stdout.write(f'Could not quarantine {len(report.quarantine_failed)} object(s) (see each message for the state of the original):')
            for item in report.quarantine_failed[:SHOW_FIRST]:
                self.stdout.write(f'  {item}')
        if options['delete_orphans']:
            if options['yes']:
                self.stdout.write(f'Quarantined {len(report.quarantined)} orphan object(s) '
                                  f'({len(report.skipped_young)} younger than 24 hours and '
                                  f'{len(report.skipped_uncovered)} not covered by a usable (non-shrunken) manifest kept).')
            else:
                self.stdout.write(f'Dry run: would quarantine {len(report.would_delete)} orphan object(s):')
                for _, key in report.would_delete[:SHOW_FIRST]:
                    self.stdout.write(f'  {key}')
                if report.would_delete:
                    self.stdout.write('Run again with --yes to quarantine them.')
        problems = report.problem_count()
        if problems:
            raise CommandError(f'{problems} problem(s) found')
        self.stdout.write('OK: no problems found')
