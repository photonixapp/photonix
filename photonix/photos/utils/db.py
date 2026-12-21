from datetime import datetime, timezone
from decimal import Decimal
import mimetypes
import os, time
import re
import subprocess

from django.db import transaction
from PIL import Image, UnidentifiedImageError

utc = timezone.utc

from photonix.photos.models import Camera, Lens, Photo, PhotoFile, Task, Library, Tag, PhotoTag
from photonix.photos.utils.metadata import PhotoMetadata, parse_datetime, parse_gps_location, get_mimetype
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
            photo_file = PhotoFile.objects.get(path=path, storage_state='L')
        except PhotoFile.DoesNotExist:
            return True
        return delete_photo_record(photo_file)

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
    return _record_photo_metadata(path, library_id, path, mimetype, file_modified_at, photo_file)


def record_remote_photo(spool_path, library, logical_path, sha256, delete_source=False):
    """Record a file that is about to be stored in object storage.

    The metadata is read from the local file at spool_path; the PhotoFile
    gets the logical path (YYYY/MM/DD/name), state 'S' and a store_original
    task. Returns the Photo, or None when the file isn't a supported type.
    """
    if type(library) == Library:
        library_id = library.id
    else:
        library_id = str(library)

    mimetype = get_mimetype(spool_path)

    if not is_image(spool_path) and not mimetype in MIMETYPE_WHITELIST and subprocess.run(['dcraw', '-i', spool_path]).returncode:
        logger.error(f'File is not a supported type: {spool_path} ({mimetype})')
        return None

    file_modified_at = datetime.fromtimestamp(os.stat(spool_path).st_mtime, tz=utc)

    logger.info(f'Recording photo {spool_path} as {logical_path}')
    with transaction.atomic():
        remote_fields = dict(
            storage_state='S', spool_path=os.path.realpath(spool_path), sha256=sha256,
            bytes=os.stat(spool_path).st_size, delete_source=delete_source)
        photo_file = PhotoFile()
        photo = _record_photo_metadata(
            spool_path, library_id, logical_path, mimetype, file_modified_at, photo_file,
            remote_fields=remote_fields)
        Task(type='store_original', subject_id=photo_file.id, library_id=library_id).save()
    return photo


def _record_photo_metadata(path, library_id, logical_path, mimetype, file_modified_at, photo_file, remote_fields=None):
    """Read the file's metadata and create or find the Photo, Camera, Lens and
    tags, then save the PhotoFile. `path` is the local file to read;
    `logical_path` is what the PhotoFile records (the same as path for local
    files)."""
    metadata = PhotoMetadata(path)
    date_taken = None
    possible_date_keys = ['Create Date', 'Date/Time Original', 'Date Time Original', 'Date/Time', 'Date Time', 'GPS Date/Time', 'File Modification Date/Time']
    for date_key in possible_date_keys:
        date_taken = parse_datetime(metadata.get(date_key))
        if date_taken:
            break
    # If EXIF data not found.
    date_taken = date_taken or datetime.strptime(time.ctime(os.path.getctime(path)), "%a %b %d %H:%M:%S %Y")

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
            if photo_entry.files.filter(path=logical_path).exists():
                photo = photo_entry
                break
        if not photo:
            file_stem = os.path.splitext(os.path.basename(logical_path))[0]
            for photo_entry in photo_set:
                for photo_file_entry in photo_entry.files.all():
                    if os.path.splitext(os.path.basename(photo_file_entry.path))[0] == file_stem:
                        photo = photo_entry
                        break
                if photo:
                    break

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
    if not photo:
        # Save Photo
        aperture = None
        aperturestr = metadata.get('Aperture')
        if aperturestr:
            try:
                aperture = Decimal(aperturestr)
                if aperture.is_infinite():
                    aperture = None
            except:
                pass

        photo = Photo(
            library_id=library_id,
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
            star_rating=metadata.get('Rating')
        )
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
        # Only local files: a remote file has no local path, so a missing
        # path says nothing about whether it still exists.
        if not remote_fields:
            for existing_photo_file in photo.files.filter(storage_state='L'):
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
    photo_file.photo = photo
    photo_file.path = logical_path
    photo_file.width = width
    photo_file.height = height
    photo_file.exif_rotation = exif_rotation
    photo_file.mimetype = mimetype
    photo_file.file_modified_at = file_modified_at
    photo_file.bytes = os.stat(path).st_size
    photo_file.preferred = False  # TODO
    for field, value in (remote_fields or {}).items():
        setattr(photo_file, field, value)
    photo_file.save()

    # Create task to ensure JPEG version of file exists (used for thumbnailing, analysing etc.)
    Task(
        type='ensure_raw_processed',
        subject_id=photo.id,
        complete_with_children=True,
        library=photo.library
    ).save()

    return photo


def delete_photo_record(photo_file_obj):
    """Delete photo record if photo not exixts on library path."""
    delete_photofile_and_photo_record(photo_file_obj)
    Tag.objects.filter(photo_tags=None).delete()
    Camera.objects.filter(photos=None).delete()
    Lens.objects.filter(photos=None).delete()
    return True


def move_or_rename_photo(photo_old_path, photo_new_path, library_id):
    """Rename a photoFile or change the path while moving photo in child directory."""
    try:
        photo_file = PhotoFile.objects.get(path=photo_old_path)
        photo_file.path = photo_new_path
        photo_file.save()
        return photo_file
    except Exception as e:
        return True


def delete_child_dir_all_photos(directory_path, library_id):
    """When a child directory deleted it delete all the photo records of that directory."""
    for photo_file_obj in PhotoFile.objects.filter(path__startswith=directory_path, storage_state='L'):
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
    have no remaining PhotoFiles. Only considers local files
    (storage_state='L'): a remote file has no local path, and a missing path
    must never delete its row."""
    from photonix.photos.models import PhotoFile, Photo, Tag, Camera, Lens

    photofiles = PhotoFile.objects.filter(storage_state='L')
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
