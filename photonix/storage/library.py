"""What the rest of the app calls to keep a library's files in object storage.

State machine of a remote original (`PhotoFile.storage_state`):

    S  spooled   the only copy is the local file at spool_path
    U  uploaded  PutObject succeeded; not yet checked
    V  verified  the object is present and intact (size checked after a
                 single PUT carrying Content-MD5; downloaded, decrypted and
                 hashed after a multipart upload)

Nothing is ever deleted from the source before state V. The only code that
deletes a spool file is `sweep_spool`, and it re-checks V (and that the
object is still there) immediately before it does.

All state changes are conditional queryset updates, never `save()`:
VersionedModel.save writes every column, so a stale instance (a raw
conversion that started before the upload finished) would otherwise write an
old storage_state back.
"""

import hashlib
import itertools
import os
import shutil
import tempfile
import time
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from photonix.storage import crypto
from photonix.storage.backends import get_backend
from photonix.web.utils import logger


HASH_CHUNK_SIZE = 1024 * 1024


class StorageError(Exception):
    pass


class UploadVerificationError(StorageError):
    """The object in the bucket is not what was uploaded."""


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(HASH_CHUNK_SIZE), b''):
            digest.update(chunk)
    return digest.hexdigest()


def is_remote_library(library):
    return library.paths.filter(type='St', backend_type='S3').exists()


def library_locations(library):
    """Return (originals location, derivatives location) for a remote library."""
    store = library.paths.filter(type='St', backend_type='S3').select_related('storage_location').first()
    if store is None or store.storage_location is None:
        raise StorageError(f'Library {library.id} has no object storage attached')
    thumbs = library.paths.filter(type='Th', backend_type='S3').select_related('storage_location').first()
    derivatives = thumbs.storage_location if thumbs is not None and thumbs.storage_location else store.storage_location
    return store.storage_location, derivatives


def object_key(library_id, role, photo_file_id, size=None, encrypted=True):
    """Key relative to the location's prefix. Opaque: no file names."""
    suffix = '.age' if encrypted else ''
    if role == 'originals':
        return f'{library_id}/originals/{photo_file_id}{suffix}'
    if role == 'derived':
        width, height, crop, quality = size[:4]
        return f'{library_id}/derived/{photo_file_id}/{width}x{height}_{crop}_q{quality}.jpg{suffix}'
    raise ValueError(f'Unknown object role {role!r}')


STAGING_PREFIX_ORIGINAL = 'store-orig-'
STAGING_PREFIX_DERIVATIVE = 'store-deriv-'


def _staging_dir(prefix=STAGING_PREFIX_ORIGINAL):
    base = Path(settings.SCRATCH_DIR) / 'tmp'
    base.mkdir(parents=True, exist_ok=True)
    return tempfile.mkdtemp(dir=str(base), prefix=prefix)


def _touch(queryset, **fields):
    return queryset.update(updated_at=timezone.now(), **fields)


def _verify_stored(backend, library, key, stored_size, plain_sha256, encrypted, multipart,
                   staging_prefix=STAGING_PREFIX_ORIGINAL):
    """Raise UploadVerificationError unless the object in the bucket is intact.

    A single PUT carried Content-MD5, so the provider already rejected a
    corrupted body; HEAD must then report the size we sent. A multipart upload
    has no whole-object MD5, so the object is downloaded, decrypted and hashed
    against the plaintext. `multipart` is how the object was actually
    uploaded (recorded on the row), never derived from the current threshold
    setting, which may have changed since.
    """
    info = backend.head(key)
    if info is None:
        raise UploadVerificationError(f'Object {key} is missing after upload')
    if info.size != stored_size:
        raise UploadVerificationError(
            f'Object {key} is {info.size} bytes in the bucket, expected {stored_size}')
    if not multipart:
        return
    workdir = _staging_dir(staging_prefix)
    try:
        downloaded = os.path.join(workdir, 'object')
        backend.get_to_file(key, downloaded)
        if encrypted:
            plain = os.path.join(workdir, 'plain')
            try:
                crypto.decrypt_file(downloaded, plain, library)
            except crypto.AgeError as e:
                raise UploadVerificationError(f'Object {key} does not decrypt: {e}') from e
        else:
            plain = downloaded
        if sha256_file(plain) != plain_sha256:
            raise UploadVerificationError(f'Object {key} does not decrypt to the uploaded file')
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _put(backend, library, location, local_path, key, expected_sha256=None,
         staging_prefix=STAGING_PREFIX_ORIGINAL):
    """Encrypt (if the location is encrypted) and upload.

    The source is first copied to a private staging file and everything else
    (the hash, the encryption, the upload) works on that copy, so the bytes
    that are hashed are exactly the bytes that are sent even if the source
    changes while this runs. With expected_sha256, a copy that does not match
    raises StorageError before anything is uploaded.

    Returns (stored_size, multipart, plain_sha256).
    """
    workdir = _staging_dir(staging_prefix)
    try:
        snapshot = os.path.join(workdir, 'plain')
        shutil.copyfile(local_path, snapshot)
        plain_sha256 = sha256_file(snapshot)
        if expected_sha256 is not None and plain_sha256 != expected_sha256:
            raise StorageError(f'Spool file {local_path} changed since it was imported (sha256 differs)')
        if location.encrypted:
            upload_path = os.path.join(workdir, 'object')
            crypto.encrypt_file(snapshot, upload_path, library)
        else:
            upload_path = snapshot
        stored_size = os.path.getsize(upload_path)
        multipart = stored_size > getattr(backend, 'multipart_threshold', float('inf'))
        backend.put_file(upload_path, key)
        return stored_size, multipart, plain_sha256
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def store_original(photo_file):
    """Move a file from S to V: encrypt, upload, verify.

    Safe to call again after any failure: a failed upload leaves the row in S
    (and the spool file untouched); a crash after the upload leaves U, which is
    re-verified, or sent again from the spool file if the check fails.
    """
    from photonix.photos.models import PhotoFile

    pf = PhotoFile.objects.select_related('photo__library').get(pk=photo_file.pk)
    if pf.storage_state == 'V':
        return
    if pf.storage_state == 'L':
        raise StorageError(f'PhotoFile {pf.id} is a local file')
    library = pf.photo.library
    location, _ = library_locations(library)
    backend = get_backend(location)
    key = object_key(library.id, 'originals', pf.id, encrypted=location.encrypted)

    if pf.storage_state == 'U':
        try:
            _verify_stored(backend, library, key, pf.stored_bytes, pf.sha256, location.encrypted, pf.stored_multipart)
        except UploadVerificationError as e:
            logger.warning(f'Re-checking uploaded original {pf.id} failed ({e}); uploading again')
            _touch(PhotoFile.objects.filter(pk=pf.pk, storage_state='U'), storage_state='S')
            pf.refresh_from_db()
        else:
            _touch(PhotoFile.objects.filter(pk=pf.pk, storage_state='U'), storage_state='V')
            return

    if pf.storage_state != 'S':
        return
    if not pf.spool_path or not os.path.isfile(pf.spool_path):
        raise StorageError(f'Spool file for PhotoFile {pf.id} is missing: {pf.spool_path!r}')

    stored_size, multipart, _ = _put(backend, library, location, pf.spool_path, key, expected_sha256=pf.sha256)
    _touch(PhotoFile.objects.filter(pk=pf.pk, storage_state='S'),
           storage_state='U', stored_bytes=stored_size, stored_multipart=multipart)

    _verify_stored(backend, library, key, stored_size, pf.sha256, location.encrypted, multipart)
    _touch(PhotoFile.objects.filter(pk=pf.pk, storage_state='U'), storage_state='V')


def store_derivative(photo_file, size, local_path):
    """Encrypt and upload one derivative JPEG, then check it arrived intact.

    `size` is a THUMBNAIL_SIZES-style tuple (width, height, crop, quality, ...).
    """
    library = photo_file.photo.library
    _, location = library_locations(library)
    backend = get_backend(location)
    key = object_key(library.id, 'derived', photo_file.id, size, encrypted=location.encrypted)
    stored_size, multipart, plain_sha256 = _put(
        backend, library, location, local_path, key, staging_prefix=STAGING_PREFIX_DERIVATIVE)
    _verify_stored(backend, library, key, stored_size, plain_sha256, location.encrypted, multipart,
                   staging_prefix=STAGING_PREFIX_DERIVATIVE)


def process_store_original_task(photo_file_id, task):
    from photonix.photos.models import PhotoFile

    if not task.claim():
        return  # Another processor replica claimed this task first
    try:
        photo_file = PhotoFile.objects.get(id=photo_file_id)
    except PhotoFile.DoesNotExist:
        task.failed(f'PhotoFile instance does not exist with id={photo_file_id}')
        return
    try:
        store_original(photo_file)
    except Exception as e:
        # The row stays in S or U and the spool file is untouched;
        # requeue_stuck_tasks puts the task back to Pending to try again
        task.failed(f'Storing original of PhotoFile {photo_file_id} failed: {type(e).__name__}: {e}')
        return
    task.complete()


def _needs_spool_q():
    """Q for PhotoFiles that still need their spool: derivatives not yet stored
    at the current thumbnailer version, or a raw conversion still pending or
    started. The sweep skips these rows and _check_source treats a V row that
    matches as a reason not to delete its source.
    """
    from django.db.models import Q
    from photonix.photos.models import Task
    from photonix.photos.utils.thumbnails import THUMBNAILER_VERSION

    pending_raw = Task.objects.filter(type='process_raw').exclude(status='C').values('subject_id')
    return ~Q(derivatives_stored_version=THUMBNAILER_VERSION) | Q(id__in=pending_raw)


def sweep_spool(batch=64):
    """Free the spool of files that are safely stored. Returns how many were swept.

    A file is swept only when it is in state V, all its derivatives are stored
    at the current thumbnailer version and no raw conversion is still pending
    for it. The raw JPEG in scratch is removed; the source file is removed
    only if the import asked for that, and only after it is checked to still
    be the very bytes that were stored. The object is checked once more
    immediately before anything is deleted.

    Candidates are walked in id order past rows that cannot be swept now, so a
    run of stuck rows never starves the ones behind them. At most `batch`
    files are swept per call. A row that was skipped is not tried again for
    SWEEP_RETRY_SECONDS.
    """
    from photonix.photos.models import PhotoFile

    now = time.monotonic()
    for i in [i for i, t in _sweep_skipped.items() if now - t >= SWEEP_RETRY_SECONDS]:
        del _sweep_skipped[i]
    backed_off = set(_sweep_skipped)
    base = (PhotoFile.objects
            .filter(storage_state='V')
            .exclude(spool_path='')
            .exclude(_needs_spool_q())
            .select_related('photo__library')
            .order_by('id'))
    if len(backed_off) <= SWEEP_SQL_EXCLUDE_LIMIT:
        base = base.exclude(id__in=backed_off)
    swept = 0
    last_id = None
    while swept < batch:
        queryset = base.filter(id__gt=last_id) if last_id is not None else base
        if len(backed_off) > SWEEP_SQL_EXCLUDE_LIMIT:
            # Too many ids for one SQL statement (SQLite allows ~999 parameters)
            rows = []
            for chunk_start in itertools.count():
                chunk = list(queryset[chunk_start * batch:(chunk_start + 1) * batch])
                if not chunk:
                    break
                rows = [r for r in chunk if r.id not in backed_off]
                if rows:
                    break
        else:
            rows = list(queryset[:batch])
        if not rows:
            break
        for pf in rows:
            last_id = pf.id
            try:
                if _sweep_one(pf):
                    swept += 1
                    _sweep_skipped.pop(pf.id, None)
                else:
                    _sweep_skipped[pf.id] = time.monotonic()
            except Exception as e:
                if pf.id not in _sweep_skipped:
                    logger.error(f'Could not sweep spool of PhotoFile {pf.id}: {type(e).__name__}: {e}')
                _sweep_skipped[pf.id] = time.monotonic()
            if swept >= batch:
                break
    return swept


SWEEP_RETRY_SECONDS = 60
SWEEP_SQL_EXCLUDE_LIMIT = 500

# PhotoFile id -> time.monotonic() of the sweep attempt that skipped it. Rows
# that cannot be swept (object missing, wrong size, path in use) are left alone
# for SWEEP_RETRY_SECONDS instead of being HEADed and re-hashed every loop.
_sweep_skipped = {}


def reset_sweep_backoff():
    _sweep_skipped.clear()


def remove_stale_staging_dirs():
    """Remove store-orig-* staging dirs that a killed process left behind.

    Only meant for the start of the storage processor, which is the only
    process that stages originals. Derivative uploads (store-deriv-*) come
    from the separate thumbnail process and may be live, so they are left.
    """
    base = Path(settings.SCRATCH_DIR) / 'tmp'
    removed = 0
    for path in base.glob(STAGING_PREFIX_ORIGINAL + '*'):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
    return removed


def _check_source(path, expected_sha256, expected_size, exclude_row_id=None):
    """Return 'ok', 'missing', 'conflict' (another row needs the path) or 'changed'.

    The row conflicts are checked, the file is re-hashed (slow), then the
    conflicts are checked again so the window between the last check and the
    caller's unlink is as small as possible.
    """
    real = os.path.realpath(path)
    if not os.path.isfile(real):
        return 'missing'
    if _source_conflict(path, real, exclude_row_id, expected_sha256, expected_size):
        return 'conflict'
    if os.path.getsize(real) != expected_size or sha256_file(real) != expected_sha256:
        logger.error(f'Not deleting {real}: it is not the file that was stored')
        return 'changed'
    if _source_conflict(path, real, exclude_row_id, expected_sha256, expected_size):
        return 'conflict'
    return 'ok'


def _is_same_file(candidate, path, real, real_stat):
    """True when `candidate` (a stored path) is the file at `path`: same string,
    same resolved path, or the same device and inode (a hardlink)."""
    if not candidate:
        return False
    if candidate in (path, real) or os.path.realpath(candidate) == real:
        return True
    if real_stat is not None:
        try:
            other = os.stat(candidate)
        except OSError:
            return False
        return (other.st_dev, other.st_ino) == (real_stat.st_dev, real_stat.st_ino)
    return False


def _source_conflict(path, real, exclude_row_id, expected_sha256='', expected_size=None):
    """True when some row still depends on the file at `path`.

    A row depends on it when it is not yet stored (not V), when it is V but
    still needs its spool (see _needs_spool_q; a V row that is itself ready to
    be swept does not count, or two such rows would block each other), or when
    it is a local (L) file. Candidate rows are prefiltered widely (same
    basename in path or spool_path, or same sha256, or same size) because rows
    may hold unresolved symlink paths under another name, and local rows may
    have no sha256. Each candidate is then compared by resolved path and by
    device and inode, which also catches hardlinks.
    """
    from django.db.models import Q
    from photonix.photos.models import PhotoFile

    name = os.path.basename(real)
    try:
        real_stat = os.stat(real)
    except OSError:
        real_stat = None
    match = Q(path__endswith=name) | Q(spool_path__endswith=name)
    if expected_sha256:
        match |= Q(sha256=expected_sha256)
    if expected_size is not None:
        match |= Q(bytes=expected_size)

    rows = (PhotoFile.objects.filter(match)
            .filter(~Q(storage_state='V') | _needs_spool_q()))
    if exclude_row_id is not None:
        rows = rows.exclude(pk=exclude_row_id)
    for row in rows:
        if _is_same_file(row.spool_path, path, real, real_stat):
            logger.error(f'Not deleting {real}: PhotoFile {row.id} still needs it as its source')
            return True
        if row.storage_state == 'L' and _is_same_file(row.path, path, real, real_stat):
            logger.error(f'Not deleting {real}: it is the file of local PhotoFile {row.id}')
            return True
    for row in PhotoFile.objects.filter(match, storage_state='L'):
        if _is_same_file(row.path, path, real, real_stat):
            logger.error(f'Not deleting {real}: it is the file of local PhotoFile {row.id}')
            return True
    return False


def source_safe_to_delete(path, expected_sha256, expected_size, exclude_row_id=None):
    """True only when `path` is, right now, exactly the stored bytes and no
    other row (any library) still depends on it.

    Refuses when any PhotoFile in any library that is not verified (S or U)
    has this file as its spool, when a V row still needs its spool, when a
    local (L) PhotoFile is this file (by path, symlink or hardlink), or
    when the file's size or sha256 differ from what is expected (it is
    re-hashed here, not trusted from an earlier hash). Callers must also have
    verified the stored object themselves.
    """
    return _check_source(path, expected_sha256, expected_size, exclude_row_id) == 'ok'


def verified_object_present(pf):
    """HEAD the original of a V row: True when it exists with the recorded size."""
    library = pf.photo.library
    location, _ = library_locations(library)
    backend = get_backend(location)
    key = object_key(library.id, 'originals', pf.id, encrypted=location.encrypted)
    info = backend.head(key)
    return info is not None and info.size == pf.stored_bytes


def _skip(pf, message):
    if pf.id not in _sweep_skipped:
        logger.error(message)
    return False


def _sweep_one(pf):
    from photonix.photos.models import PhotoFile

    pf.refresh_from_db()
    if pf.storage_state != 'V' or not pf.spool_path:
        return False
    if not verified_object_present(pf):
        return _skip(pf, f'Not sweeping PhotoFile {pf.id}: its object is missing or the wrong size')

    delete_source = pf.delete_source and os.path.isfile(pf.spool_path)
    if delete_source:
        reason = _check_source(pf.spool_path, pf.sha256, pf.bytes, exclude_row_id=pf.pk)
        if reason == 'conflict':
            return _skip(pf, f'Not sweeping PhotoFile {pf.id}: its source path is in use by another file')
        if reason != 'ok':
            # The original is verified in the bucket, so whatever is at the
            # path now is somebody else's file: keep it and let go of the path
            delete_source = False

    try:
        os.unlink(pf.scratch_raw_path)
    except FileNotFoundError:
        pass
    if delete_source:
        try:
            os.unlink(pf.spool_path)
        except FileNotFoundError:
            pass
    _touch(PhotoFile.objects.filter(pk=pf.pk, storage_state='V', spool_path=pf.spool_path), spool_path='')
    return True
