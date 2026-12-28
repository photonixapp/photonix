import hashlib
import io
import os
import shutil
import threading
import time
from pathlib import Path
from unittest import mock

import boto3
import pytest
from django.core.management import call_command
from django.utils import timezone
from moto import mock_aws

from photonix.photos.models import Photo, PhotoFile, Task
from photonix.photos.utils.organise import import_photos_to_remote_library
from photonix.photos.utils.raw import ensure_raw_processing_tasks, process_raw_tasks
from photonix.photos.utils.tasks import requeue_stuck_tasks
from photonix.photos.utils.thumbnails import THUMBNAILER_VERSION, process_generate_thumbnails_tasks
from photonix.storage import crypto
from photonix.storage.backends import get_backend
from photonix.storage.library import (UploadVerificationError, library_locations, object_key,
                                       process_store_original_task, sha256_file, store_original,
                                       sweep_spool)
from photonix.storage import library as storage_library

from .factories import LibraryFactory
from .test_raw_processing import build_synthetic_dng
from .test_storage_setup import ACCESS_KEY, BUCKET, make_location


PHOTOS_DIR = Path(__file__).parent / 'photos'


@pytest.fixture(autouse=True)
def clear_crypto_caches():
    crypto.clear_caches()
    yield
    crypto.clear_caches()


@pytest.fixture
def aws(monkeypatch):
    for name in list(os.environ):
        if name.startswith('AWS_'):
            monkeypatch.delenv(name)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-east-1')
    with mock_aws():
        client = boto3.client('s3', region_name='us-east-1')
        client.create_bucket(Bucket=BUCKET)
        yield client


def attach(encrypted=True):
    library = LibraryFactory()
    location = make_location(encrypted=encrypted)
    call_command('attach_library_storage', str(library.id), '--originals', str(location.id),
                 stdout=io.StringIO())
    library.refresh_from_db()
    return library, location


@pytest.fixture(autouse=True)
def reset_backoff():
    storage_library.reset_sweep_backoff()
    yield
    storage_library.reset_sweep_backoff()


@pytest.fixture
def source(tmp_path):
    directory = tmp_path / 'source'
    directory.mkdir()
    return directory


def make_jpeg(directory, name='tree.jpg', source_name='tree.jpg'):
    shutil.copy2(PHOTOS_DIR / source_name, directory / name)
    return directory / name


def _local_photo(library):
    return Photo.objects.create(library=library)


def run_stores():
    for task in Task.objects.filter(type='store_original', status='P'):
        process_store_original_task(task.subject_id, task)


def run_pipeline():
    run_stores()
    ensure_raw_processing_tasks()
    process_raw_tasks()
    process_generate_thumbnails_tasks()


def keys(aws_client):
    return sorted(o['Key'] for o in aws_client.list_objects_v2(Bucket=BUCKET).get('Contents', []))


def photo_file_for(library, name):
    return PhotoFile.objects.get(photo__library=library, path__endswith=name)


# --- End to end -------------------------------------------------------------

@pytest.mark.django_db
def test_jpeg_and_raw_end_to_end_leave_one_original_and_three_derivatives_each(aws, source):
    library, location = attach()
    jpeg = make_jpeg(source)
    raw = source / 'synthetic.dng'
    build_synthetic_dng(str(raw))
    original_bytes = {jpeg.name: jpeg.read_bytes(), raw.name: raw.read_bytes()}

    imported, duplicates, bad = import_photos_to_remote_library(str(source), library, delete_after_import=True)
    assert (imported, duplicates, bad) == (2, 0, 0)
    assert set(PhotoFile.objects.values_list('storage_state', flat=True)) == {'S'}
    # The files are still where they were: nothing is deleted before V
    assert jpeg.exists() and raw.exists()

    run_pipeline()

    jpeg_file = photo_file_for(library, 'tree.jpg')
    raw_file = photo_file_for(library, 'synthetic.dng')
    for photo_file in (jpeg_file, raw_file):
        assert photo_file.storage_state == 'V'
        assert photo_file.derivatives_stored_version == THUMBNAILER_VERSION
        assert photo_file.sha256 == hashlib.sha256(original_bytes[os.path.basename(photo_file.path)]).hexdigest()
        # The logical path is a date layout, never an absolute path
        assert not photo_file.path.startswith('/') and photo_file.path.count('/') == 3

    all_keys = keys(aws)
    assert len(all_keys) == 8
    for photo_file in (jpeg_file, raw_file):
        assert f'{library.id}/originals/{photo_file.id}.age' in all_keys
        derived = [k for k in all_keys if k.startswith(f'{library.id}/derived/{photo_file.id}/')]
        assert sorted(os.path.basename(k) for k in derived) == [
            '1920x1920_contain_q75.jpg.age', '256x256_cover_q50.jpg.age', '3840x3840_contain_q75.jpg.age']
    # Every object is a post-quantum age file with no file name in its key
    workdir = source.parent / 'dl'
    workdir.mkdir()
    backend = get_backend(location)
    for key in all_keys:
        assert 'tree' not in key and 'synthetic' not in key
        backend.get_to_file(key, str(workdir / 'obj'))
        header = crypto.inspect_file(str(workdir / 'obj'))
        assert header['postquantum'] == 'yes'

    # The stored original decrypts to the exact source bytes
    for photo_file, name in ((jpeg_file, 'tree.jpg'), (raw_file, 'synthetic.dng')):
        key = object_key(library.id, 'originals', photo_file.id)
        backend.get_to_file(key, str(workdir / 'obj'))
        crypto.decrypt_file(str(workdir / 'obj'), str(workdir / 'plain'), library)
        assert (workdir / 'plain').read_bytes() == original_bytes[name]
        assert photo_file.stored_bytes == backend.head(key).size

    # The spool sweep ran: no spool path, source deleted (flag set), raw JPEG gone
    assert sweep_spool() == 2
    for photo_file in PhotoFile.objects.all():
        assert photo_file.spool_path == ''
        assert not os.path.exists(photo_file.scratch_raw_path)
    assert not jpeg.exists() and not raw.exists()
    assert list(source.iterdir()) == []


@pytest.mark.django_db
def test_source_kept_without_the_flag_but_spool_cleared(aws, source):
    library, _ = attach()
    jpeg = make_jpeg(source)

    import_photos_to_remote_library(str(source), library)
    run_pipeline()
    assert sweep_spool() == 1

    photo_file = PhotoFile.objects.get()
    assert photo_file.storage_state == 'V' and photo_file.spool_path == ''
    assert jpeg.exists()


@pytest.mark.django_db
def test_nothing_is_swept_before_derivatives_are_stored(aws, source):
    library, _ = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)

    run_stores()
    assert PhotoFile.objects.get().storage_state == 'V'
    assert sweep_spool() == 0
    assert jpeg.exists() and PhotoFile.objects.get().spool_path == str(jpeg)

    ensure_raw_processing_tasks()
    process_generate_thumbnails_tasks()
    assert sweep_spool() == 1
    assert not jpeg.exists()


@pytest.mark.django_db
def test_sweep_never_touches_a_file_that_is_not_verified(aws, source):
    library, _ = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    ensure_raw_processing_tasks()
    process_generate_thumbnails_tasks()  # derivatives stored, original still in S
    photo_file = PhotoFile.objects.get()
    assert photo_file.storage_state == 'S'
    assert photo_file.derivatives_stored_version == THUMBNAILER_VERSION

    PhotoFile.objects.filter(pk=photo_file.pk).update(storage_state='S')
    assert sweep_spool() == 0
    assert jpeg.exists()


@pytest.mark.django_db
def test_sweep_never_touches_an_uploaded_but_unverified_file(aws, source):
    library, _ = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    run_pipeline()
    photo_file = PhotoFile.objects.get()
    # A real U row: the object is in the bucket at the right size and the
    # derivatives are stored, but nothing has confirmed the upload yet
    assert photo_file.derivatives_stored_version == THUMBNAILER_VERSION
    PhotoFile.objects.filter(pk=photo_file.pk).update(storage_state='U')
    assert len(keys(aws)) == 4

    assert sweep_spool() == 0
    assert jpeg.exists()
    assert PhotoFile.objects.get().spool_path == str(jpeg)


@pytest.mark.django_db
def test_sweep_skips_a_verified_file_with_a_pending_raw_task(aws, source):
    library, _ = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    run_pipeline()
    photo_file = PhotoFile.objects.get()
    assert photo_file.storage_state == 'V' and photo_file.derivatives_stored_version == THUMBNAILER_VERSION
    Task(type='process_raw', subject_id=photo_file.id, library=library).save()

    assert sweep_spool() == 0
    assert jpeg.exists()


@pytest.mark.django_db
def test_sweep_skips_a_verified_file_whose_object_has_the_wrong_size(aws, source):
    library, _ = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    run_pipeline()
    photo_file = PhotoFile.objects.get()
    PhotoFile.objects.filter(pk=photo_file.pk).update(stored_bytes=photo_file.stored_bytes + 1)

    assert sweep_spool() == 0
    assert jpeg.exists()
    assert PhotoFile.objects.get().spool_path == str(jpeg)


@pytest.mark.django_db
def test_sweep_keeps_a_replaced_file_and_releases_the_path(aws, source):
    library, _ = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    run_pipeline()
    # The same path now holds other bytes (a camera reusing a file name, a
    # second restore into the same folder): the original is verified, so the
    # new file is kept and the path is released
    jpeg.write_bytes(b'a different photograph')

    sweep_spool()
    assert jpeg.read_bytes() == b'a different photograph'
    assert PhotoFile.objects.get().spool_path == ''


@pytest.mark.django_db
def test_replaced_file_can_be_imported_after_the_sweep_released_the_path(aws, source):
    library, _ = attach()
    shutil.copy2(PHOTOS_DIR / 'tree.jpg', source / 'tree.jpg')
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    run_pipeline()
    # Replace with a different real photo at the same path
    shutil.copy2(PHOTOS_DIR / 'snow.jpg', source / 'tree.jpg')
    assert import_photos_to_remote_library(str(source), library, delete_after_import=True) == (0, 0, 1)
    sweep_spool()
    assert import_photos_to_remote_library(str(source), library, delete_after_import=True) == (1, 0, 0)
    assert PhotoFile.objects.count() == 2
    assert (source / 'tree.jpg').exists()


@pytest.mark.django_db
def test_sweep_skips_a_row_only_once_per_minute(aws, source):
    library, location = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    run_pipeline()
    photo_file = PhotoFile.objects.get()
    get_backend(location).delete(object_key(library.id, 'originals', photo_file.id))

    with mock.patch.object(storage_library, '_sweep_one', wraps=storage_library._sweep_one) as one:
        assert sweep_spool() == 0
        assert sweep_spool() == 0
        assert one.call_count == 1
        storage_library._sweep_skipped[photo_file.id] -= storage_library.SWEEP_RETRY_SECONDS + 1
        assert sweep_spool() == 0
        assert one.call_count == 2
    assert jpeg.exists()


@pytest.mark.django_db
def test_sweep_never_deletes_a_path_another_unstored_row_still_uses(aws, source):
    library, _ = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    run_pipeline()
    photo_file = PhotoFile.objects.get()
    PhotoFile.objects.create(
        photo=photo_file.photo, path='2020/01/01/other.jpg', file_modified_at=photo_file.file_modified_at,
        bytes=1, sha256='0' * 64, storage_state='S', spool_path=photo_file.spool_path)

    assert sweep_spool() == 0
    assert jpeg.exists()


@pytest.mark.django_db
def test_sweep_walks_past_more_than_a_batch_of_stuck_rows(aws, source):
    import uuid
    from django.utils import timezone

    library, _ = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    run_pipeline()
    photo_file = PhotoFile.objects.get()
    # 70 rows that sort before the real one and can never be swept (no object)
    for i in range(1, 71):
        PhotoFile.objects.create(
            id=uuid.UUID(int=i), photo=photo_file.photo, path=f'2020/01/01/stuck{i}.jpg',
            file_modified_at=timezone.now(), bytes=1, sha256=f'{i:064x}', storage_state='V',
            stored_bytes=10, spool_path=f'/nonexistent/stuck{i}.jpg', delete_source=True,
            derivatives_stored_version=THUMBNAILER_VERSION)

    assert sweep_spool(batch=64) == 1
    assert not jpeg.exists()
    assert PhotoFile.objects.get(pk=photo_file.pk).spool_path == ''
    assert PhotoFile.objects.filter(storage_state='V').exclude(spool_path='').count() == 70


@pytest.mark.django_db
def test_sweep_keeps_the_source_when_the_object_has_gone_missing(aws, source):
    library, location = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    run_pipeline()
    photo_file = PhotoFile.objects.get()
    get_backend(location).delete(object_key(library.id, 'originals', photo_file.id))

    assert sweep_spool() == 0
    assert jpeg.exists()
    assert PhotoFile.objects.get().spool_path == str(jpeg)


@pytest.mark.django_db
def test_duplicate_branch_never_deletes_another_librarys_unstored_source(aws, source, tmp_path):
    lib_a, _ = attach()
    lib_b, _ = attach()
    other = tmp_path / 'other'
    other.mkdir()
    make_jpeg(other)
    import_photos_to_remote_library(str(other), lib_a)
    run_stores()
    assert PhotoFile.objects.get(photo__library=lib_a).storage_state == 'V'
    # Library B imports X without the flag: its only copy is X
    x = make_jpeg(source)
    import_photos_to_remote_library(str(source), lib_b)
    pf_b = PhotoFile.objects.get(photo__library=lib_b)
    assert pf_b.storage_state == 'S' and pf_b.spool_path == str(x)

    import_photos_to_remote_library(str(source), lib_a, delete_after_import=True)
    assert x.exists()
    pf_b.refresh_from_db()
    assert pf_b.storage_state == 'S' and pf_b.spool_path == str(x)


@pytest.mark.django_db
def test_duplicate_branch_keeps_the_source_when_the_existing_object_is_gone(aws, source, tmp_path):
    library, location = attach()
    make_jpeg(source)
    other = tmp_path / 'other'
    other.mkdir()
    duplicate = make_jpeg(other, name='copy.jpg')
    import_photos_to_remote_library(str(source), library)
    run_stores()
    pf = PhotoFile.objects.get()
    get_backend(location).delete(object_key(library.id, 'originals', pf.id))

    import_photos_to_remote_library(str(other), library, delete_after_import=True)
    assert duplicate.exists()


@pytest.mark.django_db
def test_source_safe_to_delete_resolves_symlinks_and_rehashes(aws, source, tmp_path):
    library, _ = attach()
    x = make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    pf = PhotoFile.objects.get()
    link_dir = tmp_path / 'link'
    link_dir.symlink_to(source)

    assert not storage_library.source_safe_to_delete(str(link_dir / 'tree.jpg'), pf.sha256, pf.bytes)
    assert storage_library.source_safe_to_delete(str(link_dir / 'tree.jpg'), pf.sha256, pf.bytes, exclude_row_id=pf.pk)
    x.write_bytes(b'changed')
    assert not storage_library.source_safe_to_delete(str(x), pf.sha256, pf.bytes, exclude_row_id=pf.pk)


@pytest.mark.django_db
def test_delete_after_import_never_deletes_files_of_a_local_library(aws, source, tmp_path):
    library, _ = attach()
    local = LibraryFactory()
    x = make_jpeg(source)
    PhotoFile.objects.create(
        photo=_local_photo(local),
        path=str(x), file_modified_at=timezone.now(),
        bytes=x.stat().st_size, sha256=sha256_file(str(x)), storage_state='L')
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    run_pipeline()
    sweep_spool()
    assert x.exists()


@pytest.mark.django_db
@pytest.mark.parametrize('kind', ['symlink', 'hardlink'])
def test_delete_after_import_keeps_a_file_a_local_row_reaches_by_link(aws, source, tmp_path, kind):
    library, _ = attach()
    local = LibraryFactory()
    x = make_jpeg(source)
    links = tmp_path / 'links'
    links.mkdir()
    link = links / ('link.jpg' if kind == 'symlink' else 'hard.jpg')
    if kind == 'symlink':
        link.symlink_to(x)
    else:
        os.link(x, link)
    PhotoFile.objects.create(
        photo=_local_photo(local),
        path=str(link), file_modified_at=timezone.now(),
        bytes=x.stat().st_size, sha256='', storage_state='L')
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    run_pipeline()
    sweep_spool()
    assert x.exists()


# --- Duplicates and names ----------------------------------------------------

@pytest.mark.django_db
def test_same_bytes_twice_creates_one_photo_file(aws, source, tmp_path):
    library, _ = attach()
    make_jpeg(source)
    other = tmp_path / 'other'
    other.mkdir()
    make_jpeg(other, name='copy_of_tree.jpg')

    first = import_photos_to_remote_library(str(source), library)
    second = import_photos_to_remote_library(str(other), library)

    assert first == (1, 0, 0)
    assert second == (0, 1, 0)
    assert PhotoFile.objects.count() == 1
    assert Task.objects.filter(type='store_original').count() == 1
    assert (other / 'copy_of_tree.jpg').exists()


@pytest.mark.django_db
def test_duplicate_source_deleted_only_when_the_existing_copy_is_verified(aws, source, tmp_path):
    library, _ = attach()
    make_jpeg(source)
    other = tmp_path / 'other'
    other.mkdir()
    duplicate = make_jpeg(other, name='copy_of_tree.jpg')
    import_photos_to_remote_library(str(source), library)

    # The stored copy is only in S: the duplicate may be the only safe copy
    import_photos_to_remote_library(str(other), library, delete_after_import=True)
    assert duplicate.exists()

    run_stores()
    assert PhotoFile.objects.get().storage_state == 'V'
    import_photos_to_remote_library(str(other), library, delete_after_import=True)
    assert not duplicate.exists()
    assert (source / 'tree.jpg').exists()


@pytest.mark.django_db
def test_reimporting_the_spool_file_itself_never_deletes_it(aws, source):
    library, _ = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    run_stores()  # V, but the sweep has not run: spool_path is still this file

    import_photos_to_remote_library(str(source), library, delete_after_import=True)

    assert jpeg.exists()
    assert PhotoFile.objects.count() == 1


@pytest.mark.django_db
def test_different_files_with_the_same_name_and_date_get_a_new_logical_name(aws, source, tmp_path):
    library, _ = attach()
    make_jpeg(source, name='a.jpg', source_name='tree.jpg')
    other = tmp_path / 'other'
    other.mkdir()
    make_jpeg(other, name='a.jpg', source_name='tree.jpg')
    # Change one byte so the hashes differ; the date comes from the file's mtime/EXIF
    with open(other / 'a.jpg', 'ab') as f:
        f.write(b'\0')
    os.utime(other / 'a.jpg', (os.stat(source / 'a.jpg').st_atime, os.stat(source / 'a.jpg').st_mtime))

    import_photos_to_remote_library(str(source), library)
    import_photos_to_remote_library(str(other), library)

    paths = sorted(os.path.basename(p) for p in PhotoFile.objects.values_list('path', flat=True))
    assert paths == ['a.jpg', 'a_1.jpg']


@pytest.mark.django_db
def test_unsupported_file_is_counted_bad_and_leaves_no_rows(aws, source):
    library, _ = attach()
    (source / 'notes.txt').write_text('not a photo')

    assert import_photos_to_remote_library(str(source), library) == (0, 0, 1)
    assert PhotoFile.objects.count() == 0 and Photo.objects.count() == 0
    assert Task.objects.count() == 0


@pytest.mark.django_db
def test_importer_skips_a_path_that_is_the_unswept_source_of_other_bytes(aws, source):
    library, _ = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    jpeg.write_bytes(b'a different photograph')

    assert import_photos_to_remote_library(str(source), library, delete_after_import=True) == (0, 0, 1)
    assert PhotoFile.objects.count() == 1
    assert jpeg.read_bytes() == b'a different photograph'


@pytest.mark.django_db
def test_remote_import_takes_the_per_library_lock_for_each_file(aws, source):
    from photonix.photos.utils import organise

    library, _ = attach()
    make_jpeg(source, name='a.jpg')
    make_jpeg(source, name='b.jpg')
    taken = []
    real_lock = organise.Lock

    def spy(connection, name, **kwargs):
        taken.append(name)
        return real_lock(connection, name, **kwargs)

    with mock.patch.object(organise, 'Lock', side_effect=spy):
        import_photos_to_remote_library(str(source), library)

    assert taken == [f'remote_import_{library.id}'] * 2


@pytest.mark.django_db
def test_sequential_imports_give_distinct_logical_paths_and_one_row_per_content(aws, source, tmp_path):
    library, _ = attach()
    make_jpeg(source, name='a.jpg')
    other = tmp_path / 'other'
    other.mkdir()
    make_jpeg(other, name='a.jpg')
    with open(other / 'a.jpg', 'ab') as f:
        f.write(b'\0')
    os.utime(other / 'a.jpg', (os.stat(source / 'a.jpg').st_atime, os.stat(source / 'a.jpg').st_mtime))

    import_photos_to_remote_library(str(source), library)
    import_photos_to_remote_library(str(other), library)
    import_photos_to_remote_library(str(source), library)

    paths = list(PhotoFile.objects.values_list('path', flat=True))
    assert len(paths) == len(set(paths)) == 2


# --- Swept files and the raw pipeline -------------------------------------------

@pytest.mark.django_db
def test_jpeg_imported_after_its_raw_sibling_was_swept_still_completes(aws, source):
    import subprocess

    library, _ = attach()
    raw = source / 'pair.dng'
    build_synthetic_dng(str(raw))
    jpeg = make_jpeg(source, name='pair.jpg')
    for path in (raw, jpeg):
        subprocess.run(['exiftool', '-overwrite_original', '-CreateDate=2019:06:15 12:00:00', str(path)],
                       check=True, capture_output=True)
    pair = source.parent / 'pair'
    pair.mkdir()
    jpeg_in_pair = pair / 'pair.jpg'
    shutil.move(str(jpeg), str(jpeg_in_pair))

    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    run_pipeline()
    assert sweep_spool() == 1
    raw_file = PhotoFile.objects.get()
    assert raw_file.spool_path == '' and not raw.exists()

    import_photos_to_remote_library(str(pair), library, delete_after_import=True)
    assert Photo.objects.count() == 1 and PhotoFile.objects.count() == 2
    run_pipeline()
    run_pipeline()

    assert Task.objects.filter(status='F').count() == 0
    assert Task.objects.exclude(status='C').count() == Task.objects.filter(type='classify_images').exclude(status='C').count()
    jpeg_file = PhotoFile.objects.get(path__endswith='.jpg')
    assert jpeg_file.storage_state == 'V'
    assert jpeg_file.derivatives_stored_version == THUMBNAILER_VERSION
    assert sweep_spool() == 1
    assert not jpeg_in_pair.exists()
    assert PhotoFile.objects.exclude(spool_path='').count() == 0


# --- Failure handling --------------------------------------------------------

@pytest.mark.django_db
def test_failed_put_keeps_the_source_and_state_s_and_is_retried(aws, source):
    library, location = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    backend = get_backend(location)

    with mock.patch.object(backend, 'put_file', side_effect=IOError('connection reset')):
        run_stores()

    photo_file = PhotoFile.objects.get()
    assert photo_file.storage_state == 'S'
    assert photo_file.spool_path == str(jpeg) and jpeg.exists()
    task = Task.objects.get(type='store_original')
    assert task.status == 'F'
    assert keys(aws) == []
    # Nothing is swept, even with derivatives stored
    ensure_raw_processing_tasks()
    process_generate_thumbnails_tasks()
    assert sweep_spool() == 0 and jpeg.exists()

    requeue_stuck_tasks('store_original', age_hours=0)
    task.refresh_from_db()
    assert task.status == 'P'
    run_stores()
    assert PhotoFile.objects.get().storage_state == 'V'
    assert sweep_spool() == 1
    assert not jpeg.exists()


@pytest.mark.django_db
def test_size_mismatch_on_head_keeps_state_u_and_the_source(aws, source):
    library, location = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    backend = get_backend(location)
    real_head = backend.head

    def short_head(key):
        info = real_head(key)
        info.size -= 1
        return info

    with mock.patch.object(backend, 'head', side_effect=short_head):
        run_stores()
        ensure_raw_processing_tasks()
        process_generate_thumbnails_tasks()  # derivatives fail verification too
        assert sweep_spool() == 0

    photo_file = PhotoFile.objects.get()
    assert photo_file.storage_state == 'U'
    assert photo_file.stored_bytes == real_head(object_key(library.id, 'originals', photo_file.id)).size
    assert photo_file.derivatives_stored_version == 0
    assert photo_file.spool_path == str(jpeg) and jpeg.exists()
    assert Task.objects.get(type='store_original').status == 'F'

    # A later run re-checks the upload and, now that HEAD is right, verifies it
    requeue_stuck_tasks('store_original', age_hours=0)
    run_stores()
    assert PhotoFile.objects.get().storage_state == 'V'


@pytest.mark.django_db
def test_state_u_with_a_missing_object_uploads_again_from_the_spool(aws, source):
    library, location = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    photo_file = PhotoFile.objects.get()
    PhotoFile.objects.filter(pk=photo_file.pk).update(storage_state='U', stored_bytes=1234)

    store_original(photo_file)

    photo_file.refresh_from_db()
    assert photo_file.storage_state == 'V'
    assert photo_file.stored_bytes == get_backend(location).head(
        object_key(library.id, 'originals', photo_file.id)).size
    assert jpeg.exists()


@pytest.mark.django_db
def test_changed_or_missing_spool_file_fails_and_stays_s(aws, source):
    library, _ = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    photo_file = PhotoFile.objects.get()

    with open(jpeg, 'ab') as f:
        f.write(b'changed')
    with pytest.raises(Exception, match='changed since'):
        store_original(photo_file)
    jpeg.unlink()
    with pytest.raises(Exception, match='missing'):
        store_original(photo_file)

    assert PhotoFile.objects.get().storage_state == 'S'
    assert keys(aws) == []


@pytest.mark.django_db
def test_multipart_object_is_downloaded_and_hashed_before_v(aws, source):
    library, location = attach()
    make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    backend = get_backend(location)
    backend.multipart_threshold = 100  # force multipart and the full read-back
    photo_file = PhotoFile.objects.get()
    key = object_key(library.id, 'originals', photo_file.id)
    real_put = backend.put_file
    calls = []

    def corrupting_put(local_path, key_):
        info = real_put(local_path, key_)
        calls.append(key_)
        if len(calls) == 1:
            # Same size, different bytes: only a read-back can notice
            aws.put_object(Bucket=BUCKET, Key=backend.prefix + key_, Body=b'x' * info.size)
        return info

    with mock.patch.object(backend, 'put_file', side_effect=corrupting_put):
        with pytest.raises(UploadVerificationError, match='does not decrypt'):
            store_original(photo_file)
    assert PhotoFile.objects.get().storage_state == 'U'

    # The retry notices the bad object, uploads again and passes the read-back
    store_original(photo_file)
    assert PhotoFile.objects.get().storage_state == 'V'
    assert backend.head(key).size == PhotoFile.objects.get().stored_bytes


@pytest.mark.django_db
def test_verification_follows_how_the_object_was_uploaded_not_the_current_threshold(aws, source):
    library, location = attach()
    make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    backend = get_backend(location)
    backend.multipart_threshold = 100  # the upload is multipart
    photo_file = PhotoFile.objects.get()
    real_put = backend.put_file
    calls = []

    def corrupting_put(local_path, key_):
        info = real_put(local_path, key_)
        calls.append(key_)
        if len(calls) == 1:
            aws.put_object(Bucket=BUCKET, Key=backend.prefix + key_, Body=b'x' * info.size)
        return info

    with mock.patch.object(backend, 'put_file', side_effect=corrupting_put):
        with pytest.raises(UploadVerificationError):
            store_original(photo_file)
        row = PhotoFile.objects.get()
        assert row.storage_state == 'U' and row.stored_multipart is True

        backend.multipart_threshold = 1024 ** 3  # setting raised: HEAD size alone would now pass
        store_original(photo_file)

    # The object was still read back and found bad, then sent again (single PUT)
    assert len(calls) == 2
    row = PhotoFile.objects.get()
    assert row.storage_state == 'V' and row.stored_multipart is False
    key = object_key(library.id, 'originals', row.id)
    workdir = source.parent / 'dl'
    workdir.mkdir()
    backend.get_to_file(key, str(workdir / 'obj'))
    crypto.decrypt_file(str(workdir / 'obj'), str(workdir / 'plain'), library)
    assert sha256_file(str(workdir / 'plain')) == row.sha256


@pytest.mark.django_db
def test_bytes_uploaded_are_the_bytes_that_were_hashed(aws, source):
    library, location = attach()
    jpeg = make_jpeg(source)
    original = jpeg.read_bytes()
    import_photos_to_remote_library(str(source), library)
    photo_file = PhotoFile.objects.get()
    real_encrypt = crypto.encrypt_file

    def encrypt_after_source_changes(path, out, lib):
        # The source file is rewritten after the hash was taken: the encrypted
        # input must be the private copy, not the source
        assert path != str(jpeg)
        jpeg.write_bytes(b'changed during the upload')
        return real_encrypt(path, out, lib)

    with mock.patch.object(crypto, 'encrypt_file', side_effect=encrypt_after_source_changes):
        store_original(photo_file)

    key = object_key(library.id, 'originals', photo_file.id)
    workdir = source.parent / 'dl'
    workdir.mkdir()
    get_backend(location).get_to_file(key, str(workdir / 'obj'))
    crypto.decrypt_file(str(workdir / 'obj'), str(workdir / 'plain'), library)
    assert (workdir / 'plain').read_bytes() == original


@pytest.mark.django_db
def test_unencrypted_location_round_trip(aws, source):
    library, location = attach(encrypted=False)
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)

    run_pipeline()
    assert sweep_spool() == 1

    photo_file = PhotoFile.objects.get()
    assert photo_file.storage_state == 'V'
    key = object_key(library.id, 'originals', photo_file.id, encrypted=False)
    assert not key.endswith('.age')
    backend = get_backend(location)
    out = source.parent / 'plain'
    backend.get_to_file(key, str(out))
    assert sha256_file(str(out)) == photo_file.sha256
    assert not jpeg.exists()
    assert len([k for k in keys(aws) if '/derived/' in k]) == 3


# --- Raw tasks do not clobber upload progress ---------------------------------

@pytest.mark.django_db
def test_raw_conversion_does_not_write_back_a_stale_storage_state(aws, source):
    library, _ = attach()
    raw = source / 'synthetic.dng'
    build_synthetic_dng(str(raw))
    import_photos_to_remote_library(str(source), library)
    ensure_raw_processing_tasks()
    photo_file = PhotoFile.objects.get()
    from photonix.photos.utils import raw as raw_module

    real_generate = raw_module.generate_jpeg

    def generate_while_upload_finishes(path):
        # The upload completes while the conversion is running
        run_stores()
        return real_generate(path)

    with mock.patch.object(raw_module, 'generate_jpeg', side_effect=generate_while_upload_finishes):
        process_raw_tasks()

    photo_file.refresh_from_db()
    assert photo_file.storage_state == 'V'
    assert photo_file.raw_processed is True
    assert os.path.exists(photo_file.scratch_raw_path)
    assert photo_file.width and photo_file.height


# --- Local libraries are untouched ---------------------------------------------

@pytest.mark.django_db
def test_local_record_photo_is_unchanged(tmp_path):
    from photonix.photos.utils.db import record_photo

    library = LibraryFactory()
    path = make_jpeg(tmp_path)

    photo = record_photo(str(path), library)

    photo_file = photo.files.get()
    assert photo_file.path == str(path)
    assert photo_file.storage_state == 'L' and photo_file.spool_path == '' and photo_file.sha256 == ''
    assert photo_file.delete_source is False
    assert photo_file.bytes == path.stat().st_size
    assert photo_file.base_image_path == str(path)
    assert Task.objects.filter(type='store_original').count() == 0
    assert Task.objects.filter(type='ensure_raw_processed', subject_id=photo.id).count() == 1


@pytest.mark.django_db
def test_import_photos_command_refuses_the_flag_for_a_local_library(tmp_path):
    library = LibraryFactory()
    with pytest.raises(SystemExit):
        call_command('import_photos', str(tmp_path), '--library', str(library.id), '--delete-after-import')


@pytest.mark.django_db
def test_import_photos_command_refuses_abbreviated_options(tmp_path):
    from django.core.management.base import CommandError

    library = LibraryFactory()
    with pytest.raises((CommandError, SystemExit)):
        call_command('import_photos', str(tmp_path), '--library', str(library.id), '--delete')


@pytest.mark.django_db
def test_import_photos_command_imports_into_a_remote_library(aws, source):
    library, _ = attach()
    make_jpeg(source)

    call_command('import_photos', str(source), '--library', str(library.id), stdout=io.StringIO())

    assert PhotoFile.objects.get().storage_state == 'S'


# --- Processor ----------------------------------------------------------------

def test_storage_processor_worker_survives_bad_task(monkeypatch):
    from photonix.photos.management.commands import storage_processor

    class StubTask:
        subject_id = 'poisoned'
        id = 'stub-task-id'
        marked_failed = False

        def failed(self):
            self.marked_failed = True

    def raise_error(subject_id, task):
        raise ValueError('simulated failure')

    monkeypatch.setattr(storage_processor, 'process_store_original_task', raise_error)
    task = StubTask()
    thread = threading.Thread(target=storage_processor.worker, daemon=True)
    thread.start()
    storage_processor.q.put(task)
    deadline = time.time() + 10
    while storage_processor.q.unfinished_tasks and time.time() < deadline:
        time.sleep(0.05)
    assert storage_processor.q.unfinished_tasks == 0
    assert task.marked_failed
    storage_processor.q.put(None)
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_storage_processor_requeues_failed_uploads_after_an_hour(monkeypatch):
    from photonix.photos.management.commands import storage_processor

    calls = []

    def fake_requeue(task_type, **kwargs):
        calls.append((task_type, kwargs))
        raise KeyboardInterrupt

    monkeypatch.setattr(storage_processor, 'requeue_stuck_tasks', fake_requeue)
    monkeypatch.setenv('STORAGE_WORKERS', 'not-a-number')
    storage_processor.Command().run_processors()

    # Failed uploads are retried after an hour; started ones only after the default 24 hours
    assert calls == [('store_original', {'failed_age_hours': storage_processor.STORE_ORIGINAL_REQUEUE_HOURS})]
    assert storage_processor.STORE_ORIGINAL_REQUEUE_HOURS == 1


def test_storage_processor_removes_leftover_staging_dirs_on_start(monkeypatch, tmp_path, settings):
    from photonix.photos.management.commands import storage_processor

    settings.SCRATCH_DIR = str(tmp_path)
    base = tmp_path / 'tmp'
    (base / 'store-orig-abc').mkdir(parents=True)
    (base / 'store-orig-abc' / 'plain').write_bytes(b'x')
    (base / 'store-deriv-abc').mkdir()
    (base / 'store-deriv-abc' / 'plain').write_bytes(b'x')
    (base / 'keep-me').mkdir()
    (base / 'store-file').write_bytes(b'x')

    def stop(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(storage_processor, 'requeue_stuck_tasks', stop)
    monkeypatch.setenv('STORAGE_WORKERS', '1')
    storage_processor.Command().run_processors()

    assert not (base / 'store-orig-abc').exists()
    # Derivative uploads come from another process and may be live
    assert (base / 'store-deriv-abc').exists()
    assert (base / 'keep-me').exists()
    assert (base / 'store-file').exists()


@pytest.mark.django_db
def test_duplicate_branch_keeps_source_while_another_librarys_verified_row_still_needs_its_spool(aws, source, tmp_path):
    lib_a, _ = attach()
    lib_b, _ = attach()
    other = tmp_path / 'other'
    other.mkdir()
    make_jpeg(other)
    import_photos_to_remote_library(str(other), lib_a)
    run_stores()
    x = make_jpeg(source)
    import_photos_to_remote_library(str(source), lib_b)
    run_stores()
    pf_b = PhotoFile.objects.get(photo__library=lib_b)
    # Stored and verified, but its derivatives (which read the spool) are not made yet
    assert pf_b.storage_state == 'V' and pf_b.derivatives_stored_version != THUMBNAILER_VERSION

    import_photos_to_remote_library(str(source), lib_a, delete_after_import=True)
    assert x.exists()

    run_pipeline()
    assert sweep_spool() >= 1
    pf_b.refresh_from_db()
    assert pf_b.spool_path == '' and x.exists()   # B never asked for deletion

    import_photos_to_remote_library(str(source), lib_a, delete_after_import=True)
    assert not x.exists()


@pytest.mark.django_db
def test_two_swept_ready_rows_on_one_path_do_not_block_each_other(aws, source):
    lib_a, _ = attach()
    lib_b, _ = attach()
    x = make_jpeg(source)
    import_photos_to_remote_library(str(source), lib_a, delete_after_import=True)
    import_photos_to_remote_library(str(source), lib_b, delete_after_import=True)
    run_pipeline()
    assert PhotoFile.objects.filter(storage_state='V', derivatives_stored_version=THUMBNAILER_VERSION).count() == 2
    assert x.exists()

    assert sweep_spool() == 2
    assert not x.exists()
    assert not PhotoFile.objects.exclude(spool_path='').exists()


@pytest.mark.django_db
def test_source_is_kept_when_a_conflicting_row_appears_while_hashing(aws, source):
    library, _ = attach()
    x = make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    pf = PhotoFile.objects.get()
    real_sha = storage_library.sha256_file

    def hashing_creates_conflict(path):
        PhotoFile.objects.create(
            photo=pf.photo, path='2020/01/01/late.jpg', file_modified_at=pf.file_modified_at,
            bytes=1, sha256='0' * 64, storage_state='S', spool_path=str(x))
        return real_sha(path)

    with mock.patch.object(storage_library, 'sha256_file', hashing_creates_conflict):
        assert not storage_library.source_safe_to_delete(str(x), pf.sha256, pf.bytes, exclude_row_id=pf.pk)
    assert x.exists()


@pytest.mark.django_db
def test_sweep_with_many_backed_off_rows_filters_in_python(aws, source, monkeypatch):
    import uuid

    library, _ = attach()
    make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    run_pipeline()
    photo_file = PhotoFile.objects.get()
    for i in range(1, 11):
        PhotoFile.objects.create(
            id=uuid.UUID(int=i), photo=photo_file.photo, path=f'2020/01/01/stuck{i}.jpg',
            file_modified_at=timezone.now(), bytes=1, sha256=f'{i:064x}', storage_state='V',
            stored_bytes=10, spool_path=f'/nonexistent/stuck{i}.jpg', derivatives_stored_version=THUMBNAILER_VERSION)
    monkeypatch.setattr(storage_library, 'SWEEP_SQL_EXCLUDE_LIMIT', 3)

    assert sweep_spool(batch=4) == 1
    assert len(storage_library._sweep_skipped) == 10
    with mock.patch.object(storage_library, '_sweep_one', wraps=storage_library._sweep_one) as one:
        assert sweep_spool(batch=4) == 0
        assert one.call_count == 0


# --- Importing again repairs a lost original ----------------------------------

@pytest.mark.django_db
@pytest.mark.parametrize('kind', ['jpeg', 'raw'])
def test_reimport_repairs_a_row_whose_source_vanished_before_the_upload(aws, source, tmp_path, kind):
    library, _ = attach()
    name = 'tree.jpg' if kind == 'jpeg' else 'synthetic.dng'
    make = make_jpeg if kind == 'jpeg' else (lambda directory: build_synthetic_dng(str(directory / name)))
    make(source)
    data = (source / name).read_bytes()
    import_photos_to_remote_library(str(source), library)
    os.unlink(source / name)
    run_pipeline()
    assert PhotoFile.objects.get().storage_state == 'S'
    assert keys(aws) == []

    other = tmp_path / 'other'
    other.mkdir()
    (other / name).write_bytes(data)
    assert import_photos_to_remote_library(str(other), library, delete_after_import=True) == (1, 0, 0)
    assert (other / name).exists()  # nothing is deleted before V
    run_pipeline()

    pf = PhotoFile.objects.get()
    assert pf.storage_state == 'V'
    assert pf.derivatives_stored_version == THUMBNAILER_VERSION
    assert len(keys(aws)) == 4
    assert sweep_spool() == 1
    assert not (other / name).exists()


@pytest.mark.django_db
def test_reimport_repairs_a_row_whose_unstored_source_was_replaced(aws, source, tmp_path):
    library, _ = attach()
    jpeg = make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    jpeg.write_bytes(b'x' * jpeg.stat().st_size)  # same size, other bytes
    other = tmp_path / 'other'
    other.mkdir()
    good = make_jpeg(other)
    assert import_photos_to_remote_library(str(other), library) == (1, 0, 0)
    assert PhotoFile.objects.get().spool_path == str(good)
    assert Task.objects.filter(type='store_original').count() == 1  # still pending, not doubled
    run_stores()
    assert PhotoFile.objects.get().storage_state == 'V'


@pytest.mark.django_db
def test_reimport_stores_an_original_whose_object_is_gone(aws, source, tmp_path):
    library, location = attach()
    make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    run_pipeline()
    assert sweep_spool() == 1
    pf = PhotoFile.objects.get()
    key = object_key(library.id, 'originals', pf.id)
    get_backend(location).delete(key)

    other = tmp_path / 'other'
    other.mkdir()
    make_jpeg(other)
    assert import_photos_to_remote_library(str(other), library) == (1, 0, 0)
    run_stores()
    pf.refresh_from_db()
    assert pf.storage_state == 'V'
    assert get_backend(location).head(key).size == pf.stored_bytes
    # A healthy row is an ordinary duplicate again
    assert import_photos_to_remote_library(str(other), library) == (0, 1, 0)


@pytest.mark.django_db
def test_reimport_during_an_outage_changes_nothing(aws, source, tmp_path):
    library, _ = attach()
    make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    run_pipeline()
    other = tmp_path / 'other'
    other.mkdir()
    duplicate = make_jpeg(other)
    with mock.patch('photonix.storage.library.verified_object_present', side_effect=OSError('down')):
        result = import_photos_to_remote_library(str(other), library, delete_after_import=True)
    assert result == (0, 1, 0)
    assert duplicate.exists()
    assert PhotoFile.objects.get().storage_state == 'V'


@pytest.mark.django_db
def test_reattach_leaves_a_row_that_was_stored_and_swept_meanwhile(aws, source, tmp_path):
    library, _ = attach()
    make_jpeg(source)
    import_photos_to_remote_library(str(source), library, delete_after_import=True)
    stale = PhotoFile.objects.select_related('photo__library').get()
    run_pipeline()
    assert sweep_spool() == 1
    other = tmp_path / 'other'
    other.mkdir()
    assert not storage_library.reattach_lost_original(stale, str(make_jpeg(other)))
    pf = PhotoFile.objects.get()
    assert (pf.storage_state, pf.spool_path) == ('V', '')
