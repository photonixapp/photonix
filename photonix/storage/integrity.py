"""Integrity tools for remote libraries: fsck, the manifest and export.

None of these change or delete a database row. Orphan objects are never deleted
outright: `fsck(delete_orphans=True, confirm=True)` quarantines them (copies each to
`<library id>/quarantine/<YYYYMMDD>/<key>`, verifies the copy's size, then deletes the
original). Only `purge_quarantine` deletes from `quarantine/`, and only date folders
at least 30 days old.

Orphan quarantine rule (a restored database must never cost the objects). An
object is quarantined only if ALL of these hold:
  1. no PhotoFile row (any state, any library) refers to it now;
  2. no retained manifest lists it;
  3. every manifest in the bucket could be read (one that can't, for any
     reason, refuses the whole deletion);
  4. it is older than the 24 h grace period;
  5. its last_modified, plus 1 h, is before the write time of some retained
     manifest that is not "shrunken". A manifest is shrunken if it lists fewer
     photofile ids than an earlier retained one.
Why 5: a manifest written after the object existed, that does not list it,
says no U/V row referred to it then. A database restored from a backup (rows
lost) makes the next nightly manifest smaller than the one before the loss, so
that manifest is shrunken and proves nothing; the older ones, which do list
the objects, are kept by the rotation rule in write_manifest for as long as
their objects exist. Residual risk, stated plainly: if rows are lost without
the next manifest being smaller than an earlier retained one (a restore point
that is no older than the newest pre-loss manifest, with objects uploaded
since), the later manifest looks normal and such objects can be quarantined.
Quarantine keeps them recoverable until purged.
"""

import errno
import json
import os
import re
import shutil
import socket
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone

from django.conf import settings
from django.utils import timezone

from photonix.photos.models import PhotoFile
from photonix.photos.utils.redis import redis_connection
from photonix.photos.utils.thumbnails import THUMBNAILER_VERSION
from photonix.storage import crypto
from photonix.storage.backends import BucketUnreachable, ObjectNotFound, get_backend
from photonix.storage.library import (STAGING_PREFIX_FSCK, STAGING_PREFIX_MANIFEST, StorageError,
                                      StorageUnavailable, _staging_dir, _verify_stored, library_locations,
                                      object_key, prune_fetch_leftovers, sha256_file)
from photonix.web.utils import logger


ORPHAN_GRACE = timedelta(hours=24)
STUCK_AFTER = timedelta(hours=1)
MANIFEST_KEEP = 7
MANIFEST_KEEP_MONTHS = 12
MANIFEST_MARGIN = timedelta(hours=1)
DEEP_MAX_CONSECUTIVE_ERRORS = 10
SHOW_FIRST = 20
ID_CHUNK = 500

# manifest-YYYYMMDDTHHMMSSZ.jsonl[.age]; the older date-only form manifest-YYYYMMDD.jsonl[.age]
# is still read. Both sort correctly as plain strings (a date-only name sorts before a
# same-day timestamped one, because '.' < 'T').
MANIFEST_RE = re.compile(
    r'^(?P<lib>[^/]+)/manifest/manifest-(?P<day>\d{8})(?:T(?P<time>\d{6})Z)?\.jsonl(\.age)?$')
ORIGINAL_RE = re.compile(r'^(?P<lib>[^/]+)/originals/(?P<id>[^/.]+?)(\.age)?$')
DERIVED_RE = re.compile(r'^(?P<lib>[^/]+)/derived/(?P<id>[^/]+)/[^/]+\.jpg(\.age)?$')
QUARANTINE_RE = re.compile(r'^(?P<lib>[^/]+)/quarantine/(?P<day>\d{8})/(?P<rest>.+)$')
QUARANTINE_MIN_DAYS = 30


def _canonical_uuid(value):
    """Lowercase canonical form of a UUID string, or None."""
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def _key_id(key, library):
    """Canonical row id from an original or derived key of this library, or None."""
    match = ORIGINAL_RE.match(key) or DERIVED_RE.match(key)
    if match and match.group('lib') == str(library.id):
        return _canonical_uuid(match.group('id'))
    return None


def derivative_sizes():
    return [tuple(size) for size in settings.THUMBNAIL_SIZES]


# --- fsck -------------------------------------------------------------------

class FsckAborted(StorageError):
    """The check stopped early because the bucket stopped answering."""


class OrphanDeleteRefused(StorageError):
    """Orphan deletion needs every manifest in the bucket to be readable."""


class QuarantineError(StorageError):
    """A quarantine or purge request that must not run."""


def quarantine_key(library_id, day, key):
    """Where an orphan `key` (relative to the backend, under `<library id>/`) is moved to."""
    prefix = f'{library_id}/'
    assert key.startswith(prefix)
    return f'{library_id}/quarantine/{day:%Y%m%d}/{key[len(prefix):]}'


class FsckReport:
    CLASSES = ('missing', 'missing_derivative', 'size_mismatch', 'stuck', 'orphan', 'in_manifest',
               'unrecognised', 'corrupt', 'unreadable')

    def __init__(self):
        self.found = {name: [] for name in self.CLASSES}
        self.quarantined = []
        self.quarantine_failed = []
        self.quarantine = {}   # YYYYMMDD -> [object count, bytes]; informational, not a problem
        self.would_delete = []
        self.skipped_young = []
        self.skipped_uncovered = []
        self.changed_during = []
        self.notes = []
        self.checked_rows = 0
        self.deep_checked = 0
        self.local_rows = 0
        self.last_row_id = None

    def add(self, kind, text):
        self.found[kind].append(text)

    def problem_count(self):
        deleted = set(self.quarantined)
        total = len(self.quarantine_failed)
        for kind, items in self.found.items():
            if kind == 'orphan':
                total += len([i for i in items if i.split(' ')[0] not in deleted])
            else:
                total += len(items)
        return total


def _list_library(backend, library):
    """key -> (size, last_modified). Only these are kept: a big bucket must not cost one object per key."""
    return {info.key: (info.size, info.last_modified) for info in backend.list(f'{library.id}/')}


def _rows(library, resume_after=None):
    rows = PhotoFile.objects.filter(photo__library=library)
    if resume_after:
        rows = rows.filter(id__gt=resume_after)
    return (rows.order_by('id')
            .values_list('id', 'storage_state', 'stored_bytes', 'sha256', 'bytes', 'updated_at',
                         'derivatives_stored_version', 'path')
            .iterator(chunk_size=2000))


def _referenced_ids(ids):
    """Ids (canonical strings) of PhotoFile rows that exist, in any state, in any library."""
    found = set()
    ids = list(ids)
    for start in range(0, len(ids), ID_CHUNK):
        chunk = ids[start:start + ID_CHUNK]
        found.update(str(i) for i in PhotoFile.objects.filter(id__in=chunk).values_list('id', flat=True))
    return found


def _deep_check(backend, library, location, key, expected_sha256, expected_bytes, workdir):
    """Return None when the object decrypts to the recorded bytes, else (kind, text).
    Kind 'outage' means the bucket itself stopped answering."""
    downloaded = os.path.join(workdir, 'object')
    plain = os.path.join(workdir, 'plain')
    try:
        try:
            backend.get_to_file(key, downloaded)
        except ObjectNotFound:
            return 'missing', 'object is gone'
        except (BucketUnreachable, StorageUnavailable) as e:
            return 'outage', f'{type(e).__name__}: {e}'
        except Exception as e:
            return 'unreadable', f'{type(e).__name__}: {e}'
        if location.encrypted:
            try:
                crypto.decrypt_file(downloaded, plain, library)
            except crypto.AgeError as e:
                return 'corrupt', f'does not decrypt ({str(e)[:120]})'
        else:
            plain = downloaded
        if not expected_sha256:
            return 'corrupt', 'no sha256 recorded, cannot verify'
        if expected_bytes is not None and os.path.getsize(plain) != expected_bytes:
            return 'corrupt', f'decrypts to {os.path.getsize(plain)} bytes, expected {expected_bytes}'
        if sha256_file(plain) != expected_sha256:
            return 'corrupt', 'decrypted content does not match the recorded sha256'
        return None
    finally:
        for name in (downloaded, plain):
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass


def fsck(library, deep=False, delete_orphans=False, confirm=False, stuck_after=STUCK_AFTER,
         orphan_grace=ORPHAN_GRACE, progress=None, now=None, resume_after=None, include_manifest_listed=False):
    """Compare the bucket with the database. Read-only except for orphan deletion."""
    now = now or timezone.now()
    originals_location, derivatives_location = library_locations(library)
    locations = {originals_location.id: originals_location, derivatives_location.id: derivatives_location}
    backends = {lid: get_backend(loc) for lid, loc in locations.items()}
    # Rows that change from here on are not judged against the listing
    listing_started = timezone.now()
    # A listing that fails raises: it must never be mistaken for "everything is missing"
    listings = {lid: _list_library(backends[lid], library) for lid in locations}
    orig_list = listings[originals_location.id]
    deriv_list = listings[derivatives_location.id]
    report = FsckReport()
    sizes = derivative_sizes()

    manifests = None
    if delete_orphans:
        manifests = _load_manifests(report, library, backends[originals_location.id], orig_list)
        if not manifests or any(m['ids'] is None for m in manifests):
            raise OrphanDeleteRefused(
                'Refusing to delete orphans: every manifest in the bucket must be readable, and at least one '
                'must exist. A manifest is how objects of a restored database are told from real orphans. '
                'Run storage_manifest first, or retry if the bucket had a transient failure.\n'
                + '\n'.join(report.notes))

    workdir = None
    if deep:
        try:
            prune_fetch_leftovers()
        except Exception:
            pass
        workdir = _staging_dir(STAGING_PREFIX_FSCK)

    consecutive_errors = 0
    try:
        for row_id, state, stored_bytes, sha256, plain_bytes, updated_at, deriv_version, path in _rows(
                library, resume_after):
            if state == 'L':
                report.local_rows += 1
                continue
            label = f'{row_id} ({path})'
            if updated_at >= listing_started:
                report.changed_during.append(label)
                continue
            report.checked_rows += 1
            key = object_key(library.id, 'originals', row_id, encrypted=originals_location.encrypted)
            size = (orig_list.get(key) or (None,))[0]
            if state in ('S', 'U') and now - updated_at > stuck_after:
                report.add('stuck', f'{label} in state {state} since {updated_at:%Y-%m-%d %H:%M}')
            if state == 'S':
                report.last_row_id = row_id
                continue
            if size is None:
                report.add('missing', f'{label} original {key}')
            else:
                if stored_bytes is not None and size != stored_bytes:
                    report.add('size_mismatch', f'{label} original {key} is {size} bytes, expected {stored_bytes}')
                elif deep and state == 'V':
                    result = _deep_check(backends[originals_location.id], library, originals_location,
                                         key, sha256, plain_bytes, workdir)
                    report.deep_checked += 1
                    if progress and report.deep_checked % 200 == 0:
                        progress(f'  deep-checked {report.deep_checked} originals...')
                    if result:
                        kind, text = result
                        if kind == 'outage':
                            consecutive_errors = DEEP_MAX_CONSECUTIVE_ERRORS
                        elif kind == 'unreadable':
                            consecutive_errors += 1
                        else:
                            consecutive_errors = 0
                        if consecutive_errors >= DEEP_MAX_CONSECUTIVE_ERRORS:
                            raise FsckAborted(
                                f'Aborting the deep check: the bucket is not answering ({text}). '
                                f'{report.checked_rows} rows checked, {report.deep_checked} originals '
                                f'deep-checked, {sum(len(v) for v in report.found.values())} finding(s) so far. '
                                f'Continue later with --resume-after {report.last_row_id or resume_after or "<none>"}')
                        if kind != 'outage':
                            report.add(kind, f'{label} original {key}: {text}')
                    else:
                        consecutive_errors = 0
            if state == 'V' and deriv_version == THUMBNAILER_VERSION:
                for dsize in sizes:
                    dkey = object_key(library.id, 'derived', row_id, dsize, encrypted=derivatives_location.encrypted)
                    if dkey not in deriv_list:
                        report.add('missing_derivative', f'{label} derivative {dkey}')
            report.last_row_id = row_id
    finally:
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)

    _find_orphans(report, library, originals_location, locations, listings, backends, delete_orphans, confirm,
                  orphan_grace, now, manifests, include_manifest_listed and delete_orphans)
    return report


def _find_orphans(report, library, originals_location, locations, listings, backends, delete_orphans,
                  confirm, orphan_grace, now, manifests, include_manifest_listed=False):
    unreferenced = []  # (location id, key, canonical id)
    unrecognised = []
    pending = []

    def flush():
        referenced = _referenced_ids({c[2] for c in pending})
        unreferenced.extend(c for c in pending if c[2] not in referenced)
        pending.clear()

    for lid, listing in listings.items():
        for key, (qsize, _) in listing.items():
            if MANIFEST_RE.match(key):
                continue
            quarantined = QUARANTINE_RE.match(key)
            if quarantined and quarantined.group('lib') == str(library.id):
                stats = report.quarantine.setdefault(quarantined.group('day'), [0, 0])
                stats[0] += 1
                stats[1] += qsize or 0
                continue
            row_id = _key_id(key, library)
            if row_id is None:
                unrecognised.append(key)
                continue
            pending.append((lid, key, row_id))
            if len(pending) >= ID_CHUNK:
                flush()
    flush()
    for key in sorted(unrecognised):
        report.add('unrecognised', f'{key} (not a Photonix object name; never deleted)')
    if not unreferenced:
        return
    if manifests is None:
        manifests = _load_manifests(report, library, backends[originals_location.id],
                                    listings[originals_location.id])
    listed = set()
    for m in manifests:
        listed |= m['ids'] or set()
    cutoff = _coverage_cutoff(manifests)
    for lid, key, row_id in sorted(unreferenced, key=lambda c: c[1]):
        if row_id in listed:
            if not include_manifest_listed:
                report.add('in_manifest', f'{key} (in a manifest but not in the database; the database may have '
                                          f'been restored; not deleted)')
                continue
            entry = listings[lid].get(key)
            if entry is None:
                continue
            size, modified = entry
            young = modified is None or now - modified < orphan_grace
            note = ', younger than the grace period' if young else ', listed by a manifest; --include-manifest-listed'
            report.add('in_manifest', f'{key} (in a manifest but not in the database; {size} bytes{note})')
            if young:
                report.skipped_young.append(key)
            else:
                report.would_delete.append((lid, key))
            continue
        entry = listings[lid].get(key)
        if entry is None:
            continue
        size, modified = entry
        young = modified is None or now - modified < orphan_grace
        covered = modified is not None and cutoff is not None and modified + MANIFEST_MARGIN < cutoff
        note = ''
        if young:
            note = ', younger than the grace period'
        elif not covered:
            note = ', not covered by a usable (non-shrunken) manifest; not quarantined'
        report.add('orphan', f'{key} ({size} bytes{note})')
        if young:
            report.skipped_young.append(key)
        elif not covered:
            report.skipped_uncovered.append(key)
        else:
            report.would_delete.append((lid, key))
    if not (delete_orphans and confirm):
        return
    for lid, key in list(report.would_delete):
        row_id = _key_id(key, library)
        # Re-check right before deleting: a row may have appeared since the scan
        if PhotoFile.objects.filter(id=row_id).exists():
            continue
        try:
            _quarantine_object(backends[lid], library, key, now)
        except Exception as e:
            report.quarantine_failed.append(f'{key}: {type(e).__name__}: {str(e)[:200]}; the quarantine copy exists; the original may be partly deleted; re-run to finish')
            continue
        report.quarantined.append(key)


def _quarantine_object(backend, library, key, now):
    """Copy `key` to its quarantine key, check the copy's size, then delete the original (all versions)."""
    source = backend.head(key)
    if source is None:
        return   # already gone
    day = now.astimezone(dt_timezone.utc) if now.tzinfo else now
    target = quarantine_key(library.id, day, key)
    existing = backend.head(target)
    if existing is None or existing.size != source.size:
        if existing is not None:
            raise StorageError(f'{target} already exists with a different size; refusing to overwrite it')
        backend.copy(key, target)
    copied = backend.head(target)
    if copied is None or copied.size != source.size:
        raise StorageError(f'the quarantine copy {target} is '
                           f'{"missing" if copied is None else str(copied.size) + " bytes"}, expected {source.size}')
    backend.delete(key)


def purge_quarantine(library, older_than_days, confirm=False, now=None, location=None):
    """Permanently delete quarantine objects whose date folder is more than `older_than_days`
    old (at least QUARANTINE_MIN_DAYS). Dry run unless `confirm`. Returns (would_purge, purged,
    failed): lists of keys, and "key: error" strings. Nothing else ever deletes from quarantine/.

    With `location`, only that StorageLocation's `<library id>/quarantine/` is listed, directly
    (the library's own locations are not consulted): that is how the quarantine a
    migrate_library_storage left in a location the library no longer uses is purged."""
    if older_than_days < QUARANTINE_MIN_DAYS:
        raise QuarantineError(f'--purge-quarantine-older-than must be at least {QUARANTINE_MIN_DAYS} days')
    now = now or timezone.now()
    today = (now.astimezone(dt_timezone.utc) if now.tzinfo else now).date()
    if location is not None:
        locations = {location.id: location}
    else:
        originals_location, derivatives_location = library_locations(library)
        locations = {originals_location.id: originals_location, derivatives_location.id: derivatives_location}
    would, purged, failed = [], [], []
    for location in locations.values():
        backend = get_backend(location)
        for info in backend.list(f'{library.id}/quarantine/'):
            match = QUARANTINE_RE.match(info.key)
            if not match or match.group('lib') != str(library.id):
                continue
            try:
                folder = datetime.strptime(match.group('day'), '%Y%m%d').date()
            except ValueError:
                continue
            if (today - folder).days <= older_than_days:
                continue
            would.append(info.key)
            if confirm:
                try:
                    backend.delete(info.key)
                    purged.append(info.key)
                except Exception as e:
                    failed.append(f'{info.key}: {type(e).__name__}: {str(e)[:200]}')
    return would, purged, failed


# --- manifest ---------------------------------------------------------------

def manifest_key(library_id, when, encrypted=True):
    when = when.astimezone(dt_timezone.utc) if when.tzinfo else when
    return f'{library_id}/manifest/manifest-{when:%Y%m%dT%H%M%SZ}.jsonl' + ('.age' if encrypted else '')


def _manifest_order(key):
    match = MANIFEST_RE.match(key)
    return match.group('day'), match.group('time') or '', key


def manifest_lines(library):
    originals_location, derivatives_location = library_locations(library)
    sizes = derivative_sizes()
    rows = (PhotoFile.objects.filter(photo__library=library, storage_state__in=('U', 'V'))
            .values_list('id', 'photo_id', 'path', 'sha256', 'bytes', 'mimetype', 'stored_bytes',
                         'storage_state', 'derivatives_stored_version', 'photo__taken_at')
            .order_by('path', 'id').iterator(chunk_size=2000))
    for (row_id, photo_id, path, sha256, plain_bytes, mimetype, stored_bytes, state, deriv_version,
         taken_at) in rows:
        taken = taken_at.isoformat() if taken_at else None
        yield {
            'key': object_key(library.id, 'originals', row_id, encrypted=originals_location.encrypted),
            'role': 'original', 'photo_id': str(photo_id), 'photofile_id': str(row_id), 'path': path,
            'sha256': sha256, 'bytes': plain_bytes, 'stored_bytes': stored_bytes, 'mimetype': mimetype,
            'taken_at': taken, 'state': state,
        }
        if state == 'V' and deriv_version == THUMBNAILER_VERSION:
            for size in sizes:
                yield {
                    'key': object_key(library.id, 'derived', row_id, size, encrypted=derivatives_location.encrypted),
                    'role': 'derived', 'photo_id': str(photo_id), 'photofile_id': str(row_id), 'path': path,
                    'sha256': None, 'bytes': None, 'stored_bytes': None, 'mimetype': 'image/jpeg',
                    'taken_at': taken, 'state': state,
                }


def _manifest_scan(backend, library, key, collect_ids=True):
    """Download and read one manifest. Returns (line count, set of photofile ids), or None if it can't be read."""
    workdir = _staging_dir(STAGING_PREFIX_MANIFEST)
    try:
        downloaded = os.path.join(workdir, 'object')
        plain = os.path.join(workdir, 'plain')
        try:
            backend.get_to_file(key, downloaded)
            if key.endswith('.age'):
                crypto.decrypt_file(downloaded, plain, library)
            else:
                plain = downloaded
            count = 0
            ids = set()
            with open(plain, encoding='utf-8') as f:
                for line in f:
                    if not line.strip():
                        continue
                    entry = json.loads(line)
                    count += 1
                    if collect_ids:
                        for candidate in (entry.get('photofile_id'), _key_id(entry.get('key') or '', library)):
                            canonical = _canonical_uuid(str(candidate)) if candidate else None
                            if canonical:
                                ids.add(canonical)
            return count, ids
        except Exception as e:
            logger.warning(f'Could not read manifest {key}: {type(e).__name__}: {str(e)[:120]}')
            return None
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _load_manifests(report, library, backend, listing):
    """Every manifest in the listing, oldest first: dicts with key, modified (write time from
    the listing), ids (set of photofile ids, or None when it could not be read) and, once
    shrunken has been decided, shrunken."""
    manifests = []
    seen_ids = 0
    for key in sorted((k for k in listing if MANIFEST_RE.match(k)), key=_manifest_order):
        scanned = _manifest_scan(backend, library, key)
        entry = {'key': key, 'modified': listing[key][1], 'ids': None, 'shrunken': False}
        if scanned is None:
            report.notes.append(f'Manifest {key} could not be read')
        else:
            entry['ids'] = scanned[1]
            entry['shrunken'] = len(scanned[1]) < seen_ids
            seen_ids = max(seen_ids, len(scanned[1]))
        manifests.append(entry)
    if not manifests:
        report.notes.append('The bucket holds no manifest for this library')
    return manifests


def _coverage_cutoff(manifests):
    """Write time of the newest readable manifest that is not shrunken, or None."""
    times = [m['modified'] for m in manifests if m['ids'] is not None and not m['shrunken'] and m['modified']]
    return max(times) if times else None


def _manifests_to_keep(keys_, today, keep=MANIFEST_KEEP):
    """The newest `keep`, plus the oldest of each calendar month of the last twelve."""
    parsed = sorted(((_manifest_order(k)[:2], k) for k in keys_))
    kept = {k for _, k in parsed[-keep:]}
    months = set()
    year, month = today.year, today.month
    for _ in range(MANIFEST_KEEP_MONTHS):
        months.add(f'{year:04d}{month:02d}')
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    oldest = {}
    for (day, _), k in parsed:
        oldest.setdefault(day[:6], k)
    kept |= {k for ym, k in oldest.items() if ym in months}
    return kept


def write_manifest(library, today=None, keep=MANIFEST_KEEP):
    """Write a new manifest (encrypted to the library recipient, named with the time so
    a second run the same day never overwrites an earlier one), verify it, then prune.

    Pruning: the newest `keep` and the oldest of each of the last twelve months are
    always kept. Any other old manifest is deleted only if every photofile id it lists
    is either listed in the new manifest or has no object left in the bucket: a database
    that lost rows must not rotate away its only record of them while their objects
    still exist. Returns (key, line count)."""
    today = today or timezone.now()
    location, _ = library_locations(library)
    backend = get_backend(location)
    when = today
    key = manifest_key(library.id, when, encrypted=location.encrypted)
    while backend.head(key) is not None:
        when += timedelta(seconds=1)
        key = manifest_key(library.id, when, encrypted=location.encrypted)
    try:
        prune_fetch_leftovers()
    except Exception:
        pass
    workdir = _staging_dir(STAGING_PREFIX_MANIFEST)
    new_ids = set()
    try:
        plain = os.path.join(workdir, 'manifest.jsonl')
        count = 0
        with open(plain, 'w', encoding='utf-8') as f:
            for line in manifest_lines(library):
                f.write(json.dumps(line, ensure_ascii=True) + '\n')
                new_ids.add(_canonical_uuid(line['photofile_id']))
                count += 1
        plain_sha = sha256_file(plain)
        if location.encrypted:
            upload = os.path.join(workdir, 'manifest.age')
            crypto.encrypt_file(plain, upload, library)
        else:
            upload = plain
        stored_size = os.path.getsize(upload)
        multipart = stored_size > getattr(backend, 'multipart_threshold', float('inf'))
        backend.put_file(upload, key)
        _verify_stored(backend, library, key, stored_size, plain_sha, location.encrypted, multipart,
                       staging_prefix=STAGING_PREFIX_MANIFEST)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    # Only after the new one is written and checked
    bucket_keys = [info.key for info in backend.list(f'{library.id}/')]
    existing = sorted((k for k in bucket_keys if MANIFEST_RE.match(k)), key=_manifest_order)
    kept = _manifests_to_keep(existing, today, keep)
    candidates = [k for k in existing if k not in kept and k != key]
    if not candidates:
        return key, count
    in_bucket = {i for i in (_key_id(k, library) for k in bucket_keys if not MANIFEST_RE.match(k)) if i}
    for old in candidates:
        scanned = _manifest_scan(backend, library, old)
        if scanned is None:
            logger.warning(f'Manifest {old} could not be read; keeping it')
            continue
        still_needed = (scanned[1] - new_ids) & in_bucket
        if still_needed:
            logger.warning(f'Keeping manifest {old}: it lists {len(still_needed)} object(s) that are in the '
                           f'bucket but not in the new manifest {key} (a database that lost rows?)')
            continue
        backend.delete(old)
    return key, count


def run_nightly_manifests(now=None):
    """Housekeeping entry point: at most one manifest per remote library per
    day (a Redis claim; a failed run keeps the claim for an hour so the
    five-minute housekeeping loop does not hammer a failing bucket)."""
    from photonix.photos.models import Library
    from photonix.storage.library import is_remote_library

    now = now or timezone.now()
    for library in Library.objects.filter(paths__type='St', paths__backend_type='S3').distinct():
        claim = f'photonix:storage-manifest:{library.id}:{now:%Y%m%d}'
        try:
            if not is_remote_library(library) or not library.age_recipient:
                continue
            if not redis_connection.set(claim, '1', nx=True, ex=3600):
                continue
            try:
                key, count = write_manifest(library, today=now)
            except Exception:
                logger.exception(f'Housekeeping: writing the manifest of library {library.id} failed')
                continue
            redis_connection.expire(claim, 3 * 86400)
            logger.info(f'Housekeeping: wrote manifest {key} ({count} entries)')
        except Exception:
            logger.exception(f'Housekeeping: manifest check for library {library.id} failed')


# --- export -----------------------------------------------------------------

LOCAL_EXPORT_DIR = '_local'
COLLISION_DIR = '_collisions'
EXPORT_LEFTOVER_RE = re.compile(r'^\..*\.[0-9a-f]{32}\.partial$')


def _safe_name(logical_path):
    parts = [p for p in (logical_path or '').split('/') if p not in ('', '.', '..')]
    return parts[-1].replace('\x00', '') if parts and parts[-1].replace('\x00', '') else 'file'


def safe_destination(root, logical_path, photo_file_id):
    """Absolute destination for a stored logical path, always inside `root`.

    A path that is absolute, has a '..' part, an empty result or resolves
    (through a symlink already under root) outside it is not trusted: the
    file goes to `_unsafe-paths/<photofile id>/<file name>` instead.
    """
    root_real = os.path.realpath(root)
    parts = [p for p in (logical_path or '').split('/') if p not in ('', '.')]
    unsafe = (not parts or logical_path.startswith('/') or '..' in parts or '\x00' in logical_path)
    if not unsafe:
        dest = os.path.join(root_real, *parts)
        # Resolve what exists of the parent chain (symlinks), then compare
        probe = os.path.realpath(os.path.dirname(dest))
        if probe == root_real or probe.startswith(root_real + os.sep):
            return dest, False
    return os.path.join(root_real, '_unsafe-paths', str(photo_file_id), _safe_name(logical_path)), True


class ExportReport:
    def __init__(self):
        self.written = 0
        self.skipped = 0
        self.redirected = 0
        self.collisions = 0
        self.local_copied = 0
        self.failures = []
        self.bytes = 0


LOCK_NAME = '.photonix-export.lock'
LOCK_STALE_AFTER = timedelta(hours=24)


class ExportLocked(StorageError):
    """Another export is writing into the same directory."""


LOCK_REFRESH_FILES = 100
LOCK_REFRESH_SECONDS = 300


def _acquire_export_lock(root):
    """Exclusive lock file in `root`, holding a random token, hostname and pid. The holder
    refreshes its mtime while it works, so a lock whose mtime is over 24 h old means nobody
    has touched it for a day and is taken over. Returns (path, token)."""
    path = os.path.join(root, LOCK_NAME)
    token = uuid.uuid4().hex
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            try:
                age = timezone.now().timestamp() - os.stat(path).st_mtime
                with open(path) as f:
                    holder = f.read().split()
            except OSError:
                age, holder = 0, []
            if age > LOCK_STALE_AFTER.total_seconds():
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
                continue
            who = f'host {holder[1]}, pid {holder[2]}' if len(holder) >= 3 else 'unknown holder'
            raise ExportLocked(f'another export holds {path} ({who}); if none is running, delete that file '
                               f'once it has not been touched for 24 hours')
        with os.fdopen(fd, 'w') as f:
            f.write(f'{token} {socket.gethostname()} {os.getpid()}\n')
        return path, token
    raise ExportLocked(f'could not take {path}')


def _refresh_export_lock(lock):
    """Touch our lock so its age measures inactivity (no-op if it is no longer ours)."""
    path, token = lock
    try:
        with open(path) as f:
            if f.read().split()[:1] != [token]:
                return
        os.utime(path, None)
    except (OSError, IndexError):
        pass


def _release_export_lock(lock):
    """Remove the lock only if it still holds our token."""
    path, token = lock
    try:
        with open(path) as f:
            if f.read().split()[:1] != [token]:
                return
        os.unlink(path)
    except OSError:
        pass


def _clean_export_leftovers(root):
    """Remove what a killed earlier export left under `root` (only our own names). Call only
    with the export lock held."""
    for entry in os.scandir(root):
        if entry.name.startswith('.photonix-export-') and entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path, ignore_errors=True)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
        for name in filenames:
            if EXPORT_LEFTOVER_RE.match(name):
                try:
                    os.unlink(os.path.join(dirpath, name))
                except OSError:
                    pass


def _place_exclusive(plain, dest):
    """Put a copy of `plain` at `dest`, failing (FileExistsError) rather than overwriting.

    Copies beside the destination and links it into place so a file never
    appears half written. On file systems without hard links (exFAT, FAT,
    some network shares) it re-checks that dest is absent and renames the
    staged copy into place (an export directory has a single writer, held by
    the export lock, so the gap between check and rename is not contested).
    A kill leaves only a `.partial` file, cleaned at the next start.
    """
    staged = os.path.join(os.path.dirname(dest), f'.{os.path.basename(dest)}.{uuid.uuid4().hex}.partial')
    try:
        shutil.copyfile(plain, staged)
        try:
            os.link(staged, dest)
            return
        except FileExistsError:
            raise
        except OSError as e:
            if e.errno == errno.EEXIST or os.path.lexists(dest):
                raise FileExistsError(dest)
        os.rename(staged, dest)
    finally:
        try:
            os.unlink(staged)
        except FileNotFoundError:
            pass


def export_library(library, to, progress=None):
    """Fetch, decrypt and verify every stored original into `to`.

    Writes only under `to`, never deletes or overwrites anything: a file
    that already has the right sha256 is skipped, and one that exists with
    other content is reported as a failure and left alone. Files still on
    local disk (state L) are copied from their local path under `_local/`,
    verified the same way. Two files that would land on the same name
    (ignoring case) put the second under `_collisions/<photofile id>/`.
    """
    originals_location, _ = library_locations(library)
    backend = get_backend(originals_location)
    os.makedirs(to, exist_ok=True)
    root = os.path.realpath(to)
    lock = _acquire_export_lock(root)
    try:
        return _export(library, root, originals_location, backend, progress, lock)
    finally:
        _release_export_lock(lock)


def _export(library, root, originals_location, backend, progress, lock=None):
    _clean_export_leftovers(root)
    report = ExportReport()
    workdir = tempfile.mkdtemp(dir=root, prefix='.photonix-export-')
    rows = (PhotoFile.objects.filter(photo__library=library)
            .order_by('path', 'id').iterator(chunk_size=500))
    claimed = set()
    try:
        seen = 0
        last_refresh = time.monotonic()
        for pf in rows:
            seen += 1
            if lock and (seen % LOCK_REFRESH_FILES == 0 or time.monotonic() - last_refresh >= LOCK_REFRESH_SECONDS):
                _refresh_export_lock(lock)
                last_refresh = time.monotonic()
            label = f'{pf.id} ({pf.path})'
            local = pf.storage_state == 'L'
            if not local and pf.storage_state != 'V':
                report.failures.append(f'{label}: not stored yet (state {pf.storage_state})')
                continue
            downloaded = os.path.join(workdir, 'object')
            plain = os.path.join(workdir, 'plain')
            key = object_key(library.id, 'originals', pf.id, encrypted=originals_location.encrypted)
            try:
                if local:
                    if not os.path.isfile(pf.path):
                        report.failures.append(f'{label}: local file is missing')
                        continue
                    source = pf.path
                    expected_sha = pf.sha256 or sha256_file(source)
                    logical = f'{LOCAL_EXPORT_DIR}/{pf.path.lstrip("/")}'
                else:
                    if not pf.sha256:
                        report.failures.append(f'{label}: no sha256 recorded, cannot verify')
                        continue
                    source = None
                    expected_sha = pf.sha256
                    logical = pf.path
                dest, redirected = safe_destination(root, logical, pf.id)
                if redirected:
                    report.redirected += 1
                normalised = os.path.normcase(dest).casefold()
                if normalised in claimed:
                    dest = os.path.join(root, COLLISION_DIR, str(pf.id), _safe_name(logical))
                    normalised = dest.casefold()
                    report.collisions += 1
                claimed.add(normalised)
                if os.path.isfile(dest) and os.path.getsize(dest) == pf.bytes and sha256_file(dest) == expected_sha:
                    report.skipped += 1
                    continue
                if os.path.lexists(dest):
                    report.failures.append(f'{label}: {dest} already exists with different content; left alone')
                    continue
                if local:
                    plain = source
                else:
                    backend.get_to_file(key, downloaded)
                    if originals_location.encrypted:
                        crypto.decrypt_file(downloaded, plain, library)
                    else:
                        plain = downloaded
                if os.path.getsize(plain) != pf.bytes or sha256_file(plain) != expected_sha:
                    raise StorageError('content does not match the recorded sha256')
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                # Re-check containment after creating directories
                real_parent = os.path.realpath(os.path.dirname(dest))
                if real_parent != root and not real_parent.startswith(root + os.sep):
                    raise StorageError('destination resolves outside the export directory')
                _place_exclusive(plain, dest)
                mtime = pf.file_modified_at.timestamp() if pf.file_modified_at else None
                if mtime:
                    os.utime(dest, (mtime, mtime))
                report.written += 1
                if local:
                    report.local_copied += 1
                report.bytes += pf.bytes
                if progress and report.written % 200 == 0:
                    progress(f'  exported {report.written} files...')
            except ObjectNotFound:
                report.failures.append(f'{label}: object {key} is missing')
            except FileExistsError:
                report.failures.append(f'{label}: {dest} appeared meanwhile; left alone')
            except Exception as e:
                report.failures.append(f'{label}: {type(e).__name__}: {str(e)[:200]}')
            finally:
                for name in (downloaded, plain):
                    if local and name == plain:
                        continue
                    try:
                        os.unlink(name)
                    except FileNotFoundError:
                        pass
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return report
