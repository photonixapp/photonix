from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from photonix.photos.models import LibraryPath, Photo
from photonix.storage.crypto import AgeError, StorageNotConfigured, ensure_library_keys

from ._storage_helpers import NoAbbrevMixin, get_library, get_location


class Command(NoAbbrevMixin, BaseCommand):
    help = (
        'Attach object storage to a library that has no photos yet: sets its originals (and '
        'optionally derivatives) location and generates its age keys. Libraries that already '
        'have photos need migrate_library_storage.'
    )

    def add_arguments(self, parser):
        parser.add_argument('library', help='Library id or name')
        parser.add_argument('--originals', required=True, help='Storage location id or name for originals')
        parser.add_argument('--derivatives', help='Storage location id or name for derivatives (default: same as originals)')

    def check_location(self, location, library):
        if location.backend != 'S3':
            raise CommandError(f'Storage location {location.name} is not an S3 location')
        if location.library_id is not None and location.library_id != library.id:
            raise CommandError(f'Storage location {location.name} belongs to a different library')

    def set_path(self, library, path_type, location):
        paths = library.paths.filter(type=path_type)
        path = paths.first()
        if path is None:
            path = LibraryPath(library=library, type=path_type)
        elif path.backend_type == 'S3':
            raise CommandError(f'Library already has object storage attached ({path_type} path)')
        path.backend_type = 'S3'
        path.path = location.bucket
        path.storage_location = location
        path.delete_after_import = False
        path.watch_for_changes = False
        path.save()

    def handle(self, *args, **options):
        library = get_library(options['library'])
        originals = get_location(options['originals'])
        derivatives = get_location(options['derivatives']) if options['derivatives'] else None
        self.check_location(originals, library)
        if derivatives:
            self.check_location(derivatives, library)

        if Photo.objects.filter(library=library).exists():
            raise CommandError(
                'This library already has photos. Use migrate_library_storage to move them; '
                'attach_library_storage only works on a library with no photos.')
        if library.paths.filter(type__in=['St', 'Th'], backend_type='S3').exists():
            raise CommandError('Library already has object storage attached')

        try:
            ensure_library_keys(library)
        except (StorageNotConfigured, AgeError) as e:
            raise CommandError(str(e))

        with transaction.atomic():
            self.set_path(library, 'St', originals)
            if derivatives:
                self.set_path(library, 'Th', derivatives)

        self.stdout.write(f'Attached {originals.name} to library {library.name} ({library.id})')
        self.stdout.write(f'Library recipient: {library.age_recipient}')
        self.stdout.write(
            'Now export and store the library key: python manage.py export_library_key '
            f'{library.id}')
