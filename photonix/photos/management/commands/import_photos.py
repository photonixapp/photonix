from django.core.management.base import BaseCommand

from photonix.photos.management.commands._storage_helpers import NoAbbrevMixin
from photonix.photos.models import Library
from photonix.photos.utils.organise import import_photos_from_dir, import_photos_to_remote_library
from photonix.photos.utils.system import missing_system_dependencies
from photonix.storage.library import is_remote_library
from photonix.web.utils import logger


class Command(NoAbbrevMixin, BaseCommand):
    help = 'Copies all photos from one directory into structured data folder hierchy and creates relevant database records'

    def add_arguments(self, parser):
        parser.add_argument('paths', nargs='+')
        parser.add_argument('--library', help='ID of the library to import photos into (required if more than one library exists)')
        parser.add_argument('--delete-after-import', action='store_true', help='Libraries kept in object storage only: delete each source file once its upload is verified')

    def import_photos(self, paths, library_id=None, delete_after_import=False):
        missing = missing_system_dependencies(['exiftool', ])
        if missing:
            logger.critical('Missing dependencies: {}'.format(missing))
            exit(1)

        if library_id:
            try:
                library = Library.objects.get(id=library_id)
            except Library.DoesNotExist:
                logger.critical('No library exists with ID {}'.format(library_id))
                exit(1)
        else:
            libraries = list(Library.objects.all()[:2])
            if len(libraries) != 1:
                logger.critical('There should be exactly one library or you should specify one with --library')
                exit(1)
            library = libraries[0]

        if is_remote_library(library):
            if not library.age_recipient:
                logger.critical('Library {} has object storage attached but no encryption keys; run attach_library_storage first'.format(library.id))
                exit(1)
            for path in paths:
                import_photos_to_remote_library(path, library, delete_after_import=delete_after_import)
            return

        if delete_after_import:
            logger.critical('--delete-after-import only applies to libraries kept in object storage')
            exit(1)
        for path in paths:
            import_photos_from_dir(path, library)

    def handle(self, *args, **options):
        self.import_photos(options['paths'], options['library'], options['delete_after_import'])
