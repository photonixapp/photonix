from django.apps import AppConfig
from django.dispatch import receiver

from graphql_jwt.refresh_token.signals import refresh_token_revoked, refresh_token_rotated

from photonix.accounts.sessions import end_grace_periods, retire_refresh_token


class UsersConfig(AppConfig):
    name = 'photonix.accounts'
    label = 'accounts'
    verbose_name = 'Photonix Accounts'


# Refresh tokens are single use, apart from a short grace period
@receiver(refresh_token_rotated)
def retire_rotated_refresh_token(sender, request, refresh_token, **kwargs):
    retire_refresh_token(refresh_token)


# Logging out only sends the newest token, so also stop the one it replaced
@receiver(refresh_token_revoked)
def end_grace_periods_on_logout(sender, request, refresh_token, **kwargs):
    end_grace_periods(refresh_token.user)
