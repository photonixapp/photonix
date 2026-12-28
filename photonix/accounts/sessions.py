from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _
import graphql_jwt
from graphql_jwt.exceptions import JSONWebTokenError
from graphql_jwt.refresh_token.utils import get_refresh_token_model


# How long a refresh token still works after being swapped for a new one. If the
# page is reloaded or the connection drops before the browser stores the new
# token, the old one is all it has, and refusing it would sign the user out.
REFRESH_TOKEN_GRACE = timedelta(seconds=60)


def _live() -> Q:
    """Tokens that still work. After a swap, `revoked` is set to the time the
    grace period ends, so it can be in the future."""
    return Q(revoked__isnull=True) | Q(revoked__gt=timezone.now())


def get_live_refresh_token(refresh_token_model, token, context=None):
    """JWT_GET_REFRESH_TOKEN_HANDLER: allows tokens in their grace period."""
    return refresh_token_model.objects.get(_live(), token=token)


def retire_refresh_token(refresh_token) -> None:
    """Start the grace period of a token that has been swapped for a new one.

    Only the first swap counts, so using the token again doesn't extend it, and
    a token revoked while the swap was running stays revoked."""
    get_refresh_token_model().objects.filter(
        pk=refresh_token.pk, revoked__isnull=True).update(revoked=timezone.now() + REFRESH_TOKEN_GRACE)


def end_grace_periods(user) -> None:
    """Stop the user's already swapped tokens from working."""
    now = timezone.now()
    get_refresh_token_model().objects.filter(user=user, revoked__gt=now).update(revoked=now)


def revoke_refresh_tokens(user) -> int:
    """Revoke every live refresh token for user; return how many.

    Access tokens already issued keep working until they expire
    (JWT_EXPIRATION_DELTA). Update the user's row first, in the same
    transaction: that lock is what keeps sign-ins out (see lock_sign_in)."""
    return get_refresh_token_model().objects.filter(
        _live(), user=user).update(revoked=timezone.now())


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
