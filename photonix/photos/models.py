from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models, transaction
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone

from photonix.common.models import UUIDModel, VersionedModel
from photonix.web.utils import logger


User = get_user_model()


LIBRARY_SETUP_STAGE_COMPLETED_CHOICES = (
    ('St', 'Storage backend configured'),
    ('Im', 'Photo importing configured'),
    ('Th', 'Thumbnailing storage configured'),
)


class ForUserQuerySet(models.QuerySet):
    """Scopes lookups to libraries the given user is a member of.

    API resolvers must never look objects up by bare primary key - always go
    through for_user() so one user can't read or mutate another's data.
    """
    user_path = 'library__users__user'

    def for_user(self, user):
        if user is None or user.is_anonymous:
            return self.none()
        return self.filter(**{self.user_path: user})


class PhotoRelatedForUserQuerySet(ForUserQuerySet):
    user_path = 'photo__library__users__user'


class Library(UUIDModel, VersionedModel):
    name = models.CharField(max_length=128, help_text='Display name of the library')
    classification_color_enabled = models.BooleanField(default=False, help_text='Run color analysis on photos?')
    classification_location_enabled = models.BooleanField(default=False, help_text='Run location detection on photos?')
    classification_style_enabled = models.BooleanField(default=False, help_text='Run style classification on photos?')
    classification_object_enabled = models.BooleanField(default=False, help_text='Run object detection on photos?')
    classification_face_enabled = models.BooleanField(default=False, help_text='Run face detection on photos?')
    classification_event_enabled = models.BooleanField(default=False, help_text='Run event detection on photos?')
    classification_clip_enabled = models.BooleanField(default=False, help_text='Run CLIP semantic embedding on photos?')
    setup_stage_completed = models.CharField(max_length=2, choices=LIBRARY_SETUP_STAGE_COMPLETED_CHOICES, blank=True, null=True, help_text='Where the user got to during onboarding setup')
    age_recipient = models.TextField(blank=True, default='', help_text='Public age recipient (age1pq1...) that this library\'s remote objects are encrypted to')
    age_identity_enc = models.TextField(blank=True, default='', help_text='Library age identity, encrypted to the instance identity')

    # Only ensure_library_keys' conditional UPDATE may write these.
    KEY_FIELDS = ('age_recipient', 'age_identity_enc')

    def save(self, *args, **kwargs):
        """Never write the key fields on an update of an existing row.

        VersionedModel.save writes every column, so an instance loaded before
        ensure_library_keys committed would otherwise write empty keys back.
        """
        if self._state.adding:
            return super().save(*args, **kwargs)
        now = timezone.now()
        if not self.created_at:
            self.created_at = now
        self.updated_at = now
        update_fields = [
            f.name for f in self._meta.concrete_fields
            if not f.primary_key and f.name not in self.KEY_FIELDS]
        models.Model.save(self, update_fields=update_fields)

    def has_remote_files(self):
        return PhotoFile.objects.filter(photo__library=self).exclude(storage_state='L').exists()

    class Meta:
        verbose_name_plural = 'Libraries'

    def __str__(self):
        return self.name

    def rescan(self):
        for library_path in self.paths:
            library_path.rescan()

    def get_library_path_store(self):
        return self.paths.filter(type='St')[0]


def remote_library_delete_message(library):
    return (f'Library {library.name} has photos in object storage, and deleting it would destroy the key that '
            f'decrypts them. Move them out first (migrate_library_storage {library.id} --to local:<directory>), '
            f'or export the key (export_library_key {library.id}) and delete its photos')


@receiver(pre_delete, sender=Library)
def refuse_to_delete_remote_library(sender, instance, **kwargs):
    # A signal rather than Library.delete(), which queryset deletes never call
    if instance.has_remote_files():
        raise models.ProtectedError(remote_library_delete_message(instance), {instance})


LIBRARY_PATH_TYPE_CHOICES = (
    ('St', 'Store'),
    ('Im', 'Import only'),
    ('Th', 'Thumbnails'),
)

LIBRARY_PATH_BACKEND_TYPE_CHOICES = (
    ('Lo', 'Local filesystem'),
    ('S3', 'S3-compatible block storage'),
)


STORAGE_BACKEND_CHOICES = (
    ('Lo', 'Local filesystem'),
    ('S3', 'S3-compatible object storage'),
)


class StorageLocation(UUIDModel, VersionedModel):
    name = models.CharField(max_length=128)
    backend = models.CharField(max_length=2, choices=STORAGE_BACKEND_CHOICES)
    library = models.ForeignKey(
        Library, null=True, blank=True, related_name='storage_locations', on_delete=models.CASCADE,
        help_text='Leave empty for an instance-wide location that any library can use')
    endpoint_url = models.CharField(max_length=256, blank=True, help_text='Blank means AWS')
    region = models.CharField(max_length=64, blank=True)
    bucket = models.CharField(max_length=128, blank=True)
    prefix = models.CharField(max_length=256, blank=True, help_text='Empty, or ends with /')
    addressing_style = models.CharField(max_length=8, default='auto', help_text='auto, path or virtual')
    access_key_id = models.CharField(max_length=128, blank=True)
    secret_access_key_enc = models.TextField(blank=True, help_text='age-armored, encrypted to the instance identity')
    encrypted = models.BooleanField(default=True, help_text='Store objects as age ciphertext')
    checksum_mode = models.CharField(max_length=16, default='when_required', help_text='when_required or when_supported')

    def __str__(self):
        return self.name


class LibraryPath(UUIDModel, VersionedModel):
    library = models.ForeignKey(Library, related_name='paths', on_delete=models.CASCADE)
    type = models.CharField(max_length=2, choices=LIBRARY_PATH_TYPE_CHOICES, help_text='What type of path this is')
    backend_type = models.CharField(max_length=2, choices=LIBRARY_PATH_BACKEND_TYPE_CHOICES, help_text='What type of storage to use for imported photos')
    path = models.CharField(max_length=128, help_text='Path for storing photos - local path or bucket name')
    delete_after_import = models.BooleanField(default=False, help_text='Remove the photo from import_path after import succeeded?')
    watch_for_changes = models.BooleanField(default=False, help_text='Watch import_path for local filesystem changes?')
    # RESTRICT, not PROTECT: a location in use can't be deleted on its own, but
    # one that belongs to a library goes with it when the library is deleted
    storage_location = models.ForeignKey(StorageLocation, null=True, blank=True, on_delete=models.RESTRICT, related_name='library_paths')

    def rescan(self):
        from photonix.photos.utils.organise import import_photos_in_place

        if self.type == 'St' and self.backend_type == 'Lo':
            import_photos_in_place(self)


class LibraryUser(UUIDModel, VersionedModel):
    library = models.ForeignKey(Library, related_name='users', on_delete=models.CASCADE)
    user = models.ForeignKey(User, related_name='libraries', on_delete=models.CASCADE)
    owner = models.BooleanField(default=False, help_text='This User is responsible for this Library\'s settings and maintenance')

    class Meta:
        unique_together = [['library', 'user']]

    def __str__(self):
        return f'{self.library.name} ({self.user.username})'


class LibraryInvitation(UUIDModel, VersionedModel):
    """Shareable invitation to join a Library as a non-owner member.

    The uuid4 primary key is the capability token (the same trust model as
    thumbnail/download URLs): possession of the invite link is the grant.
    Single-use, expiring and revocable.
    """
    library = models.ForeignKey(Library, related_name='invitations', on_delete=models.CASCADE)
    created_by = models.ForeignKey(User, related_name='invitations_sent', on_delete=models.CASCADE)
    expires_at = models.DateTimeField(help_text='Invitation cannot be accepted after this time')
    revoked = models.BooleanField(default=False, help_text='Invitation was withdrawn by a library owner')
    accepted_by = models.ForeignKey(User, blank=True, null=True, related_name='invitations_accepted', on_delete=models.SET_NULL)
    accepted_at = models.DateTimeField(blank=True, null=True)

    def __str__(self):
        return f'{self.library.name} invitation ({self.id})'

    @property
    def valid(self):
        return not self.revoked and self.accepted_at is None and self.expires_at > timezone.now()

    @classmethod
    def get_valid(cls, token):
        """Return the invitation for a raw token string, or None.

        None for malformed tokens, unknown tokens and known-but-spent/expired/
        revoked ones alike, so callers can't distinguish (no token oracle).
        """
        from django.core.exceptions import ValidationError

        try:
            invitation = cls.objects.select_related('library', 'created_by').get(pk=token)
        except (cls.DoesNotExist, ValidationError, ValueError):
            return None
        return invitation if invitation.valid else None


class Camera(UUIDModel, VersionedModel):
    library = models.ForeignKey(Library, related_name='cameras', on_delete=models.CASCADE)
    make = models.CharField(max_length=128)
    model = models.CharField(max_length=128)
    earliest_photo = models.DateTimeField()
    latest_photo = models.DateTimeField()

    objects = ForUserQuerySet.as_manager()

    class Meta:
        unique_together = [['library', 'make', 'model']]
        ordering = ['make', 'model']

    def __str__(self):
        return '{} {}'.format(self.make, self.model)


class Lens(UUIDModel, VersionedModel):
    library = models.ForeignKey(Library, related_name='lenses', on_delete=models.CASCADE)
    name = models.CharField(max_length=128)
    earliest_photo = models.DateTimeField()
    latest_photo = models.DateTimeField()

    objects = ForUserQuerySet.as_manager()

    class Meta:
        verbose_name_plural = 'lenses'
        ordering = ['name']

    def __str__(self):
        return self.name


class Photo(UUIDModel, VersionedModel):
    library = models.ForeignKey(Library, related_name='photos', on_delete=models.CASCADE)
    visible = models.BooleanField(default=False)
    taken_at = models.DateTimeField(null=True)
    taken_by = models.CharField(max_length=128, blank=True, null=True)
    aperture = models.DecimalField(max_digits=3, decimal_places=1, null=True)
    exposure = models.CharField(max_length=8, blank=True, null=True)
    iso_speed = models.PositiveIntegerField(null=True)
    focal_length = models.DecimalField(max_digits=4, decimal_places=1, null=True)
    flash = models.BooleanField(null=True)
    metering_mode = models.CharField(max_length=64, null=True)
    drive_mode = models.CharField(max_length=64, null=True)
    shooting_mode = models.CharField(max_length=64, null=True)
    camera = models.ForeignKey(Camera, related_name='photos', null=True, on_delete=models.CASCADE)
    lens = models.ForeignKey(Lens, related_name='photos', null=True, on_delete=models.CASCADE)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True)
    altitude = models.DecimalField(max_digits=6, decimal_places=1, null=True)
    star_rating = models.PositiveIntegerField(
        help_text='assign rating to photo', verbose_name="Rating", null=True, blank=True)
    preferred_photo_file = models.ForeignKey('PhotoFile', related_name='+', null=True, on_delete=models.SET_NULL)  # File selected by the user that is the best version to be used
    thumbnailed_version = models.PositiveIntegerField(default=0)  # Version from photos.utils.thumbnails.THUMBNAILER_VERSION at time of generating the required thumbnails declared in settings.THUMBNAIL_SIZES
    deleted = models.BooleanField(default=False)

    objects = ForUserQuerySet.as_manager()

    class Meta:
        ordering = ['-taken_at']

    def __str__(self):
        return str(self.id)

    # @property
    # def country(self):
    #     return country_from_point_field(self.location)

    def thumbnail_url(self, thumbnail):
        return '/thumbnails/{}x{}_{}_q{}/{}.jpg'.format(thumbnail[0], thumbnail[1], thumbnail[2], thumbnail[3], self.id)

    def thumbnail_path(self, thumbnail):
        return str(Path(settings.THUMBNAIL_ROOT) / 'photofile' / '{}x{}_{}_q{}/{}.jpg'.format(thumbnail[0], thumbnail[1], thumbnail[2], thumbnail[3], self.base_file.id))

    @property
    def base_file(self):
        preferred_files = []
        if self.preferred_photo_file:
            preferred_files = [self.preferred_photo_file]
        if not preferred_files:
            preferred_files = self.files.all().order_by('-file_modified_at')
        if preferred_files:
            return preferred_files[0]
        return None

    @property
    def base_image_path(self):
        return self.base_file.base_image_path

    @property
    def download_url(self):
        path = str(self.base_file.path)
        # Local files live under /data and must not be exposed at their real
        # (guessable/enumerable) filename — serve them via an unguessable,
        # uuid4-based per-photo URL instead.
        if path.startswith('/data') or self.base_file.is_remote:
            return '/download/{}/'.format(self.id)
        # Local files outside /data are served from the /photos/ prefix
        # (LibraryPath.url, which used to override it, has been removed).
        library_url = '/photos/'
        # The library's local folder that holds this file. A library part way
        # through migrate_library_storage has a bucket name as its store path,
        # which says nothing about where a local file lives; a file outside
        # every local folder (e.g. after a back-out) has no /photos/ URL.
        store = self.library.get_library_path_store()
        candidates = [store.path or '/data/photos/'] if store.backend_type == 'Lo' else []
        candidates += [p.path for p in self.library.paths.filter(backend_type='Lo').order_by('-path') if p.path]
        library_path = next((c for c in candidates if path.startswith(c.rstrip('/') + '/')), None)
        if library_path is None:
            return '/download/{}/'.format(self.id)
        return path.replace(library_path, library_url)

    @property
    def dimensions(self):
        """Return display dimensions (post-rotation).

        Width/height in DB are pre-rotation (original file dimensions).
        This property swaps them based on total rotation (exif + user).
        """
        file = self.base_file
        if file:
            total_rotation = (getattr(file, 'exif_rotation', 0) or 0) + (getattr(file, 'user_rotation', 0) or 0)
            total_rotation = total_rotation % 360
            # Swap dimensions for 90 or 270 degree rotations
            if total_rotation in (90, 270):
                return (file.height, file.width)
            return (file.width, file.height)
        return (None, None)

    @property
    def has_photo_files(self):
        return self.files.all().count() == 0

    def clear_tags(self, source, type):
        self.photo_tags.filter(tag__source=source, tag__type=type).delete()


STORAGE_STATE_CHOICES = (
    ('L', 'Local file'),
    ('S', 'Spooled'),
    ('U', 'Uploaded'),
    ('V', 'Verified'),
)


class PhotoFile(UUIDModel, VersionedModel):
    photo = models.ForeignKey(Photo, related_name='files', on_delete=models.CASCADE)
    path = models.CharField(max_length=512)
    # Dimensions are stored PRE-rotation (original file dimensions from sensor).
    # Display dimensions are calculated at query time by swapping based on total rotation.
    # This simplifies user rotation handling - no need to update dimensions when user rotates.
    width = models.PositiveIntegerField(null=True)
    height = models.PositiveIntegerField(null=True)
    mimetype = models.CharField(max_length=32, blank=True, null=True)
    file_modified_at = models.DateTimeField()
    bytes = models.BigIntegerField()
    sha256 = models.CharField(max_length=64, blank=True, db_index=True, help_text='SHA-256 of the plaintext file')
    storage_state = models.CharField(max_length=1, default='L', db_index=True, choices=STORAGE_STATE_CHOICES)
    stored_bytes = models.BigIntegerField(null=True, blank=True, help_text='Size of the stored object')
    spool_path = models.CharField(max_length=1024, blank=True, help_text='Local source while it exists')
    derivatives_stored_version = models.PositiveIntegerField(default=0)  # THUMBNAILER_VERSION once all derivatives are uploaded
    stored_multipart = models.BooleanField(default=False, help_text='The object was uploaded as a multipart upload (so only a full read-back verifies it)')
    delete_source = models.BooleanField(default=False, help_text='Delete the spool file once the original is verified (import --delete-after-import)')
    migration_source_path = models.CharField(max_length=1024, blank=True, default='', help_text='migrate_library_storage: the local file this row came from, kept until that source is removed or the row is local again')
    migration_owned = models.BooleanField(default=False, help_text='migrate_library_storage moved this row to object storage (so a later run may finish or back out its source)')
    thumbnailed_version = models.PositiveIntegerField(default=0)  # Version from photos.utils.thumbnails.THUMBNAILER_VERSION at time of generating the required thumbnails declared in settings.THUMBNAIL_SIZES
    raw_processed = models.BooleanField(default=False)
    raw_version = models.PositiveIntegerField(null=True)
    raw_external_params = models.CharField(max_length=32, blank=True, null=True)
    raw_external_version = models.CharField(max_length=32, blank=True, null=True)
    # Rotation handling:
    # - exif_rotation: Original EXIF orientation from camera (0, 90, 180, 270 degrees clockwise).
    # - user_rotation: User-specified rotation adjustment (0, 90, 180, 270 degrees clockwise).
    # Total rotation for display = (exif_rotation + user_rotation) % 360.
    # Thumbnails are stored WITHOUT rotation; frontend applies via CSS transform.
    exif_rotation = models.PositiveIntegerField(null=True, default=0)
    user_rotation = models.PositiveIntegerField(null=True, default=0)

    objects = PhotoRelatedForUserQuerySet.as_manager()

    def __str__(self):
        return str(self.path)

    @property
    def is_remote(self):
        return self.storage_state != 'L'

    @property
    def url(self):
        return self.path.split('/data', 1)[1]

    @property
    def base_image_path(self):
        from photonix.photos.utils.raw import NON_RAW_MIMETYPES

        if self.is_remote:
            # Raw conversions live in scratch only; a non-raw original is
            # read from where it was spooled until the sweep clears it
            if self.mimetype not in NON_RAW_MIMETYPES:
                return self.scratch_raw_path
            return self.spool_path
        if self.mimetype not in NON_RAW_MIMETYPES:
            return str(Path(settings.PHOTO_RAW_PROCESSED_DIR) / str('{}.jpg'.format(self.id)))
        return self.path

    @property
    def scratch_raw_path(self):
        return str(Path(settings.SCRATCH_DIR) / 'raw' / '{}.jpg'.format(self.id))


SOURCE_CHOICES = (
    ('C', 'Computer'),
    ('H', 'Human'),
)
TAG_TYPE_CHOICES = (
    ('A', 'Album'),  # Assigned to an album by user
    ('C', 'Color'), # Color detected by classifier
    ('E', 'Event'),  # Image creation date matches a festival or type of event
    ('F', 'Face'), # Face detected by classifier
    ('G', 'Generic'),  # Tags assigned by user
    ('L', 'Location'), # Location detected using GPS coordinates by classifier
    ('O', 'Object'), # Object detected by classifier
    ('S', 'Style'),  # See Karayev et al.: Recognizing Image Style
)


class Tag(UUIDModel, VersionedModel):
    library = models.ForeignKey(Library, related_name='tags', on_delete=models.CASCADE)
    name = models.CharField(max_length=128)
    parent = models.ForeignKey('Tag', related_name='+', null=True, on_delete=models.CASCADE)
    type = models.CharField(max_length=1, choices=TAG_TYPE_CHOICES, null=True, db_index=True)
    source = models.CharField(max_length=1, choices=SOURCE_CHOICES, db_index=True)
    ordering = models.FloatField(null=True)

    objects = ForUserQuerySet.as_manager()

    class Meta:
        ordering = ['ordering', 'name']
        unique_together = [['library', 'name', 'type', 'source']]

    def __str__(self):
        return '{} ({})'.format(self.name, self.type)


class PhotoTag(UUIDModel, VersionedModel):
    photo = models.ForeignKey(Photo, related_name='photo_tags', on_delete=models.CASCADE, null=True)
    tag = models.ForeignKey(Tag, related_name='photo_tags', on_delete=models.CASCADE)
    source = models.CharField(max_length=1, choices=SOURCE_CHOICES, db_index=True)
    model_version = models.PositiveIntegerField(default=0, help_text='Version number of classifier model if source is Computer (YYYYMMDD)')
    retrained_model_version = models.PositiveBigIntegerField(default=0, help_text='If classifier has models that are re-trained locally (e.g. Face) then we want to store this too (YYYYMMDDHHMMSS)')
    confidence = models.FloatField()
    significance = models.FloatField(null=True)
    verified = models.BooleanField(default=False)
    hidden = models.BooleanField(default=False)
    # Optional bounding boxes from object detection or face detection
    position_x = models.FloatField(null=True)
    position_y = models.FloatField(null=True)
    size_x = models.FloatField(null=True)
    size_y = models.FloatField(null=True)
    # A place to store extra JSON data such as face feature positions for eyes, nose and mouth
    extra_data = models.TextField(null=True)
    deleted = models.BooleanField(default=False)

    objects = PhotoRelatedForUserQuerySet.as_manager()

    class Meta:
        ordering = ['-significance']

    def __str__(self):
        return '{}: {}'.format(self.photo, self.tag)


PHOTO_EMBEDDING_TYPE_CHOICES = (
    ('C', 'CLIP'),  # CLIP ViT-B/32 semantic embedding
)


class PhotoEmbedding(UUIDModel, VersionedModel):
    photo = models.ForeignKey(Photo, related_name='embeddings', on_delete=models.CASCADE)
    type = models.CharField(max_length=16, choices=PHOTO_EMBEDDING_TYPE_CHOICES, db_index=True, help_text='Which model produced the embedding, e.g. CLIP')
    model_version = models.PositiveIntegerField(default=0, help_text='Version number of the model that produced this embedding (YYYYMMDD)')
    embedding = models.BinaryField(help_text='Raw little-endian float32 bytes of the embedding vector')

    objects = PhotoRelatedForUserQuerySet.as_manager()

    class Meta:
        unique_together = [['photo', 'type']]

    def __str__(self):
        return '{}: {}'.format(self.photo_id, self.type)


TASK_STATUS_CHOICES = (
    ('P', 'Pending'),
    ('S', 'Started'),
    ('C', 'Completed'),
    ('F', 'Failed'),
    ('M', 'Memory Wait'),
    ('D', 'Delayed'),
)


class Task(UUIDModel, VersionedModel):
    type = models.CharField(max_length=128, db_index=True)
    subject_id = models.UUIDField(db_index=True)
    status = models.CharField(max_length=1, choices=TASK_STATUS_CHOICES, default='P', db_index=True)
    priority = models.IntegerField(default=0, db_index=True)  # Higher = higher priority (like k8s)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    memory_retry_at = models.DateTimeField(null=True, blank=True)
    delayed_until = models.DateTimeField(null=True, blank=True)
    parent = models.ForeignKey('self', related_name='children', null=True, on_delete=models.CASCADE)
    complete_with_children = models.BooleanField(default=False)
    library = models.ForeignKey(Library, related_name='task_library', on_delete=models.CASCADE, null=True, blank=True)

    class Meta:
        ordering = ['-priority', 'created_at']  # Higher priority first, then oldest first

    def __str__(self):
        return '{}: {}'.format(self.type, self.created_at)

    def claim(self):
        """Atomically claim a Pending task for processing.

        Uses a conditional UPDATE so that when several processor replicas
        fetch the same Pending task, only one of them wins the claim and
        the others skip it. Returns True if this caller claimed the task.
        """
        now = timezone.now()
        claimed = Task.objects.filter(pk=self.pk, status='P').update(
            status='S', started_at=now, updated_at=now)
        if claimed:
            self.refresh_from_db()
        return bool(claimed)

    def complete(self, next_type=None, next_subject_id=None):
        # Atomically transition to Completed. If another process completed
        # this task already, do nothing - otherwise concurrent completions
        # would each create their own downstream task chain.
        now = timezone.now()
        updated = Task.objects.filter(pk=self.pk).exclude(status='C').update(
            status='C', finished_at=now, updated_at=now)
        if not updated:
            return
        self.refresh_from_db()

        # Create next task in the chain if there should be one
        if not self.parent and next_type:
            Task(type=next_type, subject_id=next_subject_id, library=self.library).save()

        if self.parent and self.parent.complete_with_children:
            # If all siblings are complete, we should mark our parent as complete
            with transaction.atomic():
                # Lock the parent row so only one completing child at a time
                # runs the all-siblings-complete check
                parent = Task.objects.select_for_update().get(pk=self.parent_id)
                if parent.status != 'C' and not parent.children.exclude(status='C').exists():
                    parent.complete(
                        next_type=next_type, next_subject_id=next_subject_id)

    def failed(self, error=None, traceback=None):
        # Atomically transition to Failed. Never clobber a concurrent
        # completion - a task that already Completed stays Completed.
        now = timezone.now()
        updated = Task.objects.filter(pk=self.pk).exclude(status='C').update(
            status='F', finished_at=now, updated_at=now)
        if updated:
            self.refresh_from_db()

        if error:
            logger.error(error)

    def memory_wait(self):
        """Mark task as waiting for memory, to be retried later."""
        from datetime import timedelta
        from django.conf import settings
        retry_seconds = getattr(settings, 'CLASSIFIER_MEMORY_RETRY_SECONDS', 300)
        self.status = 'M'
        self.memory_retry_at = timezone.now() + timedelta(seconds=retry_seconds)
        self.save()

    def delay(self, seconds=10):
        """Mark task as delayed, to start processing after a delay.

        Used to debounce rapid user actions like multiple rotation clicks.
        """
        from datetime import timedelta
        self.status = 'D'
        self.delayed_until = timezone.now() + timedelta(seconds=seconds)
        self.save()
