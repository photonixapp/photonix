import os
from pathlib import Path
import sys

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.utils import IntegrityError

from photonix.photos.models import Library, LibraryPath, LibraryUser
from photonix.photos.utils.db import record_photo
from photonix.photos.utils.fs import determine_destination, download_file


User = get_user_model()


class Command(BaseCommand):
    help = 'Create admin user from environment variables ADMIN_USERNAME and ADMIN_PASSWORD'

    def report_existing(self, username):
        print(f'User "{username}" already exists so not making changes')

    def create_admin(self):
        username = os.environ.get('ADMIN_USERNAME', 'admin')
        password = os.environ.get('ADMIN_PASSWORD')

        # An existing account is left as it is, so ADMIN_PASSWORD is not judged.
        # system/run.sh runs with `set -e`, so this must exit successfully.
        if User.objects.filter(username=username).exists():
            self.report_existing(username)
            return

        if not password:
            print('ADMIN_PASSWORD environment variable needs to be set')
            sys.exit(1)

        user = User(username=username, has_set_personal_info=True, is_staff=True)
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
