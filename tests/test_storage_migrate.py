import contextlib
import hashlib
import io
import os
import re
import shutil
import time
from datetime import timedelta
from pathlib import Path
from unittest import mock

import pytest
from botocore.exceptions import ClientError
from django.core.management import call_command
from django.core.management import call_command  # noqa: F811
from django.core.management.base import CommandError
from django.utils import timezone
from PIL import Image

from photonix.photos.models import (Library, LibraryPath, Photo, PhotoEmbedding, PhotoFile, PhotoTag, StorageLocation,
                                    Tag, Task)
from photonix.photos.utils.db import record_photo
from photonix.photos.utils.organise import import_photos_in_place, import_photos_to_remote_library
from photonix.photos.utils.redis import redis_connection
from photonix.photos.utils.thumbnails import (THUMBNAILER_VERSION, get_thumbnail, get_thumbnail_path,
                                              process_generate_thumbnails_tasks)
from photonix.storage import integrity
from photonix.storage.backends import S3Backend, get_backend
from photonix.storage.library import (StorageError, StorageUnavailable, library_locations, object_key,
                                       prune_fetch_leftovers, sweep_spool)
from photonix.storage.migrate import Migrator

from .factories import LibraryFactory
from .test_raw_processing import build_synthetic_dng
from .test_storage_ingest import (aws, attach, clear_crypto_caches, keys, make_jpeg, reset_backoff,  # noqa: F401
                                  run_pipeline, source)
from .test_storage_setup import BUCKET, make_location


PHOTOS_DIR = Path(__file__).parent / 'photos'
NAMES = ('tree.jpg', 'snow.jpg', 'photo_no_metadata_1.jpg')


class Killed(BaseException):
    """Stands in for the process being killed: not an Exception, so nothing catches it."""


@pytest.fixture(autouse=True)
def dirs(settings, tmp_path):
    settings.THUMBNAIL_ROOT = str(tmp_path / 'cache' / 'thumbnails')
    settings.CACHE_DIR = str(tmp_path / 'cache')
    settings.SCRATCH_DIR = str(tmp_path / 'scratch')
    settings.PHOTO_RAW_PROCESSED_DIR = str(tmp_path / 'raw-processed')
    for pattern in ('photonix:storage-manifest:*', 'storage_migrate_*', 'remote_import_*'):
        for key in redis_connection.scan_iter(pattern):
            redis_connection.delete(key)
    return tmp_path


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    try:
        call_command(*args, stdout=out, stderr=err)
        code = 0
    except CommandError as e:
        code = 1
        err.write(str(e))
    return code, out.getvalue(), err.getvalue()


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def make_local_library(tmp_path, names=NAMES):
    library = LibraryFactory()
    store = tmp_path / 'photos'
    store.mkdir()
    LibraryPath.objects.create(library=library, type='St', backend_type='Lo', path=str(store),
                               watch_for_changes=True)
    for name in names:
        shutil.copy2(PHOTOS_DIR / name, store / name)
        assert record_photo(str(store / name), library)
    for photo in Photo.objects.filter(library=library):
        tag = Tag.objects.create(library=library, name=f'tag-{photo.id}', type='G', source='H')
        PhotoTag.objects.create(photo=photo, tag=tag, source='H', confidence=1.0)
        PhotoEmbedding.objects.create(photo=photo, type='C', model_version=1, embedding=b'\x00' * 8)
    return library, store


def analysis_snapshot():
    return {model.__name__: list(model.objects.order_by('id').values())
            for model in (Photo, Tag, PhotoTag, PhotoEmbedding)}


def full_snapshot():
    snap = analysis_snapshot()
    for model in (Library, LibraryPath, StorageLocation, PhotoFile, Task):
        snap[model.__name__] = list(model.objects.order_by('id').values())
    return snap


def tree(directory):
    return sorted(str(p.relative_to(directory)) for p in Path(directory).rglob('*'))


def migrate(library, *args):
    return run('migrate_library_storage', str(library.id), *args)


def to_remote(library, location, *flags):
    return migrate(library, '--to', str(location.id), *flags)


def object_count(aws_client, library, prefix=''):
    """Live objects (not manifests, not the quarantine)."""
    return len([k for k in keys(aws_client) if k.startswith(f'{prefix}{library.id}/')
                and '/manifest/' not in k and '/quarantine/' not in k])


def quarantined(aws_client, library, prefix=''):
    return [k for k in keys(aws_client) if k.startswith(f'{prefix}{library.id}/quarantine/')]


def deep_fsck(library):
    library.refresh_from_db()  # the migration generated the library's keys
    return integrity.fsck(library, deep=True)


def kill_after(n, name):
    original = getattr(Migrator, name)
    calls = {'n': 0}

    def wrapper(self, *args, **kwargs):
        if calls['n'] >= n:
            raise Killed()
        calls['n'] += 1
        return original(self, *args, **kwargs)

    return mock.patch.object(Migrator, name, wrapper)


def assert_all_served(library, names=None):
    """Every photo of the library gives a thumbnail at both sizes, from an empty cache."""
    from django.conf import settings
    shutil.rmtree(settings.THUMBNAIL_ROOT, ignore_errors=True)
    for photo in Photo.objects.filter(library=library):
        for size, crop, quality in ((256, 'cover', 50), (1920, 'contain', 75)):
            path = get_thumbnail(photo=photo, width=size, height=size, crop=crop, quality=quality)
            with Image.open(path) as im:
                im.load()


@pytest.fixture
def location2(aws):  # noqa: F811
    return make_location(name='second bucket', prefix='second/')


@pytest.fixture
def remote_lib(aws, source):  # noqa: F811
    """A remote library with two JPEGs and a raw file imported, verified and swept."""
    library, location = attach()
    make_jpeg(source)
    make_jpeg(source, name='snow.jpg', source_name='snow.jpg')
    build_synthetic_dng(str(source / 'synthetic.dng'))
    import_photos_to_remote_library(str(source), library)
    run_pipeline()
    sweep_spool()
    assert set(PhotoFile.objects.values_list('storage_state', flat=True)) == {'V'}
    return library, location


# --- Dry run ---------------------------------------------------------------

@pytest.mark.django_db
def test_dry_run_changes_nothing_in_any_direction(aws, remote_lib, location2, tmp_path):
    library, location = remote_lib
    local_library, store = make_local_library(tmp_path)
    target = tmp_path / 'target'
    before_objects = keys(aws)

    for lib, args, expected in (
            (local_library, ('--to', str(location2.id)), 'Local to remote: 3 file(s)'),
            (library, ('--to', f'local:{target}'), 'Remote to local: 3 file(s)'),
            (library, ('--to', str(location2.id)), 'Remote to remote')):
        before = full_snapshot()
        tree_before = tree(tmp_path)
        code, out, err = migrate(lib, *args, '--dry-run', '--delete-source')
        assert code == 0, out + err
        assert expected in out and 'bytes' in out
        assert full_snapshot() == before
        assert tree(tmp_path) == tree_before
        assert keys(aws) == before_objects
        assert not target.exists()


@pytest.mark.django_db
def test_flags_cannot_be_abbreviated(aws, tmp_path, location2):
    library, _ = make_local_library(tmp_path)
    for flag in ('--delete', '--delete-s', '--dry'):
        code, out, err = migrate(library, '--to', str(location2.id), flag)
        assert code == 1
    assert not keys(aws)
    assert not PhotoFile.objects.exclude(storage_state='L').exists()


# --- Local to remote --------------------------------------------------------

@pytest.mark.django_db
def test_local_to_remote_keeps_everything_without_delete_source(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    location = make_location()
    analysis = analysis_snapshot()
    originals = {name: (store / name).read_bytes() for name in NAMES}

    code, out, err = to_remote(library, location)
    assert code == 0, out + err

    assert analysis_snapshot() == analysis
    rows = PhotoFile.objects.filter(photo__library=library)
    assert set(rows.values_list('storage_state', flat=True)) == {'V'}
    for pf in rows:
        assert pf.derivatives_stored_version == THUMBNAILER_VERSION
        assert not pf.path.startswith('/') and pf.path.count('/') == 3
        assert pf.spool_path == '' and pf.sha256 == hashlib.sha256(originals[os.path.basename(pf.path)]).hexdigest()
    # Nothing was removed: every source file is there, byte for byte
    for name in NAMES:
        assert (store / name).read_bytes() == originals[name]
    # One original and three derivatives each, plus the manifest
    assert object_count(aws, library) == 12
    assert any('/manifest/' in k for k in keys(aws))
    # The library is a remote library now
    store_path = library.paths.get(type='St')
    assert store_path.backend_type == 'S3' and store_path.storage_location_id == location.id
    assert not LibraryPath.objects.filter(library=library, type='St', backend_type='Lo').exists()
    # Verified end to end, and readable with an empty cache
    assert deep_fsck(library).problem_count() == 0
    assert_all_served(library)
    # No duplicate rows from a second run, no more objects
    code, out, err = to_remote(library, location)
    assert code == 0, out + err
    assert PhotoFile.objects.filter(photo__library=library).count() == 3
    assert object_count(aws, library) == 12


@pytest.mark.django_db
def test_delete_source_removes_each_file_only_after_its_copy_is_verified(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    location = make_location()
    code, out, err = to_remote(library, location, '--delete-source')
    assert code == 0, out + err
    assert 'Sources removed: 3' in out
    assert [p.name for p in store.iterdir()] == []
    assert set(PhotoFile.objects.values_list('storage_state', flat=True)) == {'V'}
    assert deep_fsck(library).problem_count() == 0
    # Every original still decrypts to what was recorded
    backend = get_backend(location)
    for pf in PhotoFile.objects.all():
        assert backend.head(object_key(library.id, 'originals', pf.id)).size == pf.stored_bytes


@pytest.mark.django_db
def test_no_source_is_deleted_when_the_upload_cannot_be_verified(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    location = make_location()
    from photonix.storage.library import UploadVerificationError
    with mock.patch('photonix.storage.library._verify_stored', side_effect=UploadVerificationError('bad')):
        code, out, err = to_remote(library, location, '--delete-source')
    assert code == 1
    assert sorted(p.name for p in store.iterdir()) == sorted(NAMES)
    assert set(PhotoFile.objects.values_list('storage_state', flat=True)) == {'U'}
    assert all(PhotoFile.objects.values_list('spool_path', flat=True))
    # Next run, with the bucket answering properly, finishes the files and (with the flag) removes the sources
    code, out, err = to_remote(library, location, '--delete-source')
    assert code == 0, out + err
    assert [p.name for p in store.iterdir()] == []
    assert set(PhotoFile.objects.values_list('storage_state', flat=True)) == {'V'}


@pytest.mark.django_db
def test_source_another_row_depends_on_is_kept(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    other_library = LibraryFactory()
    tree_row = PhotoFile.objects.get(path=str(store / 'tree.jpg'))
    other_photo = Photo.objects.create(library=other_library)
    PhotoFile.objects.create(photo=other_photo, path=str(store / 'tree.jpg'), mimetype='image/jpeg',
                             bytes=tree_row.bytes, file_modified_at=tree_row.file_modified_at)
    code, out, err = to_remote(library, make_location(), '--delete-source')
    assert code == 0, out + err
    assert (store / 'tree.jpg').exists()
    assert not (store / 'snow.jpg').exists()
    assert 'kept: 1' in out


@pytest.mark.django_db
def test_missing_local_file_is_reported_and_its_row_survives(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    (store / 'snow.jpg').unlink()
    code, out, err = to_remote(library, make_location(), '--delete-source')
    assert code == 1
    assert 'snow.jpg' in out
    missing = PhotoFile.objects.get(path=str(store / 'snow.jpg'))
    assert missing.storage_state == 'L'
    assert PhotoFile.objects.filter(photo__library=library, storage_state='V').count() == 2


@pytest.mark.django_db
def test_killed_halfway_then_rerun_finishes_without_duplicates(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    location = make_location()
    analysis = analysis_snapshot()
    with kill_after(1, '_finish_remote'):
        with pytest.raises(Killed):
            to_remote(library, location, '--delete-source')
    states = sorted(PhotoFile.objects.filter(photo__library=library).values_list('storage_state', flat=True))
    assert states == ['L', 'S', 'V']
    # The half-moved library already serves every thumbnail (local, spooled and remote files)
    assert_all_served(library)

    code, out, err = to_remote(library, location, '--delete-source')
    assert code == 0, out + err
    assert PhotoFile.objects.filter(photo__library=library).count() == 3
    assert set(PhotoFile.objects.values_list('storage_state', flat=True)) == {'V'}
    assert object_count(aws, library) == 12
    assert [p.name for p in store.iterdir()] == []
    assert analysis_snapshot() == analysis
    assert deep_fsck(library).problem_count() == 0


@pytest.mark.django_db
def test_resuming_never_touches_the_source_of_an_ordinary_import(aws, tmp_path, source):
    library, store = make_local_library(tmp_path, names=('tree.jpg',))
    location = make_location()
    to_remote(library, location)
    make_jpeg(source, name='imported.jpg', source_name='snow.jpg')
    import_photos_to_remote_library(str(source), library)  # state S, delete_after_import off
    code, out, err = to_remote(library, location, '--delete-source')
    assert code == 0, out + err
    assert (source / 'imported.jpg').exists()
    assert PhotoFile.objects.get(path__endswith='imported.jpg').storage_state == 'S'


@pytest.mark.django_db
def test_rescan_does_not_duplicate_a_migrated_library(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    to_remote(library, make_location())
    from photonix.photos.utils.organise import rescan_photo_libraries
    rescan_photo_libraries()
    assert PhotoFile.objects.filter(photo__library=library).count() == 3


@pytest.mark.django_db
def test_collision_in_logical_path_is_made_unique(aws, tmp_path):
    library, store = make_local_library(tmp_path, names=('tree.jpg',))
    (store / 'sub').mkdir()
    shutil.copy2(PHOTOS_DIR / 'tree.jpg', store / 'sub' / 'tree.jpg')
    record_photo(str(store / 'sub' / 'tree.jpg'), library)
    PhotoFile.objects.filter(photo__library=library).update(file_modified_at='2020-01-01T00:00:00Z')
    Photo.objects.filter(library=library).update(taken_at='2020-01-01T00:00:00Z')
    code, out, err = to_remote(library, make_location())
    assert code == 0, out + err
    paths = sorted(PhotoFile.objects.filter(photo__library=library).values_list('path', flat=True))
    assert paths == ['2020/01/01/tree.jpg', '2020/01/01/tree_1.jpg']


@pytest.mark.django_db
def test_local_raw_file_gets_its_derivatives_from_the_converted_jpeg(aws, tmp_path, settings):
    library = LibraryFactory()
    store = tmp_path / 'photos'
    store.mkdir()
    LibraryPath.objects.create(library=library, type='St', backend_type='Lo', path=str(store))
    build_synthetic_dng(str(store / 'synthetic.dng'))
    assert record_photo(str(store / 'synthetic.dng'), library)
    pf = PhotoFile.objects.get()
    processed = Path(settings.PHOTO_RAW_PROCESSED_DIR)
    processed.mkdir(parents=True, exist_ok=True)
    shutil.copy2(PHOTOS_DIR / 'tree.jpg', processed / f'{pf.id}.jpg')
    code, out, err = to_remote(library, make_location(), '--delete-source')
    assert code == 0, out + err
    pf.refresh_from_db()
    assert pf.storage_state == 'V' and pf.derivatives_stored_version == THUMBNAILER_VERSION
    assert not (store / 'synthetic.dng').exists()


# --- Mixed photos and thumbnails ---------------------------------------------

@pytest.mark.django_db
def test_photo_with_local_and_remote_files_thumbnails_both_and_uploads_once(aws, source, tmp_path):
    library, _ = attach()
    make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    run_pipeline()
    remote = PhotoFile.objects.get()
    local_path = tmp_path / 'local-copy.jpg'
    shutil.copy2(PHOTOS_DIR / 'snow.jpg', local_path)
    local = PhotoFile.objects.create(
        photo=remote.photo, path=str(local_path), mimetype='image/jpeg',
        bytes=local_path.stat().st_size, file_modified_at=remote.file_modified_at)
    assert not os.path.exists(get_thumbnail_path(local.id, 256, 256, 'cover', 50))

    Task(type='generate_thumbnails', subject_id=remote.photo_id, library=library).save()
    with mock.patch('photonix.storage.library.store_derivative') as store_derivative:
        process_generate_thumbnails_tasks()
    assert os.path.exists(get_thumbnail_path(local.id, 256, 256, 'cover', 50))
    store_derivative.assert_not_called()  # the remote file's derivatives are already stored
    assert not Task.objects.filter(type='generate_thumbnails', status='F').exists()


# --- Remote to local ---------------------------------------------------------

@pytest.mark.django_db
def test_remote_to_local_writes_verified_files_and_keeps_the_bucket(aws, remote_lib, tmp_path):
    library, location = remote_lib
    analysis = analysis_snapshot()
    originals = {pf.id: pf for pf in PhotoFile.objects.all()}
    objects_before = keys(aws)
    target = tmp_path / 'restored'

    code, out, err = migrate(library, '--to', f'local:{target}')
    assert code == 0, out + err

    assert analysis_snapshot() == analysis
    assert keys(aws) == objects_before  # nothing removed from the bucket
    for pf in PhotoFile.objects.all():
        assert pf.storage_state == 'L' and pf.spool_path == '' and pf.stored_bytes is None
        assert pf.path.startswith(str(target)) and os.path.isfile(pf.path)
        assert sha(pf.path) == originals[pf.id].sha256 and os.path.getsize(pf.path) == pf.bytes
    store_path = library.paths.get(type='St')
    assert store_path.backend_type == 'Lo' and store_path.path == str(target) and store_path.storage_location_id is None
    # The converted JPEG of the raw file is made by the ordinary raw task
    assert Task.objects.filter(type='ensure_raw_processed', status='P').count() == 1
    # A rescan of the new folder finds every file already known
    before = PhotoFile.objects.count()
    import_photos_in_place(store_path)
    assert PhotoFile.objects.count() == before
    assert not [n for n in tree(target) if '.photonix-migrate' in n]
    assert_all_served_local(library)


def assert_all_served_local(library):
    for photo in Photo.objects.filter(library=library):
        pf = photo.base_file
        if pf.mimetype != 'image/jpeg':
            continue
        path = get_thumbnail(photo=photo, width=256, height=256, crop='cover', quality=50)
        assert os.path.getsize(path) > 0


@pytest.mark.django_db
def test_remote_to_local_delete_source_removes_objects_after_the_files_are_written(aws, remote_lib, tmp_path):
    library, location = remote_lib
    target = tmp_path / 'restored'
    code, out, err = migrate(library, '--to', f'local:{target}', '--delete-source')
    assert code == 0, out + err
    assert object_count(aws, library) == 0
    assert len(quarantined(aws, library)) == 12  # recoverable: moved, not deleted
    assert set(PhotoFile.objects.values_list('storage_state', flat=True)) == {'L'}
    assert all(os.path.isfile(p) for p in PhotoFile.objects.values_list('path', flat=True))


@pytest.mark.django_db
def test_remote_to_local_never_deletes_an_object_it_could_not_restore(aws, remote_lib, tmp_path):
    library, location = remote_lib
    target = tmp_path / 'restored'
    from photonix.storage import migrate as migrate_module
    real = migrate_module._fetch_decrypt
    calls = {'n': 0}

    def flaky(*args, **kwargs):
        calls['n'] += 1
        if calls['n'] == 2:
            raise migrate_module.StorageError('boom')
        return real(*args, **kwargs)

    with mock.patch.object(migrate_module, '_fetch_decrypt', flaky):
        code, out, err = migrate(library, '--to', f'local:{target}', '--delete-source')
    assert code == 1
    states = sorted(PhotoFile.objects.values_list('storage_state', flat=True))
    assert states == ['L', 'L', 'V']
    failed = PhotoFile.objects.get(storage_state='V')
    assert get_backend(location).head(object_key(library.id, 'originals', failed.id)) is not None
    # The library stays a remote library until everything is local
    assert library.paths.get(type='St').backend_type == 'S3'
    # A second run finishes it
    code, out, err = migrate(library, '--to', f'local:{target}', '--delete-source')
    assert code == 0, out + err
    assert object_count(aws, library) == 0
    assert library.paths.get(type='St').backend_type == 'Lo'


@pytest.mark.django_db
def test_remote_to_local_never_overwrites_a_different_file(aws, remote_lib, tmp_path):
    library, _ = remote_lib
    target = tmp_path / 'restored'
    pf = PhotoFile.objects.get(path__endswith='tree.jpg')
    existing = target / pf.path
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b'somebody else\'s file')
    code, out, err = migrate(library, '--to', f'local:{target}')
    assert code == 0, out + err
    assert existing.read_bytes() == b'somebody else\'s file'
    pf.refresh_from_db()
    assert pf.path == str(existing).replace('.jpg', '_1.jpg') and sha(pf.path) == pf.sha256
    assert 'Name collision' in out


@pytest.mark.django_db
def test_remote_to_local_cannot_escape_the_destination(aws, remote_lib, tmp_path):
    library, _ = remote_lib
    target = tmp_path / 'restored'
    pf = PhotoFile.objects.get(path__endswith='tree.jpg')
    PhotoFile.objects.filter(pk=pf.pk).update(path='../../escaped/tree.jpg')
    code, out, err = migrate(library, '--to', f'local:{target}')
    assert code == 0, out + err
    pf.refresh_from_db()
    assert pf.path.startswith(str(target) + os.sep) and '_unsafe-paths' in pf.path
    assert not (tmp_path.parent / 'escaped').exists() and not (tmp_path / 'escaped').exists()


@pytest.mark.django_db
def test_remote_to_local_killed_after_writing_then_rerun_reuses_the_file(aws, remote_lib, tmp_path):
    library, _ = remote_lib
    target = tmp_path / 'restored'
    with kill_after(1, '_flip_to_local'):
        with pytest.raises(Killed):
            migrate(library, '--to', f'local:{target}')
    assert sorted(PhotoFile.objects.values_list('storage_state', flat=True)) == ['L', 'V', 'V']
    code, out, err = migrate(library, '--to', f'local:{target}')
    assert code == 0, out + err
    assert set(PhotoFile.objects.values_list('storage_state', flat=True)) == {'L'}
    names = [n for n in tree(target) if os.path.isfile(target / n)]
    assert len(names) == 3 and not [n for n in names if '_1' in n]
    assert not [n for n in tree(target) if '.photonix-migrate' in n]


@pytest.mark.django_db
def test_remote_to_local_skips_files_not_stored_yet(aws, remote_lib, tmp_path):
    library, _ = remote_lib
    pf = PhotoFile.objects.get(path__endswith='tree.jpg')
    PhotoFile.objects.filter(pk=pf.pk).update(storage_state='S')
    code, out, err = migrate(library, '--to', f'local:{tmp_path / "restored"}')
    assert code == 1 and 'not stored yet' in out
    pf.refresh_from_db()
    assert pf.storage_state == 'S'
    assert library.paths.get(type='St').backend_type == 'S3'


# --- Remote to remote ---------------------------------------------------------

@pytest.mark.django_db
def test_remote_to_remote_copies_repoints_and_keeps_the_old_objects(aws, remote_lib, location2):
    library, location = remote_lib
    analysis = analysis_snapshot()
    old_objects = object_count(aws, library)
    ids = {pf.id for pf in PhotoFile.objects.all()}

    code, out, err = to_remote(library, location2)
    assert code == 0, out + err

    assert analysis_snapshot() == analysis
    assert {pf.id for pf in PhotoFile.objects.all()} == ids  # same rows, same ids: no orphans
    assert object_count(aws, library, 'second/') == old_objects
    assert object_count(aws, library) == old_objects  # the old copy is kept
    originals, derivatives = library_locations(library)
    assert originals.id == location2.id
    report = deep_fsck(library)
    assert report.problem_count() == 0, report.found
    assert any('second/' in k and '/manifest/' in k for k in keys(aws))
    assert_all_served(library)


@pytest.mark.django_db
def test_remote_to_remote_delete_source_leaves_only_the_new_copy(aws, remote_lib, location2):
    library, location = remote_lib
    code, out, err = to_remote(library, location2, '--delete-source')
    assert code == 0, out + err
    assert object_count(aws, library) == 0
    # Moved to the old location's quarantine, not deleted: three originals and nine derivatives
    assert len(quarantined(aws, library)) == 12
    assert not Task.objects.filter(library=library, type__in=('migrate_from_originals', 'migrate_from_derivatives'))
    assert deep_fsck(library).problem_count() == 0


@pytest.mark.django_db
def test_remote_to_remote_half_finished_leaves_nothing_fsck_would_quarantine(aws, remote_lib, location2):
    library, location = remote_lib
    with kill_after(2, '_copy_row'):
        with pytest.raises(Killed):
            to_remote(library, location2, '--delete-source')
    # Still pointing at the old location, which is untouched
    assert library_locations(library)[0].id == location.id
    assert object_count(aws, library) == 12
    report = deep_fsck(library)
    assert report.problem_count() == 0, report.found
    assert report.found['orphan'] == [] and report.found['unrecognised'] == []
    # Re-run finishes, copying only what is missing
    code, out, err = to_remote(library, location2, '--delete-source')
    assert code == 0, out + err
    assert library_locations(library)[0].id == location2.id
    assert object_count(aws, library, 'second/') == 12
    assert deep_fsck(library).problem_count() == 0


@pytest.mark.django_db
def test_remote_to_remote_with_a_missing_source_object_does_not_repoint(aws, remote_lib, location2):
    library, location = remote_lib
    pf = PhotoFile.objects.get(path__endswith='tree.jpg')
    get_backend(location).delete(object_key(library.id, 'originals', pf.id))
    code, out, err = to_remote(library, location2, '--delete-source')
    assert code == 1
    assert library_locations(library)[0].id == location.id
    assert 'missing' in out
    # Nothing was removed from the old location for the files that did copy
    assert object_count(aws, library) > 0


@pytest.mark.django_db
def test_remote_to_remote_refuses_the_same_bucket_and_prefix(aws, remote_lib):
    library, location = remote_lib
    twin = make_location(name='twin')  # same bucket, same (empty) prefix
    code, out, err = to_remote(library, twin, '--delete-source')
    assert code == 1 and 'same bucket' in err
    assert object_count(aws, library) == 12
    code, out, err = to_remote(library, location, '--delete-source')
    assert code == 0  # already there: nothing to copy, nothing deleted
    assert object_count(aws, library) == 12


# --- Aliasing and the library's other locations ----------------------------------

@pytest.mark.django_db
def test_remote_to_remote_refuses_the_derivatives_location_as_target(aws, source):
    library = LibraryFactory()
    a = make_location(name='a', prefix='a/')
    b = make_location(name='b', prefix='b/')
    call_command('attach_library_storage', str(library.id), '--originals', str(a.id), '--derivatives', str(b.id),
                 stdout=io.StringIO())
    library.refresh_from_db()
    make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    run_pipeline()
    sweep_spool()
    before, snap = keys(aws), full_snapshot()
    code, out, err = to_remote(library, b, '--delete-source')
    assert code == 1 and 'derivatives location' in err
    assert keys(aws) == before
    assert full_snapshot() == snap


@pytest.mark.django_db
def test_remote_to_remote_refuses_another_spelling_of_the_same_bucket(aws, remote_lib):
    library, location = remote_lib
    # The same moto bucket and (empty) prefix, reached through an explicit endpoint
    alias = make_location(name='alias', endpoint_url='https://s3.us-east-1.amazonaws.com')
    before, snap = keys(aws), full_snapshot()
    code, out, err = to_remote(library, alias, '--delete-source')
    assert code == 1 and 'same storage' in err, out + err
    assert keys(aws) == before  # the test object was removed again, nothing else touched
    assert object_count(aws, library) == 12 and not quarantined(aws, library)
    assert full_snapshot() == snap


# --- Remote to remote: the record, late writes and what the destination holds ----------

@pytest.mark.django_db
def test_remote_to_remote_wrong_destination_objects_are_copied_again_never_adopted(aws, remote_lib, location2):
    library, location = remote_lib
    tree = PhotoFile.objects.get(path__endswith='tree.jpg')
    snow = PhotoFile.objects.get(path__endswith='snow.jpg')
    aws.put_object(Bucket=BUCKET, Key=f'second/{object_key(library.id, "originals", tree.id)}', Body=b'partial')
    aws.put_object(Bucket=BUCKET, Key=f'second/{object_key(library.id, "originals", snow.id)}',
                   Body=b'x' * snow.stored_bytes)  # right size, wrong bytes
    code, out, err = to_remote(library, location2)
    assert code == 0, out + err
    report = deep_fsck(library)
    assert report.problem_count() == 0, report.found  # every original decrypts to its sha256 again
    for pf in (tree, snow):
        assert get_backend(location2).head(object_key(library.id, 'originals', pf.id)).size == pf.stored_bytes


@pytest.mark.django_db
def test_remote_to_remote_killed_after_the_repoint_then_a_rerun_repairs_and_finishes(aws, remote_lib, location2,
                                                                                    settings):
    library, location = remote_lib
    with mock.patch.object(Migrator, '_finish_remote_move', side_effect=Killed):
        with pytest.raises(Killed):
            to_remote(library, location2, '--delete-source')
    assert library_locations(library)[0].id == location2.id
    assert Task.objects.filter(library=library, type='migrate_from_originals').exists()
    assert object_count(aws, library) == 12 and not quarantined(aws, library)
    # A row whose object only the old location got (a store that finished late)
    late = PhotoFile.objects.get(path__endswith='snow.jpg')
    new = get_backend(location2)
    new.delete(object_key(library.id, 'originals', late.id))
    for size in settings.THUMBNAIL_SIZES:
        new.delete(object_key(library.id, 'derived', late.id, size))

    code, out, err = to_remote(library, location2)  # no flag: repairs, keeps the old copies
    assert code == 0, out + err
    assert deep_fsck(library).problem_count() == 0
    assert object_count(aws, library) == 12 and not quarantined(aws, library)
    assert Task.objects.filter(library=library, type='migrate_from_originals').exists()

    code, out, err = to_remote(library, location2, '--delete-source')
    assert code == 0, out + err
    assert object_count(aws, library) == 0 and len(quarantined(aws, library)) == 12
    assert not Task.objects.filter(library=library, type__in=('migrate_from_originals', 'migrate_from_derivatives'))
    assert deep_fsck(library).problem_count() == 0
    assert_all_served(library)


@pytest.mark.django_db
def test_remote_to_remote_old_objects_are_kept_when_the_copy_disappears_before_the_delete_step(aws, remote_lib,
                                                                                                location2):
    library, location = remote_lib
    original = Migrator._delete_old_copies

    def wrapper(self):
        pf = PhotoFile.objects.get(path__endswith='tree.jpg')
        self._dst.delete(object_key(library.id, 'originals', pf.id))
        return original(self)

    with mock.patch.object(Migrator, '_delete_old_copies', wrapper):
        code, out, err = to_remote(library, location2, '--delete-source')
    assert code == 1
    assert object_count(aws, library) == 12 and not quarantined(aws, library)  # nothing was moved
    assert Task.objects.filter(library=library, type='migrate_from_originals').exists()
    code, out, err = to_remote(library, location2, '--delete-source')  # repairs, then moves
    assert code == 0, out + err
    assert object_count(aws, library) == 0 and len(quarantined(aws, library)) == 12
    assert deep_fsck(library).problem_count() == 0


@pytest.mark.django_db
def test_remote_to_remote_second_pass_under_the_lock_copies_a_row_that_became_verified_late(aws, remote_lib,
                                                                                            location2):
    library, location = remote_lib
    late = PhotoFile.objects.get(path__endswith='tree.jpg')
    PhotoFile.objects.filter(pk=late.pk).update(storage_state='U')
    original_copy, original_repoint = Migrator._copy_one, Migrator._repoint
    state = {'done': False, 'present': None}

    def copy_one(self, pf_id, repair=False):
        if not state['done']:
            state['done'] = True
            PhotoFile.objects.filter(pk=late.pk).update(storage_state='V', updated_at=timezone.now())
        return original_copy(self, pf_id, repair)

    def repoint(self, *args):
        state['present'] = get_backend(location2).head(object_key(library.id, 'originals', late.id)) is not None
        return original_repoint(self, *args)

    with mock.patch.object(Migrator, '_copy_one', copy_one), mock.patch.object(Migrator, '_repoint', repoint):
        code, out, err = to_remote(library, location2)
    assert code == 0, out + err
    assert state['present'] is True  # copied by the pass under the lock, before the switch


# --- Local to remote: delete-source reliability ----------------------------------------

@pytest.mark.django_db
def test_copy_first_then_delete_later_removes_the_sources(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    location = make_location()
    code, out, err = to_remote(library, location)
    assert code == 0, out + err
    assert sorted(p.name for p in store.iterdir()) == sorted(NAMES)
    code, out, err = to_remote(library, location, '--delete-source')
    assert code == 0, out + err
    assert 'Sources removed: 3; kept: 0' in out
    assert [p.name for p in store.iterdir()] == []
    assert deep_fsck(library).problem_count() == 0
    code, out, err = to_remote(library, location, '--delete-source')
    assert code == 0 and 'Sources removed: 0; kept: 0' in out


@pytest.mark.django_db
def test_delete_later_keeps_a_source_that_changed_or_is_needed(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    location = make_location()
    to_remote(library, location)
    (store / 'tree.jpg').write_bytes(b'edited since')
    code, out, err = to_remote(library, location, '--delete-source')
    assert code == 0, out + err
    assert (store / 'tree.jpg').read_bytes() == b'edited since'
    assert 'Sources removed: 2; kept: 1' in out


@pytest.mark.django_db
def test_killed_delete_source_run_then_a_plain_run_removes_nothing(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    location = make_location()
    with kill_after(1, '_finish_remote'):
        with pytest.raises(Killed):
            to_remote(library, location, '--delete-source')
    assert PhotoFile.objects.filter(photo__library=library, delete_source=True, storage_state='S').exists()
    left = sorted(p.name for p in store.iterdir())
    assert len(left) == 2  # the first file's source went with its verified copy

    code, out, err = to_remote(library, location)
    assert code == 0, out + err
    assert sorted(p.name for p in store.iterdir()) == left
    assert not PhotoFile.objects.filter(delete_source=True).exists()
    assert set(PhotoFile.objects.values_list('storage_state', flat=True)) == {'V'}


@pytest.mark.django_db
def test_killed_after_verify_before_the_sweep_is_finished_by_a_delete_source_rerun(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    location = make_location()
    with mock.patch('photonix.storage.migrate._sweep_one', side_effect=Killed):
        with pytest.raises(Killed):
            to_remote(library, location, '--delete-source')
    verified = PhotoFile.objects.get(storage_state='V')
    assert verified.spool_path and os.path.exists(verified.spool_path)
    code, out, err = to_remote(library, location, '--delete-source')
    assert code == 0, out + err
    assert [p.name for p in store.iterdir()] == []
    for pf in PhotoFile.objects.filter(photo__library=library):
        assert pf.storage_state == 'V' and pf.derivatives_stored_version == THUMBNAILER_VERSION
    assert deep_fsck(library).problem_count() == 0


@pytest.mark.django_db
def test_the_processors_sweep_honours_the_flag_after_a_kill(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    location = make_location()
    with mock.patch('photonix.storage.migrate._sweep_one', side_effect=Killed):
        with pytest.raises(Killed):
            to_remote(library, location, '--delete-source')
    verified = PhotoFile.objects.get(storage_state='V')
    assert verified.delete_source and os.path.exists(verified.spool_path)
    source = verified.spool_path
    assert sweep_spool() == 1
    assert not os.path.exists(source)
    assert PhotoFile.objects.get(pk=verified.pk).spool_path == ''


@pytest.mark.django_db
def test_a_file_that_changed_before_the_flip_stays_local_and_is_reported(aws, tmp_path):
    library, store = make_local_library(tmp_path, names=('tree.jpg',))
    import photonix.storage.migrate as migrate_module
    real = migrate_module.find_new_logical_path

    def change_then_choose(*args, **kwargs):
        (store / 'tree.jpg').write_bytes(b'replaced while we were reading')
        return real(*args, **kwargs)

    with mock.patch.object(migrate_module, 'find_new_logical_path', change_then_choose):
        code, out, err = to_remote(library, make_location(), '--delete-source')
    assert code == 1 and 'changed while it was being read' in out
    pf = PhotoFile.objects.get()
    assert pf.storage_state == 'L' and pf.path == str(store / 'tree.jpg')
    assert (store / 'tree.jpg').read_bytes() == b'replaced while we were reading'
    assert not PhotoFile.objects.filter(migration_owned=True).exists()


@pytest.mark.django_db
def test_the_logical_path_is_chosen_under_the_remote_import_lock(aws, tmp_path):
    from photonix.photos.utils.organise import remote_import_lock
    library, store = make_local_library(tmp_path, names=('tree.jpg',))
    import photonix.storage.migrate as migrate_module
    real = migrate_module.find_new_logical_path
    seen = []

    def check(library_id, logical):
        other = remote_import_lock(library_id)
        got = other.acquire(blocking=False)
        if got:
            other.release()
        seen.append(got)
        return real(library_id, logical)

    with mock.patch.object(migrate_module, 'find_new_logical_path', check):
        code, out, err = to_remote(library, make_location())
    assert code == 0, out + err
    assert seen == [False]  # an importer could not have taken the same name meanwhile


# --- Outages and backing out ----------------------------------------------------------------

@pytest.mark.django_db
def test_an_outage_stops_the_run_and_flips_no_further_files(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    with mock.patch('photonix.storage.migrate.store_original', side_effect=StorageUnavailable('down')):
        code, out, err = to_remote(library, make_location(), '--delete-source')
    assert code == 1 and 'Migration stopped' in err
    assert 'Moved 0 file(s)' in out  # the counts are still printed
    assert sorted(PhotoFile.objects.values_list('storage_state', flat=True)) == ['L', 'L', 'S']
    assert sorted(p.name for p in store.iterdir()) == sorted(NAMES)


@pytest.mark.django_db
def test_consecutive_failures_stop_the_run(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    with mock.patch.object(Migrator, 'failure_limit', 2), \
            mock.patch('photonix.storage.migrate.store_original', side_effect=StorageError('boom')):
        code, out, err = to_remote(library, make_location())
    assert code == 1 and 'in a row failed' in err
    assert sorted(PhotoFile.objects.values_list('storage_state', flat=True)) == ['L', 'S', 'S']


@pytest.mark.django_db
def test_backout_turns_unfinished_files_back_into_local_files_then_the_rest_follows(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    location = make_location()
    with kill_after(1, '_finish_remote'):
        with pytest.raises(Killed):
            to_remote(library, location)
    assert sorted(PhotoFile.objects.values_list('storage_state', flat=True)) == ['L', 'S', 'V']
    spooled = PhotoFile.objects.get(storage_state='S')
    name = os.path.basename(spooled.spool_path)

    code, out, err = migrate(library, '--to', 'local')
    assert code == 0, out + err
    assert 'Backed out to local files: 1' in out
    spooled.refresh_from_db()
    assert spooled.storage_state == 'L' and spooled.path == str(store / name) and spooled.spool_path == ''
    assert (store / name).exists()
    assert not PhotoFile.objects.filter(pk=spooled.pk, migration_owned=True).exists() and spooled.migration_source_path == ''
    assert sorted(PhotoFile.objects.values_list('storage_state', flat=True)) == ['L', 'L', 'V']

    target = tmp_path / 'restored'
    code, out, err = migrate(library, '--to', f'local:{target}')
    assert code == 0, out + err
    assert set(PhotoFile.objects.values_list('storage_state', flat=True)) == {'L'}
    assert library.paths.get(type='St').backend_type == 'Lo'


@pytest.mark.django_db
def test_backout_leaves_a_changed_local_file_alone(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    with kill_after(1, '_finish_remote'):
        with pytest.raises(Killed):
            to_remote(library, make_location())
    spooled = PhotoFile.objects.get(storage_state='S')
    Path(spooled.spool_path).write_bytes(b'changed')
    code, out, err = migrate(library, '--to', 'local')
    assert code == 1 and 'not the bytes that were recorded' in out
    spooled.refresh_from_db()
    assert spooled.storage_state == 'S'


# --- Remote to local: durability, quarantine, adoption, leftovers -------------------------------

@pytest.mark.django_db
def test_remote_to_local_syncs_files_and_directories_before_the_flip(aws, remote_lib, tmp_path):
    library, _ = remote_lib
    with mock.patch('photonix.storage.migrate.os.fsync', wraps=os.fsync) as fsync:
        code, out, err = migrate(library, '--to', f'local:{tmp_path / "restored"}')
    assert code == 0, out + err
    assert fsync.call_count >= 3 * 3  # each file (staged, placed) and its directories


@pytest.mark.django_db
def test_remote_to_local_keeps_the_object_when_the_restored_file_changed(aws, remote_lib, tmp_path):
    library, location = remote_lib
    target = tmp_path / 'restored'
    with mock.patch.object(Migrator, '_finish_local_paths'):  # killed after the last flip
        assert migrate(library, '--to', f'local:{target}')[0] == 0
    tampered = PhotoFile.objects.get(path__endswith='tree.jpg')
    data = bytearray(Path(tampered.path).read_bytes())
    data[-1] ^= 0xFF
    Path(tampered.path).write_bytes(bytes(data))
    code, out, err = migrate(library, '--to', f'local:{target}', '--delete-source')
    assert code == 1 and 'not the stored bytes' in out
    assert get_backend(location).head(object_key(library.id, 'originals', tampered.id)) is not None
    others = PhotoFile.objects.exclude(pk=tampered.pk)
    assert all(get_backend(location).head(object_key(library.id, 'originals', pf.id)) is None for pf in others)
    assert len(quarantined(aws, library)) == 8  # the two files that matched: an original and three derivatives each


@pytest.mark.django_db
def test_remote_to_local_does_not_adopt_a_file_another_row_owns(aws, remote_lib, tmp_path):
    library, _ = remote_lib
    target = tmp_path / 'restored'
    pf = PhotoFile.objects.get(path__endswith='tree.jpg')
    existing = target / pf.path
    existing.parent.mkdir(parents=True)
    shutil.copy2(PHOTOS_DIR / 'tree.jpg', existing)  # the very bytes, so it would be adopted
    other_dir = tmp_path / 'other'
    other_dir.mkdir()
    os.link(existing, other_dir / 'tree.jpg')  # another row's file, a hard link of the candidate
    other = LibraryFactory()
    PhotoFile.objects.create(photo=Photo.objects.create(library=other), path=str(other_dir / 'tree.jpg'),
                             mimetype='image/jpeg', bytes=pf.bytes, file_modified_at=pf.file_modified_at)
    code, out, err = migrate(library, '--to', f'local:{target}')
    assert code == 0, out + err
    pf.refresh_from_db()
    assert pf.path == str(existing).replace('.jpg', '_1.jpg') and sha(pf.path) == pf.sha256
    assert sha(existing) == sha(PHOTOS_DIR / 'tree.jpg')


@pytest.mark.django_db
def test_remote_to_local_cleans_up_what_an_earlier_run_left_in_the_target(aws, remote_lib, tmp_path):
    library, _ = remote_lib
    target = tmp_path / 'restored'
    (target / 'sub').mkdir(parents=True)
    staging = target / f'.photonix-migrate-{library.id}-abc'
    staging.mkdir()
    (staging / 'file').write_bytes(b'half a file')
    partial = target / 'sub' / f'.tree.jpg.{"a" * 32}.photonix-migrate-partial'
    partial.write_bytes(b'half')
    users = target / 'sub' / '.keep.partial'
    users.write_bytes(b'not ours')
    code, out, err = migrate(library, '--to', f'local:{target}')
    assert code == 0, out + err
    assert not staging.exists() and not partial.exists()
    assert users.exists()


@pytest.mark.django_db
def test_migration_staging_in_scratch_is_pruned_with_the_other_leftovers(aws, dirs, settings):
    leftover = Path(settings.SCRATCH_DIR) / 'tmp' / 'migrate-abc123'
    leftover.mkdir(parents=True)
    (leftover / 'object').write_bytes(b'x')
    assert prune_fetch_leftovers(now=time.time() + 7200) >= 1
    assert not leftover.exists()


@pytest.mark.django_db
def test_remote_to_local_refuses_a_directory_the_library_path_cannot_hold(aws, remote_lib, tmp_path):
    library, _ = remote_lib
    long_dir = '/' + 'a' * 130
    code, out, err = migrate(library, '--to', f'local:{long_dir}')
    assert code == 1 and '128' in err
    assert not os.path.exists(long_dir)
    assert set(PhotoFile.objects.values_list('storage_state', flat=True)) == {'V'}


@pytest.mark.django_db
def test_an_os_error_is_a_command_error(aws, remote_lib, tmp_path):
    library, _ = remote_lib
    blocker = tmp_path / 'blocker'
    blocker.write_text('a file, not a directory')
    code, out, err = migrate(library, '--to', f'local:{blocker}/sub')
    assert code == 1 and 'Migration stopped' in err


# --- The watcher and download URLs -----------------------------------------------------------------

def test_the_watcher_removes_every_subdirectory_watch_and_drops_the_entry():
    from photonix.photos.management.commands.watch_photos import add_watches, remove_watches

    class FakeInotify:
        def __init__(self):
            self.added, self.removed = [], []

        def add_watch(self, directory, mask):
            self.added.append(directory)
            return len(self.added)

        def rm_watch(self, watch):
            self.removed.append(watch)

    inotify = FakeInotify()
    watching = {}
    add_watches(inotify, watching, '/photos', 'lib1', ['/photos', '/photos/a', '/photos/a/b'])
    add_watches(inotify, watching, '/photos', 'lib1', ['/photos/new'])  # a directory created later
    add_watches(inotify, watching, '/other', 'lib2', ['/other'])
    remove_watches(inotify, watching, {'/other': 'lib2'})  # /photos became object storage
    assert sorted(inotify.removed) == [1, 2, 3, 4]
    assert list(watching) == ['/other']
    remove_watches(inotify, watching, {'/other': 'lib2'})
    assert sorted(inotify.removed) == [1, 2, 3, 4]


@pytest.mark.django_db
def test_download_url_of_a_local_only_library_is_unchanged(tmp_path):
    library, store = make_local_library(tmp_path, names=('tree.jpg',))
    photo = Photo.objects.get(library=library)
    assert photo.download_url == str(store / 'tree.jpg').replace(str(store), '/photos/')


@pytest.mark.django_db
def test_download_url_of_a_local_file_in_a_library_with_object_storage_ignores_the_bucket_name(aws, tmp_path):
    library, _ = attach()
    folder = tmp_path / BUCKET  # a folder whose name contains the bucket name
    folder.mkdir()
    LibraryPath.objects.create(library=library, type='Im', backend_type='Lo', path=str(folder))
    shutil.copy2(PHOTOS_DIR / 'tree.jpg', folder / 'tree.jpg')
    photo = Photo.objects.create(library=library)
    PhotoFile.objects.create(photo=photo, path=str(folder / 'tree.jpg'), mimetype='image/jpeg', bytes=1,
                             file_modified_at=timezone.now())
    assert photo.download_url == '/photos//tree.jpg'
    elsewhere = Photo.objects.create(library=library)
    PhotoFile.objects.create(photo=elsewhere, path=str(tmp_path / 'nowhere' / 'x.jpg'), mimetype='image/jpeg',
                             bytes=1, file_modified_at=timezone.now())
    assert elsewhere.download_url == f'/download/{elsewhere.id}/'


# =============================================================================
# Fix round: migration fields, guards pinned by tests
# =============================================================================

def killed_after_repoint(library, location2):
    with mock.patch.object(Migrator, '_finish_remote_move', side_effect=Killed):
        with pytest.raises(Killed):
            to_remote(library, location2, '--delete-source')
    assert library_locations(library)[0].id == location2.id


@pytest.fixture
def multipart(settings):
    """Every object a freshly built backend writes counts as a multipart upload."""
    from photonix.storage import backends
    backends._backends.clear()
    settings.STORAGE_MULTIPART_THRESHOLD = 1
    yield
    backends._backends.clear()


def spooled_row(tmp_path):
    """A local library killed after the first file was flipped to S (its upload not started)."""
    library, store = make_local_library(tmp_path)
    location = make_location()
    with mock.patch('photonix.storage.migrate.store_original', side_effect=Killed):
        with pytest.raises(Killed):
            to_remote(library, location)
    return library, store, location, PhotoFile.objects.get(storage_state='S')


@contextlib.contextmanager
def record_fsyncs():
    """The paths os.fsync was called on (read from /proc/self/fd at the time of the call)."""
    seen = []
    real = os.fsync

    def fsync(fd):
        with contextlib.suppress(OSError):
            seen.append(os.readlink(f'/proc/self/fd/{fd}'))
        return real(fd)

    with mock.patch('os.fsync', fsync):
        yield seen


def parents_up_to(path, root):
    directory = os.path.dirname(path)
    chain = [directory]
    while directory != root and os.path.dirname(directory) != directory:
        directory = os.path.dirname(directory)
        chain.append(directory)
    return chain


# --- A1: the migration fields ---------------------------------------------------------------------

@pytest.mark.django_db
def test_the_migration_fields_are_set_with_the_flip_and_cleared_when_the_source_goes(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    location = make_location()
    paths = {pf.id: pf.path for pf in PhotoFile.objects.all()}
    with mock.patch('photonix.storage.migrate.store_original', side_effect=Killed):
        with pytest.raises(Killed):
            to_remote(library, location)
    flipped = PhotoFile.objects.get(storage_state='S')
    assert flipped.migration_owned and flipped.migration_source_path == paths[flipped.id]
    assert not PhotoFile.objects.exclude(pk=flipped.pk).filter(migration_owned=True).exists()

    code, out, err = to_remote(library, location)
    assert code == 0, out + err
    rows = PhotoFile.objects.all()
    assert all(pf.migration_owned and pf.migration_source_path == paths[pf.id] for pf in rows)  # kept for later
    code, out, err = to_remote(library, location, '--delete-source')
    assert code == 0 and 'Sources removed: 3' in out, out + err
    assert all(pf.migration_owned and pf.migration_source_path == '' for pf in PhotoFile.objects.all())
    assert [p.name for p in store.iterdir()] == []


@pytest.mark.django_db
def test_round_trip_back_out_and_again_leaves_rows_local_at_their_original_paths(aws, tmp_path):
    from photonix.photos.utils.db import cleanup_orphaned_photofiles
    library, store = make_local_library(tmp_path)
    location = make_location()
    paths = {pf.id: pf.path for pf in PhotoFile.objects.all()}
    for _ in range(2):  # local -> remote (killed before the verify), back out, again
        with mock.patch('photonix.storage.migrate.store_original', side_effect=Killed):
            with pytest.raises(Killed):
                to_remote(library, location)
        assert PhotoFile.objects.filter(storage_state='S', migration_owned=True).count() == 1
        code, out, err = migrate(library, '--to', 'local')
        assert code == 0, out + err
        assert {pf.id: pf.path for pf in PhotoFile.objects.all()} == paths
        assert set(PhotoFile.objects.values_list('storage_state', flat=True)) == {'L'}
        assert not PhotoFile.objects.filter(migration_owned=True).exists()
        assert not PhotoFile.objects.exclude(migration_source_path='').exists()
        cleanup_orphaned_photofiles(library)  # housekeeping
        sweep_spool()
        assert PhotoFile.objects.count() == 3 and all(os.path.isfile(p) for p in paths.values())


@pytest.mark.django_db
def test_backout_uses_the_recorded_path_only_when_it_is_the_spooled_file(aws, tmp_path):
    library, store, location, spooled = spooled_row(tmp_path)
    stranger = tmp_path / 'elsewhere.jpg'
    stranger.write_bytes(b'not the file')
    PhotoFile.objects.filter(pk=spooled.pk).update(migration_source_path=str(stranger))
    spool = spooled.spool_path
    code, out, err = migrate(library, '--to', 'local')
    assert code == 0, out + err
    spooled.refresh_from_db()
    assert spooled.storage_state == 'L' and spooled.path == spool


@pytest.mark.django_db
def test_backout_uses_an_alias_of_the_spooled_file_as_recorded(aws, tmp_path):
    library, store, location, spooled = spooled_row(tmp_path)
    alias = tmp_path / 'alias.jpg'
    os.symlink(spooled.spool_path, alias)
    PhotoFile.objects.filter(pk=spooled.pk).update(migration_source_path=str(alias))
    code, out, err = migrate(library, '--to', 'local')
    assert code == 0, out + err
    spooled.refresh_from_db()
    assert spooled.storage_state == 'L' and spooled.path == str(alias)


@pytest.mark.django_db
def test_the_migration_fields_are_not_in_the_graphql_type():
    from photonix.photos.schema import PhotoFileType
    fields = PhotoFileType._meta.fields
    for name in ('migration_source_path', 'migration_owned', 'spool_path'):
        assert name not in fields


@pytest.mark.django_db
def test_a_kill_between_the_flip_and_the_upload_then_back_out_to_a_directory(aws, tmp_path):
    # C12: the S row goes back to L at its original path, the verified rows are written to the directory
    library, store = make_local_library(tmp_path)
    location = make_location()
    with kill_after(1, '_finish_remote'):
        with pytest.raises(Killed):
            to_remote(library, location)
    spooled = PhotoFile.objects.get(storage_state='S')
    original = spooled.migration_source_path
    assert original.startswith(str(store))
    target = tmp_path / 'restored'
    code, out, err = migrate(library, '--to', f'local:{target}')
    assert code == 0, out + err
    spooled.refresh_from_db()
    assert spooled.storage_state == 'L' and spooled.path == original and os.path.isfile(original)
    assert set(PhotoFile.objects.values_list('storage_state', flat=True)) == {'L'}
    # B12: a file outside the new store root has no /photos/ URL, but still a valid one
    inside, outside = 0, 0
    for photo in Photo.objects.filter(library=library):
        path = photo.base_file.path
        if path.startswith(str(target)):
            inside += 1
            assert photo.download_url.startswith('/photos/')
        else:
            outside += 1
            assert photo.download_url == f'/download/{photo.id}/'
    assert inside >= 1 and outside >= 1


# --- B2, B3: the recorded old location ----------------------------------------------------------------

@pytest.mark.django_db
def test_remote_to_remote_keeps_the_record_and_old_copies_while_a_row_is_not_stored_yet(aws, remote_lib, location2):
    library, location = remote_lib
    pending = PhotoFile.objects.get(path__endswith='tree.jpg')
    PhotoFile.objects.filter(pk=pending.pk).update(storage_state='U')
    code, out, err = to_remote(library, location2, '--delete-source')
    assert code == 0, out + err
    assert library_locations(library)[0].id == location2.id
    assert Task.objects.filter(library=library, type='migrate_from_originals').exists()
    assert quarantined(aws, library) == [] and object_count(aws, library) == 12
    assert 'not stored yet' in out
    PhotoFile.objects.filter(pk=pending.pk).update(storage_state='V', updated_at=timezone.now())
    code, out, err = to_remote(library, location2, '--delete-source')
    assert code == 0, out + err
    assert object_count(aws, library) == 0 and len(quarantined(aws, library)) == 12
    assert not Task.objects.filter(library=library, type='migrate_from_originals').exists()
    assert deep_fsck(library).problem_count() == 0


@pytest.mark.django_db
def test_a_recorded_old_location_that_is_gone_stops_the_run_until_it_is_restored_or_abandoned(aws, remote_lib,
                                                                                            location2):
    library, location = remote_lib
    killed_after_repoint(library, location2)
    old_id = location.id
    location.delete()
    before, snap = keys(aws), full_snapshot()
    code, out, err = to_remote(library, location2, '--delete-source')
    assert code == 1 and 'no longer exists' in err and '--abandon-old-location' in err
    assert keys(aws) == before and full_snapshot() == snap

    code, out, err = migrate(library, '--to', str(location2.id), '--abandon-old-location')
    assert code == 1 and '--yes' in err
    code, out, err = migrate(library, '--to', str(location2.id), '--yes')
    assert code == 1 and '--abandon-old-location' in err
    assert full_snapshot() == snap

    code, out, err = migrate(library, '--to', str(location2.id), '--abandon-old-location', '--yes')
    assert code == 0, out + err
    assert 'WARNING' in out
    assert not Task.objects.filter(library=library, type__in=('migrate_from_originals', 'migrate_from_derivatives'))
    assert object_count(aws, library) == 12 and not quarantined(aws, library)  # the old bucket was not touched
    assert not StorageLocation.objects.filter(pk=old_id).exists()


@pytest.mark.django_db
def test_a_recorded_old_location_whose_credentials_fail_stops_the_run(aws, remote_lib, location2):
    library, location = remote_lib
    killed_after_repoint(library, location2)
    import photonix.storage.migrate as migrate_module
    real = migrate_module.get_backend

    def get_backend_(loc):
        if loc.id == location.id:
            raise ClientError({'Error': {'Code': 'InvalidAccessKeyId', 'Message': 'bad key'}}, 'HeadObject')
        return real(loc)

    before = keys(aws)
    with mock.patch.object(migrate_module, 'get_backend', get_backend_):
        code, out, err = to_remote(library, location2, '--delete-source')
    assert code == 1 and location.name in err and 'cannot be used' in err and '--abandon-old-location' in err
    assert keys(aws) == before
    assert Task.objects.filter(library=library, type='migrate_from_originals').exists()


@pytest.mark.django_db
def test_a_provider_error_anywhere_is_a_command_error(aws, tmp_path):
    library, store = make_local_library(tmp_path)
    error = ClientError({'Error': {'Code': 'AccessDenied', 'Message': 'no'}}, 'PutObject')
    with mock.patch.object(Migrator, '_prepare_remote', side_effect=error):
        code, out, err = to_remote(library, make_location())
    assert code == 1 and 'Migration stopped' in err and 'AccessDenied' in err
    assert set(PhotoFile.objects.values_list('storage_state', flat=True)) == {'L'}


# --- B4: target directories --------------------------------------------------------------------------------

@pytest.mark.django_db
def test_remote_to_local_refuses_directories_that_belong_to_something_else(aws, remote_lib, tmp_path):
    library, _ = remote_lib
    other = LibraryFactory()
    other_dir = tmp_path / 'other-library'
    other_dir.mkdir()
    LibraryPath.objects.create(library=other, type='St', backend_type='Lo', path=str(other_dir))
    refused = [
        tmp_path / 'cache' / 'thumbnails' / 'x',   # inside THUMBNAIL_ROOT
        tmp_path / 'cache',                         # CACHE_DIR (contains THUMBNAIL_ROOT)
        tmp_path / 'scratch',                       # SCRATCH_DIR
        tmp_path / 'scratch' / 'new',
        tmp_path / 'raw-processed' / 'sub',         # PHOTO_RAW_PROCESSED_DIR
        other_dir, other_dir / 'sub',               # another library's folder
        tmp_path,                                   # contains all of them
    ]
    snap = full_snapshot()
    for directory in refused:
        code, out, err = migrate(library, '--to', f'local:{directory}')
        assert code == 1 and 'overlaps' in err, (directory, out, err)
    assert not (tmp_path / 'scratch' / 'new').exists() and not (tmp_path / 'cache' / 'thumbnails' / 'x').exists()
    assert not (other_dir / 'sub').exists()
    assert full_snapshot() == snap
    code, out, err = migrate(library, '--to', f'local:{tmp_path / "fine"}')
    assert code == 0, out + err


# --- B5: purging what a migration left in a location -----------------------------------------------------------------

@pytest.mark.django_db
def test_the_quarantine_a_move_to_local_left_is_purged_with_location(aws, remote_lib, tmp_path):
    library, location = remote_lib
    code, out, err = migrate(library, '--to', f'local:{tmp_path / "restored"}', '--delete-source')
    assert code == 0, out + err
    assert len(quarantined(aws, library)) == 12
    code, out, err = run('storage_fsck', str(library.id), '--purge-quarantine-older-than', '30')
    assert code == 1 and 'no object storage' in err  # the library is local now
    code, out, err = run('storage_fsck', str(library.id), '--location', str(location.id))
    assert code == 1 and '--purge-quarantine-older-than' in err
    future = timezone.now() + timedelta(days=40)
    args = ('storage_fsck', str(library.id), '--location', location.name, '--purge-quarantine-older-than', '30')
    code, out, err = run(*args)  # too young
    assert code == 0 and 'would permanently delete 0' in out
    with mock.patch('django.utils.timezone.now', return_value=future):
        code, out, err = run(*args)
        assert code == 0 and 'would permanently delete 12' in out, out + err
        assert len(quarantined(aws, library)) == 12
        code, out, err = run(*args, '--yes')
        assert code == 0 and 'deleted 12' in out, out + err
    assert quarantined(aws, library) == []


@pytest.mark.django_db
def test_the_quarantine_a_move_to_another_location_left_is_purged_with_location(aws, remote_lib, location2):
    library, location = remote_lib
    code, out, err = to_remote(library, location2, '--delete-source')
    assert code == 0, out + err
    assert len(quarantined(aws, library)) == 12
    future = timezone.now() + timedelta(days=40)
    with mock.patch('django.utils.timezone.now', return_value=future):
        # The library's own locations hold no quarantine
        code, out, err = run('storage_fsck', str(library.id), '--purge-quarantine-older-than', '30', '--yes')
        assert code == 0 and 'deleted 0' in out
        assert len(quarantined(aws, library)) == 12
        code, out, err = run('storage_fsck', str(library.id), '--location', str(location.id),
                             '--purge-quarantine-older-than', '30', '--yes')
        assert code == 0 and 'deleted 12' in out, out + err
    assert quarantined(aws, library) == []
    assert deep_fsck(library).problem_count() == 0


# --- B6: delete later --------------------------------------------------------------------------------------------------

@pytest.mark.django_db
def test_a_cleared_source_path_is_skipped_and_the_sources_are_found_without_task_queries(aws, tmp_path):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    library, store = make_local_library(tmp_path)
    location = make_location()
    to_remote(library, location)
    kept = PhotoFile.objects.get(path__endswith='tree.jpg')
    PhotoFile.objects.filter(pk=kept.pk).update(migration_source_path='')
    migrator = Migrator(library, target_location=location, delete_source=True)
    with CaptureQueriesContext(connection) as queries:
        migrator._delete_earlier_sources()
    assert not [q for q in queries.captured_queries if q['sql'].startswith('SELECT "photos_task"')]
    assert migrator.report.sources_deleted == 2
    assert (store / 'tree.jpg').exists() and not (store / 'snow.jpg').exists()


@pytest.mark.django_db
def test_delete_later_keeps_the_source_of_an_object_that_is_gone_from_the_bucket(aws, tmp_path):
    # C1: without the HEAD of the object a source would be removed although its original is not stored
    library, store = make_local_library(tmp_path)
    location = make_location()
    assert to_remote(library, location)[0] == 0
    gone = PhotoFile.objects.get(path__endswith='tree.jpg')
    get_backend(location).delete(object_key(library.id, 'originals', gone.id))
    code, out, err = to_remote(library, location, '--delete-source')
    assert code == 0, out + err
    assert 'Sources removed: 2; kept: 1' in out
    assert (store / 'tree.jpg').exists()


# --- B7, B8, B9, B10: remote to remote details ----------------------------------------------------------------

@pytest.mark.django_db
def test_a_multipart_original_is_downloaded_once_per_run_not_once_per_check(aws, remote_lib, location2, multipart):
    library, location = remote_lib
    calls = []
    real = Migrator._verify_original

    def counting(self, pf, key, multipart):
        calls.append(key)
        return real(self, pf, key, multipart)

    with mock.patch.object(Migrator, '_verify_original', counting):
        code, out, err = to_remote(library, location2, '--delete-source')
    assert code == 0, out + err
    assert len(calls) == 3  # the copy, then the repair pass, phase 1 and phase 2 only HEAD
    assert object_count(aws, library) == 0 and len(quarantined(aws, library)) == 12
    assert deep_fsck(library).problem_count() == 0


@pytest.mark.django_db
def test_the_repair_pass_only_checks_rows_changed_since_the_repoint(aws, remote_lib, location2):
    library, location = remote_lib
    killed_after_repoint(library, location2)
    repointed = Task.objects.get(library=library, type='migrate_from_originals').created_at
    fresh = PhotoFile.objects.get(path__endswith='snow.jpg')
    PhotoFile.objects.exclude(pk=fresh.pk).update(updated_at=repointed - timedelta(days=1))
    visited = []
    real = Migrator._copy_row

    def spy(self, pf, repair=False):
        visited.append(pf.id)
        return real(self, pf, repair)

    with mock.patch.object(Migrator, '_copy_row', spy):
        code, out, err = to_remote(library, location2)
    assert code == 0, out + err
    assert visited == [fresh.id]


@pytest.mark.django_db
def test_remote_to_remote_refuses_derivatives_that_differ_in_encryption_from_the_originals(aws, source):
    library = LibraryFactory()
    a = make_location(name='a', prefix='a/')
    b = make_location(name='b', prefix='b/', encrypted=False)
    call_command('attach_library_storage', str(library.id), '--originals', str(a.id), '--derivatives', str(b.id),
                 stdout=io.StringIO())
    library.refresh_from_db()
    make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    run_pipeline()
    sweep_spool()
    target = make_location(name='target', prefix='t/')
    before, snap = keys(aws), full_snapshot()
    code, out, err = to_remote(library, target, '--delete-source')
    assert code == 1 and 'encrypted' in err
    assert keys(aws) == before and full_snapshot() == snap


@pytest.mark.django_db
def test_a_canary_that_cannot_be_deleted_is_reported_with_its_key(aws, remote_lib, location2):
    library, _ = remote_lib
    real = S3Backend.delete

    def delete(self, key):
        if 'migrate-canary-' in key:
            raise RuntimeError('no delete today')
        return real(self, key)

    with mock.patch.object(S3Backend, 'delete', delete):
        code, out, err = to_remote(library, location2)
    assert code == 0, out + err
    left = [k for k in keys(aws) if 'migrate-canary-' in k]
    assert left
    for found in left:
        assert found.split('second/', 1)[-1] in out
    assert 'remove it by hand' in out and location2.name in out
    assert 'orphan' not in out


@pytest.mark.django_db
def test_a_long_transfer_keeps_its_staging_directory_out_of_the_leftover_pruner(aws, remote_lib, location2):
    library, _ = remote_lib
    import photonix.storage.migrate as migrate_module
    real = S3Backend.put_file
    seen = []

    def slow(self, local_path, key):
        if os.path.basename(local_path) != 'object' or self.prefix != 'second/':
            return real(self, local_path, key)
        workdir = os.path.dirname(local_path)
        old = time.time() - 7200  # as if the upload had been running for two hours
        os.utime(workdir, (old, old))
        os.utime(local_path, (old, old))
        time.sleep(0.4)
        prune_fetch_leftovers()
        seen.append(os.path.isdir(workdir))
        return real(self, local_path, key)

    with mock.patch.object(migrate_module, 'KEEPALIVE_SECONDS', 0.05), mock.patch.object(S3Backend, 'put_file', slow):
        code, out, err = to_remote(library, location2)
    assert code == 0, out + err
    assert seen and all(seen)


# --- C: tests that pin the guards -------------------------------------------------------------------------------------------

@pytest.mark.django_db
def test_remote_to_local_does_not_adopt_a_file_that_is_another_rows_spool(aws, remote_lib, tmp_path):
    # C2
    library, _ = remote_lib
    target = tmp_path / 'restored'
    pf = PhotoFile.objects.get(path__endswith='tree.jpg')
    existing = target / pf.path
    existing.parent.mkdir(parents=True)
    shutil.copy2(PHOTOS_DIR / 'tree.jpg', existing)
    other = LibraryFactory()
    PhotoFile.objects.create(photo=Photo.objects.create(library=other), path='2020/01/01/other.jpg',
                             spool_path=str(existing), storage_state='U', sha256=pf.sha256, bytes=pf.bytes,
                             mimetype='image/jpeg', file_modified_at=pf.file_modified_at)
    code, out, err = migrate(library, '--to', f'local:{target}')
    assert code == 0, out + err
    pf.refresh_from_db()
    assert pf.path == str(existing).replace('.jpg', '_1.jpg') and sha(pf.path) == pf.sha256
    assert sha(existing) == sha(PHOTOS_DIR / 'tree.jpg')


@pytest.mark.django_db
def test_remote_to_remote_a_garbled_copy_is_not_accepted_and_nothing_moves(aws, remote_lib, location2, multipart):
    # C3
    library, location = remote_lib
    victim = PhotoFile.objects.get(path__endswith='snow.jpg')
    bad_key = object_key(library.id, 'originals', victim.id)
    real = S3Backend.put_file

    def garbled(self, local_path, key):
        if self.prefix == 'second/' and key == bad_key:
            data = bytearray(Path(local_path).read_bytes())
            data[-1] ^= 0xFF
            junk = local_path + '.junk'
            Path(junk).write_bytes(bytes(data))
            return real(self, junk, key)
        return real(self, local_path, key)

    with mock.patch.object(S3Backend, 'put_file', garbled):
        code, out, err = to_remote(library, location2, '--delete-source')
    assert code == 1, out + err
    assert library_locations(library)[0].id == location.id  # not repointed
    assert quarantined(aws, library) == [] and object_count(aws, library) == 12


@pytest.mark.django_db
def test_remote_to_remote_a_derivative_of_the_right_size_but_wrong_bytes_is_copied_again(aws, remote_lib, location2,
                                                                                         settings):
    # C5
    library, location = remote_lib
    pf = PhotoFile.objects.get(path__endswith='tree.jpg')
    old, new = get_backend(location), get_backend(location2)
    junk = {}
    for size in settings.THUMBNAIL_SIZES:
        key = object_key(library.id, 'derived', pf.id, size)
        info = old.head(key)
        aws.put_object(Bucket=BUCKET, Key=f'second/{key}', Body=b'x' * info.size)
        junk[key] = info
    code, out, err = to_remote(library, location2)
    assert code == 0, out + err
    for key, info in junk.items():
        assert new.head(key).etag == info.etag


@pytest.mark.django_db
def test_remote_to_remote_a_same_size_junk_original_with_a_multipart_etag_is_found_by_its_hash(
        aws, remote_lib, location2, multipart, tmp_path):
    # C6: ETags cannot be compared, so only the download and hash tells it from the real thing
    library, location = remote_lib
    killed_after_repoint(library, location2)
    from photonix.storage import backends
    backends._backends.clear()
    pf = PhotoFile.objects.get(path__endswith='snow.jpg')
    key = object_key(library.id, 'originals', pf.id)
    junk = tmp_path / 'junk'
    junk.write_bytes(b'x' * pf.stored_bytes)
    get_backend(location2).put_file(str(junk), key)
    assert '-' in get_backend(location2).head(key).etag
    code, out, err = to_remote(library, location2)
    assert code == 0, out + err
    report = deep_fsck(library)
    assert report.problem_count() == 0, report.found


@pytest.mark.django_db
def test_remote_to_remote_refuses_another_spelling_of_the_derivatives_location(aws, source):
    # C7
    library = LibraryFactory()
    a = make_location(name='a', prefix='a/')
    b = make_location(name='b', prefix='b/')
    call_command('attach_library_storage', str(library.id), '--originals', str(a.id), '--derivatives', str(b.id),
                 stdout=io.StringIO())
    library.refresh_from_db()
    make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    run_pipeline()
    sweep_spool()
    alias = make_location(name='alias of b', prefix='b/', endpoint_url='https://s3.us-east-1.amazonaws.com')
    before, snap = keys(aws), full_snapshot()
    code, out, err = to_remote(library, alias, '--delete-source')
    assert code == 1 and 'same storage' in err, out + err
    assert keys(aws) == before and full_snapshot() == snap


@pytest.mark.django_db
def test_phase_two_looks_again_before_an_old_object_is_moved(aws, remote_lib, location2):
    # C4: the copy disappears between the two looks; that row's old objects stay
    library, location = remote_lib
    victim = {}
    real = Migrator._row_copy_verified

    def wrapper(self, pf, head_only=False):
        if head_only and not victim:
            victim['pf'] = pf
            self._dst.delete(object_key(library.id, 'originals', pf.id))
        return real(self, pf, head_only=head_only)

    with mock.patch.object(Migrator, '_row_copy_verified', wrapper):
        code, out, err = to_remote(library, location2, '--delete-source')
    assert code == 1
    old = get_backend(location)
    assert old.head(object_key(library.id, 'originals', victim['pf'].id)) is not None
    assert not [k for k in quarantined(aws, library) if str(victim['pf'].id) in k]
    assert Task.objects.filter(library=library, type='migrate_from_originals').exists()


@pytest.mark.django_db
def test_backout_leaves_a_file_with_one_changed_byte_alone(aws, tmp_path):
    # C8: same size, different bytes
    library, store, location, spooled = spooled_row(tmp_path)
    data = bytearray(Path(spooled.spool_path).read_bytes())
    data[len(data) // 2] ^= 0x01
    Path(spooled.spool_path).write_bytes(bytes(data))
    code, out, err = migrate(library, '--to', 'local')
    assert code == 1 and 'not the bytes that were recorded' in out
    spooled.refresh_from_db()
    assert spooled.storage_state == 'S' and spooled.migration_owned


@pytest.mark.django_db
def test_remote_to_local_does_not_adopt_a_file_of_the_same_size_and_other_bytes(aws, remote_lib, tmp_path):
    # C9
    library, _ = remote_lib
    target = tmp_path / 'restored'
    pf = PhotoFile.objects.get(path__endswith='tree.jpg')
    existing = target / pf.path
    existing.parent.mkdir(parents=True)
    data = bytearray((PHOTOS_DIR / 'tree.jpg').read_bytes())
    data[100] ^= 0x01
    existing.write_bytes(bytes(data))
    code, out, err = migrate(library, '--to', f'local:{target}')
    assert code == 0, out + err
    pf.refresh_from_db()
    assert pf.path == str(existing).replace('.jpg', '_1.jpg') and sha(pf.path) == pf.sha256
    assert existing.read_bytes() == bytes(data)


@pytest.mark.django_db
def test_remote_to_local_never_adopts_through_a_symlink(aws, remote_lib, tmp_path):
    # C10: a link to identical bytes outside the target, and one that stays inside it
    library, _ = remote_lib
    target = tmp_path / 'restored'
    outside = tmp_path / 'outside'
    outside.mkdir()
    shutil.copy2(PHOTOS_DIR / 'tree.jpg', outside / 'tree.jpg')
    target.mkdir()
    shutil.copy2(PHOTOS_DIR / 'snow.jpg', target / 'inside-real.jpg')
    tree_row = PhotoFile.objects.get(path__endswith='tree.jpg')
    snow_row = PhotoFile.objects.get(path__endswith='snow.jpg')
    for row, real in ((tree_row, outside / 'tree.jpg'), (snow_row, target / 'inside-real.jpg')):
        link = target / row.path
        link.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(real, link)
    before = tree(outside)
    code, out, err = migrate(library, '--to', f'local:{target}')
    assert code == 0, out + err
    assert tree(outside) == before and (outside / 'tree.jpg').read_bytes() == (PHOTOS_DIR / 'tree.jpg').read_bytes()
    for row in (tree_row, snow_row):
        row.refresh_from_db()
        assert row.storage_state == 'L' and not os.path.islink(row.path) and row.path.endswith('_1.jpg')
        assert row.path.startswith(str(target) + os.sep) and sha(row.path) == row.sha256


@pytest.mark.django_db
def test_remote_to_local_writes_nothing_outside_the_target_when_a_parent_is_a_link(aws, remote_lib, tmp_path):
    # C10: a destination whose directory is a link to the outside (a race the up-front check cannot see)
    library, _ = remote_lib
    target = tmp_path / 'restored'
    outside = tmp_path / 'outside'
    outside.mkdir()
    shutil.copy2(PHOTOS_DIR / 'tree.jpg', outside / 'tree.jpg')  # identical bytes: tempting to adopt
    target.mkdir()
    os.symlink(outside, target / 'link')
    import photonix.storage.migrate as migrate_module
    real = migrate_module.safe_destination
    pf = PhotoFile.objects.get(path__endswith='tree.jpg')

    def through_the_link(root, logical, photo_file_id):
        if photo_file_id == pf.id:
            return str(target / 'link' / 'tree.jpg'), False
        return real(root, logical, photo_file_id)

    with mock.patch.object(migrate_module, 'safe_destination', through_the_link):
        code, out, err = migrate(library, '--to', f'local:{target}')
    assert code == 1  # that file failed, the others were restored
    assert tree(outside) == ['tree.jpg']
    pf.refresh_from_db()
    assert pf.storage_state == 'V'


@pytest.mark.django_db
def test_remote_to_local_fsyncs_the_file_and_its_directories_before_the_flip(aws, remote_lib, tmp_path):
    # C11
    library, _ = remote_lib
    target = tmp_path / 'restored'
    root = os.path.realpath(target)
    problems, flips = [], []
    real = Migrator._flip_to_local

    def flip(self, pf, path):
        flips.append(path)
        if path not in seen:
            problems.append(f'{path} not fsynced before the flip')
        problems.extend(f'directory {d} not fsynced' for d in parents_up_to(path, root) if d not in seen)
        if not [p for p in seen if '/.photonix-migrate-' in p and p.endswith('/file')]:
            problems.append('the staged file was not fsynced')
        return real(self, pf, path)

    with record_fsyncs() as seen, mock.patch.object(Migrator, '_flip_to_local', flip):
        code, out, err = migrate(library, '--to', f'local:{target}')
    assert code == 0, out + err
    assert len(flips) == 3 and not problems, problems


@pytest.mark.django_db
def test_remote_to_local_fsyncs_the_file_and_its_directories_before_the_object_is_quarantined(aws, remote_lib,
                                                                                              tmp_path):
    # C11
    library, _ = remote_lib
    target = tmp_path / 'restored'
    root = os.path.realpath(target)
    problems, checked = [], set()
    real_delete = Migrator._delete_restored_objects
    import photonix.storage.migrate as migrate_module
    real_quarantine = migrate_module._quarantine_object

    def delete_restored(self, *args):
        seen.clear()  # only what the deletion step itself syncs counts
        return real_delete(self, *args)

    def quarantine(backend, lib, key, now):
        match = re.search(r'/(?:originals|derived)/([0-9a-f-]{36})', key)
        pf = PhotoFile.objects.get(pk=match.group(1))
        checked.add(pf.id)
        if pf.path not in seen:
            problems.append(f'{pf.path} not fsynced')
        problems.extend(f'directory {d} not fsynced' for d in parents_up_to(pf.path, root) if d not in seen)
        return real_quarantine(backend, lib, key, now)

    with record_fsyncs() as seen, mock.patch.object(Migrator, '_delete_restored_objects', delete_restored), \
            mock.patch.object(migrate_module, '_quarantine_object', quarantine):
        code, out, err = migrate(library, '--to', f'local:{target}', '--delete-source')
    assert code == 0, out + err
    assert len(checked) == 3 and not problems, problems


def test_durable_sha256_fsyncs_the_file(tmp_path):
    from photonix.storage.migrate import _durable_sha256
    path = tmp_path / 'f'
    path.write_bytes(b'abc')
    with record_fsyncs() as seen:
        digest = _durable_sha256(str(path))
    assert digest == hashlib.sha256(b'abc').hexdigest() and str(path) in seen


# --- The watcher and download URLs, more --------------------------------------------------------------------------------------

def test_the_watcher_tolerates_a_watch_the_kernel_already_dropped():
    from photonix.photos.management.commands.watch_photos import add_watches, remove_watches

    class Gone:
        def __init__(self):
            self.n, self.tried = 0, []

        def add_watch(self, directory, mask):
            self.n += 1
            return self.n

        def rm_watch(self, watch):
            self.tried.append(watch)
            raise OSError(22, 'Invalid argument')

    inotify, watching = Gone(), {}
    add_watches(inotify, watching, '/photos', 'lib', ['/photos', '/photos/a', '/photos/b'])
    remove_watches(inotify, watching, {})
    assert inotify.tried == [1, 2, 3] and watching == {}


def test_the_watcher_matches_directories_below_a_library_path_only():
    from photonix.photos.management.commands.watch_photos import is_inside
    assert is_inside('/photos/a/b', '/photos') and is_inside('/photos', '/photos') and is_inside('/photos/a', '/photos/')
    assert not is_inside('/photos2/a', '/photos') and not is_inside('/photo', '/photos')


@pytest.mark.django_db
def test_download_url_does_not_treat_a_sibling_folder_as_inside_the_library(tmp_path):
    library, store = make_local_library(tmp_path, names=('tree.jpg',))
    sibling = tmp_path / 'photos2'
    sibling.mkdir()
    photo = Photo.objects.create(library=library)
    PhotoFile.objects.create(photo=photo, path=str(sibling / 'x.jpg'), mimetype='image/jpeg', bytes=1,
                             file_modified_at=timezone.now())
    assert photo.download_url == f'/download/{photo.id}/'


@pytest.mark.django_db
def test_earlier_local_sources_are_kept_when_the_old_copy_cleanup_did_not_complete(aws, remote_lib, location2,
                                                                                  tmp_path):
    library, location = remote_lib
    killed_after_repoint(library, location2)
    pf = PhotoFile.objects.get(path__endswith='tree.jpg')
    kept = tmp_path / 'earlier-source.jpg'
    shutil.copy2(PHOTOS_DIR / 'tree.jpg', kept)
    assert sha(kept) == pf.sha256
    PhotoFile.objects.filter(pk=pf.pk).update(migration_owned=True, migration_source_path=str(kept),
                                                updated_at=timezone.now() - timedelta(days=30))  # not re-copied by the repair pass
    # The new location holds an object of the right size with the wrong bytes: it passes HEAD, not the download
    aws.put_object(Bucket=BUCKET, Key=f'second/{object_key(library.id, "originals", pf.id)}',
                   Body=b'x' * pf.stored_bytes)
    code, out, err = to_remote(library, location2, '--delete-source')
    assert code == 1, out + err
    assert kept.exists()
    assert Task.objects.filter(library=library, type='migrate_from_originals').exists()
    assert object_count(aws, library) == 12 and not quarantined(aws, library)


# --- Remote to local without --delete-source, then a follow-up --delete-source run -------------------------

def _restore_plain(library, target):
    code, out, err = migrate(library, '--to', f'local:{target}')
    assert code == 0, out + err
    assert Task.objects.filter(library=library, type='migrate_from_originals').exists()
    assert f'--to local:{target.resolve()} --delete-source' in out
    return out


@pytest.mark.django_db
def test_a_plain_restore_then_a_delete_source_run_quarantines_every_old_object_and_clears_the_record(
        aws, remote_lib, tmp_path):
    library, location = remote_lib
    target = tmp_path / 'restored'
    _restore_plain(library, target)
    assert object_count(aws, library) == 12 and not quarantined(aws, library)

    code, out, err = migrate(library, '--to', f'local:{target}', '--delete-source')
    assert code == 0, out + err
    assert object_count(aws, library) == 0
    assert len(quarantined(aws, library)) == 12
    assert not Task.objects.filter(library=library, type__in=('migrate_from_originals', 'migrate_from_derivatives'))
    for pf in PhotoFile.objects.all():
        assert pf.storage_state == 'L' and os.path.getsize(pf.path) == pf.bytes and sha(pf.path) == pf.sha256
    # Nothing left to do, and the next run says so
    code, out, err = migrate(library, '--to', f'local:{target}', '--delete-source')
    assert code == 0 and 'nothing to move' in out
    # The old location can still be listed for the quarantine
    code, out, err = run('storage_fsck', str(library.id), '--location', str(location.id))
    assert 'no object storage' not in err


@pytest.mark.django_db
def test_a_plain_restore_then_plain_to_local_with_delete_source_works_too(aws, remote_lib, tmp_path):
    library, location = remote_lib
    _restore_plain(library, tmp_path / 'restored')
    code, out, err = migrate(library, '--to', 'local', '--delete-source')
    assert code == 0, out + err
    assert object_count(aws, library) == 0 and len(quarantined(aws, library)) == 12
    assert not Task.objects.filter(library=library, type='migrate_from_originals')


@pytest.mark.django_db
def test_a_plain_follow_up_run_changes_nothing(aws, remote_lib, tmp_path):
    library, location = remote_lib
    target = tmp_path / 'restored'
    _restore_plain(library, target)
    snap, before = full_snapshot(), keys(aws)
    code, out, err = migrate(library, '--to', f'local:{target}')
    assert code == 0 and '--delete-source' in out
    assert full_snapshot() == snap and keys(aws) == before


@pytest.mark.django_db
def test_a_restored_file_corrupted_in_between_keeps_its_object_and_the_record(aws, remote_lib, tmp_path):
    library, location = remote_lib
    target = tmp_path / 'restored'
    _restore_plain(library, target)
    tampered = PhotoFile.objects.get(path__endswith='tree.jpg')
    data = bytearray(Path(tampered.path).read_bytes())
    data[-1] ^= 0xFF
    Path(tampered.path).write_bytes(bytes(data))

    code, out, err = migrate(library, '--to', f'local:{target}', '--delete-source')
    assert code == 1 and 'not the stored bytes' in out
    assert get_backend(location).head(object_key(library.id, 'originals', tampered.id)) is not None
    others = PhotoFile.objects.exclude(pk=tampered.pk)
    assert all(get_backend(location).head(object_key(library.id, 'originals', pf.id)) is None for pf in others)
    assert Task.objects.filter(library=library, type='migrate_from_originals').exists()
    # Fixing the file lets the next run finish
    Path(tampered.path).write_bytes(bytes(data[:-1]) + bytes([data[-1] ^ 0xFF]))
    code, out, err = migrate(library, '--to', f'local:{target}', '--delete-source')
    assert code == 0, out + err
    assert object_count(aws, library) == 0
    assert not Task.objects.filter(library=library, type='migrate_from_originals')


@pytest.mark.django_db
def test_a_missing_restored_file_keeps_its_object(aws, remote_lib, tmp_path):
    library, location = remote_lib
    target = tmp_path / 'restored'
    _restore_plain(library, target)
    gone = PhotoFile.objects.get(path__endswith='tree.jpg')
    os.unlink(gone.path)
    code, out, err = migrate(library, '--to', f'local:{target}', '--delete-source')
    assert code == 1 and 'missing' in out
    assert get_backend(location).head(object_key(library.id, 'originals', gone.id)) is not None


@pytest.mark.django_db
def test_a_recorded_location_that_is_gone_stops_the_delete_run_until_abandoned(aws, remote_lib, tmp_path):
    library, location = remote_lib
    target = tmp_path / 'restored'
    _restore_plain(library, target)
    location.delete()
    before, snap = keys(aws), full_snapshot()
    code, out, err = migrate(library, '--to', f'local:{target}', '--delete-source')
    assert code == 1 and 'no longer exists' in err and '--abandon-old-location' in err
    assert keys(aws) == before and full_snapshot() == snap

    code, out, err = migrate(library, '--to', f'local:{target}', '--abandon-old-location')
    assert code == 1 and '--yes' in err
    code, out, err = migrate(library, '--to', f'local:{target}', '--abandon-old-location', '--yes')
    assert code == 0, out + err
    assert 'WARNING' in out
    assert not Task.objects.filter(library=library, type__in=('migrate_from_originals', 'migrate_from_derivatives'))
    assert keys(aws) == before  # the bucket was not touched
    assert all(os.path.isfile(p) for p in PhotoFile.objects.values_list('path', flat=True))


@pytest.mark.django_db
def test_moving_to_remote_again_is_refused_while_old_objects_are_recorded(aws, remote_lib, location2, tmp_path):
    library, location = remote_lib
    _restore_plain(library, tmp_path / 'restored')
    snap, before = full_snapshot(), keys(aws)
    code, out, err = to_remote(library, location2)
    assert code == 1 and '--delete-source' in err and '--abandon-old-location' in err
    assert full_snapshot() == snap and keys(aws) == before
    # Forgetting the old objects lifts the refusal
    code, out, err = migrate(library, '--to', str(location2.id), '--abandon-old-location', '--yes')
    assert code == 0, out + err


@pytest.mark.django_db
def test_a_delete_source_restore_leaves_no_record_and_deep_fsck_of_the_old_bucket_is_clean(aws, remote_lib, tmp_path):
    library, location = remote_lib
    code, out, err = migrate(library, '--to', f'local:{tmp_path / "restored"}', '--delete-source')
    assert code == 0, out + err
    assert not Task.objects.filter(library=library, type__in=('migrate_from_originals', 'migrate_from_derivatives'))


@pytest.mark.django_db
def test_deep_fsck_stays_clean_until_the_delete_source_run(aws, remote_lib, tmp_path):
    library, location = remote_lib
    # Remote -> local with the library kept remote by the finishing step being skipped: rows are L,
    # objects and manifest still there; fsck must not call them problems
    target = tmp_path / 'restored'
    with mock.patch.object(Migrator, '_finish_local_paths'):
        assert migrate(library, '--to', f'local:{target}')[0] == 0
    assert deep_fsck(library).problem_count() == 0
