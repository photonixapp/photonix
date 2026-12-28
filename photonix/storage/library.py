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

import contextlib
import hashlib
import itertools
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from django.conf import settings
from django.utils import timezone
from redis_lock import Lock

from photonix.photos.utils.redis import redis_connection
from photonix.storage import crypto
from photonix.storage.backends import ObjectNotFound, get_backend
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
STAGING_PREFIX_MIGRATE = 'migrate-'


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


def _spool_intact(pf):
    """True when the row's spool file is still there and still the recorded bytes."""
    return (bool(pf.spool_path) and os.path.isfile(pf.spool_path)
            and os.path.getsize(pf.spool_path) == pf.bytes
            and sha256_file(pf.spool_path) == pf.sha256)


def reattach_lost_original(pf, source, delete_source=False):
    """Give a row whose original is lost a new source, and queue its upload.

    Lost means nothing can finish or serve the row: it is not verified (S or U)
    and its spool file is gone or changed, or it is verified (V) but its object
    is missing from the bucket or the wrong size. `source` must be a local file
    with the row's sha256 (store_original hashes it again before uploading).
    Returns True if the row was repaired, False if it did not need it. Raises
    if the bucket can't be asked: an outage must never look like a lost object.
    """
    from photonix.photos.models import PhotoFile, Task

    intact = _spool_intact(pf)
    if pf.storage_state == 'V':
        if verified_object_present(pf):
            return False
    elif pf.storage_state not in ('S', 'U') or intact:
        return False

    # A U row stays U: store_original re-verifies its object, and uploads the
    # new source only if that fails
    fields = {'storage_state': 'S', 'stored_bytes': None, 'stored_multipart': False} if pf.storage_state == 'V' else {}
    if not intact:
        # An ordinary import row from here on: backing out a migration must not
        # turn it into a local file at the import folder's path
        fields.update(spool_path=os.path.realpath(source), delete_source=delete_source,
                      migration_owned=False, migration_source_path='')
    # Matches only the state judged above: the storage processor may have
    # finished and swept the row meanwhile
    if not _touch(PhotoFile.objects.filter(pk=pf.pk, storage_state=pf.storage_state, spool_path=pf.spool_path),
                  **fields):
        return False

    # Run again what failed for want of the source, now rather than in a day
    now = timezone.now()
    for task_type, subject_id in (('store_original', pf.id), ('process_raw', pf.id),
                                  ('generate_thumbnails', pf.photo_id)):
        Task.objects.filter(type=task_type, subject_id=subject_id, status='F').update(
            status='P', started_at=None, finished_at=None, updated_at=now)
    if not Task.objects.filter(type='store_original', subject_id=pf.id, status='P').exists():
        Task(type='store_original', subject_id=pf.id, library=pf.photo.library).save()
    return True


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


# --- Read paths: fetch, cache, analysis source ------------------------------
#
# A remote file's derivatives are cached under THUMBNAIL_ROOT and its fetched
# original under SCRATCH_DIR/originals. Both are disposable caches that
# `prune_caches` trims; nothing here ever touches the bucket or a source file.

STAGING_PREFIX_FETCH = 'fetch-'
# Plaintext staging of storage_fsck --deep and of the manifest writer
STAGING_PREFIX_FSCK = 'fsck-'
STAGING_PREFIX_MANIFEST = 'manifest-'
LEFTOVER_PREFIXES = ('.fetch-', 'fetch-', STAGING_PREFIX_FSCK, STAGING_PREFIX_MANIFEST, STAGING_PREFIX_MIGRATE)
FETCH_PARTIAL_PREFIX = '.fetch-'
FETCH_LOCK_SECONDS = 120
# How long a request waits for another process fetching the same object
FETCH_LOCK_TIMEOUT = 15
# After a backend error for an object, requests for it fail fast for this long
UNAVAILABLE_SECONDS = 60
BREAKER_SECONDS = 60  # a backend-wide outage window per StorageLocation
# Staging and partial files older than this are leftovers of a killed process
LEFTOVER_SECONDS = 3600
# A failed fetch_original task is run again by the next visit after this long
FETCH_ORIGINAL_RETRY_SECONDS = 60
# Longest side of the working copy that remote tiles are cut from until the
# original is loaded
WORKING_COPY_SIZE = 3840


class StorageUnavailable(StorageError):
    """The bucket could not be reached for this object. Transient: callers
    answer with a fallback now and try again later."""


class OriginalNotLocal(StorageError):
    """The original is not on this machine and the caller may not fetch it."""


def originals_cache_dir():
    return Path(settings.SCRATCH_DIR) / 'originals'


def original_cache_path(photo_file):
    """Where a fetched original lives. Keeps the extension (exiftool and dcraw
    decide by it) and never the file name, which stays out of URLs."""
    ext = os.path.splitext(photo_file.path)[1].lower()
    return originals_cache_dir() / f'{photo_file.id}{ext}'


def _fetch_lock(name):
    # auto_renewal keeps the lock for a slow download but lets it lapse if the
    # process is killed
    return Lock(redis_connection, f'storage_fetch_{name}', expire=FETCH_LOCK_SECONDS, auto_renewal=True)


def _unavailable_name(key):
    return 'storage_unavailable_' + hashlib.sha1(key.encode()).hexdigest()


def _check_available(key):
    """Raise StorageUnavailable while `key` is in its negative-cache window."""
    try:
        down = redis_connection.exists(_unavailable_name(key))
    except Exception:
        return  # Redis trouble must not make every object look unavailable
    if down:
        raise StorageUnavailable(f'Storage recently failed for {key}; not retrying yet')


def _mark_unavailable(key):
    try:
        redis_connection.set(_unavailable_name(key), '1', ex=UNAVAILABLE_SECONDS)
    except Exception:
        pass


def _breaker_name(location):
    return f'storage_breaker_{location.id}'


def _check_breaker(location):
    """Raise StorageUnavailable while `location` is in its outage window."""
    try:
        down = redis_connection.exists(_breaker_name(location))
    except Exception:
        return
    if down:
        raise StorageUnavailable('Storage location recently unreachable; not retrying yet')


def _trip_breaker(location):
    try:
        redis_connection.set(_breaker_name(location), '1', ex=BREAKER_SECONDS)
    except Exception:
        pass


def _is_outage(error):
    """True for connection, timeout and 5xx-type backend errors; false for
    per-object problems (403, malformed data)."""
    from botocore.exceptions import BotoCoreError, ClientError

    if isinstance(error, ClientError):
        status = error.response.get('ResponseMetadata', {}).get('HTTPStatusCode') or 0
        code = error.response.get('Error', {}).get('Code', '')
        return status >= 500 or code in ('SlowDown', 'RequestTimeout', 'RequestTimeTooSkewed')
    return isinstance(error, (BotoCoreError, OSError))


@contextlib.contextmanager
def _guarded_fetch(key, location=None):
    """Per-object fetch lock with a bounded wait and a negative cache.

    Raises StorageUnavailable at once for a key that failed in the last
    UNAVAILABLE_SECONDS, and if the lock isn't free within FETCH_LOCK_TIMEOUT.
    A StorageUnavailable raised inside starts the negative-cache window.
    """
    _check_available(key)
    if location is not None:
        _check_breaker(location)
    lock = _fetch_lock(key)
    if not lock.acquire(timeout=FETCH_LOCK_TIMEOUT):
        raise StorageUnavailable(f'Timed out waiting for another fetch of {key}')
    try:
        if location is not None:
            _check_breaker(location)  # it may have tripped while we waited
        yield
    except StorageUnavailable:
        _mark_unavailable(key)
        raise
    finally:
        try:
            lock.release()
        except Exception:
            pass  # Expired while we held it: nothing left to release


def _fetch_decrypt(backend, library, location, key, dest, expected_sha256=None):
    """Download `key`, decrypt it and move the plaintext to `dest` atomically.

    Everything is staged in a `.fetch-*` directory beside `dest` (so the final
    rename is atomic, a reader never sees a partial file, and this works on a
    machine whose SCRATCH_DIR is not writable, like the photonix-ml sidecar).
    If `expected_sha256` is given the plaintext is hashed first and a mismatch
    is never visible at `dest`. Raises ObjectNotFound if the object is gone
    and StorageUnavailable for any other failure to read it.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    workdir = tempfile.mkdtemp(dir=str(dest.parent), prefix=FETCH_PARTIAL_PREFIX)
    try:
        downloaded = os.path.join(workdir, 'object')
        try:
            backend.get_to_file(key, downloaded)
        except (ObjectNotFound, StorageError):
            raise
        except Exception as e:
            if _is_outage(e):
                _trip_breaker(location)
            raise StorageUnavailable(f'Could not read {key}: {type(e).__name__}') from e
        if location.encrypted:
            partial = os.path.join(workdir, 'plain')
            try:
                crypto.decrypt_file(downloaded, partial, library)
            except crypto.AgeError as e:
                raise StorageError(f'Object {key} does not decrypt: {e}') from e
        else:
            partial = downloaded
        if expected_sha256 and sha256_file(partial) != expected_sha256:
            raise StorageError(f'Object {key} does not match its recorded sha256')
        os.replace(partial, dest)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def derivative_size(width, height, crop, quality):
    for size in settings.THUMBNAIL_SIZES:
        if (width, height, crop, quality) == tuple(size[:4]):
            return tuple(size)
    return None


def ensure_derivative_local(photo_file, size):
    """Path of the cached derivative, fetched and decrypted on a miss.

    Returns None if the derivative does not exist in the bucket. Raises
    StorageUnavailable if the bucket can't be reached (and for the next
    UNAVAILABLE_SECONDS for this object). Concurrent callers for the same
    object fetch it once (per-object Redis lock).
    """
    from photonix.photos.utils.thumbnails import get_thumbnail_path

    width, height, crop, quality = size[:4]
    path = get_thumbnail_path(photo_file.id, width, height, crop, quality)
    if path.exists():
        return str(path)
    library = photo_file.photo.library
    _, location = library_locations(library)
    key = object_key(library.id, 'derived', photo_file.id, size, encrypted=location.encrypted)
    with _guarded_fetch(key, location):
        if path.exists():
            return str(path)
        try:
            _fetch_decrypt(get_backend(location), library, location, key, path)
        except ObjectNotFound:
            return None
    return str(path)


def _spool_original(photo_file):
    """The spooled original if it is on this machine and is the stored size."""
    spool = photo_file.spool_path
    if spool and os.path.isfile(spool) and os.path.getsize(spool) == photo_file.bytes:
        return spool
    return None


def cached_original(photo_file):
    """Path of the original if it is already on this machine, else None."""
    cached = original_cache_path(photo_file)
    if cached.is_file() and cached.stat().st_size == photo_file.bytes:
        return str(cached)
    return _spool_original(photo_file)


def ensure_original_local(photo_file):
    """Path of the original on local disk: the spool file or an earlier
    fetch if there is one, else fetched from the bucket, decrypted and checked
    against the recorded sha256 (before it appears in the cache).

    Raises StorageError for a file that is not in the bucket (state S or U
    with no spool left) or fails its checksum, and StorageUnavailable if the
    bucket can't be reached. Never call this from a web request: an original
    can be gigabytes; use `request_original`.
    """
    from photonix.photos.models import PhotoFile

    existing = cached_original(photo_file)
    if existing:
        return existing
    pf = PhotoFile.objects.select_related('photo__library').get(pk=photo_file.pk)
    if pf.storage_state != 'V':
        raise StorageError(f'Original of PhotoFile {pf.id} is not stored yet (state {pf.storage_state})')
    library = pf.photo.library
    location, _ = library_locations(library)
    key = object_key(library.id, 'originals', pf.id, encrypted=location.encrypted)
    dest = original_cache_path(pf)
    with _guarded_fetch(key, location):
        if cached_original(pf):
            return cached_original(pf)
        try:
            _fetch_decrypt(get_backend(location), library, location, key, dest,
                           expected_sha256=pf.sha256 or None)
        except ObjectNotFound as e:
            raise StorageError(f'Original of PhotoFile {pf.id} is missing from the bucket') from e
    return str(dest)


def process_fetch_original_task(photo_file_id, task):
    """Fetch an original into scratch for a download (the web view queues this
    rather than doing a possibly very large transfer inside a request)."""
    from photonix.photos.models import PhotoFile

    if not task.claim():
        return  # Another processor replica claimed this task first
    try:
        photo_file = PhotoFile.objects.get(id=photo_file_id)
    except PhotoFile.DoesNotExist:
        task.failed(f'PhotoFile instance does not exist with id={photo_file_id}')
        return
    try:
        ensure_original_local(photo_file)
    except Exception as e:
        task.failed(f'Fetching original of PhotoFile {photo_file_id} failed: {type(e).__name__}: {e}')
        return
    task.complete()


def request_original(photo_file, task_type='fetch_original', ready=None):
    """Ask for the original of a verified remote file without waiting for it.

    `task_type` is 'fetch_original' (a download) or 'load_original' (deep-zoom
    tiles; also converts a raw). `ready` says whether the thing wanted is
    already on this machine (default: the original itself).

    Returns (path, state): ('ready') when it is on this machine already,
    otherwise None with 'pending' (a fetch_original task is queued or running;
    asking again never queues a second one) or 'failed' (the last attempt
    failed less than FETCH_ORIGINAL_RETRY_SECONDS ago; after that the next
    call runs it again).
    """
    from datetime import timedelta
    from photonix.photos.models import Task

    path = (ready or cached_original)(photo_file)
    if path:
        return path, 'ready'
    task = (Task.objects.filter(type=task_type, subject_id=photo_file.id)
            .order_by('-created_at').first())
    if task is None:
        try:
            first = redis_connection.set(f'storage_{task_type}_queue_{photo_file.id}', '1', nx=True, ex=10)
        except Exception:
            first = True
        if first:
            Task(type=task_type, subject_id=photo_file.id,
                 library=photo_file.photo.library).save()
        return None, 'pending'
    if task.status in ('P', 'S', 'D', 'M'):
        return None, 'pending'
    now = timezone.now()
    if task.status == 'F' and task.finished_at and now - task.finished_at < timedelta(seconds=FETCH_ORIGINAL_RETRY_SECONDS):
        return None, 'failed'
    # Completed but the file was pruned since, or failed a while ago: run again
    Task.objects.filter(pk=task.pk, status=task.status).update(
        status='P', started_at=None, finished_at=None, updated_at=now)
    return None, 'pending'


# --- Deep-zoom tiles (M5) ---------------------------------------------------

def full_resolution_file(photo_file):
    """Path of the full-resolution image of a remote file if it is on this
    machine, else None: a JPEG for a raw (the original itself can't be tiled),
    the original for anything else."""
    if _is_raw(photo_file):
        raw_jpeg = photo_file.scratch_raw_path
        if os.path.isfile(raw_jpeg) and os.path.getsize(raw_jpeg) > 0:
            return raw_jpeg
        return None
    return cached_original(photo_file)


def _full_dimension(photo_file):
    return max(photo_file.width or 0, photo_file.height or 0)


def _working_copy_dimension(photo_file):
    full = _full_dimension(photo_file)
    return min(WORKING_COPY_SIZE, full) if full else WORKING_COPY_SIZE


def tile_max_dimension(photo_file):
    """Largest side, in pixels, of the image tiles are cut from. Never touches
    the bucket: a remote file is at working-copy resolution until its original
    has been loaded."""
    if not photo_file.is_remote or full_resolution_file(photo_file):
        return _full_dimension(photo_file) or None
    return _working_copy_dimension(photo_file)


def tile_source(photo_file):
    """(path, largest side in pixels) of the image to cut tiles from.

    Local files: `base_image_path`, as always. Remote files: the full-resolution
    image if it is on this machine, else the cached 3840 working copy (fetched
    on a miss; it is a few MB, unlike an original). Raises StorageError if
    there is no source and StorageUnavailable if the bucket can't be reached.
    """
    if not photo_file.is_remote:
        return photo_file.base_image_path, _full_dimension(photo_file)
    full = full_resolution_file(photo_file)
    if full:
        return full, _full_dimension(photo_file)
    size = derivative_size(WORKING_COPY_SIZE, WORKING_COPY_SIZE, 'contain', 75)
    path = ensure_derivative_local(photo_file, size) if size else None
    if not path:
        raise StorageError(f'No tile source for PhotoFile {photo_file.id}: no local file and no working copy in the bucket')
    return path, _working_copy_dimension(photo_file)


def process_load_original_task(photo_file_id, task):
    """Fetch the original for deep zoom; a raw is also converted to the scratch
    JPEG that tiles are cut from (this can take tens of seconds)."""
    from photonix.photos.models import PhotoFile

    if not task.claim():
        return
    try:
        photo_file = PhotoFile.objects.get(id=photo_file_id)
    except PhotoFile.DoesNotExist:
        task.failed(f'PhotoFile instance does not exist with id={photo_file_id}')
        return
    try:
        original = ensure_original_local(photo_file)
        if _is_raw(photo_file) and not full_resolution_file(photo_file):
            from photonix.photos.utils.raw import generate_jpeg

            converted, *_ = generate_jpeg(original)
            if not converted:
                raise StorageError(f'Could not convert the raw original of PhotoFile {photo_file.id}')
            destination = Path(photo_file.scratch_raw_path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            partial = destination.with_name(f'.{destination.name}.{uuid.uuid4().hex}.partial')
            try:
                shutil.move(str(converted), str(partial))
                os.replace(partial, destination)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(partial)
    except Exception as e:
        task.failed(f'Loading original of PhotoFile {photo_file_id} failed: {type(e).__name__}: {e}')
        return
    task.complete()


def request_load_original(photo_file):
    """Queue loading the original for deep zoom. Returns (path, state) as
    `request_original` does."""
    return request_original(photo_file, task_type='load_original', ready=full_resolution_file)


def queue_regeneration(photo_file):
    """Queue remaking a remote file's derivatives (from its original, in the
    thumbnail processor) because one is missing from the bucket. Returns True
    if a task was added; a pending or running one is never duplicated."""
    from photonix.photos.models import PhotoFile, Task
    from photonix.photos.utils.thumbnails import THUMBNAILER_VERSION

    # generate_remote_derivatives skips a file whose derivatives are recorded
    # as stored, so say they aren't
    PhotoFile.objects.filter(pk=photo_file.pk, derivatives_stored_version=THUMBNAILER_VERSION).update(
        derivatives_stored_version=0, updated_at=timezone.now())
    if Task.objects.filter(type='generate_thumbnails', subject_id=photo_file.photo_id,
                           status__in=['P', 'S']).exists():
        return False
    Task(type='generate_thumbnails', subject_id=photo_file.photo_id,
         library=photo_file.photo.library).save()
    return True


def _is_raw(photo_file):
    from photonix.photos.utils.raw import NON_RAW_MIMETYPES

    return photo_file.mimetype not in NON_RAW_MIMETYPES


@contextlib.contextmanager
def regeneration_source(photo_file, allow_fetch=True):
    """Yield a local, full-resolution JPEG-or-image path to make derivatives from.

    The spool file or scratch raw JPEG if they exist, otherwise the original
    fetched back from the bucket (a THUMBNAILER_VERSION bump on a swept
    file), converted first if it is a raw. An original fetched here, and a raw
    JPEG rebuilt from it, are removed afterwards; nothing that was already on
    this machine is. The rebuilt raw JPEG is private to this call: the shared
    scratch raw JPEG is only ever written by the raw processor.

    With allow_fetch=False (web requests) raises OriginalNotLocal rather than
    fetching.
    """
    if not photo_file.is_remote:
        yield photo_file.base_image_path
        return
    raw = _is_raw(photo_file)
    if raw:
        raw_jpeg = photo_file.scratch_raw_path
        if os.path.isfile(raw_jpeg):
            yield raw_jpeg
            return
    else:
        local = cached_original(photo_file)
        if local:
            yield local
            return
    if not allow_fetch:
        raise OriginalNotLocal(f'The original of PhotoFile {photo_file.id} is not on this machine')

    cached_before = cached_original(photo_file)
    original = ensure_original_local(photo_file)
    fetched_here = not cached_before and os.path.realpath(original).startswith(
        os.path.realpath(originals_cache_dir()) + os.sep)
    converted = None
    try:
        if not raw:
            yield original
            return
        from photonix.photos.utils.raw import generate_jpeg

        converted, *_ = generate_jpeg(original)
        if not converted:
            raise StorageError(f'Could not convert the raw original of PhotoFile {photo_file.id}')
        yield str(converted)
    finally:
        if converted:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(converted)
        if fetched_here:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(original)


@contextlib.contextmanager
def _pinned(path):
    """Yield a path to read `path` through that survives the file being
    unlinked meanwhile (the spool sweep removes it), or None if it is gone.

    A second hard link in SCRATCH_DIR/tmp keeps the data alive. Where a link
    can't be made (another filesystem, a read-only scratch) the path itself is
    used, as it always was.

    The shared scratch raw JPEG is written by the raw processor and by
    process_load_original_task, so readers pin it too.
    """
    link = None
    try:
        base = Path(settings.SCRATCH_DIR) / 'tmp'
        base.mkdir(parents=True, exist_ok=True)
        link = base / f'{PIN_PREFIX}{uuid.uuid4().hex}{os.path.splitext(path)[1]}'
        os.link(path, link)
    except FileNotFoundError:
        if not os.path.isfile(path):
            yield None
            return
        link = None
    except OSError:
        link = None
    try:
        yield str(link) if link else (path if os.path.isfile(path) else None)
    finally:
        if link:
            with contextlib.suppress(OSError):
                os.unlink(link)


def _local_analysis_file(photo_file):
    if _is_raw(photo_file):
        raw_jpeg = photo_file.scratch_raw_path
        if os.path.isfile(raw_jpeg) and os.path.getsize(raw_jpeg) > 0:
            return raw_jpeg
        return None
    return _spool_original(photo_file)


@contextlib.contextmanager
def analysis_source(photo_file):
    """Yield a local path of an image to analyse.

    Local files: `base_image_path`, exactly as before. Remote files: the
    spool file (only if it is the stored size) or raw JPEG if it is on this
    machine (the sweep removes them, and the photonix-ml sidecar never has
    them), otherwise the 3840 working copy, fetched into this machine's own
    cache.

    A working copy is yielded as a DerivativePath: it has no EXIF, so callers
    that rotate must use PhotoFile.exif_rotation (apply_photo_rotation does,
    given the path). Raises StorageUnavailable if the bucket can't be reached.
    """
    from photonix.photos.utils.rotation import DerivativePath

    if not photo_file.is_remote:
        yield photo_file.base_image_path
        return
    local = _local_analysis_file(photo_file)
    if local:
        with _pinned(local) as readable:
            if readable:
                yield readable
                return
    size = derivative_size(3840, 3840, 'contain', 75)
    path = ensure_derivative_local(photo_file, size) if size else None
    if not path:
        raise StorageError(f'No analysis source for PhotoFile {photo_file.id}: no local file and no working copy in the bucket')
    yield DerivativePath(path)


# --- Cache pruning ----------------------------------------------------------

PRUNE_GRACE_SECONDS = 300
PRUNE_BATCH = 500
# Files considered per deletion pass; if that isn't enough to get under the
# limit another pass scans again
PRUNE_PASS_SIZE = 5000


def _cache_files(root, depth):
    """Yield (path, stat) for regular, non-hidden files exactly `depth`
    directories below `root`, one directory entry at a time. Symlinks are
    never followed or yielded."""
    try:
        iterator = os.scandir(root)
    except (FileNotFoundError, NotADirectoryError):
        return
    with iterator:
        for entry in iterator:
            try:
                if depth == 0:
                    if entry.name.startswith('.') or entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    yield entry.path, entry.stat(follow_symlinks=False)
                elif entry.is_dir(follow_symlinks=False):
                    yield from _cache_files(entry.path, depth - 1)
            except FileNotFoundError:
                continue


def _remote_rows(batch, swept_only=False):
    from photonix.photos.models import PhotoFile

    ids = {}
    for path, st in batch:
        stem = os.path.splitext(os.path.basename(path))[0]
        try:
            ids[str(uuid.UUID(stem))] = None
        except ValueError:
            continue
    states = {}
    if ids:
        for pk, state, version, spool in PhotoFile.objects.filter(id__in=list(ids)).exclude(
                storage_state='L').values_list('id', 'storage_state', 'derivatives_stored_version', 'spool_path'):
            # With swept_only, a row that still has its spool is not
            # deletable (reported as 'spooled'); its file still counts
            states[str(pk)] = ('spooled' if swept_only and spool else state, version)
    for path, st in batch:
        stem = os.path.splitext(os.path.basename(path))[0]
        try:
            key = str(uuid.UUID(stem))
        except ValueError:
            continue
        if key in states:  # Otherwise a local library's file, or not one Photonix made for a row
            yield path, st, states[key][0], states[key][1]


def _scan_remote(root, depth, swept_only=False):
    """Stream (path, stat, state, derivatives_stored_version) for the files
    under `root` that belong to a remote PhotoFile, looking rows up in
    batches so no directory is held in memory."""
    batch = []
    for item in _cache_files(root, depth):
        batch.append(item)
        if len(batch) >= PRUNE_BATCH:
            yield from _remote_rows(batch, swept_only)
            batch = []
    if batch:
        yield from _remote_rows(batch, swept_only)


def _prune_directory(root, depth, max_bytes, now, swept_only=False):
    """Trim one cache directory to max_bytes; returns (files removed, bytes freed).

    Only files whose name (without extension) is the id of a remote PhotoFile
    count towards the limit, so a local library's files are never touched.
    Of those, only a verified file (V) whose derivatives are stored at the
    current thumbnailer version may be deleted: S and U rows still need their
    local data, and a file behind on derivatives_stored_version may be the
    only current copy. Anything used in the last PRUNE_GRACE_SECONDS stays.

    The directory is streamed, never listed whole: a first scan adds up the
    size, then each pass deletes the oldest PRUNE_PASS_SIZE deletable files
    (a heap, so memory stays bounded) and scans again if still over the limit.
    """
    import heapq
    from photonix.photos.utils.thumbnails import THUMBNAILER_VERSION

    root = os.path.realpath(root)
    total = sum(st.st_size for _, st, _, _ in _scan_remote(root, depth, swept_only))
    removed = freed = 0
    while total > max_bytes:
        deletable = ((max(st.st_atime, st.st_mtime), path, st.st_size)
                     for path, st, state, version in _scan_remote(root, depth, swept_only)
                     if state == 'V' and version >= THUMBNAILER_VERSION
                     and now - max(st.st_atime, st.st_mtime) >= PRUNE_GRACE_SECONDS)
        oldest = heapq.nsmallest(PRUNE_PASS_SIZE, deletable)
        progress = False
        for _, path, size in oldest:
            if total <= max_bytes:
                break
            real = os.path.realpath(path)
            if os.path.commonpath([real, root]) != root or os.path.islink(path):
                continue
            try:
                os.unlink(path)
            except FileNotFoundError:
                continue
            total -= size
            removed += 1
            freed += size
            progress = True
        if not progress:
            break
    return removed, freed


PIN_PREFIX = STAGING_PREFIX_FETCH + 'pin-'


def _newest_time(st, pin=False):
    # A hard-link pin shares its source's (maybe years old) mtime; creating
    # the link set ctime, which is its real age.
    return st.st_ctime if pin else st.st_mtime


def _remove_old_leftovers(directory, now):
    """Delete `.fetch-*` partials and `fetch-*` staging entries older than
    LEFTOVER_SECONDS directly inside `directory`. Returns how many."""
    removed = 0
    try:
        entries = list(os.scandir(directory))
    except (FileNotFoundError, NotADirectoryError):
        return 0
    for entry in entries:
        if not entry.name.startswith(LEFTOVER_PREFIXES):
            continue
        if entry.is_symlink():
            continue
        try:
            newest = _newest_time(entry.stat(follow_symlinks=False), entry.name.startswith(PIN_PREFIX))
            if entry.is_dir(follow_symlinks=False):
                with os.scandir(entry.path) as children:
                    for child in children:
                        newest = max(newest, _newest_time(child.stat(follow_symlinks=False)))
            if now - newest < LEFTOVER_SECONDS:
                continue
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path, ignore_errors=True)
            else:
                os.unlink(entry.path)
            removed += 1
        except FileNotFoundError:
            continue
    return removed


def prune_fetch_leftovers(now=None):
    """Remove fetch partials and staging left by a killed process, only in the
    two caches and the fetch staging directory."""
    now = time.time() if now is None else now
    directories = [originals_cache_dir(), Path(settings.SCRATCH_DIR) / 'tmp']
    photofile_dir = Path(settings.THUMBNAIL_ROOT) / 'photofile'
    try:
        for entry in os.scandir(photofile_dir):
            if entry.is_dir(follow_symlinks=False):
                directories.append(Path(entry.path))
    except (FileNotFoundError, NotADirectoryError):
        pass
    return sum(_remove_old_leftovers(directory, now) for directory in directories)


def prune_caches(now=None):
    """Trim THUMBNAIL_ROOT/photofile, SCRATCH_DIR/originals and the swept rows'
    SCRATCH_DIR/raw conversions to their limits.

    Deletes only inside those directories (and fetch leftovers in them and
    in SCRATCH_DIR/tmp), and only files of verified remote PhotoFiles; see
    _prune_directory. Returns immediately when no PhotoFile is remote, so a
    local-only instance never scans its thumbnails. Returns {'derivatives':
    (n, bytes), 'originals': (n, bytes), 'leftovers': (n, 0)}.
    """
    from photonix.photos.models import PhotoFile

    now = time.time() if now is None else now
    result = {'derivatives': (0, 0), 'originals': (0, 0), 'leftovers': (0, 0)}
    if not PhotoFile.objects.exclude(storage_state='L').exists():
        return result
    result['leftovers'] = (prune_fetch_leftovers(now), 0)
    result['derivatives'] = _prune_directory(
        Path(settings.THUMBNAIL_ROOT) / 'photofile', 1, settings.DERIVATIVE_CACHE_MAX_BYTES, now)
    # Originals are pruned first; swept raw JPEGs get the budget they leave.
    result['originals'] = _prune_directory(
        originals_cache_dir(), 0, settings.SCRATCH_ORIGINALS_MAX_BYTES, now)
    # Raw conversions made for deep zoom share the originals budget (what the
    # originals left of it). A row that still has its spool keeps its
    # conversion: analysis reads it until the sweep.
    raw_dir = Path(settings.SCRATCH_DIR) / 'raw'
    originals_left = sum(st.st_size for _, st, _, _ in _scan_remote(os.path.realpath(originals_cache_dir()), 0))
    raw_freed = _prune_directory(
        raw_dir, 0, max(0, settings.SCRATCH_ORIGINALS_MAX_BYTES - originals_left), now, swept_only=True)
    result['originals'] = (result['originals'][0] + raw_freed[0], result['originals'][1] + raw_freed[1])
    return result
