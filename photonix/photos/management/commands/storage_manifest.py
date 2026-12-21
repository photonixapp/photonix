from django.core.management.base import BaseCommand, CommandError

from photonix.storage.backends import BucketUnreachable
from photonix.storage.crypto import AgeError, StorageNotConfigured
from photonix.storage.integrity import MANIFEST_KEEP, write_manifest
from photonix.storage.library import StorageError, is_remote_library

from ._storage_helpers import NoAbbrevMixin, get_library


class Command(NoAbbrevMixin, BaseCommand):
    help = ('Write the library\'s encrypted manifest (manifest/manifest-YYYYMMDDTHHMMSSZ.jsonl[.age]) mapping '
            f'every object to its original path. Retention: the newest {MANIFEST_KEEP} plus the oldest of each '
            'of the last 12 months are kept; any other manifest rotates only when everything it lists is in '
            'the new manifest or gone from the bucket.')

    def add_arguments(self, parser):
        parser.add_argument('library', help='Library id or name')

    def handle(self, *args, **options):
        library = get_library(options['library'])
        if not is_remote_library(library) or not library.age_recipient:
            raise CommandError(f'Library {library.name!r} has no object storage attached')
        try:
            key, count = write_manifest(library)
        except (BucketUnreachable, StorageNotConfigured, AgeError, StorageError) as e:
            raise CommandError(f'Could not write the manifest: {e}')
        except Exception as e:
            raise CommandError(f'Could not write the manifest: {type(e).__name__}: {e}')
        self.stdout.write(f'Wrote {key} ({count} entries)')
