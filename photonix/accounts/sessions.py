from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.translation import gettext as _
import graphql_jwt
from graphql_jwt.decorators import csrf_rotation, refresh_expiration, setup_jwt_cookie
from graphql_jwt.exceptions import JSONWebTokenError
from graphql_jwt.refresh_token import signals
from graphql_jwt.refresh_token.decorators import ensure_refresh_token
from graphql_jwt.refresh_token.utils import get_refresh_token_model
from graphql_jwt.settings import jwt_settings


# How long a refresh token still works after being swapped for a new one. If the
# page is reloaded or the connection drops before the browser stores the new
# token, the old one is all it has, and refusing it would sign the user out.
REFRESH_TOKEN_GRACE = timedelta(seconds=60)


def _locked_user(pk):
    return get_user_model().objects.select_for_update().filter(pk=pk)


def _successor(token) -> str:
    """The token that `token` is swapped for. It is derived from the old one, so
    that the old one leads to it without the two being linked in the database."""
    return salted_hmac('photonix.accounts.refresh_token', token, algorithm='sha256').hexdigest()


def _find_refresh_token(refresh_token_model, token):
    """Return the token that was sent and the current one, which is the same
    unless the one sent is in its grace period. After a swap, `revoked` is set to
    the time that period ends, and it only lasts while the successors still work.

    Call inside a transaction. The user's row is locked before the tokens are
    read, so that refreshing, logging out and account changes take turns."""
    tokens = refresh_token_model.objects.select_related('user')
    user_id = tokens.values_list('user_id', flat=True).get(token=token)
    list(_locked_user(user_id).values('pk'))
    sent = current = tokens.get(token=token)
    while current.revoked:
        if current.revoked <= timezone.now():
            raise refresh_token_model.DoesNotExist
        current = tokens.get(token=_successor(current.token))
    return sent, current


def get_current_refresh_token(refresh_token_model, token, context=None):
    """JWT_GET_REFRESH_TOKEN_HANDLER: what logging out revokes."""
    return _find_refresh_token(refresh_token_model, token)[1]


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
    current = _locked_user(user.pk).values('password', 'is_active').first()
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


class Refresh(graphql_jwt.Refresh):
    # The library's refresh, except that a token is only swapped once: sending it
    # again within the grace period returns the current token.
    @classmethod
    @setup_jwt_cookie
    @csrf_rotation
    @refresh_expiration
    @ensure_refresh_token
    def refresh(cls, root, info, refresh_token, **kwargs):
        context = info.context
        model = get_refresh_token_model()
        with transaction.atomic():
            try:
                sent, current = _find_refresh_token(model, refresh_token)
            except model.DoesNotExist:
                raise JSONWebTokenError(_('Invalid refresh token'))

            if sent.is_expired(context):
                raise JSONWebTokenError(_('Refresh token is expired'))

            payload = jwt_settings.JWT_PAYLOAD_HANDLER(current.user, context)
            token = jwt_settings.JWT_ENCODE_HANDLER(payload, context)

            if sent.revoked is None:
                current = model.objects.create(user=sent.user, token=_successor(sent.token))
                sent.revoked = timezone.now() + REFRESH_TOKEN_GRACE
                sent.save(update_fields=['revoked'])
                signals.refresh_token_rotated.send(
                    sender=cls, request=context, refresh_token=sent,
                    refresh_token_issued=current.get_token())

        if getattr(context, 'jwt_cookie', False):
            context.jwt_refresh_token = current
        result = cls(payload=payload)
        result.token = token
        result.refresh_token = current.get_token()
        return result


class Revoke(graphql_jwt.Revoke):
    # Logging out. The current token is revoked, which also ends the grace period
    # of the ones before it. The transaction holds the lock taken on lookup.
    @classmethod
    def revoke(cls, root, info, **kwargs):
        with transaction.atomic():
            return super().revoke(root, info, **kwargs)
