import sys

from django.core.management.base import BaseCommand, CommandError

from photonix.photos.models import StorageLocation
from photonix.storage.backends import get_backend, normalise_prefix
from photonix.storage.crypto import AgeError, StorageNotConfigured, seal_secret

from ._storage_helpers import NoAbbrevMixin, get_library, redact


class Command(NoAbbrevMixin, BaseCommand):
    help = (
        'Create an S3-compatible storage location and test it. The secret access key is read '
        'from --secret-access-key-file, or from stdin, never from the command line.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--name', required=True)
        parser.add_argument('--backend', default='S3', choices=['S3'])
        parser.add_argument('--endpoint-url', default='', help='Blank means AWS')
        parser.add_argument('--region', default='')
        parser.add_argument('--bucket', required=True)
        parser.add_argument('--prefix', default='')
        parser.add_argument('--access-key-id', required=True)
        parser.add_argument('--secret-access-key-file', help="File holding the secret access key; '-' or omitted reads stdin")
        parser.add_argument('--library', help='Restrict the location to this library (id or name); default is instance-wide')
        parser.add_argument('--plain', action='store_true', help='Store plain objects instead of age ciphertext')
        parser.add_argument('--addressing-style', default='auto', choices=['auto', 'path', 'virtual'])
        parser.add_argument('--checksum-mode', default='when_required', choices=['when_required', 'when_supported'])

    def read_secret(self, path):
        if path and path != '-':
            try:
                with open(path) as f:
                    secret = f.read()
            except OSError as e:
                raise CommandError(f'Cannot read the secret file: {e.strerror}')
        else:
            secret = sys.stdin.read()
        secret = secret.strip()
        if not secret:
            raise CommandError('The secret access key is empty')
        return secret

    def handle(self, *args, **options):
        library = get_library(options['library']) if options['library'] else None
        secret = self.read_secret(options['secret_access_key_file'])
        try:
            sealed = seal_secret(secret)
        except (StorageNotConfigured, AgeError) as e:
            raise CommandError(redact(str(e), secret))

        location = StorageLocation.objects.create(
            name=options['name'], backend=options['backend'], library=library,
            endpoint_url=options['endpoint_url'], region=options['region'],
            bucket=options['bucket'], prefix=normalise_prefix(options['prefix']),
            addressing_style=options['addressing_style'],
            access_key_id=options['access_key_id'], secret_access_key_enc=sealed,
            encrypted=not options['plain'], checksum_mode=options['checksum_mode'])
        self.stdout.write(f'Created storage location {location.id} ({location.name})')

        try:
            ok, message = get_backend(location).test_connection()
        except Exception as e:
            ok, message = False, f'{type(e).__name__}: {e}'
        message = redact(message, secret)
        if not ok:
            self.stdout.write(
                f'The location was saved but the connection test failed: {message}\n'
                f'Fix the settings, then run: python manage.py test_storage_location {location.id}')
            raise CommandError('The connection test failed')
        self.stdout.write(f'Connection test passed: {message}')
