from django.core.management.base import BaseCommand, CommandError

from photonix.storage.backends import get_backend

from ._storage_helpers import NoAbbrevMixin, get_location, location_secret, redact


class Command(NoAbbrevMixin, BaseCommand):
    help = 'Put, head, get and delete a random object in a storage location. Exits 0 on success, 1 on failure.'

    def add_arguments(self, parser):
        parser.add_argument('location', help='Storage location id or name')

    def handle(self, *args, **options):
        location = get_location(options['location'])
        try:
            ok, message = get_backend(location).test_connection()
        except Exception as e:
            ok, message = False, f'{type(e).__name__}: {e}'
        message = redact(message, location.access_key_id, location_secret(location))
        if ok:
            self.stdout.write(f'OK: {location.name}: {message}')
            return
        raise CommandError(f'FAILED: {location.name}: {message}')
