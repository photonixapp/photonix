from django.core.exceptions import ValidationError
from django.core.management.base import CommandError

from photonix.photos.models import Library, StorageLocation


def get_library(value):
    """Find a library by id, or by name when that is unambiguous."""
    try:
        return Library.objects.get(pk=value)
    except (Library.DoesNotExist, ValueError, ValidationError):
        pass
    matches = list(Library.objects.filter(name=value)[:2])
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise CommandError(f'More than one library is named {value!r}; use its id')
    raise CommandError(f'No library with id or name {value!r}')


def get_location(value):
    try:
        return StorageLocation.objects.get(pk=value)
    except (StorageLocation.DoesNotExist, ValueError, ValidationError):
        pass
    matches = list(StorageLocation.objects.filter(name=value)[:2])
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise CommandError(f'More than one storage location is named {value!r}; use its id')
    raise CommandError(f'No storage location with id or name {value!r}')


def redact(message, *secrets):
    """Remove secret values from text before it is printed."""
    for secret in secrets:
        if secret:
            message = message.replace(secret, '***')
    return message


class NoAbbrevMixin:
    """Command mixin: no abbreviated long options, and no echoed argument values.

    argparse accepts unambiguous prefixes, so a mistyped
    "--secret-access-key SECRET" would be read as "--secret-access-key-file"
    and the secret would end up in an error message. Prefixes are refused,
    and "unrecognized arguments" errors do not repeat the values.
    """

    def create_parser(self, prog_name, subcommand, **kwargs):
        kwargs['allow_abbrev'] = False
        parser = super().create_parser(prog_name, subcommand, **kwargs)
        original_error = parser.error

        def error(message):
            if message.startswith('unrecognized arguments'):
                message = 'unrecognized arguments (values are not shown)'
            original_error(message)

        parser.error = error
        return parser


def location_secret(location):
    """The decrypted secret access key, or '' when it cannot be opened."""
    from photonix.storage.crypto import AgeError, StorageNotConfigured, open_secret
    try:
        return open_secret(location.secret_access_key_enc)
    except (StorageNotConfigured, AgeError):
        return ''
