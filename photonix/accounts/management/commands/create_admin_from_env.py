import os
from pathlib import Path
import sys

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.utils import IntegrityError

from photonix.accounts.models import SETUP_FLAGS
from photonix.photos.models import Library, LibraryPath, LibraryUser
from photonix.photos.utils.db import record_photo
from photonix.photos.utils.fs import determine_destination, download_file


User = get_user_model()


class Command(BaseCommand):
    help = 'Create admin user from environment variables ADMIN_USERNAME and ADMIN_PASSWORD'

    def report_existing(self, username):
        print(f'User "{username}" already exists so not making changes')

    def finish_stuck_setup(self, username):
        """Older versions left this admin part way through setup, unable to sign in.

        createUser signs its account in, which sets last_login, so a setup that
        is under way in a browser is not touched."""
        user = User.objects.filter(
            username=username, is_staff=True, is_active=True, has_set_personal_info=True,
            has_configured_image_analysis=False, last_login=None).first()
        if user and user.has_usable_password() and not Library.objects.exists():
            user.mark_setup_finished()
            user.save(update_fields=SETUP_FLAGS)
            print(f'Marked setup as finished for user "{username}"')

    def create_admin(self):
        username = os.environ.get('ADMIN_USERNAME', 'admin')
        password = os.environ.get('ADMIN_PASSWORD')

        # An existing account is left as it is, so ADMIN_PASSWORD is not judged.
        # system/run.sh runs with `set -e`, so this must exit successfully.
        if User.objects.filter(username=username).exists():
            self.report_existing(username)
            self.finish_stuck_setup(username)
            return

        if not password:
            print('ADMIN_PASSWORD environment variable needs to be set')
            sys.exit(1)

        user = User(username=username, is_staff=True)
        user.mark_setup_finished()
        try:
            validate_password(password, user)
        except ValidationError as error:
            print(f'ADMIN_PASSWORD was refused: {" ".join(error.messages)}')
            sys.exit(1)

        user.set_password(password)
        try:
            with transaction.atomic():
                user.save()
        except IntegrityError:
            # Another container may have created the same user since the check
            if not User.objects.filter(username=username).exists():
                raise
            self.report_existing(username)
            return
        print(f'User "{username}" created successfully and password set')

    def handle(self, *args, **options):
        self.create_admin()
