from django.core.management.base import BaseCommand, CommandError

from photonix.storage.crypto import AgeError, StorageNotConfigured, library_identity

from ._storage_helpers import NoAbbrevMixin, get_library


class Command(NoAbbrevMixin, BaseCommand):
    help = "Print the library's age identity (AGE-SECRET-KEY-PQ-1...). Store it somewhere safe."

    def add_arguments(self, parser):
        parser.add_argument('library', help='Library id or name')

    def handle(self, *args, **options):
        library = get_library(options['library'])
        if not library.age_identity_enc:
            raise CommandError('This library has no storage keys yet (attach_library_storage creates them)')
        try:
            identity = library_identity(library)
        except (StorageNotConfigured, AgeError) as e:
            raise CommandError(str(e))
        self.stderr.write(
            'WARNING: this is the secret key for the library. Anyone holding it can read every photo '
            'in its object storage, and losing it (with the instance identity) loses those photos. '
            'Store it in a password manager.')
        self.stdout.write(identity)
