from pathlib import Path

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import AbstractUser

from photonix.accounts.sessions import revoke_refresh_tokens
from photonix.common.models import UUIDModel, VersionedModel
from django.db import models, transaction


SETUP_FLAGS = (
    'has_set_personal_info', 'has_created_library', 'has_configured_importing',
    'has_configured_image_analysis')


class User(UUIDModel, AbstractUser):
    has_set_personal_info = models.BooleanField(default=False, help_text='User has set their personal info')
    has_created_library = models.BooleanField(default=False, help_text='User has created a library')
    has_configured_importing = models.BooleanField(default=False, help_text='User has configured photo importing')
    has_configured_image_analysis = models.BooleanField(default=False, help_text='User has configured image analysis')
    avatar_updated_at = models.DateTimeField(blank=True, null=True, help_text='When the avatar image was last uploaded (null means no avatar)')

    @classmethod
    def setup_finished(cls):
        """Whether the install's first-run setup is over: any account finished it."""
        return cls.objects.filter(**dict.fromkeys(SETUP_FLAGS, True)).exists()

    def mark_setup_finished(self):
        """For accounts that never go through the wizard. The caller saves."""
        for flag in SETUP_FLAGS:
            setattr(self, flag, True)

    def save(self, **kwargs):
        """Storing a new password ends the user's existing sessions.

        _password holds a password given to set_password() but not yet saved.
        Django clears it on every save, so it is read first and put back if
        this save failed or left the password out."""
        update_fields = kwargs.get('update_fields')
        saves_password = update_fields is None or 'password' in update_fields
        new_password = self._password
        ends_sessions = new_password is not None and saves_password and not self._state.adding
        stored = False
        try:
            with transaction.atomic():
                super().save(**kwargs)
                if ends_sessions:
                    revoke_refresh_tokens(self)
            stored = saves_password
        finally:
            if not stored:
                self._password = new_password

    def check_password(self, raw_password):
        """Django's check, except that upgrading the hash never overwrites a
        password that was changed after this instance was loaded."""
        def upgrade(raw_password):
            row = type(self)._default_manager.filter(pk=self.pk)
            upgraded = make_password(raw_password)
            if row.filter(password=self.password).update(password=upgraded):
                self.password = upgraded
                return
            # Another sign-in may have upgraded it first
            current = row.values_list('password', flat=True).first()
            if current and check_password(raw_password, current):
                self.password = current

        return check_password(raw_password, self.password, upgrade)

    def avatar_path(self):
        # Avatars live under cache/ because the /data mount point itself is
        # not writable — the container only mounts individual subdirectories
        # (same reasoning as the persisted SECRET_KEY file).
        return Path(settings.DATA_DIR) / 'cache' / 'avatars' / f'{self.id}.jpg'

    @property
    def avatar_url(self):
        if not self.avatar_updated_at:
            return None
        return f'/avatar/{self.id}.jpg?v={int(self.avatar_updated_at.timestamp())}'
