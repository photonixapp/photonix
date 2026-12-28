"""Move a library's files between local disk and object storage, or between
two storage locations (`migrate_library_storage`).

This moves people's only copy of their photos, so every step is per file,
idempotent, and built from the helpers the ingest path already trusts:

* Nothing is removed unless `delete_source` is set. With it, a source is
  removed per file and only after the destination copy is verified AND durable:
    local -> remote   state V with the object HEAD-verified, no other row
                      depends on the file and a fresh re-hash matches
                      (`_sweep_one`, the same code the spool sweep uses). The
                      flag is recorded on the row (`delete_source`), so the
                      storage processor's sweep honours it after a kill; a run
                      without the flag clears it again. A later run with the
                      flag also removes the sources of files an earlier run
                      moved without it (their original path is kept on the row,
                      `migration_source_path`), under the same rules;
    remote -> local   the file is fsynced (and its directories), then read
                      back fresh and its sha256 equals the row's, and the row
                      has flipped to L;
    remote -> remote  every object of the row is present at the destination
                      (size and, for single-part objects, ETag; anything else
                      is downloaded and hashed), and the library is repointed.
* A bucket object is never deleted directly: `--delete-source` moves it to the
  library's quarantine (`<library id>/quarantine/<YYYYMMDD>/...`, a verified
  server-side copy, then the delete), the same recoverable step `storage_fsck`
  uses, until `storage_fsck --purge-quarantine-older-than` removes it. For
  remote -> remote the quarantine is in the OLD location.
* Database changes are conditional queryset updates, never `save()`.
* Local -> remote flips an L row to S (logical path assigned, the local file
  recorded as its spool, exactly the state an import leaves) and then runs the
  ordinary S -> U -> V upload itself. Only the next run of this command
  continues an S row of a migration: the storage processor handles
  `store_original` tasks, and none is queued for these rows. (A V row whose
  spool is still recorded is swept by the processor.) Rows that belong to a
  migration have `migration_owned` set and keep the original local path in
  `migration_source_path` (set in the same update that flips them to S, cleared
  when the source is removed or the row is local again), so a resumed run
  never touches the source of an ordinary import.
* Remote -> remote records "migrating from" (the old locations) in completed
  `migrate_from_*` records (Task rows) when it repoints the library. Every later run, and the end of
  the same run, checks the V rows changed since the repoint at the new location
  and copies what is missing or wrong from the old location (a store that was
  running against the old location can finish after the repoint; rows that were
  verified before the repoint are not downloaded again). `--delete-source` then
  runs only when every row is V and present at the new location (it verifies
  all of them), and the record is cleared after that step only. The old
  location must stay usable until then.
* A run stops (MigrationAborted) when the backend is down (StorageUnavailable,
  a connection error or a 5xx) or after `failure_limit` failures in a row.

Library paths: a library is "remote" when it has a St path with backend S3.
Local -> remote turns the library's local St path into that S3 path at the
start (the local files stay readable: remote or local is decided per file),
remote -> remote repoints it (and any Th path) when the copy is complete,
remote -> local turns it into a local St path at the destination at the end,
once no remote file is left. `--to local` alone backs out: migration-owned S
and U rows whose original file is still there and unchanged go back to L.
"""

import calendar
import contextlib
import errno
import hashlib
import os
import re
import shutil
import tempfile
import threading
import uuid
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from redis_lock import Lock

from photonix.photos.models import LibraryPath, PhotoFile, StorageLocation, Task
from photonix.photos.utils.organise import find_new_logical_path, remote_import_lock
from photonix.photos.utils.redis import redis_connection
from photonix.storage import crypto
from photonix.storage.backends import ObjectNotFound, get_backend, normalise_prefix
from photonix.storage.integrity import _quarantine_object, safe_destination, write_manifest
from photonix.storage.library import (HASH_CHUNK_SIZE, STAGING_PREFIX_MIGRATE, StorageError, StorageUnavailable,
                                      UploadVerificationError, _fetch_decrypt, _is_outage, _is_raw, _is_same_file,
                                      _staging_dir, _sweep_one, _verify_stored, library_locations, object_key,
                                      original_cache_path, sha256_file, source_safe_to_delete, store_original,
                                      verified_object_present)
from photonix.web.utils import logger


FROM_ORIGINALS = 'migrate_from_originals'      # subject_id: the old originals location
FROM_DERIVATIVES = 'migrate_from_derivatives'  # subject_id: the old derivatives location
DEST_STAGING_PREFIX = '.photonix-migrate-'
PARTIAL_SUFFIX = '.photonix-migrate-partial'
PARTIAL_RE = re.compile(r'^\..+\.[0-9a-f]{32}' + re.escape(PARTIAL_SUFFIX) + '$')
COLLISION_TRIES = 10000
# The staging directory of a running transfer is touched this often so the
# leftover pruner (which removes staging older than an hour) never sees it as dead
KEEPALIVE_SECONDS = 300
# Rows changed this long before the repoint are still re-checked after it
REPAIR_MARGIN = timedelta(minutes=5)
FAILURE_LIMIT = 10


class MigrationError(StorageError):
    """The migration cannot start or cannot go on."""


class MigrationAborted(MigrationError):
    """The backend is down or keeps failing: stopped, with what was done so far in `report`."""
    report = None


class FileFailure(Exception):
    """One file could not be moved; it is left exactly as it was."""


def same_storage(a, b):
    """True when two locations are the same bucket under the same prefix, as spelled.
    (A different spelling of one endpoint is caught by the canary in `_prove_distinct`.)"""
    def normal(location):
        return (location.endpoint_url.strip().rstrip('/').lower(), location.bucket, normalise_prefix(location.prefix))
    return normal(a) == normal(b)


def current_location(library):
    """The library's originals location when it has object storage, else None."""
    store = library.paths.filter(type='St', backend_type='S3').select_related('storage_location').first()
    return store.storage_location if store else None


def _now():
    return timezone.now()


def _epoch_ns(moment):
    return calendar.timegm(moment.utctimetuple()) * 10 ** 9 + moment.microsecond * 1000


def _fsync_dir(path):
    """fsync a directory so a new name in it survives a crash. A file system
    that cannot fsync a directory (some network mounts answer EINVAL) is
    skipped: there is nothing more to ask of it."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EBADF):
            raise
    finally:
        os.close(fd)


def _fsync_parents(path, root=None):
    """fsync the directory of `path` and every parent up to `root`."""
    directory = os.path.dirname(path)
    while True:
        _fsync_dir(directory)
        parent = os.path.dirname(directory)
        if root is None or directory == root or parent == directory or not directory.startswith(root):
            break
        directory = parent


def _durable_sha256(path):
    """fsync the file, ask the kernel to drop its cached pages, and hash it
    from a descriptor opened now: the digest is of what is on the disk, not of
    what a write left in memory. (A network mount can still serve its own
    client cache; docs/storage.md says so.)"""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
        with contextlib.suppress(AttributeError, OSError):
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        digest = hashlib.sha256()
        with os.fdopen(os.dup(fd), 'rb') as f:
            for chunk in iter(lambda: f.read(HASH_CHUNK_SIZE), b''):
                digest.update(chunk)
        return digest.hexdigest()
    finally:
        os.close(fd)


def _link_exclusive(src, dst):
    """Make `dst` another name for the file `src`, failing with FileExistsError
    instead of ever replacing something. Falls back to copy + rename where hard
    links are not possible (some network and exFAT mounts). The data is fsynced
    before the name appears."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        os.link(src, dst)
        return
    except FileExistsError:
        raise
    except OSError:
        if os.path.lexists(dst):
            raise FileExistsError(dst)
    staged = os.path.join(os.path.dirname(dst), f'.{os.path.basename(dst)}.{uuid.uuid4().hex}{PARTIAL_SUFFIX}')
    try:
        shutil.copyfile(src, staged)
        fd = os.open(staged, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        if os.path.lexists(dst):
            raise FileExistsError(dst)
        os.rename(staged, dst)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(staged)


@contextlib.contextmanager
def _keepalive(directory):
    """Touch `directory` every KEEPALIVE_SECONDS while the block runs (a long upload)."""
    stop = threading.Event()

    def touch():
        while not stop.wait(KEEPALIVE_SECONDS):
            with contextlib.suppress(OSError):
                os.utime(directory)

    thread = threading.Thread(target=touch, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def _same_path(a, b):
    """The same file: equal resolved paths, or the same device and inode."""
    if not a or not b:
        return False
    if os.path.realpath(a) == os.path.realpath(b):
        return True
    try:
        sa, sb = os.stat(a), os.stat(b)
    except OSError:
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


def _candidates(dest):
    yield dest
    base, extension = os.path.splitext(dest)
    for number in range(1, COLLISION_TRIES):
        yield f'{base}_{number}{extension}'


def _single_part(etag):
    return bool(etag) and '-' not in etag


def _claimed_by_a_row(candidate, exclude_pk=None):
    """True when some row (any library) has `candidate` as its path or spool:
    the same string, the same resolved path, or the same device and inode."""
    real = os.path.realpath(candidate)
    try:
        real_stat = os.stat(real)
    except OSError:
        real_stat = None
    name = os.path.basename(candidate)
    rows = PhotoFile.objects.filter(Q(path__endswith=name) | Q(spool_path__endswith=name)
                                    | Q(path__endswith=os.path.basename(real)) | Q(spool_path__endswith=os.path.basename(real)))
    if exclude_pk is not None:
        rows = rows.exclude(pk=exclude_pk)
    for row in rows:
        if _is_same_file(row.path, candidate, real, real_stat) or _is_same_file(row.spool_path, candidate, real, real_stat):
            return True
    return False


class Report:
    def __init__(self):
        self.moved = 0
        self.bytes = 0
        self.already = 0
        self.sources_deleted = 0
        self.sources_kept = 0
        self.backed_out = 0
        self.collisions = []
        self.pending = []
        self.failures = []
        self.notes = []


class Migrator:
    failure_limit = FAILURE_LIMIT

    def __init__(self, library, target_location=None, target_dir=None, delete_source=False, say=print,
                 backout=False, abandon_old_location=False):
        if bool(target_location) + bool(target_dir) + bool(backout) != 1:
            raise ValueError('Give exactly one of a target location, a target directory or backout')
        self.library = library
        self.target = target_location
        self.target_dir = os.path.abspath(target_dir) if target_dir else None
        self.backout = backout
        self.delete_source = delete_source
        self.abandon_old_location = abandon_old_location
        self._verified = {}  # row id -> (size, etag) of an original verified at the destination in this run
        self.say = say
        self.report = Report()
        self.started = None
        self._streak = 0

    # --- planning (read only) ----------------------------------------------

    def _rows(self):
        return PhotoFile.objects.filter(photo__library=self.library)

    def _owned(self):
        return self._rows().filter(migration_owned=True)

    def _unfinished_owned(self):
        """Rows a migration started and has not finished: not yet V, or V
        with their source still recorded."""
        return self._owned().filter(
            Q(storage_state__in=('S', 'U')) | (Q(storage_state='V') & ~Q(spool_path='')))

    def plan(self):
        """Counts and bytes of what a run would do. Reads only: no database
        write, no bucket call, no file written."""
        from django.db.models import Count, Sum

        def totals(queryset):
            row = queryset.aggregate(n=Count('id'), size=Sum('bytes'))
            return row['n'] or 0, row['size'] or 0

        lines = []
        current = current_location(self.library)
        if self.backout:
            files, size = totals(self._owned().filter(storage_state__in=('S', 'U')))
            lines.append(f'Back out: {files} file(s), {size} bytes not stored yet would go back to local files '
                         f'if their original is still there and unchanged')
        elif self.target_dir:
            files, size = totals(self._rows().filter(storage_state='V'))
            lines.append(f'Remote to local: {files} file(s), {size} bytes would be written under {self.target_dir}')
            other = self._rows().filter(storage_state__in=('S', 'U')).count()
            if other:
                lines.append(f'{other} file(s) not stored yet (state S or U) would be backed out to their local '
                             f'file when this command started them, else skipped')
            local = self._rows().filter(storage_state='L').count()
            if local:
                lines.append(f'{local} file(s) already local would stay as they are')
        else:
            if current and current.id != self.target.id:
                files, size = totals(self._rows().filter(storage_state='V'))
                lines.append(f'Remote to remote ({current.name} -> {self.target.name}): {files} original(s), '
                             f'{size} bytes would be copied, plus their derivatives')
            elif self._migrating_from(strict=False) is not None:
                lines.append('An earlier remote to remote move is not finished: its files would be checked at '
                             f'{self.target.name} and anything missing copied again')
            local_rows = self._rows().filter(storage_state='L')
            files, size = totals(local_rows)
            missing = sum(1 for path in local_rows.values_list('path', flat=True) if not os.path.isfile(path))
            lines.append(f'Local to remote: {files} file(s), {size} bytes would be uploaded to {self.target.name}'
                         + (f' ({missing} local file(s) are missing and would fail)' if missing else ''))
            resume = self._unfinished_owned()
            files, size = totals(resume)
            if files:
                lines.append(f'Resuming an earlier run: {files} file(s), {size} bytes would be finished')
        if self.delete_source:
            lines.append('--delete-source: each source would be removed only after its copy is verified '
                         '(bucket objects are moved to the quarantine, not deleted)')
        else:
            lines.append('Nothing would be deleted (no --delete-source)')
        return lines

    # --- running ---------------------------------------------------------------

    def run(self):
        lock = Lock(redis_connection, f'storage_migrate_{self.library.id}', expire=120, auto_renewal=True)
        if not lock.acquire(blocking=False):
            raise MigrationError('Another migration of this library is running')
        try:
            self.started = _now()
            if self.abandon_old_location:
                self._abandon_old_location()
            if not self.delete_source:
                self._clear_delete_flags()
            if self.backout:
                self._back_out()
            elif self.target_dir:
                self._to_local()
            else:
                self._to_remote()
        except MigrationAborted as e:
            e.report = self.report
            raise
        finally:
            with contextlib.suppress(Exception):
                lock.release()
        return self.report

    def _clear_delete_flags(self):
        """A run without --delete-source removes nothing, so the flag an
        earlier killed run left on its rows must not let the processor's sweep
        remove a source now."""
        self._owned().filter(delete_source=True).update(delete_source=False, updated_at=_now())

    def _progress(self, count, total):
        if count and count % 100 == 0:
            self.say(f'  {count}/{total} files...')

    def _ok(self):
        self._streak = 0

    def _fail(self, pf_id, error):
        text = f'{pf_id}: {type(error).__name__}: {str(error)[:200]}'
        logger.error(f'migrate_library_storage: {text}')
        self.report.failures.append(text)
        if isinstance(error, (FileFailure, MigrationAborted)):
            if isinstance(error, MigrationAborted):
                raise error
            return
        if isinstance(error, StorageUnavailable) or (_is_outage(error) and not isinstance(error, OSError)):
            raise MigrationAborted(f'the storage backend is not answering ({text}); stopped. '
                                   f'Fix the connection and run the same command again')
        self._streak += 1
        if self._streak >= self.failure_limit:
            raise MigrationAborted(f'{self._streak} files in a row failed (the last: {text}); stopped. '
                                   f'Fix the cause and run the same command again')

    # --- records of a migration (row fields and the old-location tasks) ---------------------------------------------------------

    def _clear_source(self, pf_id):
        """The source file is gone (removed, or found missing)."""
        PhotoFile.objects.filter(pk=pf_id).update(migration_source_path='', updated_at=_now())

    def _migrating_from(self, strict=True):
        """(old originals location, old derivatives location) of an unfinished
        remote -> remote move, or None. A recorded location that no longer
        exists is an error (strict): the old copies cannot be checked, so
        nothing is guessed."""
        tasks = {t.type: t.subject_id for t in Task.objects.filter(
            library=self.library, type__in=(FROM_ORIGINALS, FROM_DERIVATIVES))}
        if FROM_ORIGINALS not in tasks:
            return None
        originals = StorageLocation.objects.filter(pk=tasks[FROM_ORIGINALS]).first()
        derivatives = StorageLocation.objects.filter(pk=tasks.get(FROM_DERIVATIVES, tasks[FROM_ORIGINALS])).first()
        if originals is None or derivatives is None:
            if strict:
                missing = FROM_ORIGINALS if originals is None else FROM_DERIVATIVES
                raise MigrationError(
                    f'The record of an earlier remote to remote move ({missing}: {tasks.get(missing, tasks[FROM_ORIGINALS])}) '
                    f'names a storage location that no longer exists. Restore that storage location (create it '
                    f'again with the same bucket, prefix and keys), or run again with --abandon-old-location --yes '
                    f'to forget the old copies (nothing is deleted from the old bucket)')
            return None
        return originals, derivatives

    def _repoint_time(self):
        task = Task.objects.filter(library=self.library, type=FROM_ORIGINALS).order_by('created_at').first()
        return task.created_at if task else None

    def _abandon_old_location(self):
        tasks = Task.objects.filter(library=self.library, type__in=(FROM_ORIGINALS, FROM_DERIVATIVES))
        if not tasks.exists():
            self.report.notes.append('--abandon-old-location: no earlier move is recorded; nothing to forget')
            return
        names = []
        for task in tasks:
            location = StorageLocation.objects.filter(pk=task.subject_id).first()
            names.append(location.name if location else f'a storage location that no longer exists ({task.subject_id})')
        self.report.notes.append(
            f'WARNING: --abandon-old-location: forgot the earlier move from {", ".join(sorted(set(names)))}. Files '
            f'not copied to the new location are not copied now, and --delete-source will not move the old '
            f'copies to quarantine. Nothing was deleted there; run storage_fsck to see what the new location lacks')
        self._clear_migrating_from()

    def _clear_migrating_from(self):
        Task.objects.filter(library=self.library, type__in=(FROM_ORIGINALS, FROM_DERIVATIVES)).delete()

    # --- to a remote location -------------------------------------------------------

    def _check_target(self):
        target = self.target
        if target.backend != 'S3':
            raise MigrationError(f'Storage location {target.name} is not an S3 location')
        if target.library_id is not None and target.library_id != self.library.id:
            raise MigrationError(f'Storage location {target.name} belongs to a different library')

    def _to_remote(self):
        self._check_target()
        current = current_location(self.library)
        if current is None and self._migrating_from(strict=False) is not None:
            # Safe option: refuse. The old objects of an earlier move to local disk are still recorded;
            # starting another move now would lose track of them.
            raise MigrationError('The old objects of an earlier move to local disk are still in their bucket. '
                                 'Run migrate_library_storage <library> --to local:<directory> --delete-source '
                                 'first, or --abandon-old-location --yes to forget them')
        has_work = (self._rows().filter(storage_state='L').exists() or self._unfinished_owned().exists())
        if current is None and not has_work:
            self.report.notes.append('The library has no local files: nothing to migrate '
                                     '(attach_library_storage sets up an empty library)')
            return
        record = self._migrating_from()
        move_clean = True
        if current is not None and current.id != self.target.id:
            if record is not None:
                raise MigrationError(f'An earlier move from {record[0].name} to {current.name} is not finished; '
                                     f'run it again with --to {current.id} first')
            move_clean = self._remote_to_remote(current)
            current = current_location(self.library)
            if current is None or current.id != self.target.id:
                return  # Did not finish: the failures say why
        elif record is not None:
            move_clean = self._finish_remote_move()
        self._prepare_remote()
        for pf_id in list(self._unfinished_owned().order_by('id').values_list('id', flat=True)):
            self._finish_one(pf_id)
        local_ids = list(self._rows().filter(storage_state='L').order_by('id').values_list('id', flat=True))
        for count, pf_id in enumerate(local_ids, 1):
            self._progress(count, len(local_ids))
            self._convert_one(pf_id)
        if self.delete_source:
            if move_clean:
                self._delete_earlier_sources()
            else:
                msg = ('The earlier local sources were not removed: the old copies of the remote to remote move '
                       'are not finished or not verified. Fix the failures above and run again')
                # A failure is already reported when verification failed; files still
                # waiting to upload (S/U) only defer the cleanup to a later run.
                (self.report.failures if self.report.failures else self.report.notes).append(msg)
        self._write_manifest()

    def _prepare_remote(self):
        """Keys, a working connection, and the library's store path made S3. All
        idempotent; nothing is changed if the destination does not work."""
        try:
            crypto.ensure_library_keys(self.library)
        except (crypto.StorageNotConfigured, crypto.AgeError) as e:
            raise MigrationError(str(e))
        ok, message = get_backend(self.target).test_connection()
        if not ok:
            raise MigrationError(f'Cannot use storage location {self.target.name}: {message}')
        with remote_import_lock(self.library.id), transaction.atomic():
            store = self.library.paths.filter(type='St', backend_type='S3').first()
            if store is not None:
                if store.storage_location_id != self.target.id:
                    raise MigrationError('The library is attached to a different storage location')
                return
            local = list(self.library.paths.filter(type='St', backend_type='Lo'))
            if len(local) > 1:
                raise MigrationError('The library has more than one local store path; remove the extra ones first')
            if local:
                LibraryPath.objects.filter(pk=local[0].pk).update(
                    backend_type='S3', path=self.target.bucket, storage_location=self.target,
                    watch_for_changes=False, delete_after_import=False, updated_at=_now())
                self.say(f'Library store path {local[0].path} is now {self.target.bucket} ({self.target.name}); '
                         f'files still local stay readable until they are moved. New imports go to object '
                         f'storage and the folder is no longer watched')
            else:
                LibraryPath.objects.create(library=self.library, type='St', backend_type='S3',
                                           path=self.target.bucket, storage_location=self.target)

    def _convert_one(self, pf_id):
        """L -> S -> U -> V for one file, then its derivatives and (with
        --delete-source) the source. Any failure leaves the row in a state
        the next run continues."""
        try:
            flipped = self._flip_to_spooled(pf_id)
        except Exception as e:
            self._fail(pf_id, e)
            return
        if flipped:
            self._finish_one(pf_id, count_bytes=True)

    def _flip_to_spooled(self, pf_id):
        pf = PhotoFile.objects.select_related('photo').get(pk=pf_id)
        if pf.storage_state != 'L':
            return False
        if not os.path.isfile(pf.path):
            raise FileFailure(f'local file is missing: {pf.path}')
        real = os.path.realpath(pf.path)
        size = os.path.getsize(real)
        digest = sha256_file(real)
        moment = pf.photo.taken_at or pf.file_modified_at
        logical = '%04d/%02d/%02d/%s' % (moment.year, moment.month, moment.day, os.path.basename(pf.path))
        with remote_import_lock(self.library.id), transaction.atomic():
            logical = find_new_logical_path(self.library.id, logical)
            # The hash above was taken before the lock: the file may have been
            # replaced since. A changed file stays a local row.
            if os.path.getsize(real) != size or sha256_file(real) != digest:
                raise FileFailure(f'{pf.path} changed while it was being read; it is left local '
                                  f'(run the command again)')
            flipped = PhotoFile.objects.filter(pk=pf.pk, storage_state='L', path=pf.path).update(
                path=logical, spool_path=real, sha256=digest, bytes=size, storage_state='S',
                stored_bytes=None, stored_multipart=False, delete_source=self.delete_source,
                derivatives_stored_version=0, migration_source_path=pf.path, migration_owned=True,
                updated_at=_now())
            if not flipped:
                return False
        return True

    def _finish_one(self, pf_id, count_bytes=False):
        try:
            self._finish_remote(pf_id, count_bytes)
        except Exception as e:
            self._fail(pf_id, e)
        else:
            self._ok()

    def _finish_remote(self, pf_id, count_bytes):
        from photonix.photos.utils.thumbnails import THUMBNAILER_VERSION, generate_remote_derivatives

        pf = PhotoFile.objects.select_related('photo__library').get(pk=pf_id)
        if pf.storage_state in ('S', 'U'):
            if pf.storage_state == 'S' and not (pf.spool_path and os.path.isfile(pf.spool_path)):
                raise FileFailure(f'local file is missing: {pf.spool_path!r}')
            store_original(pf)
            pf.refresh_from_db()
        if pf.storage_state != 'V':
            raise FileFailure(f'not verified (state {pf.storage_state})')
        if pf.derivatives_stored_version != THUMBNAILER_VERSION:
            self._seed_raw_jpeg(pf)
            generate_remote_derivatives([pf])
            pf.refresh_from_db()
        if pf.derivatives_stored_version != THUMBNAILER_VERSION:
            raise FileFailure('derivatives were not stored')
        if count_bytes:
            self.report.moved += 1
            self.report.bytes += pf.bytes
        if not pf.spool_path:
            return
        source = pf.spool_path
        existed = os.path.isfile(source)
        if self.delete_source:
            PhotoFile.objects.filter(pk=pf.pk, storage_state='V').update(delete_source=True, updated_at=_now())
        try:
            swept = _sweep_one(PhotoFile.objects.get(pk=pf.pk))
        finally:
            # Once the spool is released the flag has done its job. While the
            # source is still recorded (a skipped sweep) it stays, so the
            # processor's sweep removes the file when it can
            PhotoFile.objects.filter(pk=pf.pk, spool_path='').update(delete_source=False, updated_at=_now())
        if self.delete_source and existed:
            if not os.path.exists(source):
                self.report.sources_deleted += 1
                self._clear_source(pf.pk)
            else:
                self.report.sources_kept += 1
                self.report.notes.append(f'{pf.id}: source {source} kept (still needed, or not the stored bytes)')
        elif not swept:
            self.report.notes.append(f'{pf.id}: the spool of {source} was not released yet')

    def _delete_earlier_sources(self):
        """Remove the sources of files an earlier run moved without
        --delete-source. Same rules as the sweep: the row is V with its
        derivatives stored, the object is HEADed now, nothing else depends on
        the file and it is re-hashed right now."""
        from photonix.photos.utils.thumbnails import THUMBNAILER_VERSION

        rows = (self._owned().filter(storage_state='V', spool_path='').exclude(migration_source_path='')
                .select_related('photo__library').order_by('id'))
        for pf in rows.iterator(chunk_size=200):
            try:
                real = os.path.realpath(pf.migration_source_path)
                if not os.path.isfile(real):
                    self._clear_source(pf.id)
                    continue
                if (pf.derivatives_stored_version == THUMBNAILER_VERSION and pf.sha256
                        and verified_object_present(pf)
                        and source_safe_to_delete(real, pf.sha256, pf.bytes, exclude_row_id=pf.pk)):
                    os.unlink(real)
                    self.report.sources_deleted += 1
                    self._clear_source(pf.id)
                else:
                    self.report.sources_kept += 1
                    self.report.notes.append(f'{pf.id}: source {real} kept (still needed, changed, or its object '
                                             f'could not be verified)')
                self._ok()
            except Exception as e:
                self._fail(pf.id, e)

    def _seed_raw_jpeg(self, pf):
        """A raw file's derivatives are made from its full-size JPEG. A local
        library already converted it; put a copy where a remote file's
        conversion lives so it is not made again."""
        if not _is_raw(pf):
            return
        target = Path(pf.scratch_raw_path)
        existing = Path(settings.PHOTO_RAW_PROCESSED_DIR) / f'{pf.id}.jpg'
        if (target.is_file() and target.stat().st_size > 0) or not existing.is_file():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f'.{target.name}.{uuid.uuid4().hex}.partial')
        try:
            shutil.copyfile(existing, partial)
            os.replace(partial, target)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(partial)

    def _write_manifest(self):
        try:
            key, count = write_manifest(self.library)
        except Exception as e:
            self.report.failures.append(f'manifest: could not be written ({type(e).__name__}: {str(e)[:200]}); '
                                        f'run storage_manifest {self.library.id}')
            return
        self.say(f'Wrote manifest {key} ({count} entries)')

    # --- backing out ------------------------------------------------------------------

    def _back_out(self):
        if current_location(self.library) is None and self._migrating_from(strict=False) is not None:
            self._clean_up_after_restore()
            return
        self._back_out_rows()
        remote = self._rows().exclude(storage_state='L').count()
        if remote:
            self.report.notes.append(f'{remote} file(s) are in object storage or not stored yet; '
                                     f'--to local:<directory> writes them to disk')
        elif current_location(self.library) is not None:
            self.report.notes.append('Every file is local again. The library path still points at object storage: '
                                     'run again with --to local:<the folder the files are in> to turn it back '
                                     'into a local path')

    def _back_out_rows(self):
        """Rows this command moved to S or U whose original local file is
        still there, unchanged: back to L with their original path."""
        rows = self._owned().filter(storage_state__in=('S', 'U')).exclude(spool_path='').order_by('id')
        for pf in rows:
            try:
                source = pf.spool_path
                # The recorded original path, when it is the file the row's spool names
                original = pf.migration_source_path if _same_path(pf.migration_source_path, source) else source
                if not os.path.isfile(source):
                    raise FileFailure(f'the local file {source} is gone; it cannot be backed out')
                if os.path.getsize(source) != pf.bytes or _durable_sha256(source) != pf.sha256:
                    raise FileFailure(f'the local file {source} is not the bytes that were recorded; kept as it is')
                with remote_import_lock(self.library.id), transaction.atomic():
                    flipped = PhotoFile.objects.filter(pk=pf.pk, storage_state__in=('S', 'U'), spool_path=source).update(
                        path=original, storage_state='L', spool_path='', stored_bytes=None, stored_multipart=False,
                        delete_source=False, migration_owned=False, migration_source_path='', updated_at=_now())
                if flipped:
                    self.report.backed_out += 1
                    if pf.storage_state == 'U':
                        self.report.notes.append(f'{pf.id}: an uploaded object may remain in the bucket; '
                                                 f'storage_fsck reports it as an orphan')
                self._ok()
            except Exception as e:
                self._fail(pf.id, e)

    # --- remote -> remote ------------------------------------------------------------

    def _setup_move(self, old_originals, old_derivatives, recorded=False):
        """Backends of the old and the new location, and proof they are two places."""
        target = self.target
        if old_originals.encrypted != target.encrypted or old_derivatives.encrypted != old_originals.encrypted:
            raise MigrationError('Moving between an encrypted and a plain location is not supported (the '
                                 'derivatives location must be encrypted like the originals location)')
        for old in (old_originals, old_derivatives):
            if old.id == target.id or same_storage(old, target):
                raise MigrationError(f'{old.name} and {target.name} are the same bucket and prefix; '
                                     f'there is nothing to copy (and --delete-source would remove the copy)')
        self._old = {'originals': old_originals, 'derived': old_derivatives}
        try:
            self._src = {'originals': get_backend(old_originals), 'derived': get_backend(old_derivatives)}
            for backend in self._src.values():
                backend.head(f'{self.library.id}/migrate-probe')  # a bad key or a missing bucket raises here
        except Exception as e:
            if isinstance(e, MigrationAborted):
                raise
            if recorded:
                raise MigrationError(
                    f'The old storage location {old_originals.name} (recorded by an earlier move) cannot be used '
                    f'({type(e).__name__}: {str(e)[:200]}). Restore its access (keys, bucket), or run again with '
                    f'--abandon-old-location --yes to forget the old copies; keep the old location until a '
                    f'--delete-source run has finished')
            raise MigrationError(f'Cannot use the current storage location {old_originals.name} '
                                 f'({type(e).__name__}: {str(e)[:200]})')
        self._src_encrypted = old_originals.encrypted
        self._dst = get_backend(target)
        ok, message = self._dst.test_connection()
        if not ok:
            raise MigrationError(f'Cannot use storage location {target.name}: {message}')
        self._prove_distinct()

    def _prove_distinct(self):
        """Two locations can name one bucket with different spellings (an
        endpoint with and without a port, another DNS name). Write a canary
        through the destination and look for it through each source: if it is
        there they are the same storage, and copying would copy a file onto
        itself and --delete-source would delete the only copy."""
        canary = f'{self.library.id}/migrate-canary-{uuid.uuid4().hex}'
        workdir = _staging_dir(STAGING_PREFIX_MIGRATE)
        try:
            path = os.path.join(workdir, 'canary')
            with open(path, 'wb') as f:
                f.write(os.urandom(32))
            try:
                self._dst.put_file(path, canary)
                for backend in self._src.values():
                    if backend.head(canary) is not None:
                        raise MigrationError(f'{self.target.name} is the same storage as the current location '
                                             f'(a test object written to one is visible in the other); '
                                             f'nothing was copied or removed')
            finally:
                try:
                    self._dst.delete(canary)
                except Exception as e:
                    self.report.notes.append(
                        f'Could not delete the test object {canary} in {self.target.name} '
                        f'({type(e).__name__}: {str(e)[:100]}); it is harmless, remove it by hand')
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def _remote_to_remote(self, source):
        target = self.target
        originals, derivatives = library_locations(self.library)
        if derivatives.id != originals.id and target.id == derivatives.id:
            raise MigrationError(f'{target.name} is the library\'s derivatives location; choose a different '
                                 f'destination')
        self._setup_move(originals, derivatives)

        ids = list(self._rows().filter(storage_state='V').order_by('id').values_list('id', flat=True))
        self.say(f'Copying {len(ids)} verified file(s) from {source.name} to {target.name}...')
        for count, pf_id in enumerate(ids, 1):
            self._progress(count, len(ids))
            self._copy_one(pf_id)
        if self.report.failures:
            self.report.notes.append('Not repointed: fix the failures above and run again')
            return False

        # Imports and uploads that finished during the copy: one more pass
        # under the library lock, then the switch
        with remote_import_lock(self.library.id):
            recent = list(self._rows().filter(storage_state='V', updated_at__gte=self.started)
                          .order_by('id').values_list('id', flat=True))
            for pf_id in recent:
                self._copy_one(pf_id)
            if self.report.failures:
                self.report.notes.append('Not repointed: fix the failures above and run again')
                return False
            self._repoint(target, originals, derivatives)
        # A store_original that was already running against the old location
        # may have finished after the pass above: the library is repointed, and
        # this (and every later run) copies what the old location got since
        return self._finish_remote_move()

    def _finish_remote_move(self):
        """Repair pass and, with --delete-source, the old-copy cleanup. Returns
        False when the move did not complete cleanly (a failure, or the
        cleanup refused); callers must not delete anything else on the strength
        of this move then."""
        record = self._migrating_from()
        if record is None:
            return True
        old_originals, old_derivatives = record
        self._setup_move(old_originals, old_derivatives, recorded=True)
        # Rows verified at the new location before the repoint (the copy
        # passes of the run that repointed) are not downloaded again: only
        # rows changed since then, which a store that was still running
        # against the old location can have produced. `--delete-source`
        # verifies every row afresh below whatever this pass skipped.
        ids = self._rows().filter(storage_state='V')
        since = self._repoint_time()
        if since is not None:
            ids = ids.filter(updated_at__gte=since - REPAIR_MARGIN)
        for pf_id in list(ids.order_by('id').values_list('id', flat=True)):
            self._copy_one(pf_id, repair=True)
        pending = self._rows().filter(storage_state__in=('S', 'U')).count()
        if pending:
            self.report.notes.append(f'{pending} file(s) are not stored yet (state S or U); they upload to '
                                     f'{self.target.name} when the storage processor reaches them')
        if self.report.failures:
            self.report.notes.append(f'The move from {old_originals.name} is not finished (the failures above); '
                                     f'run the command again')
            return False
        if not self.delete_source:
            self.report.notes.append(f'The old copies at {old_originals.name} are kept; run again with '
                                     f'--delete-source to move them to its quarantine')
            return True
        if pending:
            self.report.notes.append(f'The old copies at {old_originals.name} are kept: {pending} file(s) are not '
                                     f'stored yet. Run again with --delete-source when they are')
            return False  # Not verified yet: nothing else may be deleted on its strength
        if self._delete_old_copies():
            self._clear_migrating_from()
            return True
        return False

    def _original_key(self, pf, encrypted):
        return object_key(self.library.id, 'originals', pf.id, encrypted=encrypted)

    def _derivative_keys(self, pf, encrypted):
        return [object_key(self.library.id, 'derived', pf.id, size, encrypted=encrypted)
                for size in settings.THUMBNAIL_SIZES]

    def _copy_one(self, pf_id, repair=False):
        try:
            self._copy_row(PhotoFile.objects.get(pk=pf_id), repair)
        except Exception as e:
            self._fail(pf_id, e)
        else:
            self._ok()

    def _copy_row(self, pf, repair=False):
        if pf.storage_state != 'V':
            return
        key = self._original_key(pf, self._src_encrypted)
        source = self._src['originals'].head(key)
        source_ok = source is not None and source.size == pf.stored_bytes
        multipart = pf.stored_bytes > getattr(self._dst, 'multipart_threshold', float('inf'))
        if repair and self._dest_original_ok(pf, key, source if source_ok else None):
            pass  # already there (the common case of a repair pass)
        elif not source_ok:
            raise FileFailure(f'object {key} is {"missing" if source is None else str(source.size) + " bytes"} '
                              f'at the source, expected {pf.stored_bytes}')
        elif not repair and self._dest_original_ok(pf, key, source):
            self.report.already += 1
        else:
            self._transfer(self._src['originals'], key, source.size)
            self._verify_original(pf, key, multipart)
            if multipart:
                copied = self._dst.head(key)
                if copied is not None:
                    self._verified[pf.id] = (copied.size, copied.etag)
            self.report.moved += 1
            self.report.bytes += source.size
        if pf.stored_multipart != multipart:
            PhotoFile.objects.filter(pk=pf.pk, storage_state='V').update(stored_multipart=multipart, updated_at=_now())
        for dkey in self._derivative_keys(pf, self._src_encrypted):
            info = self._src['derived'].head(dkey)
            if info is None:
                continue  # Derivatives are rebuildable; fsck reports a missing one
            if self._dest_object_ok(dkey, info):
                continue
            self._transfer(self._src['derived'], dkey, info.size)
            copied = self._dst.head(dkey)
            if copied is None or copied.size != info.size:
                raise FileFailure(f'derivative {dkey} is not {info.size} bytes at the destination')

    def _dest_object_ok(self, key, source):
        """The destination holds `key` with the source's size and, when both
        are single-part objects, the same ETag (a copy of the same bytes has
        the same MD5). A wrong-size or different object is never adopted."""
        existing = self._dst.head(key)
        if existing is None or existing.size != source.size:
            return False
        if _single_part(existing.etag) and _single_part(source.etag):
            return existing.etag == source.etag
        return True

    def _dest_original_ok(self, pf, key, source, head_only=False):
        """As `_dest_object_ok` for an original; when the ETags cannot be
        compared (a multipart object, or the source is gone) the object is
        downloaded, decrypted and hashed against the row's sha256, once per
        run: the (size, ETag) that passed is remembered, and a later check
        (`head_only`, the second look right before an old object is moved) only
        HEADs and requires the same size and ETag."""
        existing = self._dst.head(key)
        if existing is None or existing.size != pf.stored_bytes:
            return False
        if source is not None and _single_part(existing.etag) and _single_part(source.etag):
            return existing.etag == source.etag
        if self._verified.get(pf.id) == (existing.size, existing.etag):
            return True
        if head_only:
            return False
        try:
            self._verify_original(pf, key, True)
        except FileFailure:
            return False
        self._verified[pf.id] = (existing.size, existing.etag)
        return True

    def _verify_original(self, pf, key, multipart):
        try:
            _verify_stored(self._dst, self.library, key, pf.stored_bytes, pf.sha256, self.target.encrypted,
                           multipart, staging_prefix=STAGING_PREFIX_MIGRATE)
        except UploadVerificationError as e:
            raise FileFailure(str(e))

    def _transfer(self, source_backend, key, size):
        workdir = _staging_dir(STAGING_PREFIX_MIGRATE)
        try:
            staged = os.path.join(workdir, 'object')
            with _keepalive(workdir):
                source_backend.get_to_file(key, staged)
                if os.path.getsize(staged) != size:
                    raise FileFailure(f'{key} downloaded as {os.path.getsize(staged)} bytes, expected {size}')
                self._dst.put_file(staged, key)
        except ObjectNotFound:
            raise FileFailure(f'object {key} vanished from the source')
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def _repoint(self, target, old_originals, old_derivatives):
        with transaction.atomic():
            for path_type in ('St', 'Th'):
                LibraryPath.objects.filter(library=self.library, type=path_type, backend_type='S3').update(
                    storage_location=target, path=target.bucket, updated_at=_now())
            # Remember where the files came from, in the same transaction: a
            # kill right after this still leaves the next run knowing what to
            # check and (with --delete-source) what to quarantine
            self._clear_migrating_from()
            Task(type=FROM_ORIGINALS, subject_id=old_originals.id, library=self.library, status='C').save()
            Task(type=FROM_DERIVATIVES, subject_id=old_derivatives.id, library=self.library, status='C').save()
        self.say(f'Library now reads and writes {target.name}')

    def _delete_old_copies(self):
        """Quarantine, in the OLD location, the objects of every row whose copy
        is present at the destination right now. Nothing is touched unless every
        row passes (phase 1); then each row's old objects are moved to
        `<library id>/quarantine/<date>/` (phase 2), derivatives first. Returns
        True when it finished without a failure."""
        ids = list(self._rows().filter(storage_state='V').order_by('id').values_list('id', flat=True))
        bad = 0
        for pf_id in ids:
            try:
                self._row_copy_verified(PhotoFile.objects.get(pk=pf_id))
            except Exception as e:
                bad += 1
                self._fail(pf_id, e)
        if bad:
            self.report.notes.append('Some copies are not verified at the destination: no old object was '
                                     'removed; run again')
            return False
        now = _now()
        for pf_id in ids:
            try:
                pf = PhotoFile.objects.get(pk=pf_id)
                if pf.storage_state != 'V':
                    continue
                key, old_derivative_keys = self._row_copy_verified(pf, head_only=True)   # fresh again, right before the move
                for dkey in old_derivative_keys:
                    _quarantine_object(self._src['derived'], self.library, dkey, now)
                if key is not None:
                    _quarantine_object(self._src['originals'], self.library, key, now)
                    self.report.sources_deleted += 1
                self._ok()
            except Exception as e:
                self._fail(pf_id, e)
        return not self.report.failures

    def _row_copy_verified(self, pf, head_only=False):
        """Raise FileFailure unless the destination has the row's original and
        every derivative the old location has, intact. Returns the old
        original's key (None when it is already gone) and the keys of the old
        derivatives that exist."""
        key = self._original_key(pf, self._src_encrypted)
        source = self._src['originals'].head(key)
        if not self._dest_original_ok(pf, key, source, head_only=head_only):
            raise FileFailure('the copy is not verified at the destination; the old object is kept')
        old_derivatives = []
        for dkey in self._derivative_keys(pf, self._src_encrypted):
            info = self._src['derived'].head(dkey)
            if info is None:
                continue
            if not self._dest_object_ok(dkey, info):
                raise FileFailure(f'derivative {dkey} is not at the destination; the old object is kept')
            old_derivatives.append(dkey)
        return (key if source is not None else None), old_derivatives

    # --- to local disk -----------------------------------------------------------------

    def _check_directory_length(self, path):
        limit = LibraryPath._meta.get_field('path').max_length
        if len(path) > limit:
            raise MigrationError(f'The directory is {len(path)} characters long; a library path can be at most '
                                 f'{limit}. Choose a shorter directory')

    def _check_target_dir(self):
        """The directory must not be, contain or sit inside a directory that
        belongs to something else: the caches and scratch space (their files are
        pruned), or another library's folder (a rescan there would import the
        files twice)."""
        target = os.path.realpath(self.target_dir)

        def overlaps(other):
            other = os.path.realpath(other)
            return target == other or target.startswith(other + os.sep) or other.startswith(target + os.sep)

        guarded = [('THUMBNAIL_ROOT', settings.THUMBNAIL_ROOT), ('SCRATCH_DIR', settings.SCRATCH_DIR),
                   ('PHOTO_RAW_PROCESSED_DIR', settings.PHOTO_RAW_PROCESSED_DIR), ('CACHE_DIR', settings.CACHE_DIR)]
        for name, other in guarded:
            if other and overlaps(other):
                raise MigrationError(f'{self.target_dir} overlaps {name} ({other}), which Photonix prunes and '
                                     f'rewrites; choose another directory')
        for path in (LibraryPath.objects.filter(backend_type='Lo').exclude(library=self.library)
                     .exclude(path='').values_list('path', flat=True)):
            if overlaps(path):
                raise MigrationError(f'{self.target_dir} overlaps {path}, a folder of another library; '
                                     f'choose another directory')

    def _to_local(self):
        library = self.library
        self._check_directory_length(self.target_dir)
        store = library.paths.filter(type='St', backend_type='S3').select_related('storage_location').first()
        if store is None:
            self._clean_up_after_restore()
            return
        if self._migrating_from(strict=False) is not None:
            raise MigrationError('An earlier move of this library is not finished (its old copies are still '
                                 'recorded). Finish it first (run it again with --delete-source), or run with '
                                 '--abandon-old-location --yes to forget the old copies')
        self._check_target_dir()
        os.makedirs(self.target_dir, exist_ok=True)
        self.root = os.path.realpath(self.target_dir)
        self._check_directory_length(self.root)
        self._clean_staging()
        self._back_out_rows()
        ids = list(self._rows().filter(storage_state='V').order_by('id').values_list('id', flat=True))
        self.say(f'Writing {len(ids)} verified file(s) under {self.root}...')
        for count, pf_id in enumerate(ids, 1):
            self._progress(count, len(ids))
            try:
                self._restore_one(pf_id)
            except Exception as e:
                self._fail(pf_id, e)
            else:
                self._ok()
        if self.delete_source:
            self._delete_restored_objects(*library_locations(self.library))
        for pf in self._rows().filter(storage_state__in=('S', 'U')).order_by('id')[:50]:
            self.report.pending.append(f'{pf.id} ({pf.path}) is not stored yet (state {pf.storage_state})')
        if self._rows().filter(storage_state__in=('S', 'U')).exists():
            self.report.failures.append('some files are not stored yet (state S or U); run again once the '
                                        'storage processor has finished them')
        if not self.report.failures:
            self._finish_local_paths()

    def _clean_staging(self):
        """Remove what an earlier, killed run left in the target: this
        library's staging directories and the partial copies `_link_exclusive`
        names. Only names this command makes."""
        for entry in os.scandir(self.root):
            if entry.name.startswith(f'{DEST_STAGING_PREFIX}{self.library.id}-') and entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path, ignore_errors=True)
        # Under the placement lock: another run's copy in progress is not a leftover
        with Lock(redis_connection, 'storage_migrate_local_paths', expire=300, auto_renewal=True):
            for directory, _, names in os.walk(self.root):
                for name in names:
                    if PARTIAL_RE.match(name):
                        with contextlib.suppress(FileNotFoundError):
                            os.unlink(os.path.join(directory, name))

    def _restore_one(self, pf_id):
        pf = PhotoFile.objects.select_related('photo__library').get(pk=pf_id)
        if pf.storage_state != 'V':
            return
        if not pf.sha256:
            raise FileFailure('no sha256 recorded, cannot verify the copy')
        library = pf.photo.library
        originals, _ = library_locations(library)
        backend = get_backend(originals)
        key = object_key(library.id, 'originals', pf.id, encrypted=originals.encrypted)
        dest, _ = safe_destination(self.root, pf.path, pf.id)
        staging = tempfile.mkdtemp(dir=self.root, prefix=f'{DEST_STAGING_PREFIX}{self.library.id}-')
        try:
            staged = os.path.join(staging, 'file')
            _fetch_decrypt(backend, library, originals, key, staged, expected_sha256=pf.sha256)
            if os.path.getsize(staged) != pf.bytes:
                raise FileFailure(f'decrypts to {os.path.getsize(staged)} bytes, expected {pf.bytes}')
            # One writer at a time from choosing the name to the row flip, so two
            # restores (this library's, or another library's into the same
            # directory) can never end up on one file
            with Lock(redis_connection, 'storage_migrate_local_paths', expire=300, auto_renewal=True):
                placed, adopted = self._place(pf, staged, dest)
                if not adopted and pf.file_modified_at:
                    ns = _epoch_ns(pf.file_modified_at)
                    os.utime(placed, ns=(ns, ns))
                # Durable before the row says "local": the file, then the
                # directories that name it, then a hash of what the disk has
                digest = _durable_sha256(placed)
                _fsync_parents(placed, self.root)
                if os.path.getsize(placed) != pf.bytes or digest != pf.sha256:
                    if not adopted:
                        with contextlib.suppress(FileNotFoundError):
                            os.unlink(placed)
                    raise FileFailure(f'{placed} does not match the stored sha256 after writing; the row is unchanged')
                self._flip_to_local(pf, placed)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        self.report.moved += 1
        self.report.bytes += pf.bytes

    def _place(self, pf, staged, dest):
        """Put the staged file at `dest` or the first free suffixed name,
        never replacing anything. Returns (path, adopted): adopted means an
        identical, unclaimed file inside the target was already there (an
        earlier run's write). A file that is any row's path or spool (same
        name, same real path or same inode) is never adopted."""
        root = self.root

        def inside(path):
            real = os.path.realpath(path)
            return real == root or real.startswith(root + os.sep)

        fd = os.open(staged, os.O_RDONLY)
        try:
            os.fsync(fd)  # the staged data is on disk before any name points at it
        finally:
            os.close(fd)
        for candidate in _candidates(dest):
            if PhotoFile.objects.filter(path=candidate).exclude(pk=pf.pk).exists():
                continue
            if os.path.lexists(candidate):
                if (inside(candidate) and not os.path.islink(candidate) and os.path.isfile(candidate)
                        and os.path.getsize(candidate) == pf.bytes
                        and not _claimed_by_a_row(candidate)
                        and _durable_sha256(candidate) == pf.sha256):
                    self._note_collision(pf, dest, candidate)
                    return candidate, True
                continue
            os.makedirs(os.path.dirname(candidate), exist_ok=True)
            parent = os.path.realpath(os.path.dirname(candidate))
            if parent != root and not parent.startswith(root + os.sep):
                raise FileFailure('the destination resolves outside the target directory')
            try:
                _link_exclusive(staged, candidate)
            except FileExistsError:
                continue
            if candidate != dest:
                self._note_collision(pf, dest, candidate)
            return candidate, False
        raise FileFailure('no free file name found')

    def _note_collision(self, pf, wanted, got):
        if wanted != got:
            self.report.collisions.append(f'{pf.id}: {wanted} was taken, wrote {got}')

    def _flip_to_local(self, pf, path):
        if not os.path.isfile(path):
            raise FileFailure(f'{path} does not exist; the row is unchanged')
        Row = PhotoFile
        processed = Path(settings.PHOTO_RAW_PROCESSED_DIR) / f'{pf.id}.jpg'
        raw = _is_raw(pf)
        scratch_raw = Path(pf.scratch_raw_path)
        cached = original_cache_path(pf)
        if raw and not processed.is_file() and scratch_raw.is_file() and scratch_raw.stat().st_size > 0:
            processed.parent.mkdir(parents=True, exist_ok=True)
            partial = processed.with_name(f'.{processed.name}.{uuid.uuid4().hex}.partial')
            try:
                shutil.copyfile(scratch_raw, partial)
                os.replace(partial, processed)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(partial)
        with transaction.atomic():
            fields = dict(path=path, storage_state='L', spool_path='', stored_bytes=None,
                          stored_multipart=False, delete_source=False, migration_owned=False,
                          migration_source_path='', updated_at=_now())
            if raw and not processed.is_file():
                fields['raw_processed'] = False
            flipped = Row.objects.filter(pk=pf.pk, storage_state='V').update(**fields)
            if not flipped:
                raise FileFailure('the row changed while it was being restored; the file was left in place')
            if raw and not processed.is_file():
                # A local raw file is read through its converted JPEG
                Task(type='ensure_raw_processed', subject_id=pf.photo_id, library=self.library).save()
        # What the fetch cache and scratch held for it is no longer pruned (local rows are not)
        for leftover in (cached, scratch_raw):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(leftover)

    def _clean_up_after_restore(self):
        """The library is local already (no object storage attached). If an
        earlier `--to local` left the old objects (recorded in the
        migrate_from_* tasks), `--delete-source` quarantines each one whose
        local file re-verifies right now, then forgets the record."""
        record = self._migrating_from()   # a missing location raises, naming the fix
        if record is None:
            self.report.notes.append('The library has no object storage attached: nothing to move to local disk')
            return
        originals, derivatives = record
        if not self.delete_source:
            self.report.notes.append(
                f'The library is already on local disk. The old objects at {originals.name} are kept; run '
                f'again with --delete-source to move them to its quarantine (each only after its local file '
                f'is verified), or with --abandon-old-location --yes to forget them')
            return
        try:
            for location in {originals.id: originals, derivatives.id: derivatives}.values():
                get_backend(location).head(f'{self.library.id}/migrate-probe')
        except Exception as e:
            raise MigrationError(
                f'The old storage location {originals.name} (recorded by an earlier move) cannot be used '
                f'({type(e).__name__}: {str(e)[:200]}). Restore its access (keys, bucket), or run again with '
                f'--abandon-old-location --yes to forget the old copies')
        self.root = os.path.realpath(self.target_dir) if self.target_dir and os.path.isdir(self.target_dir) else None
        self._delete_restored_objects(originals, derivatives)
        if self.report.failures:
            self.report.notes.append('Some old objects were kept (the failures above); run the command again')
            return
        self._clear_migrating_from()
        self.report.notes.append('Old objects of the restored files are in the old bucket\'s quarantine '
                                 '(<library id>/quarantine/<date>/), recoverable until purged')

    def _delete_restored_objects(self, originals, derivatives):
        """Move the bucket objects of rows that are local now to the library's
        quarantine, when the local file is, right now, exactly the stored
        bytes (fsynced and read back fresh). Runs over every local row that has
        a recorded sha256 and an object in the bucket, so a run killed after
        the flip is finished by the next one. Recoverable until the quarantine
        is purged."""
        original_backend = get_backend(originals)
        derivative_backend = get_backend(derivatives)
        now = _now()
        rows = self._rows().filter(storage_state='L').exclude(sha256='').order_by('id')
        for pf in rows.iterator(chunk_size=500):
            try:
                key = object_key(self.library.id, 'originals', pf.id, encrypted=originals.encrypted)
                if original_backend.head(key) is None:
                    continue
                pf.refresh_from_db()
                if pf.storage_state != 'L' or not os.path.isfile(pf.path):
                    raise FileFailure('the local file is missing; the object is kept')
                if os.path.getsize(pf.path) != pf.bytes or _durable_sha256(pf.path) != pf.sha256:
                    raise FileFailure('the local file is not the stored bytes; the object is kept')
                _fsync_parents(pf.path, getattr(self, 'root', None))
                for size in settings.THUMBNAIL_SIZES:
                    _quarantine_object(derivative_backend, self.library,
                                       object_key(self.library.id, 'derived', pf.id, size,
                                                  encrypted=derivatives.encrypted), now)
                _quarantine_object(original_backend, self.library, key, now)
                self.report.sources_deleted += 1
                self._ok()
            except Exception as e:
                self._fail(pf.id, e)

    def _finish_local_paths(self):
        """No remote file is left: the library becomes an ordinary local one."""
        with remote_import_lock(self.library.id):
            if self._rows().exclude(storage_state='L').exists():
                self.report.notes.append('The library still has remote files; its store path stays object storage')
                return
            old_originals, old_derivatives = library_locations(self.library)
            with transaction.atomic():
                if not self.delete_source:
                    # Remember where the objects stay, so a later --delete-source run can quarantine them
                    self._clear_migrating_from()
                    Task(type=FROM_ORIGINALS, subject_id=old_originals.id, library=self.library, status='C').save()
                    Task(type=FROM_DERIVATIVES, subject_id=old_derivatives.id, library=self.library,
                         status='C').save()
                store = self.library.paths.filter(type='St', backend_type='S3').first()
                if store is not None:
                    LibraryPath.objects.filter(pk=store.pk).update(
                        backend_type='Lo', path=self.root, storage_location=None,
                        watch_for_changes=False, delete_after_import=False, updated_at=_now())
                LibraryPath.objects.filter(library=self.library, type='Th', backend_type='S3').delete()
            self.say(f'Library store path is now {self.root}')
        self.report.notes.append(
            f'The old objects and manifests remain in the bucket. To move the objects to its quarantine once '
            f'you are happy with the local copies, run: migrate_library_storage {self.library.id} '
            f'--to local:{self.root} --delete-source' if not self.delete_source else
            'Objects of the moved files are in the bucket\'s quarantine (<library id>/quarantine/<date>/), '
            'recoverable until purged; manifests remain')
