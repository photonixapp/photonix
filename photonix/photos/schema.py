import os
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, When, Value, IntegerField
from django.utils import timezone
import django_filters
from django_filters import CharFilter, OrderingFilter
import graphene
from graphene_django.filter import DjangoFilterConnectionField
from graphene_django.types import DjangoObjectType
from graphql_jwt.decorators import login_required
from graphql import GraphQLError

from photonix.accounts.schema import UserType
from photonix.photos.utils.library_paths import (
    CANNOT_CREATE_MESSAGE, require_library_admin, validate_library_path)
from photonix.photos.utils.tasks import count_remaining_task
from photonix.web.utils import demo_user_locked
from .models import Library, Camera, Lens, Photo, Tag, PhotoTag, LibraryInvitation, LibraryPath, LibraryUser, PhotoFile, Task
from photonix.photos.utils.filter_photos import filter_photos_queryset, sort_photos_exposure
from photonix.photos.utils.metadata import PhotoMetadata
from django.db.models.functions import Lower

User = get_user_model()


class LibraryType(DjangoObjectType):
    class Meta:
        model = Library
        # age_identity_enc is the library's sealed private key; never expose it.
        exclude = ('age_identity_enc',)


class CameraType(DjangoObjectType):
    class Meta:
        model = Camera
        fields = "__all__"


class LensType(DjangoObjectType):
    class Meta:
        model = Lens
        fields = "__all__"


class PhotoTagType(DjangoObjectType):
    show_verify_icon = graphene.Boolean()

    class Meta:
        model = PhotoTag
        fields = "__all__"

    def resolve_show_verify_icon(self, info):
        if self.tag.type == 'F' and not self.verified and self.tag.photo_tags.filter(verified=True).exists():
            return True
        return False

class PhotoFileType(DjangoObjectType):
    class Meta:
        model = PhotoFile
        # spool_path is a server-side filesystem path; the other two are
        # internal object storage bookkeeping.
        exclude = ('spool_path', 'delete_source', 'stored_multipart', 'migration_source_path', 'migration_owned')


class CustomNode(graphene.Node):

    class Meta:
        name = 'Node'

    @staticmethod
    def to_global_id(type, id):
        return id

class PhotoInterface(graphene.Interface):
    photo_tags__tag__id = graphene.String()
    multi_filter = graphene.String()


class PhotoNode(DjangoObjectType):
    url = graphene.String()
    location = graphene.List(graphene.Float)
    width = graphene.Int()
    height = graphene.Int()
    generic_tags = graphene.List(PhotoTagType)
    photo_file = graphene.List(PhotoFileType)
    base_file_path = graphene.String()
    base_file_id = graphene.UUID()
    rotation = graphene.Int()
    user_rotation = graphene.Int()
    download_url = graphene.String()
    tile_max_dimension = graphene.Int()

    color_tags = graphene.List(PhotoTagType)
    location_tags = graphene.List(PhotoTagType)
    person_tags = graphene.List(PhotoTagType)
    style_tags = graphene.List(PhotoTagType)
    object_tags = graphene.List(PhotoTagType)
    event_tags = graphene.List(PhotoTagType)

    class Meta:
        model = Photo
        fields = "__all__"
        interfaces = (CustomNode, PhotoInterface)

    def resolve_location(self, info):
        if self.latitude and self.longitude:
            return [self.latitude, self.longitude]
        return None

    def resolve_url(self, info):
        size = settings.THUMBNAIL_SIZES[-1]
        return self.thumbnail_url(size)

    def resolve_width(self, info):
        return self.dimensions[0]

    def resolve_height(self, info):
        return self.dimensions[1]

    def resolve_generic_tags(self, info):
        return self.photo_tags.filter(tag__type='G')

    def resolve_photo_file(self, info):
        return self.files.all().order_by('-file_modified_at')

    def resolve_base_file_path(self, info):
        return self.base_file.path

    def resolve_base_file_id(self, info):
        return self.base_file.id

    def resolve_rotation(self, info):
        """Return total rotation to apply (exif_rotation + user_rotation).

        Thumbnails are stored without rotation, so frontend applies this
        via CSS transform.
        """
        base_file = self.base_file
        exif_rotation = getattr(base_file, 'exif_rotation', 0) or 0
        user_rotation = getattr(base_file, 'user_rotation', 0) or 0
        return (exif_rotation + user_rotation) % 360

    def resolve_user_rotation(self, info):
        """Return just the user-specified rotation adjustment.

        Frontend uses this for the rotate buttons - it saves this value
        back via the mutation, not the combined rotation.
        """
        return getattr(self.base_file, 'user_rotation', 0) or 0

    def resolve_download_url(self, info):
        return self.download_url

    def resolve_tile_max_dimension(self, info):
        """Longest side in pixels of what deep-zoom tiles are cut from. Below
        the photo's own size for a remote photo whose original has not been
        loaded (see LoadOriginal). Never touches the bucket."""
        from photonix.storage.library import tile_max_dimension

        base_file = self.base_file
        return tile_max_dimension(base_file) if base_file else None

    def resolve_color_tags(self, info):
        return self.photo_tags.filter(tag__type='C')

    def resolve_location_tags(self, info):
        return self.photo_tags.filter(tag__type='L')

    def resolve_person_tags(self, info):
        return self.photo_tags.filter(tag__type='F')

    def resolve_style_tags(self, info):
        return self.photo_tags.filter(tag__type='S')

    def resolve_object_tags(self, info):
        return self.photo_tags.filter(tag__type='O')

    def resolve_event_tags(self, info):
        return self.photo_tags.filter(tag__type='E')


class PhotoFilter(django_filters.FilterSet):
    multi_filter = CharFilter(method='multi_filter_filter')

    class Meta:
        model = Photo
        fields = {
            'aperture': ['exact'],
            'camera__id': ['exact'],
            'camera__make': ['exact', 'icontains'],
            'lens__id': ['exact'],
            'photo_tags__tag__id': ['exact', 'in', 'icontains'],
            'photo_tags__tag__name': ['exact', 'icontains', 'in'],
            'library__id': ['exact'],
            'id': ['exact'],
        }

    def sanitize(self, value_list):
        return [v for v in value_list if v != '' and v not in ['in', 'near', 'during', 'taken', 'on', 'of']]  # Remove empty items

    def customize(self, value):
        return value

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        if not queryset.query.order_by:
            # Stable order so that pages can't overlap when taken_at is equal
            queryset = queryset.order_by('-taken_at', '-id')
        # The photo_tags__* arguments join rows, one per matching tag
        return queryset.distinct()

    def multi_filter_filter(self, queryset, name, value):
        if 'library_id:' not in value:
            raise GraphQLError('library_id not supplied!')
        filters = value.split(' ')
        filters = self.sanitize(filters)
        # filters = map(self.customize, filters)
        photos_list = filter_photos_queryset(filters, queryset)
        return photos_list


class LocationTagType(DjangoObjectType):
    class Meta:
        model = Tag
        fields = "__all__"


class ObjectTagType(DjangoObjectType):
    class Meta:
        model = Tag
        fields = "__all__"


class PersonTagType(DjangoObjectType):
    class Meta:
        model = Tag
        fields = "__all__"


class ColorTagType(DjangoObjectType):
    class Meta:
        model = Tag
        fields = "__all__"


class StyleTagType(DjangoObjectType):
    class Meta:
        model = Tag
        fields = "__all__"


class EventTagType(DjangoObjectType):
    class Meta:
        model = Tag
        fields = "__all__"


class LibrarySetting(graphene.ObjectType):
    """To pass fields for library setting query api."""

    library = graphene.Field(LibraryType)
    source_folder = graphene.String()
    watch_photos = graphene.Boolean()
    import_path = graphene.String()
    delete_after_import = graphene.Boolean()


def library_setting_dict(library):
    """Shape a Library into the LibrarySetting response object."""
    store_path = library.paths.filter(type='St').first()
    import_path = library.paths.filter(type='Im').first()
    return {
        'library': library,
        'source_folder': store_path.path if store_path else None,
        'watch_photos': store_path.watch_for_changes if store_path else False,
        'import_path': import_path.path if import_path else None,
        'delete_after_import': import_path.delete_after_import if import_path else False,
    }


def reject_object_storage_path_change(library, source_folder=None, watch_photos=None):
    """The source folder of an S3 library is its bucket name, and watching
    applies only to local folders; neither may be changed from the UI.
    Values equal to the current ones pass (the settings form always resends
    the current source folder); None means "not submitted"."""
    store_path = library.paths.filter(type='St', backend_type='S3').first()
    if not store_path:
        return
    folder_changed = source_folder is not None and source_folder.strip() != store_path.path
    watch_changed = watch_photos is not None and bool(watch_photos) != bool(store_path.watch_for_changes)
    if folder_changed or watch_changed:
        raise GraphQLError(
            'This library is stored in object storage; its source folder and '
            'folder watching cannot be changed here.')


def require_library_owner(user, library_id):
    """Return the Library if user is one of its owners, else raise.

    The two conditions in one filter() call constrain the same LibraryUser
    join row, so this cannot be satisfied by being a non-owner member of the
    library while owning a different one.
    """
    library = Library.objects.filter(id=library_id, users__user=user, users__owner=True).first()
    if not library:
        raise GraphQLError('User is not the owner of library!')
    return library


class LibraryUserType(DjangoObjectType):
    class Meta:
        model = LibraryUser
        fields = ('id', 'user', 'owner', 'created_at')


class LibraryInvitationType(DjangoObjectType):
    url = graphene.String()

    class Meta:
        model = LibraryInvitation
        fields = ('id', 'created_by', 'created_at', 'expires_at')

    def resolve_url(self, info):
        return f'/invite/{self.id}'


class InvitationInfo(graphene.ObjectType):
    """Public preview of an invitation for the accept page."""

    valid = graphene.Boolean()
    library_name = graphene.String()
    invited_by = graphene.String()

class PhotoMetadataFields(graphene.ObjectType):
    """ Metadata about photo as extracted by exiftool """
    data = graphene.types.generic.GenericScalar()
    ok = graphene.Boolean()

class TagNode(DjangoObjectType):

    photos_count = graphene.Int()
    cover_image = graphene.Field(PhotoNode)

    class Meta:
        model = Tag
        fields = "__all__"
        filter_fields = {
            'name': ['exact', 'icontains', 'istartswith'],
        }
        order_by = OrderingFilter(
            fields=(
                ('name'),
            )
        )
        interfaces = (CustomNode, PhotoInterface)

    def resolve_photos_count(self, info):
        return self.photo_tags.count()

    def resolve_cover_image(self, info):
        if self.photo_tags.count():
            return self.photo_tags.order_by('-photo__taken_at')[0].photo
        return None

class TaskType(graphene.ObjectType):
    """Different type of tasks."""

    generate_thumbnails = graphene.types.generic.GenericScalar()
    process_raw = graphene.types.generic.GenericScalar()
    classify_color = graphene.types.generic.GenericScalar()
    classify_location = graphene.types.generic.GenericScalar()
    classify_object = graphene.types.generic.GenericScalar()
    classify_style = graphene.types.generic.GenericScalar()
    classify_face = graphene.types.generic.GenericScalar()
    classify_event = graphene.types.generic.GenericScalar()
    classify_clip = graphene.types.generic.GenericScalar()


class PhotosAroundType(graphene.ObjectType):
    """Response type for photos_around query."""
    photo_ids = graphene.List(graphene.String)
    rotations = graphene.types.generic.GenericScalar()
    current_index = graphene.Int()


class SemanticSearchResult(graphene.ObjectType):
    """A photo matched by CLIP semantic search, with its similarity score."""
    photo = graphene.Field(PhotoNode)
    score = graphene.Float()


class Query(graphene.ObjectType):
    all_libraries = graphene.List(LibraryType)
    camera = graphene.Field(CameraType, id=graphene.UUID(), make=graphene.String(), model=graphene.String())
    all_cameras = graphene.List(CameraType, library_id=graphene.UUID())

    lens = graphene.Field(LensType, id=graphene.UUID(), name=graphene.String())
    all_lenses = graphene.List(LensType, library_id=graphene.UUID())

    all_apertures = graphene.List(graphene.Float, library_id=graphene.UUID())
    all_exposures = graphene.List(graphene.String, library_id=graphene.UUID())
    all_iso_speeds = graphene.List(graphene.Int, library_id=graphene.UUID())
    all_focal_lengths = graphene.List(graphene.Float, library_id=graphene.UUID())
    all_metering_modes = graphene.List(graphene.String, library_id=graphene.UUID())
    all_drive_modes = graphene.List(graphene.String, library_id=graphene.UUID())
    all_shooting_modes = graphene.List(graphene.String, library_id=graphene.UUID())

    photo = graphene.Field(PhotoNode, id=graphene.UUID())
    all_photos = DjangoFilterConnectionField(PhotoNode, filterset_class=PhotoFilter, max_limit=None)
    map_photos = DjangoFilterConnectionField(PhotoNode, filterset_class=PhotoFilter)
    semantic_search_photos = graphene.List(
        SemanticSearchResult,
        library_id=graphene.UUID(required=True),
        query=graphene.String(required=True),
        first=graphene.Int(default_value=50),
        description="Search a library's photos by natural-language description using CLIP embeddings",
    )
    photos_around = graphene.Field(
        PhotosAroundType,
        photo_id=graphene.UUID(required=True),
        count=graphene.Int(default_value=100),
        multi_filter=graphene.String(),
        description="Get photo IDs around a specific photo for navigation"
    )

    all_location_tags = graphene.List(LocationTagType, library_id=graphene.UUID(), multi_filter=graphene.String())
    all_object_tags = graphene.List(ObjectTagType, library_id=graphene.UUID(), multi_filter=graphene.String())
    all_person_tags = graphene.List(PersonTagType, library_id=graphene.UUID(), multi_filter=graphene.String())
    all_color_tags = graphene.List(ColorTagType, library_id=graphene.UUID(), multi_filter=graphene.String())
    all_style_tags = graphene.List(StyleTagType, library_id=graphene.UUID(), multi_filter=graphene.String())
    all_event_tags = graphene.List(EventTagType, library_id=graphene.UUID(), multi_filter=graphene.String())
    all_generic_tags = graphene.List(LocationTagType, library_id=graphene.UUID(), multi_filter=graphene.String())
    library_setting = graphene.Field(LibrarySetting, library_id=graphene.UUID())
    library_users = graphene.List(LibraryUserType, library_id=graphene.UUID(required=True))
    library_invitations = graphene.List(LibraryInvitationType, library_id=graphene.UUID(required=True))
    invitation_info = graphene.Field(InvitationInfo, token=graphene.String(required=True))
    photo_file_metadata = graphene.Field(PhotoMetadataFields, photo_file_id=graphene.UUID())
    album_list = DjangoFilterConnectionField(TagNode, library_id=graphene.UUID(), max_limit=None)
    task_progress = graphene.Field(TaskType)

    @login_required
    def resolve_all_libraries(self, info, **kwargs):
        user = info.context.user
        return Library.objects.filter(users__user=user)

    @login_required
    def resolve_camera(self, info, **kwargs):
        user = info.context.user
        id = kwargs.get('id')
        make = kwargs.get('make')
        model = kwargs.get('model')

        if id is not None:
            return Camera.objects.for_user(user).get(pk=id)

        if make is not None and model is not None:
            return Camera.objects.for_user(user).get(make=make, model=model)

        return None

    @login_required
    def resolve_all_cameras(self, info, **kwargs):
        user = info.context.user
        return Camera.objects.filter(
            library__users__user=user, library__id=kwargs.get('library_id'))

    @login_required
    def resolve_lens(self, info, **kwargs):
        user = info.context.user
        id = kwargs.get('id')
        name = kwargs.get('name')

        if id is not None:
            return Lens.objects.for_user(user).get(pk=id)

        if name is not None:
            return Lens.objects.for_user(user).get(name=name)

        return None

    @login_required
    def resolve_all_lenses(self, info, **kwargs):
        user = info.context.user
        return Lens.objects.filter(library__users__user=user, library__id=kwargs.get('library_id'))

    @login_required
    def resolve_all_apertures(self, info, **kwargs):
        user = info.context.user
        return Photo.objects.filter(library__users__user=user, library__id=kwargs.get('library_id')).exclude(aperture__isnull=True).values_list('aperture', flat=True).distinct().order_by('aperture')

    @login_required
    def resolve_all_exposures(self, info, **kwargs):
        user = info.context.user
        photo_list = Photo.objects.filter(library__users__user=user, library__id=kwargs.get('library_id')).exclude(exposure__isnull=True).values_list('exposure', flat=True).distinct().order_by('exposure')
        return sorted(photo_list, key=sort_photos_exposure)

    @login_required
    def resolve_all_iso_speeds(self, info, **kwargs):
        user = info.context.user
        return Photo.objects.filter(library__users__user=user, library__id=kwargs.get('library_id')).exclude(iso_speed__isnull=True).values_list('iso_speed', flat=True).distinct().order_by('iso_speed')

    @login_required
    def resolve_all_focal_lengths(self, info, **kwargs):
        user = info.context.user
        return Photo.objects.filter(library__users__user=user, library__id=kwargs.get('library_id')).exclude(focal_length__isnull=True).values_list('focal_length', flat=True).distinct().order_by('focal_length')

    @login_required
    def resolve_all_metering_modes(self, info, **kwargs):
        user = info.context.user
        return Photo.objects.filter(library__users__user=user, library__id=kwargs.get('library_id')).exclude(metering_mode__isnull=True).values_list('metering_mode', flat=True).distinct().order_by('metering_mode')

    @login_required
    def resolve_all_drive_modes(self, info, **kwargs):
        user = info.context.user
        return Photo.objects.filter(library__users__user=user, library__id=kwargs.get('library_id')).exclude(drive_mode__isnull=True).values_list('drive_mode', flat=True).distinct().order_by('drive_mode')

    @login_required
    def resolve_all_shooting_modes(self, info, **kwargs):
        user = info.context.user
        return Photo.objects.filter(library__users__user=user, library__id=kwargs.get('library_id')).exclude(shooting_mode__isnull=True).values_list('shooting_mode', flat=True).distinct().order_by('shooting_mode')

    @login_required
    def resolve_photo(self, info, **kwargs):
        id = kwargs.get('id')
        if id is not None:
            return Photo.objects.for_user(info.context.user).get(pk=id)
        return None

    @login_required
    def resolve_all_photos(self, info, **kwargs):
        user = info.context.user
        return Photo.objects.filter(library__users__user=user, thumbnailed_version__isnull=False, deleted=False)

    @login_required
    def resolve_map_photos(self, info, **kwargs):
        user = info.context.user
        return Photo.objects.filter(library__users__user=user, deleted=False).exclude(latitude__isnull=True, longitude__isnull=True)

    @login_required
    def resolve_semantic_search_photos(self, info, **kwargs):
        """Rank a library's photos by CLIP similarity to a natural-language query.

        Scoped to libraries the requesting user is a member of so results can
        never leak another user's photos - the same authorization the other
        photo queries enforce via for_user()/library__users__user.
        """
        user = info.context.user
        library_id = kwargs.get('library_id')
        query = kwargs.get('query')
        # Server-side cap: the query is un-paginated, so an arbitrary `first`
        # would make the response (and the ANN over-fetch) unbounded.
        first = min(max(kwargs.get('first', 50), 1), 500)

        # Only search libraries this user belongs to, and only when the
        # library has opted in to CLIP - otherwise this query would trigger
        # the ~340 MB model download the toggle exists to prevent.
        library = Library.objects.filter(id=library_id, users__user=user).first()
        if library is None or not library.classification_clip_enabled:
            return []
        if not query or not query.strip():
            return []

        from photonix.classifiers.clip.model import semantic_search
        from photonix.classifiers.model_manager import InsufficientMemoryError
        try:
            ranked = semantic_search(library_id, query, first=first)
        except InsufficientMemoryError:
            # Memory gate / load-cooldown contention with the classifier
            # processes - transient, so tell the user to retry rather than
            # surfacing the internal exception text.
            raise GraphQLError(
                'Semantic search is temporarily unavailable while models are '
                'loading. Please try again in a few seconds.')
        if not ranked:
            return []

        # Fetch the matched photos in one query, scoped to the user, then keep
        # the similarity ordering the search returned.
        photos = Photo.objects.filter(
            id__in=[photo_id for photo_id, _ in ranked],
            library__users__user=user,
            deleted=False,
        )
        photos_by_id = {str(photo.id): photo for photo in photos}
        results = []
        for photo_id, score in ranked:
            photo = photos_by_id.get(photo_id)
            if photo is not None:
                results.append(SemanticSearchResult(photo=photo, score=score))
        return results

    @login_required
    def resolve_photos_around(self, info, **kwargs):
        """
        Fetch photo IDs around a specific photo for navigation.

        Returns up to `count` photos before and after the specified photo,
        in the default ordering (-taken_at). Also returns rotations for each photo.
        When `multi_filter` is supplied, neighbours are restricted to photos
        matching the filter so navigation stays within the filtered context.
        """
        user = info.context.user
        photo_id = kwargs.get('photo_id')
        count = kwargs.get('count', 100)
        multi_filter = kwargs.get('multi_filter')

        # Get the target photo, scoped to the requesting user's libraries so a
        # caller can't discover another user's photo id/rotation by bare pk.
        try:
            target_photo = Photo.objects.for_user(user).get(pk=photo_id)
        except Photo.DoesNotExist:
            return None

        # Base queryset - same as all_photos
        base_qs = Photo.objects.filter(
            library__users__user=user,
            library=target_photo.library,
            thumbnailed_version__isnull=False,
            deleted=False
        ).order_by('-taken_at', '-id')

        # Restrict neighbours to the active search/filter context (same
        # semantics as the all_photos multi_filter). The target photo itself is
        # always included so the viewer can render it even if it no longer
        # matches the filter.
        if multi_filter:
            filters = [
                v for v in multi_filter.split(' ')
                if v != '' and v not in ['in', 'near', 'during', 'taken', 'on', 'of']
            ]
            base_qs = filter_photos_queryset(filters, base_qs).order_by('-taken_at', '-id')

        # Get photos taken after (or at same time but different id) - these come BEFORE in the list
        # Since ordering is -taken_at, photos with later taken_at come first
        photos_before_qs = base_qs.filter(
            taken_at__gt=target_photo.taken_at
        ).order_by('taken_at', 'id')[:count]  # Order ascending to get closest first
        photos_before = list(reversed(photos_before_qs))  # Reverse to get proper order

        # Get photos taken before (or at same time) - these come AFTER in the list
        photos_after_qs = base_qs.filter(
            taken_at__lt=target_photo.taken_at
        ).order_by('-taken_at', '-id')[:count]
        photos_after = list(photos_after_qs)

        # Handle photos with same taken_at as target
        same_time_photos = list(base_qs.filter(taken_at=target_photo.taken_at).exclude(id=photo_id))
        # Same order as the grid: id descending
        photos_before += [p for p in same_time_photos if str(p.id) > str(photo_id)]
        photos_after = [p for p in same_time_photos if str(p.id) < str(photo_id)] + photos_after

        # Combine: before + target + after
        all_photos = photos_before + [target_photo] + photos_after
        photo_ids = [str(p.id) for p in all_photos]
        current_index = len(photos_before)

        # Build rotations dict
        rotations = {}
        for p in all_photos:
            base_file = p.base_file
            if base_file:
                exif_rotation = getattr(base_file, 'exif_rotation', 0) or 0
                user_rotation = getattr(base_file, 'user_rotation', 0) or 0
                rotations[str(p.id)] = (exif_rotation + user_rotation) % 360

        return {
            'photo_ids': photo_ids,
            'rotations': rotations,
            'current_index': current_index,
        }

    @login_required
    def resolve_all_location_tags(self, info, **kwargs):
        user = info.context.user
        if kwargs.get('multi_filter'):
            if not kwargs.get('library_id'):
                raise GraphQLError('library_id not supplied!')
            filters = kwargs.get('multi_filter').split(' ')
            photos_list = filter_photos_queryset(
                filters, Photo.objects.filter(library__users__user=user),
                kwargs.get('library_id'))
            return Tag.objects.filter(library__users__user=user, library__id=kwargs.get('library_id'), type='L', photo_tags__photo__in=photos_list).distinct()
        return Tag.objects.filter(library__users__user=user, library__id=kwargs.get('library_id'), type='L')

    @login_required
    def resolve_all_object_tags(self, info, **kwargs):
        user = info.context.user
        if kwargs.get('multi_filter'):
            if not kwargs.get('library_id'):
                raise GraphQLError('library_id not supplied!')
            filters = kwargs.get('multi_filter').split(' ')
            photos_list = filter_photos_queryset(
                filters, Photo.objects.filter(library__users__user=user),
                kwargs.get('library_id'))
            return Tag.objects.filter(library__users__user=user, library__id=kwargs.get('library_id'), type='O', photo_tags__photo__in=photos_list).distinct()
        return Tag.objects.filter(library__users__user=user, library__id=kwargs.get('library_id'), type='O')

    @login_required
    def resolve_all_person_tags(self, info, **kwargs):
        user = info.context.user
        if kwargs.get('multi_filter'):
            if not kwargs.get('library_id'):
                raise GraphQLError('library_id not supplied!')
            filters = kwargs.get('multi_filter').split(' ')
            photos_list = filter_photos_queryset(
                filters, Photo.objects.filter(library__users__user=user),
                kwargs.get('library_id'))
            # Sort Person tags but keep "Unknown..." ones at the end
            return Tag.objects.filter(
                library__users__user=user,
                library__id=kwargs.get('library_id'),
                type='F',
                photo_tags__photo__in=photos_list
            ).annotate(
                unknown_tag=Case(
                    When(name__startswith='Unknown', then=Value(1)),
                    default=Value(2),
                    output_field=IntegerField(),
                )
            ).order_by("-unknown_tag", Lower('name')).distinct()
        # Sort Person tags but keep "Unknown..." ones at the end
        return Tag.objects.filter(
            library__users__user=user,
            library__id=kwargs.get('library_id'),
            type='F',
            photo_tags__deleted=False
        ).annotate(
            unknown_tag=Case(
                When(name__startswith='Unknown', then=Value(1)),
                default=Value(2),
                output_field=IntegerField(),
            )
        ).order_by("-unknown_tag", Lower('name')).distinct()

    @login_required
    def resolve_all_color_tags(self, info, **kwargs):
        user = info.context.user
        if kwargs.get('multi_filter'):
            if not kwargs.get('library_id'):
                raise GraphQLError('library_id not supplied!')
            filters = kwargs.get('multi_filter').split(' ')
            photos_list = filter_photos_queryset(
                filters, Photo.objects.filter(library__users__user=user),
                kwargs.get('library_id'))
            return Tag.objects.filter(library__users__user=user, library__id=kwargs.get('library_id'), type='C', photo_tags__photo__in=photos_list).distinct()
        return Tag.objects.filter(library__users__user=user, library__id=kwargs.get('library_id'), type='C')

    @login_required
    def resolve_all_style_tags(self, info, **kwargs):
        user = info.context.user
        if kwargs.get('multi_filter'):
            if not kwargs.get('library_id'):
                raise GraphQLError('library_id not supplied!')
            filters = kwargs.get('multi_filter').split(' ')
            photos_list = filter_photos_queryset(
                filters, Photo.objects.filter(library__users__user=user),
                kwargs.get('library_id'))
            return Tag.objects.filter(library__users__user=user, library__id=kwargs.get('library_id'), type='S', photo_tags__photo__in=photos_list).distinct()
        return Tag.objects.filter(library__users__user=user, library__id=kwargs.get('library_id'), type='S')

    @login_required
    def resolve_all_event_tags(self, info, **kwargs):
        user = info.context.user
        if kwargs.get('multi_filter'):
            if not kwargs.get('library_id'):
                raise GraphQLError('library_id not supplied!')
            filters = kwargs.get('multi_filter').split(' ')
            photos_list = filter_photos_queryset(
                filters, Photo.objects.filter(library__users__user=user),
                kwargs.get('library_id'))
            return Tag.objects.filter(library__users__user=user, library__id=kwargs.get('library_id'), type='E', photo_tags__photo__in=photos_list).distinct()
        return Tag.objects.filter(library__users__user=user, library__id=kwargs.get('library_id'), type='E')

    @login_required
    def resolve_all_generic_tags(self, info, **kwargs):
        user = info.context.user
        if kwargs.get('multi_filter'):
            if not kwargs.get('library_id'):
                raise GraphQLError('library_id not supplied!')
            filters = kwargs.get('multi_filter').split(' ')
            photos_list = filter_photos_queryset(
                filters, Photo.objects.filter(library__users__user=user),
                kwargs.get('library_id'))
            return Tag.objects.filter(library__users__user=user, library__id=kwargs.get('library_id'), type='G', photo_tags__photo__in=photos_list).distinct()
        return Tag.objects.filter(library__users__user=user, library__id=kwargs.get('library_id'), type='G')

    @login_required
    def resolve_library_setting(self, info, **kwargs):
        """Api for library setting query."""
        # always pass a dictionary for `library_setting`
        user = info.context.user
        library = require_library_owner(user, kwargs.get('library_id'))
        return library_setting_dict(library)

    @login_required
    def resolve_library_users(self, info, library_id):
        user = info.context.user
        # Any member may see who else is in the library; only owners may
        # change memberships (mutations below).
        if not Library.objects.filter(id=library_id, users__user=user).exists():
            raise GraphQLError('User is not a member of library!')
        return LibraryUser.objects.filter(library_id=library_id).select_related('user').order_by('created_at')

    @login_required
    def resolve_library_invitations(self, info, library_id):
        user = info.context.user
        require_library_owner(user, library_id)
        return LibraryInvitation.objects.filter(
            library_id=library_id, revoked=False, accepted_at__isnull=True,
            expires_at__gt=timezone.now()).order_by('created_at')

    def resolve_invitation_info(self, info, token):
        # Public by design: the unguessable token is the authorization.
        invitation = LibraryInvitation.get_valid(token)
        if not invitation:
            return {'valid': False}
        return {
            'valid': True,
            'library_name': invitation.library.name,
            'invited_by': invitation.created_by.username,
        }

    @login_required
    def resolve_photo_file_metadata(self, info, **kwargs):
        """Return metadata for photofile."""
        photo_file = PhotoFile.objects.for_user(info.context.user).filter(id=kwargs.get('photo_file_id'))
        if photo_file and photo_file[0].is_remote:
            # exiftool needs the file: only answer if the original is already
            # on this machine (spooled, or fetched for a download)
            from photonix.storage.library import cached_original
            local_path = cached_original(photo_file[0])
            if local_path:
                return {'data': PhotoMetadata(local_path).get_all(), 'ok': True}
            return {'ok': False}
        if photo_file and os.path.exists(photo_file[0].path):
            metadata = PhotoMetadata(photo_file[0].path)
            return {
                'data': metadata.get_all(),
                'ok': True
            }
        return {'ok': False}

    @login_required
    def resolve_album_list(self, info, **kwargs):
        """Show albums list."""
        user = info.context.user
        return Tag.objects.filter(library__users__user=user, library__id=kwargs.get('library_id'), type='A').distinct()

    @login_required
    def resolve_task_progress(self, info, **kwargs):
        """Return No. of remaining and total tasks with there diffrent types."""
        return {
            "generate_thumbnails": count_remaining_task('generate_thumbnails'),
            "process_raw": count_remaining_task('process_raw'),
            "classify_color": count_remaining_task('classify.color'),
            "classify_location": count_remaining_task('classify.location'),
            "classify_object": count_remaining_task('classify.object'),
            "classify_style": count_remaining_task('classify.style'),
            "classify_face": count_remaining_task('classify.face'),
            "classify_event": count_remaining_task('classify.event'),
            "classify_clip": count_remaining_task('classify.clip')}


class LibraryInput(graphene.InputObjectType):
    """LibraryInput to take input of library fields from frontend."""

    classification_color_enabled = graphene.Boolean()
    classification_location_enabled = graphene.Boolean()
    classification_style_enabled = graphene.Boolean()
    classification_object_enabled = graphene.Boolean()
    classification_face_enabled = graphene.Boolean()
    classification_event_enabled = graphene.Boolean()
    classification_clip_enabled = graphene.Boolean()
    source_folder = graphene.String(required=False)
    watch_photos = graphene.Boolean(required=False)
    user_id = graphene.ID()
    library_id = graphene.ID()


class UpdateLibraryColorEnabled(graphene.Mutation):
    """To update data in database that will be passed from frontend ColorEnabled api."""

    class Arguments:
        """To set arguments in for mute method."""

        input = LibraryInput(required=False)

    ok = graphene.Boolean()
    classification_color_enabled = graphene.Boolean()

    @staticmethod
    def mutate(root, info, input=None):
        """Method to save the updated data for ColorEnabled api."""
        ok = False
        user = info.context.user
        libraries = Library.objects.filter(users__user=user, users__owner=True, id=input.library_id)
        if libraries and demo_user_locked(user):
            raise GraphQLError('Library cannot be changed in demo mode!')
        if libraries and str(input.get('classification_color_enabled')) != 'None':
            library_obj = libraries[0]
            library_obj.classification_color_enabled = input.classification_color_enabled
            library_obj.save()
            ok = True
            return UpdateLibraryColorEnabled(
                ok=ok,
                classification_color_enabled=library_obj.classification_color_enabled)
        if not libraries:
            raise Exception('User is not the owner of library!')
        else:
            return UpdateLibraryColorEnabled(ok=ok, classification_color_enabled=None)


class UpdateLibraryLocationEnabled(graphene.Mutation):
    """To update data in database that will be passed from frontend LocationEnabled api."""

    class Arguments:
        """To set arguments in for mute method."""

        input = LibraryInput(required=False)

    ok = graphene.Boolean()
    classification_location_enabled = graphene.Boolean()

    @staticmethod
    def mutate(root, info, input=None):
        """Method to save the updated data for LocationEnabled api."""
        ok = False
        user = info.context.user
        libraries = Library.objects.filter(users__user=user, users__owner=True, id=input.library_id)
        if libraries and demo_user_locked(user):
            raise GraphQLError('Library cannot be changed in demo mode!')
        if libraries and str(input.get('classification_location_enabled')) != 'None':
            library_obj = libraries[0]
            library_obj.classification_location_enabled = input.classification_location_enabled
            library_obj.save()
            ok = True
            return UpdateLibraryLocationEnabled(
                ok=ok,
                classification_location_enabled=library_obj.classification_location_enabled)
        if not libraries:
            raise Exception('User is not the owner of library!')
        else:
            return UpdateLibraryLocationEnabled(ok=ok, classification_location_enabled=None)


class UpdateLibraryStyleEnabled(graphene.Mutation):
    """To update data in database that will be passed from frontend StyleEnabled api."""

    class Arguments:
        """To set arguments in for mute method."""

        input = LibraryInput(required=False)

    ok = graphene.Boolean()
    classification_style_enabled = graphene.Boolean()

    @staticmethod
    def mutate(root, info, input=None):
        """Method to save the updated data for StyleEnabled api."""
        ok = False
        user = info.context.user
        libraries = Library.objects.filter(users__user=user, users__owner=True, id=input.library_id)
        if libraries and demo_user_locked(user):
            raise GraphQLError('Library cannot be changed in demo mode!')
        if libraries and str(input.get('classification_style_enabled')) != 'None':
            library_obj = libraries[0]
            library_obj.classification_style_enabled = input.classification_style_enabled
            library_obj.save()
            ok = True
            return UpdateLibraryStyleEnabled(
                ok=ok,
                classification_style_enabled=library_obj.classification_style_enabled)
        if not libraries:
            raise Exception('User is not the owner of library!')
        else:
            return UpdateLibraryStyleEnabled(ok=ok, classification_style_enabled=None)


class UpdateLibraryObjectEnabled(graphene.Mutation):
    """To update data in database that will be passed from frontend ObjectEnabled api."""

    class Arguments:
        """To set arguments in for mute method."""

        input = LibraryInput(required=False)

    ok = graphene.Boolean()
    classification_object_enabled = graphene.Boolean()

    @staticmethod
    def mutate(root, info, input=None):
        """Method to save the updated data for ObjectEnabled api."""
        ok = False
        user = info.context.user
        libraries = Library.objects.filter(users__user=user, users__owner=True, id=input.library_id)
        if libraries and demo_user_locked(user):
            raise GraphQLError('Library cannot be changed in demo mode!')
        if libraries and str(input.get('classification_object_enabled')) != 'None':
            library_obj = libraries[0]
            library_obj.classification_object_enabled = input.classification_object_enabled
            library_obj.save()
            ok = True
            return UpdateLibraryObjectEnabled(
                ok=ok,
                classification_object_enabled=library_obj.classification_object_enabled)
        if not libraries:
            raise Exception('User is not the owner of library!')
        else:
            return UpdateLibraryObjectEnabled(ok=ok, classification_object_enabled=None)


class UpdateLibraryFaceEnabled(graphene.Mutation):
    """To update data in database that will be passed from frontend FaceEnabled api."""

    class Arguments:
        """To set arguments in for mute method."""

        input = LibraryInput(required=False)

    ok = graphene.Boolean()
    classification_face_enabled = graphene.Boolean()

    @staticmethod
    def mutate(root, info, input=None):
        """Method to save the updated data for FaceEnabled api."""
        ok = False
        user = info.context.user
        libraries = Library.objects.filter(users__user=user, users__owner=True, id=input.library_id)
        if libraries and demo_user_locked(user):
            raise GraphQLError('Library cannot be changed in demo mode!')
        if libraries and str(input.get('classification_face_enabled')) != 'None':
            library_obj = libraries[0]
            library_obj.classification_face_enabled = input.classification_face_enabled
            library_obj.save()
            ok = True
            return UpdateLibraryFaceEnabled(
                ok=ok,
                classification_face_enabled=library_obj.classification_face_enabled)
        if not libraries:
            raise Exception('User is not the owner of library!')
        else:
            return UpdateLibraryFaceEnabled(ok=ok, classification_face_enabled=None)


class UpdateLibraryEventEnabled(graphene.Mutation):
    """To update data in database that will be passed from frontend EventEnabled api."""

    class Arguments:
        """To set arguments in for mute method."""

        input = LibraryInput(required=False)

    ok = graphene.Boolean()
    classification_event_enabled = graphene.Boolean()

    @staticmethod
    def mutate(root, info, input=None):
        """Method to save the updated data for EventEnabled api."""
        ok = False
        user = info.context.user
        libraries = Library.objects.filter(users__user=user, users__owner=True, id=input.library_id)
        if libraries and str(input.get('classification_event_enabled')) != 'None':
            library_obj = libraries[0]
            library_obj.classification_event_enabled = input.classification_event_enabled
            library_obj.save()
            ok = True
            return UpdateLibraryEventEnabled(
                ok=ok,
                classification_event_enabled=library_obj.classification_event_enabled)
        if not libraries:
            raise Exception('User is not the owner of library!')
        else:
            return UpdateLibraryEventEnabled(ok=ok, classification_event_enabled=None)


class UpdateLibraryClipEnabled(graphene.Mutation):
    """To update data in database that will be passed from frontend ClipEnabled api."""

    class Arguments:
        """To set arguments in for mute method."""

        input = LibraryInput(required=False)

    ok = graphene.Boolean()
    classification_clip_enabled = graphene.Boolean()

    @staticmethod
    def mutate(root, info, input=None):
        """Method to save the updated data for ClipEnabled api."""
        ok = False
        user = info.context.user
        libraries = Library.objects.filter(users__user=user, users__owner=True, id=input.library_id)
        if libraries and str(input.get('classification_clip_enabled')) != 'None':
            library_obj = libraries[0]
            library_obj.classification_clip_enabled = input.classification_clip_enabled
            library_obj.save()
            ok = True
            return UpdateLibraryClipEnabled(
                ok=ok,
                classification_clip_enabled=library_obj.classification_clip_enabled)
        if not libraries:
            raise Exception('User is not the owner of library!')
        else:
            return UpdateLibraryClipEnabled(ok=ok, classification_clip_enabled=None)


class UpdateLibrarySourceFolder(graphene.Mutation):
    """To update data in database that will be passed from frontend SourceFolder api."""

    class Arguments:
        """To set arguments in for mute method."""

        input = LibraryInput(required=False)

    ok = graphene.Boolean()
    source_folder = graphene.String()

    @staticmethod
    def mutate(root, info, input=None):
        """Method to save the updated data for SourceFolder api."""
        ok = False
        user = info.context.user
        libraries = Library.objects.filter(users__user=user, users__owner=True, id=input.library_id)
        if libraries and demo_user_locked(user):
            raise GraphQLError('Library cannot be changed in demo mode!')
        if libraries and input.get('source_folder'):
            reject_object_storage_path_change(libraries[0], source_folder=input.source_folder)
            library_path = libraries[0].paths.filter(type='St').first()
            if not library_path:
                return UpdateLibrarySourceFolder(ok=False, source_folder=None)
            # Resending the stored folder is not a change
            if input.source_folder.strip() != library_path.path.strip():
                require_library_admin(user)
                library_path.path = validate_library_path(input.source_folder)
                library_path.save()
            return UpdateLibrarySourceFolder(
                ok=True,
                source_folder=library_path.path)
        if not libraries:
            raise Exception('User is not the owner of library!')
        else:
            return UpdateLibrarySourceFolder(ok=ok, source_folder=None)


class UpdateLibraryWatchPhotos(graphene.Mutation):
    """Persist the per-library "watch folder for new photos" toggle."""

    class Arguments:
        input = LibraryInput(required=False)

    ok = graphene.Boolean()
    watch_photos = graphene.Boolean()

    @staticmethod
    def mutate(root, info, input=None):
        user = info.context.user
        libraries = Library.objects.filter(users__user=user, users__owner=True, id=input.library_id)
        if libraries and demo_user_locked(user):
            raise GraphQLError('Library cannot be changed in demo mode!')
        if not libraries:
            raise Exception('User is not the owner of library!')
        if str(input.get('watch_photos')) == 'None':
            return UpdateLibraryWatchPhotos(ok=False, watch_photos=None)
        reject_object_storage_path_change(libraries[0], watch_photos=input.get('watch_photos'))
        watch = input.watch_photos
        libraries[0].paths.all().update(watch_for_changes=watch)
        return UpdateLibraryWatchPhotos(ok=True, watch_photos=watch)


class UpdateLibraryInput(graphene.InputObjectType):
    """Partial update: only fields that are present are applied."""

    library_id = graphene.ID(required=True)
    name = graphene.String()
    source_folder = graphene.String()
    watch_photos = graphene.Boolean()
    # Empty string removes the import path; non-empty creates or updates it.
    import_path = graphene.String()
    delete_after_import = graphene.Boolean()
    classification_color_enabled = graphene.Boolean()
    classification_location_enabled = graphene.Boolean()
    classification_style_enabled = graphene.Boolean()
    classification_object_enabled = graphene.Boolean()
    classification_face_enabled = graphene.Boolean()
    classification_event_enabled = graphene.Boolean()
    classification_clip_enabled = graphene.Boolean()


LIBRARY_CLASSIFICATION_FIELDS = (
    'classification_color_enabled',
    'classification_location_enabled',
    'classification_style_enabled',
    'classification_object_enabled',
    'classification_face_enabled',
    'classification_event_enabled',
    'classification_clip_enabled',
)


class UpdateLibrary(graphene.Mutation):
    """Owner-only consolidated settings update, replacing the historical
    single-field update* mutations (kept for backwards compatibility)."""

    class Arguments:
        input = UpdateLibraryInput(required=True)

    ok = graphene.Boolean()
    library_setting = graphene.Field(LibrarySetting)

    @staticmethod
    @login_required
    def mutate(root, info, input):
        user = info.context.user
        library = require_library_owner(user, input.library_id)
        if demo_user_locked(user):
            raise GraphQLError('Library cannot be changed in demo mode!')
        if input.get('source_folder') is not None or input.get('watch_photos') is not None:
            reject_object_storage_path_change(
                library, source_folder=input.get('source_folder'), watch_photos=input.get('watch_photos'))

        name = None
        if input.get('name') is not None:
            name = input.name.strip()
            if not name:
                raise GraphQLError('Library name cannot be blank!')

        store_path = library.paths.filter(type='St').first()
        import_path = library.paths.filter(type='Im').first()

        # Work out which folder settings differ from what is stored (the form
        # resends current values) and check them all before saving anything.
        source_folder = None
        if store_path and input.get('source_folder') is not None:
            value = input.source_folder.strip()
            if value != store_path.path.strip():
                source_folder = value
        new_import_path = None
        if input.get('import_path') is not None:
            value = input.import_path.strip()
            if value != (import_path.path.strip() if import_path else ''):
                new_import_path = value
        delete_after_import = input.get('delete_after_import')
        delete_after_import_changed = delete_after_import is not None and (
            delete_after_import != bool(import_path and import_path.delete_after_import))

        if source_folder is not None or new_import_path is not None or delete_after_import_changed:
            require_library_admin(user)
        if source_folder is not None:
            if not source_folder:
                raise GraphQLError('Source folder cannot be blank!')
            source_folder = validate_library_path(source_folder)
        if new_import_path:
            new_import_path = validate_library_path(new_import_path)

        with transaction.atomic():
            if name is not None:
                library.name = name
            for field in LIBRARY_CLASSIFICATION_FIELDS:
                if input.get(field) is not None:
                    setattr(library, field, input.get(field))
            library.save()

            if store_path:
                if source_folder is not None:
                    store_path.path = source_folder
                if input.get('watch_photos') is not None:
                    store_path.watch_for_changes = input.watch_photos
                store_path.save()

            if new_import_path == '':
                if import_path:
                    import_path.delete()
            elif new_import_path and not import_path:
                LibraryPath.objects.create(
                    library=library, type='Im', backend_type='Lo', path=new_import_path,
                    delete_after_import=bool(delete_after_import))
            elif import_path and (new_import_path or delete_after_import_changed):
                if new_import_path:
                    import_path.path = new_import_path
                if delete_after_import is not None:
                    import_path.delete_after_import = delete_after_import
                import_path.save()

        return UpdateLibrary(ok=True, library_setting=library_setting_dict(library))


class AddLibraryUser(graphene.Mutation):
    class Arguments:
        library_id = graphene.ID(required=True)
        username = graphene.String(required=True)

    ok = graphene.Boolean()

    @staticmethod
    @login_required
    def mutate(root, info, library_id, username):
        user = info.context.user
        library = require_library_owner(user, library_id)
        if demo_user_locked(user):
            raise GraphQLError('Members cannot be managed in demo mode!')
        # Exact-match only — there is intentionally no username search API,
        # and this message doesn't reveal whether the username exists.
        target = User.objects.filter(username=username.strip(), is_active=True).first()
        if not target:
            raise GraphQLError('Unable to add that user to the library')
        LibraryUser.objects.get_or_create(library=library, user=target, defaults={'owner': False})
        return AddLibraryUser(ok=True)


def _is_last_owner(membership):
    return membership.owner and not LibraryUser.objects.filter(
        library_id=membership.library_id, owner=True).exclude(pk=membership.pk).exists()


class RemoveLibraryUser(graphene.Mutation):
    class Arguments:
        library_id = graphene.ID(required=True)
        user_id = graphene.ID(required=True)

    ok = graphene.Boolean()

    @staticmethod
    @login_required
    def mutate(root, info, library_id, user_id):
        user = info.context.user
        # Members may remove themselves (leave the library); removing anyone
        # else requires ownership.
        if str(user_id) != str(user.pk):
            require_library_owner(user, library_id)
        if demo_user_locked(user):
            raise GraphQLError('Members cannot be managed in demo mode!')
        membership = LibraryUser.objects.filter(library_id=library_id, user_id=user_id).first()
        if not membership:
            raise GraphQLError('User is not a member of library!')
        if _is_last_owner(membership):
            raise GraphQLError('Cannot remove the last owner of a library!')
        membership.delete()
        return RemoveLibraryUser(ok=True)


class SetLibraryUserOwner(graphene.Mutation):
    class Arguments:
        library_id = graphene.ID(required=True)
        user_id = graphene.ID(required=True)
        owner = graphene.Boolean(required=True)

    ok = graphene.Boolean()

    @staticmethod
    @login_required
    def mutate(root, info, library_id, user_id, owner):
        user = info.context.user
        require_library_owner(user, library_id)
        if demo_user_locked(user):
            raise GraphQLError('Members cannot be managed in demo mode!')
        membership = LibraryUser.objects.filter(library_id=library_id, user_id=user_id).first()
        if not membership:
            raise GraphQLError('User is not a member of library!')
        if not owner and _is_last_owner(membership):
            raise GraphQLError('Cannot remove the last owner of a library!')
        membership.owner = owner
        membership.save()
        return SetLibraryUserOwner(ok=True)


class CreateLibraryInvitation(graphene.Mutation):
    class Arguments:
        library_id = graphene.ID(required=True)
        expires_days = graphene.Int()

    ok = graphene.Boolean()
    invitation = graphene.Field(LibraryInvitationType)

    @staticmethod
    @login_required
    def mutate(root, info, library_id, expires_days=14):
        user = info.context.user
        library = require_library_owner(user, library_id)
        if demo_user_locked(user):
            raise GraphQLError('Invitations cannot be created in demo mode!')
        expires_days = max(1, min(expires_days or 14, 90))
        invitation = LibraryInvitation.objects.create(
            library=library, created_by=user,
            expires_at=timezone.now() + timedelta(days=expires_days))
        return CreateLibraryInvitation(ok=True, invitation=invitation)


class RevokeLibraryInvitation(graphene.Mutation):
    class Arguments:
        invitation_id = graphene.ID(required=True)

    ok = graphene.Boolean()

    @staticmethod
    @login_required
    def mutate(root, info, invitation_id):
        user = info.context.user
        try:
            invitation = LibraryInvitation.objects.filter(
                pk=invitation_id, library__users__user=user, library__users__owner=True).first()
        except (ValidationError, ValueError):
            invitation = None
        if not invitation:
            raise GraphQLError('User is not the owner of library!')
        if demo_user_locked(user):
            raise GraphQLError('Library cannot be changed in demo mode!')
        invitation.revoked = True
        invitation.save()
        return RevokeLibraryInvitation(ok=True)


class AcceptLibraryInvitation(graphene.Mutation):
    """Join a library with an invitation token while logged in."""

    class Arguments:
        token = graphene.String(required=True)

    ok = graphene.Boolean()
    library_id = graphene.ID()

    @staticmethod
    @login_required
    def mutate(root, info, token):
        user = info.context.user
        invitation = LibraryInvitation.get_valid(token)
        if not invitation:
            raise GraphQLError('Invitation is no longer valid!')
        membership, created = LibraryUser.objects.get_or_create(
            library=invitation.library, user=user, defaults={'owner': False})
        if created:
            # Idempotent for existing members: the invitation is only
            # consumed when it actually granted a membership.
            invitation.accepted_by = user
            invitation.accepted_at = timezone.now()
            invitation.save()
        return AcceptLibraryInvitation(ok=True, library_id=invitation.library_id)


class CreateLibraryInput(graphene.InputObjectType):
    """CreateLibraryInput to take input of create library form fields from frontend."""

    name = graphene.String(required=True)
    backend_type = graphene.String(required=True)
    path = graphene.String(required=True)
    # Only sent by the first-run onboarding wizard; the settings area omits it
    # and acts as the authenticated user without touching onboarding flags.
    user_id = graphene.ID(required=False)


def get_onboarding_user(info, user_id):
    # The onboarding mutations historically trusted the userId argument from
    # unauthenticated callers, letting anyone act on (and ultimately be logged
    # in as) an arbitrary account. CreateUser now starts a session, so require
    # the caller to be that same user.
    user = info.context.user
    if not user.is_authenticated:
        raise GraphQLError('Not logged in')
    if str(user.pk) != str(user_id):
        raise GraphQLError('Cannot perform onboarding for another user')
    return user


class CreateLibrary(graphene.Mutation):
    """Docstring for CreateLibrary."""

    class Arguments:
        """Docstring for Arguments."""

        input = CreateLibraryInput()

    has_created_library = graphene.Boolean()
    ok = graphene.Boolean()
    user_id = graphene.ID()
    library_id = graphene.ID()
    library_path_id = graphene.ID()

    @staticmethod
    def mutate(self, info, input=None):
        """Mutate method."""
        is_onboarding = input.get('user_id') is not None
        if is_onboarding:
            user = get_onboarding_user(info, input.user_id)
        else:
            user = info.context.user
            if not user.is_authenticated:
                raise GraphQLError('Not logged in')
        if demo_user_locked(user):
            raise GraphQLError('Library cannot be created in demo mode!')
        require_library_admin(
            user, onboarding=is_onboarding and not user.has_configured_image_analysis,
            message=CANNOT_CREATE_MESSAGE)
        if input.backend_type != 'Lo':
            raise GraphQLError(
                'Only local filesystem libraries can be created here. '
                'Object storage is set up with the attach_library_storage command.')
        name = input.name.strip()
        if not name:
            raise GraphQLError('Library name cannot be blank!')
        if not input.path.strip():
            raise GraphQLError('Library path cannot be blank!')
        path = validate_library_path(input.path)
        with transaction.atomic():
            library_obj = Library.objects.create(name=name)
            library_path_obj = LibraryPath.objects.create(
                library=library_obj, type="St", backend_type='Lo', path=path)
            if is_onboarding:
                user.has_created_library = True
                user.save(update_fields=['has_created_library'])
            LibraryUser.objects.create(
                library=library_obj, user=user, owner=True)
        return CreateLibrary(
            has_created_library=user.has_created_library, ok=True,
            user_id=user.id, library_id=library_obj.id,
            library_path_id=library_path_obj.id)


class PhotoImportingInput(graphene.InputObjectType):
    """PhotoImportingInput to take input of PhotoImporting fields from frontend."""

    watch_for_changes = graphene.Boolean(required=True)
    add_another_path = graphene.Boolean(required=True)
    import_path = graphene.String(required=False)
    delete_after_import = graphene.Boolean(required=False)
    user_id = graphene.ID(required=True)
    library_id = graphene.ID(required=True)
    library_path_id = graphene.ID(required=True)


class PhotoImporting(graphene.Mutation):
    """Docstring for PhotoImporting."""

    class Arguments:
        """Docstring for Arguments."""

        input = PhotoImportingInput()

    has_configured_importing = graphene.Boolean()
    ok = graphene.Boolean()
    user_id = graphene.ID()
    library_id = graphene.ID()

    @staticmethod
    def mutate(self, info, input=None):
        """Mutate method."""
        user = get_onboarding_user(info, input.user_id)
        if demo_user_locked(user):
            raise GraphQLError('Library cannot be changed in demo mode!')
        try:
            library_path_obj = LibraryPath.objects.get(
                pk=input.library_path_id, library__users__user=user)
        except LibraryPath.DoesNotExist:
            raise GraphQLError('Library path not found')
        if input.add_another_path:
            require_library_admin(user, onboarding=not user.has_configured_image_analysis)
            import_path = validate_library_path(input.import_path)
            try:
                library = Library.objects.get(pk=input.library_id, users__user=user)
            except Library.DoesNotExist:
                raise GraphQLError('Library not found')
        library_path_obj.watch_for_changes = input.watch_for_changes
        library_path_obj.save()
        if input.add_another_path:
            LibraryPath.objects.create(
                library=library,
                type="Im", backend_type="Lo",
                path=import_path, delete_after_import=bool(input.delete_after_import))
        user.has_configured_importing = True
        user.save(update_fields=['has_configured_importing'])
        return PhotoImporting(
            has_configured_importing=user.has_configured_importing,
            ok=True, user_id=user.id, library_id=input.library_id)


class ImageAnalysis(graphene.Mutation):
    """Docstring for ImageAnalysis."""

    class Arguments:
        """Docstring for Arguments."""

        input = LibraryInput()

    has_configured_image_analysis = graphene.Boolean()
    ok = graphene.Boolean()
    user_id = graphene.ID()

    @staticmethod
    def mutate(self, info, input=None):
        """Mutate method."""
        user = get_onboarding_user(info, input.user_id)
        if demo_user_locked(user):
            raise GraphQLError('Library cannot be changed in demo mode!')
        try:
            library_obj = Library.objects.get(pk=input.library_id, users__user=user)
        except Library.DoesNotExist:
            raise GraphQLError('Library not found')
        library_obj.classification_color_enabled = input.classification_color_enabled
        library_obj.classification_location_enabled = input.classification_location_enabled
        library_obj.classification_style_enabled = input.classification_style_enabled
        library_obj.classification_object_enabled = input.classification_object_enabled
        library_obj.classification_face_enabled = input.classification_face_enabled
        # Older clients (e.g. the mobile app) predate these two fields and omit
        # them; the columns are NOT NULL, so fall back to the pre-existing
        # behaviour: event detection always ran, CLIP search didn't exist.
        library_obj.classification_event_enabled = (
            True if input.classification_event_enabled is None
            else input.classification_event_enabled)
        library_obj.classification_clip_enabled = (
            bool(input.classification_clip_enabled))
        library_obj.save()
        # No login() here: createUser started the session, and a caller who
        # signed in with a token must not be given one.
        user.has_configured_image_analysis = True
        user.save(update_fields=['has_configured_image_analysis'])
        return ImageAnalysis(
            has_configured_image_analysis=user.has_configured_image_analysis,
            ok=True, user_id=input.user_id)


class PhotoRating(graphene.Mutation):
    """Mutation to save star rating for photo."""

    class Arguments:
        photo_id = graphene.ID()
        star_rating = graphene.Int()

    ok = graphene.Boolean()
    photo = graphene.Field(PhotoNode)

    @staticmethod
    @login_required
    def mutate(self, info, photo_id=None, star_rating=None):
        try:
            if 0 <= star_rating <= 5:
                photo_obj = Photo.objects.for_user(info.context.user).get(pk=photo_id)
                photo_obj.star_rating = star_rating
                photo_obj.save()
                return PhotoRating(ok=True, photo=photo_obj)
        except:
            raise GraphQLError("rating is required!")
        return PhotoRating(ok=False, photo=None)


class CreateGenricTag(graphene.Mutation):
    class Arguments:
        name = graphene.String()
        photo_id = graphene.ID()

    ok = graphene.Boolean()
    tag_id = graphene.ID()
    photo_tag_id = graphene.ID()
    name = graphene.String()

    @staticmethod
    @login_required
    def mutate(self, info, name=None, photo_id=None):
        try:
            photo_obj = Photo.objects.for_user(info.context.user).get(id=photo_id)
        except Exception as e:
            raise GraphQLError("Invalid photo id!")
        tag_obj, created = Tag.objects.get_or_create(
            library=photo_obj.library,
            name=name, type='G', source='H', defaults={})
        if (not created) and photo_obj.photo_tags.filter(tag=tag_obj).exists():
            return CreateGenricTag(
                ok=False, tag_id=None,
                photo_tag_id=None, name=None)
        photo_tag_obj = PhotoTag.objects.create(
            photo=photo_obj,
            tag=tag_obj,
            confidence=1.0,
            significance=1.0,
            verified=True,
            source='H',
        )
        return CreateGenricTag(
            ok=True, tag_id=tag_obj.id,
            photo_tag_id=photo_tag_obj.id, name=tag_obj.name)


class RemoveGenericTag(graphene.Mutation):
    class Arguments:
        photo_id = graphene.ID()
        tag_id = graphene.ID()

    ok = graphene.Boolean()

    @staticmethod
    @login_required
    def mutate(self, info, photo_id=None, tag_id=None):
        user = info.context.user
        photo = Photo.objects.for_user(user).get(id=photo_id)
        photo.photo_tags.remove(PhotoTag.objects.get(photo_id=photo_id, tag__id=tag_id))
        if Photo.objects.filter(photo_tags__tag__id=tag_id).count() == 0:
            Tag.objects.for_user(user).get(id=tag_id).delete()
        return RemoveGenericTag(ok=True)


class ChangePreferredPhotoFile(graphene.Mutation):
    """To update preferred_photo_file with selected photofile version on frontend."""

    class Arguments:
        """Input arguments which will pass from frontend."""

        selected_photo_file_id = graphene.ID()

    ok = graphene.Boolean()

    @staticmethod
    @login_required
    def mutate(self, info, selected_photo_file_id=None):
        """Mutation to update preferred_photo_file for photo.

        Also queues re-classification for rotation-sensitive classifiers
        since the new file may have different content/orientation.
        """
        from photonix.photos.utils.tasks import queue_reclassification_for_photo

        photo_file = PhotoFile.objects.for_user(info.context.user).get(id=selected_photo_file_id)
        photo_obj = photo_file.photo
        photo_obj.preferred_photo_file = photo_file
        photo_obj.save()
        Task(type='generate_thumbnails', subject_id=photo_obj.id, library=photo_obj.library).save()

        # Queue re-classification with delay for debouncing
        queue_reclassification_for_photo(photo_obj)

        return ChangePreferredPhotoFile(ok=True)


class EditFaceTag(graphene.Mutation):
    """Face tagging for face Detection."""

    class Arguments:
        """Input arguments which will pass from frontend."""
        photo_tag_id = graphene.ID()
        new_name = graphene.String()

    ok = graphene.Boolean()

    @staticmethod
    @login_required
    def mutate(self, info, photo_tag_id=None, new_name=None):
        """Mutation to create or update face tags and assign them to photoTag."""
        photo_tag = PhotoTag.objects.for_user(info.context.user).get(id=photo_tag_id)
        obj = Tag.objects.filter(library=photo_tag.photo.library, name=new_name, type='F').first()
        already_assigned_tag = photo_tag.tag
        if obj:
            photo_tag.tag = obj
            photo_tag.save()
            already_assigned_tag.photo_tags.all().count() or already_assigned_tag.delete()
        else:
            already_assigned_tag.name = new_name
            already_assigned_tag.save()
        photo_tag.verified = True
        photo_tag.confidence = 1
        photo_tag.deleted = False
        photo_tag.save()
        return EditFaceTag(ok=True)


class BlockFaceTag(graphene.Mutation):
    """Face tagging for face Detection."""

    class Arguments:
        """Input arguments which will pass from frontend."""

        photo_tag_id = graphene.ID()

    ok = graphene.Boolean()

    @staticmethod
    @login_required
    def mutate(self, info, photo_tag_id=None, new_name=None):
        """Mutation to block a face 'F' type photoTag."""
        photo_tag = PhotoTag.objects.for_user(info.context.user).get(id=photo_tag_id)
        photo_tag.deleted = True
        photo_tag.verified = False
        photo_tag.confidence = 0
        photo_tag.save()
        return BlockFaceTag(ok=True)


class VerifyPhoto(graphene.Mutation):
    """Face tagging for face Detection."""

    class Arguments:
        """Input arguments which will pass from frontend."""

        photo_tag_id = graphene.ID()

    ok = graphene.Boolean()

    @staticmethod
    @login_required
    def mutate(self, info, photo_tag_id=None, new_name=None):
        """Mutation to set verify a face 'F' type photoTag."""
        photo_tag = PhotoTag.objects.for_user(info.context.user).get(id=photo_tag_id)
        photo_tag.verified = True
        photo_tag.confidence = 1
        photo_tag.save()
        return VerifyPhoto(ok=True)


class AssignTagToPhotos(graphene.Mutation):
    """Create and assign tag to the list of photos."""
    class Arguments:
        name = graphene.String()
        photo_ids = graphene.String()
        tag_type= graphene.String()

    ok = graphene.Boolean()

    @staticmethod
    @login_required
    def mutate(self, info, name, photo_ids, tag_type):
        try:
            photo_list = Photo.objects.for_user(info.context.user).filter(id__in=photo_ids.split(','))
            tag_obj, created = Tag.objects.get_or_create(
                library=photo_list[0].library,
                name=name, type=tag_type, source='H', defaults={})            
            for photo in photo_list:
                if not photo.photo_tags.filter(tag=tag_obj).exists():
                    photo_tag_obj = PhotoTag.objects.create(
                        photo=photo,
                        tag=tag_obj,
                        confidence=1.0,
                        significance=1.0,
                        verified=True,
                        source='H',
                    )
            return AssignTagToPhotos(ok=True)
        except Exception as e:
            raise GraphQLError("Something Went wrong!")


class SetPhotosDeleted(graphene.Mutation):
    """Set delete field true for a photo objects."""

    class Arguments:
        """Input arguments which will pass from frontend."""

        photo_ids = graphene.String()

    ok = graphene.Boolean()

    @staticmethod
    @login_required
    def mutate(self, info, photo_ids):
        """Mutation to set delete field true for a photo objects."""
        try:
            photo_list = Photo.objects.for_user(info.context.user).filter(id__in=photo_ids.split(','))
            for photo in photo_list:
                photo.deleted = True
                photo.save() 
            return SetPhotosDeleted(ok=True)
        except Exception as e:
            raise GraphQLError("Something Went wrong!")


class RemovePhotosFromAlbum(graphene.Mutation):
    """Remove photos from particular album tag."""

    class Arguments:
        """Input arguments which will pass from frontend."""

        photo_ids = graphene.String()
        album_id  = graphene.String()

    ok = graphene.Boolean()

    @staticmethod
    @login_required
    def mutate(self, info, photo_ids, album_id):
        """Mutation remove photos from particular album tag."""
        try:
            for photo_id in photo_ids.split(','):
                photo_tag = PhotoTag.objects.for_user(info.context.user).get(photo__id=photo_id,tag__id=album_id)
                photo_tag.delete()
            return RemovePhotosFromAlbum(ok=True)
        except Exception as e:
            raise GraphQLError("Something Went wrong!")


class LoadOriginal(graphene.Mutation):
    """Make the full-resolution image of a remote photo available for deep zoom.

    Never fetches inside the request (an original can be gigabytes and the
    provider can be down): it queues a `load_original` task for the storage
    processor and answers at once. `pending` is true while that runs; the
    client asks again until `pending` is false. `ok` is false when the last
    attempt failed. Local photos are always ok.
    """

    class Arguments:
        photo_id = graphene.ID(required=True)

    ok = graphene.Boolean(required=True)
    pending = graphene.Boolean(required=True)
    tile_max_dimension = graphene.Int()

    @staticmethod
    @login_required
    def mutate(self, info, photo_id):
        from photonix.storage.library import request_load_original, tile_max_dimension

        try:
            photo = Photo.objects.for_user(info.context.user).get(pk=photo_id)
        except (Photo.DoesNotExist, ValueError, ValidationError):
            raise GraphQLError('Photo not found')
        photo_file = photo.base_file
        if not photo_file:
            raise GraphQLError('Photo not found')
        if not photo_file.is_remote:
            return LoadOriginal(ok=True, pending=False, tile_max_dimension=tile_max_dimension(photo_file))
        if photo_file.storage_state != 'V' and not photo_file.spool_path:
            return LoadOriginal(ok=False, pending=False, tile_max_dimension=tile_max_dimension(photo_file))
        try:
            _, state = request_load_original(photo_file)
        except Exception:
            return LoadOriginal(ok=False, pending=False, tile_max_dimension=tile_max_dimension(photo_file))
        return LoadOriginal(ok=state != 'failed', pending=state == 'pending',
                            tile_max_dimension=tile_max_dimension(photo_file))


class SavePhotoFileRotation(graphene.Mutation):
    """To save photoFile rotation."""

    class Arguments:
        """Input arguments which will pass from frontend."""
        photo_file_id = graphene.ID()
        rotation = graphene.Int()

    ok = graphene.Boolean()
    rotation = graphene.Int()

    @staticmethod
    @login_required
    def mutate(self, info, photo_file_id=None, rotation=None):
        """Mutation to save photoFile rotation.

        Note: Thumbnails are stored without rotation applied, so no regeneration
        is needed. The frontend applies rotation via CSS transform.

        Rotation-sensitive classifiers (face, object, style) are re-queued
        with a delay to handle rapid consecutive rotations (debouncing).
        """
        from photonix.photos.utils.tasks import queue_reclassification_for_photo

        if photo_file_id and rotation in [0, 90, 180, 270]:
            photofile_obj = PhotoFile.objects.for_user(info.context.user).get(id=photo_file_id)
            # Only this column: a full save() would write back whatever
            # storage_state / spool_path this instance read, over the
            # progress of a remote file's upload pipeline
            PhotoFile.objects.filter(pk=photofile_obj.pk).update(
                user_rotation=rotation, updated_at=timezone.now())
            photofile_obj.user_rotation = rotation

            # Queue re-classification with delay for debouncing
            queue_reclassification_for_photo(photofile_obj.photo)

            return SavePhotoFileRotation(ok=True, rotation=rotation)
        return SavePhotoFileRotation(ok=False, rotation=rotation)


class Mutation(graphene.ObjectType):
    update_color_enabled = UpdateLibraryColorEnabled.Field()
    update_location_enabled = UpdateLibraryLocationEnabled.Field()
    update_style_enabled = UpdateLibraryStyleEnabled.Field()
    update_object_enabled = UpdateLibraryObjectEnabled.Field()
    update_face_enabled = UpdateLibraryFaceEnabled.Field()
    update_event_enabled = UpdateLibraryEventEnabled.Field()
    update_clip_enabled = UpdateLibraryClipEnabled.Field()
    update_source_folder = UpdateLibrarySourceFolder.Field()
    update_watch_photos = UpdateLibraryWatchPhotos.Field()
    update_library = UpdateLibrary.Field()
    add_library_user = AddLibraryUser.Field()
    remove_library_user = RemoveLibraryUser.Field()
    set_library_user_owner = SetLibraryUserOwner.Field()
    create_library_invitation = CreateLibraryInvitation.Field()
    revoke_library_invitation = RevokeLibraryInvitation.Field()
    accept_library_invitation = AcceptLibraryInvitation.Field()
    create_library = CreateLibrary.Field()
    Photo_importing = PhotoImporting.Field()
    image_analysis = ImageAnalysis.Field()
    photo_rating = PhotoRating.Field()
    create_generic_tag = CreateGenricTag.Field()
    remove_generic_tag = RemoveGenericTag.Field()
    change_preferred_photo_file = ChangePreferredPhotoFile.Field()
    edit_face_tag = EditFaceTag.Field()
    block_face_tag = BlockFaceTag.Field()
    verify_photo = VerifyPhoto.Field()
    assign_tag_to_photos = AssignTagToPhotos.Field()
    set_photos_deleted = SetPhotosDeleted.Field()
    remove_photos_from_album = RemovePhotosFromAlbum.Field()
    save_photoFile_rotation = SavePhotoFileRotation.Field()
    load_original = LoadOriginal.Field()
