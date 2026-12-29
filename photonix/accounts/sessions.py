from django.contrib.auth import get_user, get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _
import graphql_jwt
from graphql_jwt.exceptions import JSONWebTokenError
from graphql_jwt.refresh_token.utils import get_refresh_token_model


# Mark the session of a browser in the first-run wizard: the account it created
# and that account's library, which resubmitting a step edits.
SETUP_USER_KEY = 'setup_user_id'
SETUP_LIBRARY_KEY = 'setup_library_id'


def get_setup_user(request):
    """Return the account this browser created and is still setting up, or None.

    Only the Django session counts, not an access token."""
    user = get_user(request)
    if (user.is_authenticated and user.is_active and not user.has_configured_image_analysis
            and request.session.get(SETUP_USER_KEY) == str(user.pk)):
        return user
    return None


def revoke_refresh_tokens(user) -> int:
    """Revoke every live refresh token for user; return how many.

    Access tokens already issued keep working until they expire
    (JWT_EXPIRATION_DELTA). Update the user's row first, in the same
    transaction: that lock is what keeps sign-ins out (see lock_sign_in)."""
    return get_refresh_token_model().objects.filter(
        user=user, revoked__isnull=True).update(revoked=timezone.now())


def lock_sign_in(user) -> bool:
    """Lock the row of a user who has just been authenticated, and return
    whether the account is still active with the same password.

    Create the refresh token in the same transaction. A password change or
    deactivation updates the row and then revokes, so it either commits first
    and is seen here, or waits for this transaction and revokes the new token."""
    current = get_user_model().objects.select_for_update().filter(
        pk=user.pk).values('password', 'is_active').first()
    return bool(current and current['is_active'] and current['password'] == user.password)


class ObtainJSONWebToken(graphql_jwt.ObtainJSONWebToken):
    """Obtain JSON Web Token mutation"""

    # The refresh token is only created inside this transaction because /graphql
    # is wrapped in jwt_cookie (web/urls.py); otherwise the library creates it later.
    @classmethod
    def mutate(cls, root, info, **kwargs):
        previous_user = info.context.user
        try:
            with transaction.atomic():
                return super().mutate(root, info, **kwargs)
        except JSONWebTokenError:
            info.context.user = previous_user
            raise

    @classmethod
    def resolve(cls, root, info, **kwargs):
        # Called once the user is authenticated and before any token is created
        if not lock_sign_in(info.context.user):
            raise JSONWebTokenError(_('Please enter valid credentials'))
        return super().resolve(root, info, **kwargs)
