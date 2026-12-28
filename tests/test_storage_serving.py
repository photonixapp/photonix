"""Read paths for files kept in object storage: thumbnails, downloads,
analysis source and cache pruning (M4)."""
import hashlib
import os
import shutil
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest
from django.test import Client
from django.utils import timezone

from photonix.photos.models import PhotoFile, Task
from photonix.photos.utils.organise import import_photos_to_remote_library
from photonix.photos.utils.thumbnails import THUMBNAILER_VERSION, get_thumbnail, process_generate_thumbnails_tasks
from photonix.storage import library as storage_library
from photonix.storage.backends import S3Backend, get_backend
from photonix.storage.library import (StorageError, analysis_source, ensure_derivative_local,
                                       ensure_original_local, library_locations, object_key,
                                       prune_caches, sweep_spool)

from .test_storage_ingest import (aws, attach, clear_crypto_caches, keys, make_jpeg,  # noqa: F401
                                  reset_backoff, run_pipeline, source)
from .test_raw_processing import build_synthetic_dng
from .utils import get_graphql_content

SIZE_256 = (256, 256, 'cover', 50, True, True)
SIZE_3840 = (3840, 3840, 'contain', 75, False, False)
OLD = time.time() - 3600


@pytest.fixture(autouse=True)
def dirs(settings, tmp_path):
    settings.THUMBNAIL_ROOT = str(tmp_path / 'cache' / 'thumbnails')
    settings.CACHE_DIR = str(tmp_path / 'cache')
    settings.SCRATCH_DIR = str(tmp_path / 'scratch')
    return tmp_path


def import_swept(source_dir, name='tree.jpg', raw=False, delete=True, maker=None):
    """Import one file into a fresh remote library and sweep its spool.
    Returns (library, photo_file, original bytes)."""
    library, location = attach()
    if raw:
        path = source_dir / name
        build_synthetic_dng(str(path))
    elif maker:
        path = maker(source_dir, name)
    else:
        path = make_jpeg(source_dir, name)
    original = path.read_bytes()
    import_photos_to_remote_library(str(source_dir), library, delete_after_import=delete)
    run_pipeline()
    assert sweep_spool() == 1
    photo_file = PhotoFile.objects.get(photo__library=library)
    assert photo_file.storage_state == 'V' and photo_file.spool_path == ''
    return library, photo_file, original


def empty_caches(settings):
    shutil.rmtree(settings.THUMBNAIL_ROOT, ignore_errors=True)
    shutil.rmtree(settings.SCRATCH_DIR, ignore_errors=True)


@pytest.mark.django_db
def test_thumbnail_url_after_cache_is_emptied_returns_jpeg_and_recreates_file(aws, source, settings):
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    cached = Path(settings.THUMBNAIL_ROOT) / 'photofile' / '256x256_cover_q50' / f'{pf.id}.jpg'
    assert not cached.exists()

    response = Client().get(f'/thumbnails/photofile/256x256_cover_q50/{pf.id}.jpg')
    assert response.status_code == 200 and response['Content-Type'] == 'image/jpeg'
    assert response.content[:3] == b'\xff\xd8\xff'
    assert cached.is_file() and cached.read_bytes() == response.content

    # The /thumbnailer/ redirect also works from an empty cache
    cached.unlink()
    response = Client().get(f'/thumbnailer/photo/256x256_cover_q50/{pf.photo_id}/')
    assert response.status_code == 302
    assert cached.is_file()


@pytest.mark.django_db
def test_thumbnail_missing_remotely_is_regenerated_from_fetched_original(aws, source, settings):
    library, pf, _ = import_swept(source)
    location = library_locations(library)[1]
    backend = get_backend(location)
    backend.delete(object_key(library.id, 'derived', pf.id, SIZE_256))
    empty_caches(settings)
    path = get_thumbnail(photo_file=pf, width=256, height=256, crop='cover', quality=50, force_accurate=True)
    assert Path(path).is_file()
    # The original was fetched back to make it, and removed again afterwards
    assert not any(Path(settings.SCRATCH_DIR, 'originals').iterdir())


@pytest.mark.django_db
def test_fetch_view_answers_with_x_accel_redirect_and_404s_for_unknown(aws, source, settings, rf, monkeypatch):
    from photonix.photos import views
    from photonix.photos.views import derivative_fetch

    monkeypatch.setattr(views, 'NGINX_CACHE_ALIAS', settings.CACHE_DIR)
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    response = derivative_fetch(rf.get('/x'), '256x256_cover_q50', str(pf.id))
    assert response.status_code == 200
    assert response['X-Accel-Redirect'] == f'/_cache/thumbnails/photofile/256x256_cover_q50/{pf.id}.jpg'
    assert (Path(settings.THUMBNAIL_ROOT) / 'photofile' / '256x256_cover_q50' / f'{pf.id}.jpg').is_file()

    assert derivative_fetch(rf.get('/x'), '257x257_cover_q50', str(pf.id)).status_code == 404
    assert derivative_fetch(rf.get('/x'), '256x256_cover_q50',
                            '11111111-1111-4111-8111-111111111111').status_code == 404


@pytest.mark.django_db
def test_concurrent_requests_fetch_the_object_once(aws, source, settings, monkeypatch):
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    pf = PhotoFile.objects.select_related('photo__library').get(pk=pf.pk)
    locations = library_locations(library)
    monkeypatch.setattr(storage_library, 'library_locations', lambda library: locations)
    from photonix.storage import crypto
    crypto.library_identity(library)  # Warm the in-memory identity so threads don't touch the database

    calls = []
    real = S3Backend.get_to_file

    def slow_get(self, key, local_path):
        calls.append(key)
        time.sleep(0.5)
        return real(self, key, local_path)

    monkeypatch.setattr(S3Backend, 'get_to_file', slow_get)
    results = []
    threads = [threading.Thread(target=lambda: results.append(ensure_derivative_local(pf, SIZE_256)))
               for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert len(results) == 3 and len(set(results)) == 1 and Path(results[0]).is_file()
    assert len(calls) == 1


@pytest.mark.django_db
def test_download_of_unverified_file_without_spool_is_404(aws, source, settings):
    library, pf, _ = import_swept(source)
    PhotoFile.objects.filter(pk=pf.pk).update(storage_state='U')
    empty_caches(settings)
    assert Client().get(f'/download/{pf.photo_id}/').status_code == 404


@pytest.mark.django_db
def test_download_detects_corrupt_object(aws, source, settings):
    library, pf, _ = import_swept(source)
    PhotoFile.objects.filter(pk=pf.pk).update(sha256='0' * 64)
    empty_caches(settings)
    with pytest.raises(StorageError):
        ensure_original_local(PhotoFile.objects.get(pk=pf.pk))
    assert not any(Path(settings.SCRATCH_DIR, 'originals').glob('*'))


@pytest.mark.django_db
def test_photo_file_metadata_only_when_original_is_local(aws, source, settings):
    from .factories import UserFactory
    from django.test.client import RequestFactory

    library, pf, _ = import_swept(source)
    empty_caches(settings)
    user = UserFactory()
    from photonix.photos.models import LibraryUser
    LibraryUser.objects.create(library=library, user=user, owner=True)

    from photonix.web.schema import schema
    query = 'query($id: UUID) { photoFileMetadata(photoFileId: $id) { ok } }'

    def ask():
        request = RequestFactory().post('/graphql')
        request.user = user
        result = schema.execute(query, variables={'id': str(pf.id)}, context_value=request)
        assert not result.errors, result.errors
        return result.data['photoFileMetadata']['ok']

    assert ask() is False
    ensure_original_local(PhotoFile.objects.get(pk=pf.pk))
    assert ask() is True


@pytest.mark.django_db
def test_analysis_source_with_empty_caches_and_spool_set_uses_working_copy(aws, source, settings):
    library, pf, _ = import_swept(source)
    # The sidecar case: a spool path is recorded but doesn't exist here, and
    # there is no scratch or cache
    PhotoFile.objects.filter(pk=pf.pk).update(spool_path='/nonexistent/spool/tree.jpg')
    empty_caches(settings)
    pf = PhotoFile.objects.get(pk=pf.pk)
    with analysis_source(pf) as path:
        assert path.startswith(settings.THUMBNAIL_ROOT) and path.endswith(f'{pf.id}.jpg')
        assert '3840x3840_contain_q75' in path
        from PIL import Image
        assert Image.open(path).width > 0
    assert not Path(settings.SCRATCH_DIR, 'originals').exists()


@pytest.mark.django_db
def test_analysis_source_prefers_spool_and_keeps_local_path(aws, source, tmp_path, settings):
    library, location = attach()
    path = make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    pf = PhotoFile.objects.get(photo__library=library)
    with analysis_source(pf) as p:
        assert os.path.samefile(p, path)

    from .factories import LibraryFactory
    from photonix.photos.utils.db import record_photo
    local = record_photo(str(Path(__file__).parent / 'photos' / 'snow.jpg'), LibraryFactory())
    with analysis_source(local.base_file) as p:
        assert p == local.base_file.base_image_path


@pytest.mark.django_db
def test_classifier_run_on_swept_remote_photo_with_empty_cache(aws, source, settings):
    from photonix.classifiers.runners import results_for_model_on_photo
    from PIL import Image

    library, pf, _ = import_swept(source)
    empty_caches(settings)
    seen = []

    class FakeModel:
        def predict(self, path, photo_file=None):
            seen.append(path)
            assert Image.open(path).width > 0
            return [{'label': 'ok'}]

    photo, results = results_for_model_on_photo(FakeModel(), pf.photo_id)
    assert results == [{'label': 'ok'}] and len(seen) == 1
    assert seen[0].startswith(settings.THUMBNAIL_ROOT)


@pytest.mark.django_db
def test_thumbnailer_version_bump_on_swept_jpeg_refetches_original(aws, source, settings):
    library, pf, original = import_swept(source)
    PhotoFile.objects.filter(pk=pf.pk).update(derivatives_stored_version=1)
    empty_caches(settings)
    Task(type='generate_thumbnails', subject_id=pf.photo_id, library=library).save()
    process_generate_thumbnails_tasks()
    pf = PhotoFile.objects.get(pk=pf.pk)
    assert pf.derivatives_stored_version == THUMBNAILER_VERSION
    assert Task.objects.filter(type='generate_thumbnails', status='C').count() >= 1


@pytest.mark.django_db
def test_swept_raw_with_missing_scratch_jpeg_is_rebuilt_from_fetched_original(aws, source, settings):
    library, pf, _ = import_swept(source, name='synthetic.dng', raw=True)
    PhotoFile.objects.filter(pk=pf.pk).update(derivatives_stored_version=1, raw_processed=True)
    empty_caches(settings)
    Task(type='generate_thumbnails', subject_id=pf.photo_id, library=library).save()
    process_generate_thumbnails_tasks()
    pf = PhotoFile.objects.get(pk=pf.pk)
    assert pf.derivatives_stored_version == THUMBNAILER_VERSION
    # The rebuilt full-size JPEG is not left behind
    assert not Path(pf.scratch_raw_path).exists()


# --- Pruning -----------------------------------------------------------------

def _age(path, when=OLD):
    os.utime(path, (when, when))


def _cache_file(settings, pf, size='256x256_cover_q50', content=b'x' * 100):
    directory = Path(settings.THUMBNAIL_ROOT) / 'photofile' / size
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f'{pf.id}.jpg'
    path.write_bytes(content)
    _age(path)
    return path


@pytest.mark.django_db
def test_prune_removes_old_remote_files_but_never_local_or_unverified(aws, source, settings):
    library, pf, _ = import_swept(source)
    from photonix.photos.utils.db import record_photo
    from .factories import LibraryFactory
    local = record_photo(str(Path(__file__).parent / 'photos' / 'snow.jpg'), LibraryFactory()).base_file

    # A second remote file in state S, and a third verified but behind on version
    other = PhotoFile.objects.get(pk=pf.pk)
    spooled = PhotoFile.objects.create(
        photo=other.photo, path='2020/01/01/s.jpg', mimetype='image/jpeg', bytes=1, file_modified_at=other.file_modified_at,
        storage_state='S', derivatives_stored_version=THUMBNAILER_VERSION)
    behind = PhotoFile.objects.create(
        photo=other.photo, path='2020/01/01/b.jpg', mimetype='image/jpeg', bytes=1, file_modified_at=other.file_modified_at,
        storage_state='V', derivatives_stored_version=1)

    settings.DERIVATIVE_CACHE_MAX_BYTES = 0
    empty_caches(settings)
    old_remote = _cache_file(settings, pf)
    local_thumb = _cache_file(settings, local)
    s_thumb = _cache_file(settings, spooled)
    behind_thumb = _cache_file(settings, behind)
    recent = _cache_file(settings, pf, size='1920x1920_contain_q75')
    os.utime(recent, None)
    stray = Path(settings.THUMBNAIL_ROOT) / 'photofile' / '256x256_cover_q50' / 'not-a-row.jpg'
    stray.write_bytes(b'z')
    _age(stray)

    result = prune_caches()
    assert result['derivatives'][0] == 1
    assert not old_remote.exists()
    for kept in (local_thumb, s_thumb, behind_thumb, recent, stray):
        assert kept.exists()


@pytest.mark.django_db
def test_prune_trims_oldest_first_until_under_the_limit(aws, source, settings):
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    oldest = _cache_file(settings, pf, size='256x256_cover_q50', content=b'a' * 1000)
    _age(oldest, OLD - 1000)
    newer = _cache_file(settings, pf, size='1920x1920_contain_q75', content=b'b' * 1000)
    settings.DERIVATIVE_CACHE_MAX_BYTES = 1500
    prune_caches()
    assert not oldest.exists() and newer.exists()


@pytest.mark.django_db
def test_prune_scratch_originals_only_inside_originals_and_only_verified(aws, source, settings):
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    ensure_original_local(PhotoFile.objects.get(pk=pf.pk))
    originals = Path(settings.SCRATCH_DIR) / 'originals'
    fetched = next(originals.iterdir())
    _age(fetched)
    raw_dir = Path(settings.SCRATCH_DIR) / 'raw'
    raw_dir.mkdir(parents=True)
    raw_file = raw_dir / f'{pf.id}.jpg'
    raw_file.write_bytes(b'r')
    _age(raw_file)
    spool = source / 'keep.jpg'
    spool.write_bytes(b'spool')
    _age(spool)

    settings.SCRATCH_ORIGINALS_MAX_BYTES = 0
    settings.DERIVATIVE_CACHE_MAX_BYTES = 10 ** 12
    prune_caches()
    assert not fetched.exists()
    assert spool.exists()
    # A swept row's raw conversion is a cache too (see the raw tests below)
    assert not raw_file.exists()

    # In state U it is never pruned
    ensure_original_local(PhotoFile.objects.get(pk=pf.pk))
    fetched = next(originals.iterdir())
    _age(fetched)
    PhotoFile.objects.filter(pk=pf.pk).update(storage_state='U')
    prune_caches()
    assert fetched.exists()


@pytest.mark.django_db
def test_prune_never_follows_symlinks_out_of_the_cache(aws, source, settings, tmp_path):
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    outside = tmp_path / 'outside.jpg'
    outside.write_bytes(b'precious')
    directory = Path(settings.THUMBNAIL_ROOT) / 'photofile' / '256x256_cover_q50'
    directory.mkdir(parents=True)
    (directory / f'{pf.id}.jpg').symlink_to(outside)
    settings.DERIVATIVE_CACHE_MAX_BYTES = 0
    prune_caches()
    assert outside.read_bytes() == b'precious'


# === Review fixes (M4) =======================================================

import numpy as np
from botocore.exceptions import EndpointConnectionError
from PIL import Image, ImageOps

from photonix.photos.models import PhotoTag, Photo
from photonix.photos.utils.redis import redis_connection
from photonix.photos.utils.rotation import DerivativePath, apply_photo_rotation
from photonix.photos.views import UNAVAILABLE_MESSAGE
from photonix.storage.library import (FETCH_PARTIAL_PREFIX, OriginalNotLocal, StorageUnavailable,
                                       process_fetch_original_task, prune_fetch_leftovers,
                                       queue_regeneration, regeneration_source)


@pytest.fixture(autouse=True)
def clear_redis_keys():
    def clear():
        try:
            for pattern in ('storage_unavailable_*', 'storage_breaker_*', 'storage_fetch_original_queue_*'):
                for key in redis_connection.scan_iter(pattern):
                    redis_connection.delete(key)
        except Exception:
            pass
    clear()
    yield
    clear()


def make_exif_jpeg(directory, name='exif.jpg'):
    """A 640x480 gradient with EXIF orientation 6, GPS 51.5N 0.1167W (London)
    and a date of Christmas Day 2019."""
    array = np.zeros((480, 640, 3), dtype=np.uint8)
    array[:, :, 0] = np.linspace(0, 255, 640, dtype=np.uint8)
    array[:, :, 1] = np.linspace(0, 255, 480, dtype=np.uint8)[:, None]
    exif = Image.Exif()
    exif[0x0112] = 6
    exif[0x8769] = {0x9003: '2019:12:25 10:00:00'}
    exif[0x8825] = {1: 'N', 2: (51.0, 30.0, 0.0), 3: 'W', 4: (0.0, 7.0, 0.0)}
    Image.fromarray(array).save(directory / name, exif=exif, quality=92)
    return directory / name


def location_stub():
    from photonix.classifiers.location.model import LocationModel

    model = LocationModel.__new__(LocationModel)
    model.calls = []
    model._ensure_loaded = lambda: None

    def get_country(lon, lat):
        model.calls.append((lon, lat))
        return {'name': 'United Kingdom', 'code': 'GB'}

    model.get_country = get_country
    model.get_city = lambda lon, lat, country_code=None: None
    return model


def failing_get(monkeypatch, calls=None):
    def fail(self, key, local_path):
        if calls is not None:
            calls.append(key)
        raise EndpointConnectionError(endpoint_url='https://b2.invalid')

    monkeypatch.setattr(S3Backend, 'get_to_file', fail)


# --- 1. EXIF is not in derivatives -------------------------------------------

@pytest.mark.django_db
def test_exif_in_original_gives_remote_photo_the_same_rotation_location_and_date_as_local(aws, source, settings, tmp_path):
    from photonix.classifiers.event.model import EventModel
    from photonix.classifiers.runners import results_for_model_on_photo

    library, pf, original = import_swept(source, maker=make_exif_jpeg)
    local_copy = tmp_path / 'orig.jpg'
    local_copy.write_bytes(original)
    empty_caches(settings)
    pf = PhotoFile.objects.get(pk=pf.pk)
    photo = pf.photo
    assert pf.exif_rotation == 90
    assert float(photo.latitude) == pytest.approx(51.5, abs=1e-3)
    assert float(photo.longitude) == pytest.approx(-0.1167, abs=1e-3)
    assert (photo.taken_at.year, photo.taken_at.month, photo.taken_at.day) == (2019, 12, 25)

    # Rotation: the working copy has no EXIF, so exif_rotation is applied; the
    # result matches what the local path makes from the original
    with analysis_source(pf) as path:
        assert isinstance(path, DerivativePath)
        assert not Image.open(path).getexif().get(0x0112)
        remote = apply_photo_rotation(Image.open(path), pf, source=path)
    local = apply_photo_rotation(Image.open(local_copy), pf)
    assert remote.size == local.size == (480, 640)
    assert np.abs(np.asarray(remote, dtype=int) - np.asarray(local, dtype=int)).mean() < 10
    pf.user_rotation = 90
    with analysis_source(pf) as path:
        remote = apply_photo_rotation(Image.open(path), pf, source=path)
    local = apply_photo_rotation(Image.open(local_copy), pf)
    assert remote.size == local.size == (640, 480)
    assert np.abs(np.asarray(remote, dtype=int) - np.asarray(local, dtype=int)).mean() < 10

    # Location: the database position, with the caches still empty
    empty_caches(settings)
    model = location_stub()
    _, results = results_for_model_on_photo(model, photo.id)
    assert results['country']['name'] == 'United Kingdom'
    local_model = location_stub()
    local_model.predict(str(local_copy))
    assert model.calls[0] == pytest.approx(local_model.calls[0], abs=1e-3)
    assert not Path(settings.THUMBNAIL_ROOT).exists()  # nothing was fetched for it

    # Event: the taken date, not when anything was fetched
    _, events = results_for_model_on_photo(EventModel(), photo.id)
    assert events == ['Christmas Day'] == EventModel().predict(str(local_copy))
    assert not Path(settings.THUMBNAIL_ROOT).exists()


@pytest.mark.django_db
def test_event_for_remote_photo_without_a_date_keeps_existing_tags(aws, source, settings):
    from photonix.classifiers.event import model as event_model
    from photonix.classifiers.runners import get_or_create_tag

    library, pf, _ = import_swept(source, maker=make_exif_jpeg)
    photo = Photo.objects.get(pk=pf.photo_id)
    tag = get_or_create_tag(library=library, name='Christmas Day', type='E', source='C')
    PhotoTag.objects.create(photo=photo, tag=tag, source='C', confidence=0.5, significance=0.5)
    Photo.objects.filter(pk=photo.pk).update(taken_at=None)
    empty_caches(settings)
    # A cache file's mtime must never be used as the date
    os.makedirs(settings.THUMBNAIL_ROOT)

    assert event_model.EventModel().predict(None, photo_file=PhotoFile.objects.get(pk=pf.pk)) is None
    event_model.run_on_photo(photo.id)
    assert photo.photo_tags.filter(tag__type='E').count() == 1


@pytest.mark.django_db
def test_real_clip_and_face_run_on_swept_remote_photo_with_empty_caches(aws, source, settings, monkeypatch):
    from photonix.classifiers import model_manager
    from photonix.classifiers.clip import model as clip_model
    from photonix.classifiers.face import model as face_model

    library, pf, _ = import_swept(source, maker=make_exif_jpeg)
    empty_caches(settings)
    seen = []

    class FakeClip:
        version = 1

        def predict(self, path, photo_file=None):
            seen.append(path)
            return np.ones(512, dtype=np.float32)

    class FakeFace:
        version = 1
        retrained_version = 0
        library_id = None

        def predict(self, path, photo_file=None):
            seen.append(path)
            # A face in the displayed (rotated, 480x640) image
            return [{'box': (10, 20, 100, 100), 'confidence': 0.9, 'keypoints': {}}]

        def crop(self, image, box):
            return image

        def get_face_embedding(self, image, keypoints=None):
            return [0.0] * 4

        def find_closest_face_tag(self, embedding):
            return None, 999

    class FakeManager:
        def get_model(self, name, model_class, **kwargs):
            return FakeClip() if name == 'clip' else FakeFace()

    monkeypatch.setattr(model_manager, 'get_model_manager', lambda: FakeManager())

    photo, _ = clip_model.run_on_photo(pf.photo_id)
    assert photo.embeddings.count() == 1 if hasattr(photo, 'embeddings') else True
    assert seen[0].startswith(settings.THUMBNAIL_ROOT) and '3840x3840_contain_q75' in seen[0]

    face_model.run_on_photo(pf.photo_id)
    assert seen[1].startswith(settings.THUMBNAIL_ROOT)
    tag = PhotoTag.objects.get(photo_id=pf.photo_id, tag__type='F')
    # Normalised by the rotated image (480 wide, 640 high), as the local path does
    assert tag.position_x == pytest.approx((10 + 50) / 480)
    assert tag.position_y == pytest.approx((20 + 50) / 640)


# --- 2. Sidecar: nothing under SCRATCH_DIR/tmp -------------------------------

@pytest.mark.django_db
def test_derivative_fetch_works_when_scratch_is_not_writable(aws, source, settings, tmp_path):
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    blocker = tmp_path / 'a-file'
    blocker.write_text('x')
    settings.SCRATCH_DIR = str(blocker / 'scratch')  # can never be created

    path = ensure_derivative_local(PhotoFile.objects.get(pk=pf.pk), SIZE_256)
    assert Path(path).is_file() and Path(path).read_bytes()[:3] == b'\xff\xd8\xff'
    # Staged beside the destination and cleaned up
    assert not [p for p in Path(path).parent.iterdir() if p.name.startswith(FETCH_PARTIAL_PREFIX)]


@pytest.mark.django_db
def test_original_is_staged_beside_the_originals_cache_not_in_scratch_tmp(aws, source, settings):
    library, pf, original = import_swept(source)
    empty_caches(settings)
    path = ensure_original_local(PhotoFile.objects.get(pk=pf.pk))
    assert Path(path).read_bytes() == original
    assert not (Path(settings.SCRATCH_DIR) / 'tmp').exists()
    assert not [p for p in Path(path).parent.iterdir() if p.name.startswith(FETCH_PARTIAL_PREFIX)]


# --- 3. Outages ---------------------------------------------------------------

@pytest.mark.django_db
def test_read_client_has_short_timeouts_and_three_attempts_in_total_but_writes_keep_defaults(aws, source):
    library, pf, _ = import_swept(source)
    backend = get_backend(library_locations(library)[0])
    read = backend.read_client.meta.config
    assert (read.connect_timeout, read.read_timeout) == (5, 20)
    assert read.retries == {'mode': 'standard', 'total_max_attempts': 3}  # botocore max_attempts=2 means two retries, so three attempts in total
    write = backend.client.meta.config
    assert write.read_timeout >= 60 and backend.client is not backend.read_client


@pytest.mark.django_db
def test_fetch_lock_wait_times_out_as_unavailable_without_poisoning_the_key(aws, source, settings, monkeypatch):
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    pf = PhotoFile.objects.select_related('photo__library').get(pk=pf.pk)
    key = object_key(library.id, 'derived', pf.id, SIZE_256)
    monkeypatch.setattr(storage_library, 'FETCH_LOCK_TIMEOUT', 1)
    held = storage_library._fetch_lock(key)
    assert held.acquire()
    try:
        started = time.monotonic()
        with pytest.raises(StorageUnavailable):
            ensure_derivative_local(pf, SIZE_256)
        assert time.monotonic() - started < 10
    finally:
        held.release()
    assert Path(ensure_derivative_local(pf, SIZE_256)).is_file()  # not negatively cached


@pytest.mark.django_db
def test_backend_error_is_negatively_cached_so_the_key_is_not_retried_for_a_minute(aws, source, settings, monkeypatch, rf):
    from photonix.photos.views import derivative_fetch

    library, pf, _ = import_swept(source)
    empty_caches(settings)
    pf = PhotoFile.objects.select_related('photo__library').get(pk=pf.pk)
    calls = []
    failing_get(monkeypatch, calls)

    with pytest.raises(StorageUnavailable):
        ensure_derivative_local(pf, SIZE_256)
    assert len(calls) == 1
    key = object_key(library.id, 'derived', pf.id, SIZE_256)
    assert 0 < redis_connection.ttl(storage_library._unavailable_name(key)) <= 60

    # Fails fast now, from the view as a 404, without asking the backend again
    with pytest.raises(StorageUnavailable):
        ensure_derivative_local(pf, SIZE_256)
    assert derivative_fetch(rf.get('/x'), '256x256_cover_q50', str(pf.id)).status_code == 404
    assert len(calls) == 1
    assert not Task.objects.filter(type='generate_thumbnails', status='P').exists()  # nothing is "missing"

    # After the window it tries again
    redis_connection.delete(storage_library._unavailable_name(key), *redis_connection.keys('storage_breaker_*'))
    with pytest.raises(StorageUnavailable):
        ensure_derivative_local(pf, SIZE_256)
    assert len(calls) == 2


@pytest.mark.django_db
def test_web_thumbnail_request_never_fetches_an_original_and_queues_regeneration_once(aws, source, settings, monkeypatch):
    library, pf, _ = import_swept(source)
    backend = get_backend(library_locations(library)[1])
    backend.delete(object_key(library.id, 'derived', pf.id, SIZE_256))
    empty_caches(settings)
    keys_read = []
    real = S3Backend.get_to_file

    def spy(self, key, local_path):
        keys_read.append(key)
        return real(self, key, local_path)

    monkeypatch.setattr(S3Backend, 'get_to_file', spy)
    Task.objects.all().delete()

    url = f'/thumbnailer/photofile/256x256_cover_q50/{pf.id}/'
    assert Client().get(url).status_code == 404
    assert Client().get(url).status_code == 404
    assert not [k for k in keys_read if '/originals/' in k]
    assert Task.objects.filter(type='generate_thumbnails', subject_id=pf.photo_id).count() == 1
    assert PhotoFile.objects.get(pk=pf.pk).derivatives_stored_version == 0

    # The nginx fallback view does the same
    assert Client().get(f'/thumbnails/photofile/256x256_cover_q50/{pf.id}.jpg').status_code == 404
    assert Task.objects.filter(type='generate_thumbnails').count() == 1
    assert not [k for k in keys_read if '/originals/' in k]

    # The task (thumbnail processor) fetches the original and makes it again
    process_generate_thumbnails_tasks()
    assert PhotoFile.objects.get(pk=pf.pk).derivatives_stored_version == THUMBNAILER_VERSION
    assert backend.head(object_key(library.id, 'derived', pf.id, SIZE_256)) is not None
    assert Client().get(url).status_code == 302


@pytest.mark.django_db
def test_queue_regeneration_does_not_duplicate_a_running_task(aws, source):
    library, pf, _ = import_swept(source)
    Task.objects.all().delete()
    pf = PhotoFile.objects.select_related('photo__library').get(pk=pf.pk)
    assert queue_regeneration(pf) is True
    assert queue_regeneration(pf) is False
    Task.objects.filter(type='generate_thumbnails').update(status='S')
    assert queue_regeneration(pf) is False


@pytest.mark.django_db
def test_regeneration_source_refuses_to_fetch_when_told_not_to(aws, source, settings):
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    with pytest.raises(OriginalNotLocal):
        with regeneration_source(PhotoFile.objects.get(pk=pf.pk), allow_fetch=False):
            pass
    assert not Path(settings.SCRATCH_DIR, 'originals').exists()


# --- 4. Downloads --------------------------------------------------------------

@pytest.mark.django_db
def test_download_of_uncached_original_is_queued_then_served_with_its_name(aws, source, settings):
    library, pf, original = import_swept(source)
    empty_caches(settings)
    url = f'/download/{pf.photo_id}/'

    response = Client().get(url)
    assert response.status_code == 202
    body = response.content.decode()
    assert 'Preparing your download' in body and 'http-equiv="refresh"' in body
    assert Client().get(url).status_code == 202  # a refresh
    assert Client().head(url).status_code == 202  # what the UI polls with
    tasks = Task.objects.filter(type='fetch_original', subject_id=pf.id)
    assert tasks.count() == 1 and tasks.get().status == 'P'
    assert not any(Path(settings.SCRATCH_DIR, 'originals').glob('*')) if Path(settings.SCRATCH_DIR, 'originals').exists() else True

    process_fetch_original_task(pf.id, tasks.get())
    assert Task.objects.get(type='fetch_original').status == 'C'
    response = Client().get(url)
    assert response.status_code == 200
    body = b''.join(response.streaming_content)
    assert hashlib.sha256(body).hexdigest() == hashlib.sha256(original).hexdigest()
    assert 'attachment' in response['Content-Disposition'] and 'tree.jpg' in response['Content-Disposition']
    assert Task.objects.filter(type='fetch_original').count() == 1


@pytest.mark.django_db
def test_download_error_is_generic_and_retries_after_the_wait(aws, source, settings, monkeypatch):
    library, pf, _ = import_swept(source)
    backend = get_backend(library_locations(library)[0])
    backend.delete(object_key(library.id, 'originals', pf.id))
    empty_caches(settings)
    url = f'/download/{pf.photo_id}/'

    assert Client().get(url).status_code == 202
    process_fetch_original_task(pf.id, Task.objects.get(type='fetch_original'))
    assert Task.objects.get(type='fetch_original').status == 'F'

    response = Client().get(url)
    assert response.status_code == 503
    text = response.content.decode()
    assert text == UNAVAILABLE_MESSAGE
    for leak in ('Storage', 'originals', str(pf.id), '.age', 'bucket', 'Error'):
        assert leak not in text
    assert Task.objects.get(type='fetch_original').status == 'F'  # not hammered

    monkeypatch.setattr(storage_library, 'FETCH_ORIGINAL_RETRY_SECONDS', 0)
    assert Client().get(url).status_code == 202
    assert Task.objects.filter(type='fetch_original').count() == 1
    assert Task.objects.get(type='fetch_original').status == 'P'


@pytest.mark.django_db
def test_download_serves_spooled_original_immediately(aws, source, settings):
    library, location = attach()
    path = make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    pf = PhotoFile.objects.get(photo__library=library)
    response = Client().get(f'/download/{pf.photo_id}/')
    assert response.status_code == 200
    assert b''.join(response.streaming_content) == path.read_bytes()
    assert not Task.objects.filter(type='fetch_original').exists()


# --- 5. X-Accel only where nginx's alias is the real directory -------------------

@pytest.mark.django_db
def test_download_uses_x_accel_only_when_scratch_is_the_nginx_alias(aws, source, settings, monkeypatch):
    from photonix.photos import views

    library, pf, original = import_swept(source)
    ext = os.path.splitext(pf.path)[1]
    url = f'/download/{pf.photo_id}/'
    Client().get(url)
    process_fetch_original_task(pf.id, Task.objects.get(type='fetch_original'))
    monkeypatch.delenv('ENV')

    # SCRATCH_DIR is not /data/scratch: stream from the app
    response = Client().get(url)
    assert response.status_code == 200 and not response.has_header('X-Accel-Redirect')
    assert b''.join(response.streaming_content) == original

    monkeypatch.setattr(views, 'NGINX_ORIGINALS_ALIAS', str(Path(settings.SCRATCH_DIR) / 'originals'))
    response = Client().get(url)
    assert response['X-Accel-Redirect'] == f'/_scratch/originals/{pf.id}{ext}'
    assert 'filename="tree.jpg"' in response['Content-Disposition']

    # A symlinked SCRATCH_DIR that resolves to the alias also qualifies
    real = Path(settings.SCRATCH_DIR)
    link = real.parent / 'scratch-link'
    link.symlink_to(real)
    settings.SCRATCH_DIR = str(link)
    assert Client().get(url)['X-Accel-Redirect'] == f'/_scratch/originals/{pf.id}{ext}'


@pytest.mark.django_db
def test_fetch_view_uses_x_accel_only_when_the_cache_is_the_nginx_alias(aws, source, settings, monkeypatch, rf):
    from photonix.photos import views

    library, pf, _ = import_swept(source)
    empty_caches(settings)
    monkeypatch.setattr(views, 'NGINX_CACHE_ALIAS', '/data/cache')  # not where the test cache is
    response = views.derivative_fetch(rf.get('/x'), '256x256_cover_q50', str(pf.id))
    assert response.status_code == 200 and not response.has_header('X-Accel-Redirect')
    assert b''.join(response.streaming_content)[:3] == b'\xff\xd8\xff'
    assert response['Content-Type'] == 'image/jpeg'

    monkeypatch.setattr(views, 'NGINX_CACHE_ALIAS', settings.CACHE_DIR)
    response = views.derivative_fetch(rf.get('/x'), '256x256_cover_q50', str(pf.id))
    assert response['X-Accel-Redirect'] == f'/_cache/thumbnails/photofile/256x256_cover_q50/{pf.id}.jpg'


# --- 6. Hash before the file is visible ----------------------------------------

@pytest.mark.django_db
def test_original_is_hashed_before_it_appears_in_the_cache(aws, source, settings, monkeypatch):
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    PhotoFile.objects.filter(pk=pf.pk).update(sha256='0' * 64)
    pf = PhotoFile.objects.get(pk=pf.pk)
    dest = storage_library.original_cache_path(pf)
    visible_when_hashed = []
    real = storage_library.sha256_file

    def spy(path):
        visible_when_hashed.append(dest.exists())
        return real(path)

    monkeypatch.setattr(storage_library, 'sha256_file', spy)
    with pytest.raises(StorageError):
        ensure_original_local(pf)
    assert visible_when_hashed == [False] and not dest.exists()


# --- 7-8. Leftovers and pruning --------------------------------------------------

def _old_entry(path, directory=False, when=OLD):
    if directory:
        path.mkdir(parents=True)
        (path / 'object').write_bytes(b'partial')
        os.utime(path / 'object', (when, when))
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'partial')
    os.utime(path, (when, when))
    return path


@pytest.mark.django_db
def test_prune_removes_old_fetch_leftovers_only_in_the_fetch_places(aws, source, settings):
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    size_dir = Path(settings.THUMBNAIL_ROOT) / 'photofile' / '256x256_cover_q50'
    originals = Path(settings.SCRATCH_DIR) / 'originals'
    tmp = Path(settings.SCRATCH_DIR) / 'tmp'
    very_old = time.time() - 2 * 3600
    gone = [
        _old_entry(size_dir / f'{FETCH_PARTIAL_PREFIX}abc', directory=True, when=very_old),
        _old_entry(size_dir / f'{FETCH_PARTIAL_PREFIX}file', when=very_old),
        _old_entry(originals / f'{FETCH_PARTIAL_PREFIX}abc', directory=True, when=very_old),
        _old_entry(tmp / 'fetch-old', directory=True, when=very_old),
    ]
    kept = [
        _old_entry(size_dir / f'{FETCH_PARTIAL_PREFIX}young', directory=True, when=time.time() - 60),
        _old_entry(tmp / 'store-orig-old', directory=True, when=very_old),  # not ours to delete here
        _old_entry(size_dir / 'photo-looking.jpg', when=very_old),
        _old_entry(Path(settings.SCRATCH_DIR) / 'raw' / 'fetch-raw.jpg', when=very_old),
    ]
    # A partial whose directory is old but whose download is still writing
    live = size_dir / f'{FETCH_PARTIAL_PREFIX}live'
    _old_entry(live, directory=True, when=very_old)
    os.utime(live / 'object', None)
    kept.append(live)

    assert prune_caches()['leftovers'][0] == len(gone)
    assert not any(p.exists() for p in gone)
    assert all(p.exists() for p in kept)


@pytest.mark.django_db
def test_fresh_hard_link_pin_of_an_old_file_survives_and_is_aged_by_ctime(aws, source, settings, monkeypatch):
    tmp = Path(settings.SCRATCH_DIR) / 'tmp'
    tmp.mkdir(parents=True, exist_ok=True)
    src = tmp.parent / 'source-original.jpg'
    src.write_bytes(b'x')
    os.utime(src, (OLD, OLD))  # years-old mtime, shared by every link to it
    pin = tmp / 'fetch-pin-live.jpg'
    os.link(src, pin)
    assert pin.stat().st_mtime == OLD and pin.stat().st_ctime > time.time() - 60

    assert storage_library._remove_old_leftovers(str(tmp), time.time()) == 0
    assert pin.exists()

    # Two hours on, the pin (by ctime) is a leftover
    later = time.time() + 2 * 3600
    assert storage_library._remove_old_leftovers(str(tmp), later) == 1
    assert not pin.exists() and src.exists()


@pytest.mark.django_db
def test_prune_returns_at_once_when_no_file_is_remote(settings, monkeypatch):
    from .factories import LibraryFactory
    from photonix.photos.utils.db import record_photo

    record_photo(str(Path(__file__).parent / 'photos' / 'snow.jpg'), LibraryFactory())

    def boom(*args, **kwargs):
        raise AssertionError('scanned a cache directory')

    monkeypatch.setattr(storage_library, '_cache_files', boom)
    monkeypatch.setattr(storage_library, 'prune_fetch_leftovers', boom)
    assert prune_caches() == {'derivatives': (0, 0), 'originals': (0, 0), 'leftovers': (0, 0)}


@pytest.mark.django_db
def test_housekeeping_carries_on_when_pruning_fails(aws, source, settings, monkeypatch, caplog):
    from photonix.photos.management.commands.housekeeping import Command

    library, pf, _ = import_swept(source)
    Photo.objects.filter(pk=pf.photo_id).update(thumbnailed_version=1)
    Task.objects.all().delete()

    def boom(*args, **kwargs):
        raise RuntimeError('disk exploded')

    monkeypatch.setattr(storage_library, 'prune_caches', boom)
    Command().housekeeping()
    assert 'pruning the remote file caches failed' in caplog.text
    # The step after pruning still ran
    assert Task.objects.filter(type='generate_thumbnails', subject_id=pf.photo_id).exists()


@pytest.mark.django_db
def test_prune_scans_in_passes_and_streams(aws, source, settings, monkeypatch):
    import inspect

    library, pf, _ = import_swept(source)
    empty_caches(settings)
    assert inspect.isgenerator(storage_library._cache_files(settings.THUMBNAIL_ROOT, 1))
    monkeypatch.setattr(storage_library, 'PRUNE_PASS_SIZE', 1)
    monkeypatch.setattr(storage_library, 'PRUNE_BATCH', 1)
    paths = []
    for i, size in enumerate(('256x256_cover_q50', '1920x1920_contain_q75', '3840x3840_contain_q75')):
        path = _cache_file(settings, pf, size=size, content=b'a' * 1000)
        _age(path, OLD - 1000 * (3 - i))
        paths.append(path)
    settings.DERIVATIVE_CACHE_MAX_BYTES = 1500
    assert prune_caches()['derivatives'] == (2, 2000)
    assert [p.exists() for p in paths] == [False, False, True]


@pytest.mark.django_db
def test_local_library_thumbnails_do_not_count_towards_the_limit(aws, source, settings):
    from photonix.photos.utils.db import record_photo
    from .factories import LibraryFactory

    library, pf, _ = import_swept(source)
    local = record_photo(str(Path(__file__).parent / 'photos' / 'snow.jpg'), LibraryFactory()).base_file
    empty_caches(settings)
    remote_file = _cache_file(settings, pf, content=b'r' * 100)
    local_file = _cache_file(settings, local, content=b'l' * 5000)
    settings.DERIVATIVE_CACHE_MAX_BYTES = 150  # more than the remote file, far less than both
    assert prune_caches()['derivatives'] == (0, 0)
    assert remote_file.exists() and local_file.exists()


# --- 9. Regeneration cleans up what it fetched ------------------------------------

@pytest.mark.django_db
def test_regeneration_removes_an_original_it_fetched_but_keeps_one_already_cached(aws, source, settings):
    library, pf, original = import_swept(source)
    empty_caches(settings)
    pf = PhotoFile.objects.select_related('photo__library').get(pk=pf.pk)
    cache = storage_library.original_cache_path(pf)

    with regeneration_source(pf) as path:
        assert Path(path) == cache and cache.read_bytes() == original
    assert not cache.exists()

    ensure_original_local(pf)
    with regeneration_source(pf) as path:
        assert Path(path) == cache
    assert cache.read_bytes() == original  # it was there first


@pytest.mark.django_db
def test_rebuilt_raw_jpeg_is_private_and_never_touches_the_shared_scratch_raw(aws, source, settings):
    library, pf, _ = import_swept(source, name='synthetic.dng', raw=True)
    empty_caches(settings)
    pf = PhotoFile.objects.select_related('photo__library').get(pk=pf.pk)
    with regeneration_source(pf) as path:
        assert path != pf.scratch_raw_path and Path(path).is_file()
        assert not Path(pf.scratch_raw_path).exists()
        rebuilt = path
    assert not Path(rebuilt).exists()
    assert not any(Path(settings.SCRATCH_DIR, 'originals').iterdir())


# --- 10. Transient errors in classification ----------------------------------------

@pytest.mark.django_db
def test_classification_task_is_delayed_not_failed_when_storage_is_unreachable(aws, source, settings, monkeypatch):
    from datetime import timedelta
    from django.utils import timezone
    from photonix.classifiers.runners import results_for_model_on_photo
    from photonix.photos.utils.classification import process_classification_task
    from photonix.photos.utils.tasks import requeue_delayed_tasks

    library, pf, _ = import_swept(source)
    empty_caches(settings)

    class FakeModel:
        def predict(self, path, photo_file=None):
            return [('ok', 1.0)]

    def runner(photo_id):
        return results_for_model_on_photo(FakeModel(), photo_id)

    task = Task(type='classify.color', subject_id=pf.photo_id, library=library)
    task.save()
    with monkeypatch.context() as patch:
        failing_get(patch)
        process_classification_task(task, runner)
    task.refresh_from_db()
    assert task.status == 'D' and task.delayed_until > timezone.now()

    # Not due yet: stays; due: pending again, and succeeds once the bucket is back
    assert requeue_delayed_tasks('classify.color') == 0
    Task.objects.filter(pk=task.pk).update(delayed_until=timezone.now() - timedelta(seconds=1))
    assert requeue_delayed_tasks('classify.color') == 1
    redis_connection.delete(*redis_connection.keys('storage_unavailable_*') or ['x'], *redis_connection.keys('storage_breaker_*'))
    task = Task.objects.get(pk=task.pk)
    process_classification_task(task, runner)
    task.refresh_from_db()
    assert task.status == 'C'


@pytest.mark.django_db
def test_classification_task_fails_when_there_is_no_working_copy(aws, source, settings):
    from photonix.classifiers.runners import results_for_model_on_photo
    from photonix.photos.utils.classification import process_classification_task

    library, pf, _ = import_swept(source)
    get_backend(library_locations(library)[1]).delete(object_key(library.id, 'derived', pf.id, SIZE_3840))
    empty_caches(settings)
    task = Task(type='classify.color', subject_id=pf.photo_id, library=library)
    task.save()
    process_classification_task(task, lambda photo_id: results_for_model_on_photo(object(), photo_id))
    task.refresh_from_db()
    assert task.status == 'F'


# --- 11. analysis_source and files that go away ---------------------------------------

@pytest.mark.django_db
def test_analysis_source_keeps_reading_a_file_the_sweep_removes(aws, source, settings):
    library, location = attach()
    path = make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    pf = PhotoFile.objects.get(photo__library=library)
    with analysis_source(pf) as readable:
        os.unlink(path)  # the sweep, mid-analysis
        assert Image.open(readable).width > 0
    assert not list((Path(settings.SCRATCH_DIR) / 'tmp').glob('fetch-pin-*'))


@pytest.mark.django_db
def test_analysis_source_falls_back_to_the_working_copy_when_the_file_vanishes(aws, source, settings, monkeypatch):
    library, pf, _ = import_swept(source)
    monkeypatch.setattr(storage_library, '_local_analysis_file', lambda photo_file: '/nonexistent/vanished.jpg')
    with analysis_source(PhotoFile.objects.get(pk=pf.pk)) as path:
        assert isinstance(path, DerivativePath) and Image.open(path).width > 0


@pytest.mark.django_db
def test_truncated_spool_is_not_used_for_analysis(aws, source, settings):
    library, location = attach()
    path = make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    run_pipeline()
    pf = PhotoFile.objects.get(photo__library=library)
    assert pf.spool_path
    path.write_bytes(path.read_bytes()[:1000])
    with analysis_source(pf) as used:
        assert isinstance(used, DerivativePath) and used.startswith(settings.THUMBNAIL_ROOT)


@pytest.mark.django_db
def test_truncated_cached_original_is_not_used_and_is_replaced(aws, source, settings):
    library, pf, original = import_swept(source)
    empty_caches(settings)
    pf = PhotoFile.objects.get(pk=pf.pk)
    cache = storage_library.original_cache_path(pf)
    cache.parent.mkdir(parents=True)
    cache.write_bytes(original[:1000])
    assert storage_library.cached_original(pf) is None
    assert ensure_original_local(pf) == str(cache)
    assert cache.read_bytes() == original


# --- 12b. Version bump replaces stale cache files ---------------------------------------

@pytest.mark.django_db
def test_version_bump_replaces_stale_files_in_the_cache(aws, source, settings):
    library, pf, _ = import_swept(source)
    PhotoFile.objects.filter(pk=pf.pk).update(derivatives_stored_version=1)
    empty_caches(settings)
    stale = []
    for size in ('256x256_cover_q50', '1920x1920_contain_q75', '3840x3840_contain_q75'):
        path = Path(settings.THUMBNAIL_ROOT) / 'photofile' / size / f'{pf.id}.jpg'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'stale marker')
        stale.append(path)
    Task(type='generate_thumbnails', subject_id=pf.photo_id, library=library).save()
    process_generate_thumbnails_tasks()
    assert PhotoFile.objects.get(pk=pf.pk).derivatives_stored_version == THUMBNAILER_VERSION
    for path in stale:
        assert path.read_bytes()[:3] == b'\xff\xd8\xff'

    # get_thumbnail(force_regenerate) with no source also remakes, not returns, the stale file
    stale[0].write_bytes(b'stale marker')
    get_thumbnail(photo_file=PhotoFile.objects.get(pk=pf.pk), width=256, height=256, crop='cover',
                  quality=50, force_regenerate=True, force_accurate=True)
    assert stale[0].read_bytes()[:3] == b'\xff\xd8\xff'
    assert not any(Path(settings.SCRATCH_DIR, 'originals').iterdir())


def test_storage_processor_worker_dispatches_fetch_original_tasks(monkeypatch):
    import queue
    from photonix.photos.management.commands import storage_processor

    monkeypatch.setattr(storage_processor, 'q', queue.Queue())  # leave the shared queue as it was
    handled = []
    monkeypatch.setattr(storage_processor, 'process_fetch_original_task', lambda subject_id, task: handled.append(('fetch', subject_id)))
    monkeypatch.setattr(storage_processor, 'process_store_original_task', lambda subject_id, task: handled.append(('store', subject_id)))

    class StubTask:
        def __init__(self, type, subject_id):
            self.type, self.subject_id = type, subject_id

    thread = threading.Thread(target=storage_processor.worker, daemon=True)
    thread.start()
    storage_processor.q.put(StubTask('fetch_original', 'a'))
    storage_processor.q.put(StubTask('store_original', 'b'))
    deadline = time.time() + 10
    while len(handled) < 2 and time.time() < deadline:
        time.sleep(0.05)
    storage_processor.q.put(None)
    thread.join(timeout=5)
    assert handled == [('fetch', 'a'), ('store', 'b')]


# --- Backend-wide breaker ----------------------------------------------------------

@pytest.mark.django_db
def test_one_backend_error_trips_the_location_breaker_for_other_keys(aws, source, settings, monkeypatch):
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    pf = PhotoFile.objects.select_related('photo__library').get(pk=pf.pk)
    location = library_locations(library)[1]
    calls = []
    failing_get(monkeypatch, calls)

    with pytest.raises(StorageUnavailable):
        ensure_derivative_local(pf, SIZE_256)
    assert len(calls) == 1
    assert 0 < redis_connection.ttl(storage_library._breaker_name(location)) <= 60

    # A different key at the same location fails fast with no backend call
    with pytest.raises(StorageUnavailable):
        ensure_derivative_local(pf, SIZE_3840)
    assert len(calls) == 1

    # A different location is unaffected
    class Other:
        id = 'another-location'
    storage_library._check_breaker(Other())

    # Expiry re-allows the network
    redis_connection.delete(storage_library._breaker_name(location))
    with pytest.raises(StorageUnavailable):
        ensure_derivative_local(pf, SIZE_3840)
    assert len(calls) == 2


@pytest.mark.django_db
def test_not_found_does_not_trip_the_breaker(aws, source, settings, monkeypatch):
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    pf = PhotoFile.objects.select_related('photo__library').get(pk=pf.pk)
    location = library_locations(library)[1]

    def missing(self, key, local_path):
        raise storage_library.ObjectNotFound(key)

    monkeypatch.setattr(S3Backend, 'get_to_file', missing)
    assert ensure_derivative_local(pf, SIZE_256) is None
    assert not redis_connection.exists(storage_library._breaker_name(location))


@pytest.mark.django_db
def test_breaker_window_expires(aws, source, settings, monkeypatch):
    library, pf, _ = import_swept(source)
    location = library_locations(library)[1]
    monkeypatch.setattr(storage_library, 'BREAKER_SECONDS', 1)
    storage_library._trip_breaker(location)
    with pytest.raises(StorageUnavailable):
        storage_library._check_breaker(location)
    time.sleep(1.2)
    storage_library._check_breaker(location)  # window over: allowed again


# --- Deep-zoom tiles and "Load original" (M5) -----------------------------------

LOAD_ORIGINAL = """
    mutation loadOriginal($photoId: ID!) {
        loadOriginal(photoId: $photoId) { ok pending tileMaxDimension }
    }
"""


def _graphql_client_for(library):
    from .conftest import ApiClient
    from .factories import LibraryUserFactory
    return ApiClient(user=LibraryUserFactory(library=library).user)


def _pretend_large(pf, width=8000, height=6000):
    PhotoFile.objects.filter(pk=pf.pk).update(width=width, height=height)
    pf.refresh_from_db()
    return pf


def _tile_size(photo_id, rotation=0):
    from io import BytesIO
    from PIL import Image

    response = Client().get(f'/thumbnailer/tile/{photo_id}/0/0/0.jpg?rotation={rotation}')
    assert response.status_code == 200
    return Image.open(BytesIO(response.content)).size


@pytest.mark.django_db
def test_remote_tile_comes_from_the_working_copy_and_the_cap_is_reported(aws, source, settings):
    from photonix.storage.library import tile_max_dimension, tile_source

    library, pf, _ = import_swept(source)
    empty_caches(settings)
    _pretend_large(pf)

    assert tile_max_dimension(pf) == 3840
    path, dimension = tile_source(pf)
    assert dimension == 3840
    assert Path(path) == Path(settings.THUMBNAIL_ROOT) / 'photofile' / '3840x3840_contain_q75' / f'{pf.id}.jpg'
    assert _tile_size(pf.photo_id) == (256, 256)
    # Serving a tile never fetched the original
    assert not Path(settings.SCRATCH_DIR, 'originals').exists()


@pytest.mark.django_db
def test_remote_tile_is_503_when_the_bucket_is_unreachable_and_404_without_a_working_copy(aws, source, settings, monkeypatch):
    library, pf, _ = import_swept(source)
    empty_caches(settings)

    def down(*args, **kwargs):
        raise storage_library.StorageUnavailable('down')
    monkeypatch.setattr(storage_library, 'ensure_derivative_local', down)
    assert Client().get(f'/thumbnailer/tile/{pf.photo_id}/0/0/0.jpg').status_code == 503
    monkeypatch.setattr(storage_library, 'ensure_derivative_local', lambda *a, **k: None)
    assert Client().get(f'/thumbnailer/tile/{pf.photo_id}/0/0/0.jpg').status_code == 404


@pytest.mark.django_db
def test_load_original_queues_one_task_then_tiles_use_the_original(aws, source, settings):
    from photonix.storage.library import process_load_original_task, tile_max_dimension, tile_source

    library, pf, original = import_swept(source)
    empty_caches(settings)
    _pretend_large(pf)
    client = _graphql_client_for(library)

    def call():
        return client.post_graphql(LOAD_ORIGINAL, {'photoId': str(pf.photo_id)})

    data = get_graphql_content(call())['data']['loadOriginal']
    assert data == {'ok': True, 'pending': True, 'tileMaxDimension': 3840}
    assert call().status_code == 200
    tasks = Task.objects.filter(type='load_original', subject_id=pf.id)
    assert tasks.count() == 1 and tasks.get().status == 'P'
    # The request fetched nothing
    assert not Path(settings.SCRATCH_DIR, 'originals').exists()
    assert not Task.objects.filter(type='fetch_original').exists()

    process_load_original_task(pf.id, tasks.get())
    assert Task.objects.get(type='load_original').status == 'C'
    data = get_graphql_content(call())['data']['loadOriginal']
    assert data == {'ok': True, 'pending': False, 'tileMaxDimension': 8000}
    assert tile_max_dimension(pf) == 8000
    path, dimension = tile_source(pf)
    assert dimension == 8000 and Path(path).read_bytes() == original
    assert _tile_size(pf.photo_id) == (256, 256)
    assert Task.objects.filter(type='load_original').count() == 1


@pytest.mark.django_db
def test_load_original_failure_is_reported_and_retried_after_the_wait(aws, source, settings, monkeypatch):
    from photonix.storage.library import process_load_original_task

    library, pf, _ = import_swept(source)
    empty_caches(settings)
    _pretend_large(pf)
    client = _graphql_client_for(library)
    call = lambda: get_graphql_content(client.post_graphql(LOAD_ORIGINAL, {'photoId': str(pf.photo_id)}))['data']['loadOriginal']  # noqa: E731
    assert call()['pending']

    def down(*args, **kwargs):
        raise storage_library.StorageUnavailable('down')
    monkeypatch.setattr(storage_library, '_fetch_decrypt', down)
    process_load_original_task(pf.id, Task.objects.get(type='load_original'))
    assert Task.objects.get(type='load_original').status == 'F'
    assert call() == {'ok': False, 'pending': False, 'tileMaxDimension': 3840}

    Task.objects.filter(type='load_original').update(finished_at=timezone.now() - timedelta(seconds=120))
    assert call()['pending'] is True
    assert Task.objects.get(type='load_original').status == 'P'


@pytest.mark.django_db
def test_load_original_of_a_raw_makes_the_scratch_jpeg_that_tiles_use(aws, source, settings):
    from photonix.storage.library import process_load_original_task, tile_source

    library, pf, _ = import_swept(source, name='synthetic.dng', raw=True)
    empty_caches(settings)
    assert not os.path.exists(pf.scratch_raw_path)
    _pretend_large(pf)

    _, state = storage_library.request_load_original(pf)
    assert state == 'pending'
    process_load_original_task(pf.id, Task.objects.get(type='load_original'))
    assert Task.objects.get(type='load_original').status == 'C'
    path, dimension = tile_source(pf)
    assert path == pf.scratch_raw_path and os.path.getsize(path) > 0 and dimension == 8000
    assert _tile_size(pf.photo_id) == (256, 256)


@pytest.mark.django_db
def test_working_copy_is_the_cap_only_when_smaller_than_the_photo(aws, source, settings):
    from photonix.storage.library import tile_max_dimension

    library, pf, _ = import_swept(source)
    empty_caches(settings)
    full = max(pf.width, pf.height)
    assert full < 3840 and tile_max_dimension(pf) == full


@pytest.mark.django_db
def test_local_photo_tiles_and_load_original_are_unchanged(source, settings):
    from photonix.photos.models import Photo
    from photonix.photos.utils.db import record_photo
    from photonix.storage.library import tile_max_dimension, tile_source
    from .factories import LibraryFactory

    library = LibraryFactory()
    photo = record_photo(str(make_jpeg(source)), library)
    pf = photo.base_file
    # Larger than the 3840 working copy, so a cap would show if one applied
    pf = _pretend_large(pf)
    assert tile_source(pf) == (pf.base_image_path, 8000)
    assert tile_max_dimension(pf) == 8000
    client = _graphql_client_for(library)
    data = get_graphql_content(client.post_graphql(LOAD_ORIGINAL, {'photoId': str(photo.id)}))['data']['loadOriginal']
    assert data == {'ok': True, 'pending': False, 'tileMaxDimension': 8000}
    query = 'query p($id: UUID!) { photo(id: $id) { tileMaxDimension } }'
    shown = get_graphql_content(client.post_graphql(query, {'id': str(photo.id)}))['data']['photo']
    assert shown['tileMaxDimension'] == 8000
    assert not Task.objects.filter(type='load_original').exists()
    assert _tile_size(photo.id) == (256, 256)


@pytest.mark.django_db
def test_storage_processor_worker_dispatches_load_original_tasks(monkeypatch):
    import queue
    from photonix.photos.management.commands import storage_processor

    monkeypatch.setattr(storage_processor, 'q', queue.Queue())
    handled = []
    monkeypatch.setattr(storage_processor, 'process_load_original_task', lambda subject_id, task: handled.append(subject_id))

    class StubTask:
        type, subject_id = 'load_original', 'a'

    thread = threading.Thread(target=storage_processor.worker, daemon=True)
    thread.start()
    storage_processor.q.put(StubTask())
    deadline = time.time() + 10
    while not handled and time.time() < deadline:
        time.sleep(0.05)
    storage_processor.q.put(None)
    thread.join(timeout=5)
    assert handled == ['a']


@pytest.mark.django_db
def test_photo_tile_max_dimension_is_capped_for_remote_only(aws, source, settings):
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    _pretend_large(pf)
    client = _graphql_client_for(library)
    query = 'query p($id: UUID!) { photo(id: $id) { tileMaxDimension } }'
    shown = get_graphql_content(client.post_graphql(query, {'id': str(pf.photo_id)}))['data']['photo']
    assert shown['tileMaxDimension'] == 3840


def _raw_conversion(settings, pf, age=True):
    raw_dir = Path(settings.SCRATCH_DIR) / 'raw'
    raw_dir.mkdir(parents=True, exist_ok=True)
    path = raw_dir / f'{pf.id}.jpg'
    path.write_bytes(b'r' * 100)
    if age:
        _age(path)
    return path


@pytest.mark.django_db
def test_prune_trims_raw_conversions_of_swept_rows_under_the_originals_budget(aws, source, settings):
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    settings.DERIVATIVE_CACHE_MAX_BYTES = 10 ** 12
    settings.SCRATCH_ORIGINALS_MAX_BYTES = 10 ** 6
    old = _raw_conversion(settings, pf)
    prune_caches()
    assert old.exists()  # under the budget
    settings.SCRATCH_ORIGINALS_MAX_BYTES = 0
    prune_caches()
    assert not old.exists()


@pytest.mark.django_db
def test_prune_keeps_raw_conversions_that_are_recent_or_still_needed(aws, source, settings):
    library, pf, _ = import_swept(source)
    empty_caches(settings)
    settings.DERIVATIVE_CACHE_MAX_BYTES = 10 ** 12
    settings.SCRATCH_ORIGINALS_MAX_BYTES = 0
    recent = _raw_conversion(settings, pf, age=False)
    prune_caches()
    assert recent.exists()
    _age(recent)
    # Not swept yet: analysis still reads the conversion
    PhotoFile.objects.filter(pk=pf.pk).update(spool_path=str(source / 'x.cr2'))
    prune_caches()
    assert recent.exists()
    PhotoFile.objects.filter(pk=pf.pk).update(spool_path='')
    PhotoFile.objects.filter(pk=pf.pk).update(storage_state='U')
    prune_caches()
    assert recent.exists()
    PhotoFile.objects.filter(pk=pf.pk).update(storage_state='V')
    prune_caches()
    assert not recent.exists()
