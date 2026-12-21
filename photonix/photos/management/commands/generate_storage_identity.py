from django.core.management.base import BaseCommand

from photonix.storage.crypto import generate_identity


class Command(BaseCommand):
    help = 'Print a new post-quantum age identity to use as PHOTONIX_STORAGE_IDENTITY, and its recipient'

    def handle(self, *args, **options):
        identity, recipient = generate_identity()
        self.stderr.write(
            'Store this identity somewhere safe (a password manager) and set it as '
            'PHOTONIX_STORAGE_IDENTITY. Losing it, and the exported library keys, loses '
            'the photos in object storage.'
        )
        self.stdout.write(f'# public key: {recipient}')
        self.stdout.write(identity)
