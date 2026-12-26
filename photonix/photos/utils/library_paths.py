"""Rules for the server folders a library may read: only site admins choose
them, and only inside the roots the operator has allowed."""
from pathlib import Path

from django.conf import settings
from graphql import GraphQLError

from photonix.photos.models import LibraryPath
from photonix.web import utils as web_utils


CANNOT_CREATE_MESSAGE = 'Only admins can create libraries!'
CANNOT_CHANGE_FOLDERS_MESSAGE = 'Only admins can change library folders!'


def validate_library_path(value: str) -> str:
    """Return the stripped path, or raise GraphQLError."""
    stripped = (value or '').strip()
    max_length = LibraryPath._meta.get_field('path').max_length
    if len(stripped) > max_length:
        raise GraphQLError(f'Folder path is too long (maximum {max_length} characters)!')
    path = Path(stripped)
    if path.is_absolute() and '..' not in path.parts:
        try:
            # Resolving follows symlinks, so a link cannot lead out of a root
            resolved = path.resolve()
            if any(resolved.is_relative_to(Path(root).resolve())
                   for root in settings.LIBRARY_PATH_ROOTS):
                return stripped
        except (OSError, RuntimeError, ValueError):
            pass
    roots = ', '.join(settings.LIBRARY_PATH_ROOTS)
    raise GraphQLError(f'Folder must be an absolute path inside: {roots}')


def require_library_admin(user, onboarding=False, message=CANNOT_CHANGE_FOLDERS_MESSAGE) -> None:
    """Raise GraphQLError unless user.is_staff, or this is demo onboarding.

    `onboarding` must only be true until the user has finished the whole
    first-run wizard, so that going back and resubmitting a step works. Demo
    signups are not staff but have to get through the wizard.
    """
    if user.is_staff:
        return
    if onboarding and web_utils.demo_mode_enabled():
        return
    raise GraphQLError(message)
