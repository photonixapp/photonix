from datetime import datetime, timedelta, timezone
from decimal import Decimal
import mimetypes
import os, time
import re
import subprocess

from django.db import transaction
from django.db.models import Q
from PIL import Image, UnidentifiedImageError
from redis_lock import Lock

utc = timezone.utc

from photonix.photos.models import Camera, Lens, Photo, PhotoFile, Task, Library, Tag, PhotoTag
from photonix.photos.utils.metadata import PhotoMetadata, parse_datetime, parse_gps_location, get_mimetype
from photonix.photos.utils.classification import CLASSIFIER_PRIORITIES
from photonix.photos.utils.redis import redis_connection
from photonix.web.utils import logger


MIMETYPE_WHITELIST = [
    # This list is in addition to the filetypes detected by Pillow and 'dcraw -i'
    'image/heif',
    'image/heif-sequence',
    'image/heic',
    'image/heic-sequence',
    'image/avif',
    'image/avif-sequence',
]

# A temporary file is recorded only just before it is renamed into place
NEW_RECORD_AGE = timedelta(minutes=5)


def is_image(path):
    """Detect bitmap image files by their header (replacement for the imghdr
    module which was removed from the standard library in Python 3.13)."""
    try:
        with Image.open(path):
            return True
    except (UnidentifiedImageError, OSError):
        return False


def record_photo(path, library, inotify_event_type=None):
    if type(library) == Library:
        library_id = library.id
    else:
        library_id = str(library)

    # Handle deletions before anything that reads the file - it is already
    # gone from disk so any filesystem access would raise FileNotFoundError
    if inotify_event_type in ['DELETE', 'MOVED_FROM']:
        try:
            photo_file = PhotoFile.objects.get(path=path)
        except PhotoFile.DoesNotExist:
            return True
        return delete_photo_record(photo_file)

    # Cheap check first so that a rescan of known files doesn't take the lock
    if _already_recorded(path):
        return 'SKIPPED'

    with library_lock(library_id):
        return _record_photo_locked(path, library_id)


def library_lock(library_id):
    """Held while records are made for a library. The watcher and the rescan are
    separate processes and would otherwise both create the same ones."""
    return Lock(redis_connection, f'record_photo_{library_id}', expire=30, auto_renewal=True)


def _already_recorded(path):
    photo_file = PhotoFile.objects.filter(path=path).first()
    if not photo_file:
        return False
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return False
    return photo_file.file_modified_at == datetime.fromtimestamp(mtime, tz=utc)


def _record_photo_locked(path, library_id):
    mimetype = get_mimetype(path)

    if not is_image(path) and not mimetype in MIMETYPE_WHITELIST and subprocess.run(['dcraw', '-i', path]).returncode:
        logger.error(f'File is not a supported type: {path} ({mimetype})')
        return None

    try:
        photo_file = PhotoFile.objects.get(path=path)
    except PhotoFile.DoesNotExist:
        photo_file = PhotoFile()

    file_modified_at = datetime.fromtimestamp(os.stat(path).st_mtime, tz=utc)

    if photo_file and photo_file.file_modified_at == file_modified_at:
        return 'SKIPPED'

    logger.info(f'Recording photo {path}')
    metadata = PhotoMetadata(path)
    date_taken = None
    possible_date_keys = ['Create Date', 'Date/Time Original', 'Date Time Original', 'Date/Time', 'Date Time', 'GPS Date/Time', 'File Modification Date/Time']
    for date_key in possible_date_keys:
        date_taken = parse_datetime(metadata.get(date_key))
        if date_taken:
            break
    # If EXIF data not found.
    date_taken = date_taken or datetime.strptime(time.ctime(os.path.getctime(path)), "%a %b %d %H:%M:%S %Y")

    # All or nothing: a Photo must not be left without its file or its tasks.
    # The processors find tasks in the database, so none sees them any sooner
    with transaction.atomic():
        camera = None
        camera_make = metadata.get('Make', '')[:Camera.make.field.max_length]
        camera_model = metadata.get('Camera Model Name', '')
        if camera_model:
            camera_model = camera_model.replace(camera_make, '').strip()
        camera_model = camera_model[:Camera.model.field.max_length]
        if camera_make and camera_model:
            try:
                camera = Camera.objects.get(library_id=library_id, make=camera_make, model=camera_model)
                if date_taken < camera.earliest_photo:
                    camera.earliest_photo = date_taken
                    camera.save()
                if date_taken > camera.latest_photo:
                    camera.latest_photo = date_taken
                    camera.save()
            except Camera.DoesNotExist:
                camera = Camera(library_id=library_id, make=camera_make, model=camera_model,
                                earliest_photo=date_taken, latest_photo=date_taken)
                camera.save()

        lens = None
        lens_name = metadata.get('Lens ID')
        if lens_name:
            try:
                lens = Lens.objects.get(library_id=library_id, name=lens_name)
                if date_taken < lens.earliest_photo:
                    lens.earliest_photo = date_taken
                    lens.save()
                if date_taken > lens.latest_photo:
                    lens.latest_photo = date_taken
                    lens.save()
            except Lens.DoesNotExist:
                lens = Lens(library_id=library_id, name=lens_name, earliest_photo=date_taken,
                            latest_photo=date_taken)
                lens.save()

        photo = None
        if date_taken:
            # Reuse an existing photo from the same library taken at the same
            # instant: either one that already references this exact file, or one
            # with a same-named counterpart file (e.g. a raw + JPEG pair).
            # Distinct photos that merely share a timestamp stay separate
            # (issue #347).
            photo_set = Photo.objects.filter(library_id=library_id, taken_at=date_taken)
            for photo_entry in photo_set:
                if photo_entry.files.filter(path=path).exists():
                    photo = photo_entry
                    break
            if not photo:
                file_stem = os.path.splitext(os.path.basename(path))[0]
                for photo_entry in photo_set:
                    for photo_file_entry in photo_entry.files.all():
                        if os.path.splitext(os.path.basename(photo_file_entry.path))[0] == file_stem:
                            photo = photo_entry
                            break
                    if photo:
                        break

        # A file that is already a Photo's only one stays with that Photo, so that
        # ratings, tags and albums survive an edit, even one that changes the date.
        # If the new date matches another Photo, e.g. of a raw + JPEG pair, it joins that
        own_photo = photo_file.photo if photo_file.photo_id else None
        keep_own_photo = (
            own_photo is not None
            and str(own_photo.library_id) == str(library_id)
            and (photo is None or photo.id == own_photo.id)
            and own_photo.files.count() == 1)

        latitude = None
        longitude = None
        if metadata.get('GPS Position'):
            latitude, longitude = parse_gps_location(metadata.get('GPS Position'))

        iso_speed = None
        if metadata.get('ISO'):
            try:
                iso_speed = int(re.search(r'[0-9]+', metadata.get('ISO')).group(0))
            except AttributeError:
                pass
        if keep_own_photo or not photo:
            aperture = None
            aperturestr = metadata.get('Aperture')
            if aperturestr:
                try:
                    aperture = Decimal(aperturestr)
                    if aperture.is_infinite():
                        aperture = None
                except:
                    pass

            fields = dict(
                taken_at=date_taken,
                taken_by=metadata.get('Artist', '')[:Photo.taken_by.field.max_length] or None,
                aperture=aperture,
                exposure=metadata.get('Exposure Time', '')[:Photo.exposure.field.max_length] or None,
                iso_speed=iso_speed,
                focal_length=metadata.get('Focal Length') and metadata.get('Focal Length').split(' ', 1)[0] or None,
                flash=metadata.get('Flash') and 'on' in metadata.get('Flash').lower() or False,
                metering_mode=metadata.get('Metering Mode', '')[:Photo.metering_mode.field.max_length] or None,
                drive_mode=metadata.get('Drive Mode', '')[:Photo.drive_mode.field.max_length] or None,
                shooting_mode=metadata.get('Shooting Mode', '')[:Photo.shooting_mode.field.max_length] or None,
                camera=camera,
                lens=lens,
                latitude=latitude,
                longitude=longitude,
                altitude=metadata.get('GPS Altitude') and metadata.get('GPS Altitude').split(' ')[0],
            )

        if keep_own_photo:
            photo = own_photo
            for name, value in fields.items():
                setattr(photo, name, value)
            # The user's rating wins over the one in the file
            if photo.star_rating is None:
                photo.star_rating = metadata.get('Rating')
            photo.save()
        elif not photo:
            photo = Photo(library_id=library_id, star_rating=metadata.get('Rating'), **fields)
            photo.save()

            for subject in metadata.get('Subject', '').split(','):
                subject = subject.strip()
                if subject:
                    tag, _ = Tag.objects.get_or_create(library_id=library_id, name=subject, type="G")
                    PhotoTag.objects.create(
                        photo=photo,
                        tag=tag,
                        confidence=1.0
                )
        else:
            # Note: must not reuse the photo_file variable here or the new file
            # below would overwrite an existing PhotoFile row instead of being
            # added as an additional file of this photo
            for existing_photo_file in photo.files.all():
                if not os.path.exists(existing_photo_file.path):
                    existing_photo_file.delete()

        # Store original file dimensions (pre-rotation). Display dimensions are
        # calculated at query time by swapping based on total rotation.
        width = metadata.get('Image Width')
        height = metadata.get('Image Height')

        # Map EXIF orientation to rotation degrees (stored for reference and display calculation)
        exif_orientation = metadata.get('Orientation')
        exif_rotation = 0
        if exif_orientation in ['Rotate 90 CW', 'Rotate 270 CCW']:
            exif_rotation = 90
        elif exif_orientation in ['Rotate 90 CCW', 'Rotate 270 CW']:
            exif_rotation = 270
        elif exif_orientation == 'Rotate 180':
            exif_rotation = 180

        # Save PhotoFile
        content_changed = photo_file.file_modified_at is not None
        photo_file.photo = photo
        photo_file.path = path
        photo_file.width = width
        photo_file.height = height
        photo_file.exif_rotation = exif_rotation
        photo_file.mimetype = mimetype
        photo_file.file_modified_at = file_modified_at
        photo_file.bytes = os.stat(path).st_size
        photo_file.preferred = False  # TODO
        photo_file.save()

        # The new date may have moved this, its only file, to another Photo
        if (own_photo and own_photo.id != photo.id and str(own_photo.library_id) == str(library_id)
                and not own_photo.files.exists()):
            _merge_photo(own_photo, photo)

        if content_changed:
            # Thumbnails are only made when missing, and a photo is only analysed
            # once, so both need undoing
            _cleanup_photofile_thumbnails(photo_file)
            _repeat_analysis(photo)

        # Create task to ensure JPEG version of file exists (used for thumbnailing, analysing etc.)
        Task(
            type='ensure_raw_processed',
            subject_id=photo.id,
            complete_with_children=True,
            library=photo.library
        ).save()

    return photo


def _user_tags(photo):
    return photo.photo_tags.filter(Q(source='H') | Q(verified=True))


def _merge_photo(loser, survivor):
    """Two records of one photo become one. The survivor gets what the user made
    on the other, which is then deleted."""
    if loser.library_id == survivor.library_id:
        # Saving an earlier copy could bring back a preferred file since deleted
        survivor.refresh_from_db()
        survivor.star_rating = survivor.star_rating or loser.star_rating
        survivor.deleted = survivor.deleted and loser.deleted  # A live photo wins
        survivor.save()

        has_faces = survivor.photo_tags.filter(tag__type='F', verified=True).exists()
        made_by_user = loser.photo_tags.filter(
            Q(source='H') | Q(verified=True) | Q(deleted=True))  # Includes albums
        for photo_tag in made_by_user.select_related('tag'):
            if photo_tag.tag.type == 'F':
                if has_faces:
                    continue
                # Takes the place of what was detected there and not decided on
                for found in survivor.photo_tags.filter(tag__type='F', verified=False, deleted=False):
                    if found.tag_id == photo_tag.tag_id or _same_face(found, photo_tag):
                        found.delete()
            elif survivor.photo_tags.filter(tag=photo_tag.tag).exists():
                continue
            photo_tag.photo = survivor
            photo_tag.save()
    Task.objects.filter(subject_id=loser.id, status='P').delete()
    loser.delete()


def _same_face(a, b):
    """Whether the middle of one face's box lies within the other's."""
    if None in (a.position_x, a.position_y, b.position_x, b.position_y, b.size_x, b.size_y):
        return False
    return (abs(a.position_x - b.position_x) < b.size_x / 2
            and abs(a.position_y - b.position_y) < b.size_y / 2)


def _replace_photofile(dropped, kept, being_saved):
    """Deletes one file's record in favour of another's. being_saved says that
    the two are one file being saved, which must not bring it out of the trash."""
    photo = dropped.photo
    kept.user_rotation = kept.user_rotation or dropped.user_rotation
    _cleanup_photofile_thumbnails(dropped)
    dropped.delete()
    if not photo.files.exists():
        survivor = kept.photo
        trashed = being_saved and (photo.deleted or survivor.deleted)
        _merge_photo(photo, survivor)
        if trashed:
            survivor.deleted = True
            survivor.save()


def _repeat_analysis(photo):
    tasks = Task.objects.filter(type='classify_images', subject_id=photo.id)

    # Detecting faces again would undo any the user has confirmed or blocked
    faces = photo.photo_tags.filter(tag__type='F')
    if not faces.filter(Q(verified=True) | Q(deleted=True)).exists():
        # Once deleted, the thumbnail step queues it afresh
        tasks.filter(status='C').delete()
        # Still under way: re-run the classifiers that have already finished.
        # Those running are left alone as they may hold the task object
        Task.objects.filter(parent__in=tasks, status__in=['C', 'F']).update(status='P')
        return

    # classify_images stands for all classifiers, so keep a completed one to stop
    # the thumbnail step queuing it, and queue the others here
    tasks.filter(status='P').delete()  # Not expanded yet, so would include faces
    if not tasks.exists():
        Task.objects.create(type='classify_images', subject_id=photo.id, library=photo.library, status='C')
    for classifier, priority in CLASSIFIER_PRIORITIES.items():
        if classifier == 'face' or not getattr(photo.library, f'classification_{classifier}_enabled', True):
            continue
        newest = Task.objects.filter(
            type=f'classify.{classifier}', subject_id=photo.id).order_by('-created_at').first()
        if not newest:
            Task.objects.create(type=f'classify.{classifier}', subject_id=photo.id,
                                library=photo.library, priority=priority)
        elif newest.status in ['C', 'F']:
            newest.status = 'P'
            newest.save()


def _has_user_data(photo):
    return bool(photo.star_rating) or _user_tags(photo).exists()


def delete_photo_record(photo_file_obj):
    """Delete photo record if photo not exixts on library path."""
    delete_photofile_and_photo_record(photo_file_obj)
    Tag.objects.filter(photo_tags=None).delete()
    Camera.objects.filter(photos=None).delete()
    Lens.objects.filter(photos=None).delete()
    return True


def move_or_rename_photo(photo_old_path, photo_new_path, library_id):
    """Rename a photoFile or change the path while moving photo in child directory.

    Returns True if the file at the new path still needs recording."""
    with library_lock(library_id), transaction.atomic():
        photo_file = PhotoFile.objects.filter(path=photo_old_path).first()
        replaced = PhotoFile.objects.filter(path=photo_new_path).first()
        if replaced and str(photo_old_path) != str(photo_new_path):
            # Both are recorded. Usually a file saved over through a temporary
            # one, where the replaced record and its Photo are the ones to keep
            same_file = photo_file and photo_file.file_modified_at == replaced.file_modified_at
            being_saved = same_file or bool(
                photo_file and photo_file.created_at > datetime.now(utc) - NEW_RECORD_AGE)
            # Taking one file of e.g. a raw + JPEG pair would split it
            if same_file or (photo_file and _has_user_data(photo_file.photo)
                             and not _has_user_data(replaced.photo)
                             and replaced.photo.files.count() == 1):
                # The same file, recorded under its new name before we got here,
                # or the renamed one is the only one the user has done things to
                _replace_photofile(replaced, photo_file, being_saved)
                photo_file.path = photo_new_path
                photo_file.save()
                # A different file under this name still needs recording
                return photo_file if same_file else True
            if photo_file:
                _replace_photofile(photo_file, replaced, being_saved)
            replaced.file_modified_at = datetime.fromtimestamp(0, tz=utc)
            replaced.save()
            return True
        if not photo_file:
            return True
        photo_file.path = photo_new_path
        photo_file.save()
        return photo_file


def delete_child_dir_all_photos(directory_path, library_id):
    """When a child directory deleted it delete all the photo records of that directory."""
    # With the separator, so as not to include e.g. "2019 Summer" with "2019"
    inside = os.path.join(str(directory_path), '')
    for photo_file_obj in PhotoFile.objects.filter(path__startswith=inside):
        delete_photofile_and_photo_record(photo_file_obj)
    Tag.objects.filter(photo_tags=None).delete()
    Camera.objects.filter(photos=None).delete()
    Lens.objects.filter(photos=None).delete()
    return True


def delete_photofile_and_photo_record(photo_file_obj):
    """Delete photoFile object with its photo object."""
    photo_obj = photo_file_obj.photo
    # Clean up cached thumbnail files for this PhotoFile
    _cleanup_photofile_thumbnails(photo_file_obj)
    photo_file_obj.delete()
    if not photo_obj.files.all():
        photo_obj.delete()


def _cleanup_photofile_thumbnails(photo_file_obj):
    """Remove cached thumbnail files for a PhotoFile from disk."""
    from django.conf import settings
    from pathlib import Path
    import glob

    thumbnail_root = Path(settings.THUMBNAIL_ROOT) / 'photofile'
    if not thumbnail_root.exists():
        return

    # Thumbnails are stored as {photofile_id}.jpg in size-specific subdirectories
    photo_file_id = str(photo_file_obj.id)
    for size_dir in thumbnail_root.iterdir():
        if size_dir.is_dir():
            thumb_path = size_dir / f'{photo_file_id}.jpg'
            if thumb_path.exists():
                thumb_path.unlink()
                logger.info(f'Removed stale thumbnail: {thumb_path}')


def cleanup_orphaned_photofiles(library=None):
    """Remove PhotoFile records whose source files no longer exist on disk,
    along with their cached thumbnails. Also removes Photo records that
    have no remaining PhotoFiles."""
    from photonix.photos.models import PhotoFile, Photo, Tag, Camera, Lens

    photofiles = PhotoFile.objects.all()
    if library:
        photofiles = photofiles.filter(photo__library=library)

    orphaned_count = 0
    for photo_file in photofiles.iterator():
        if not os.path.exists(photo_file.path):
            logger.info(f'Cleaning up orphaned PhotoFile: {photo_file.path}')
            delete_photofile_and_photo_record(photo_file)
            orphaned_count += 1

    if orphaned_count:
        # Clean up any tags, cameras, or lenses with no remaining photos
        Tag.objects.filter(photo_tags=None).delete()
        Camera.objects.filter(photos=None).delete()
        Lens.objects.filter(photos=None).delete()
        logger.info(f'Cleaned up {orphaned_count} orphaned PhotoFile(s)')

    return orphaned_count
