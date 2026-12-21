import io
import json
import os
import shutil
import subprocess
import uuid
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from photonix.photos.models import PhotoFile
from photonix.photos.utils.organise import import_photos_to_remote_library
from photonix.storage import crypto
from photonix.storage import integrity
from photonix.storage.backends import get_backend
from photonix.storage.library import library_locations, object_key, sweep_spool
from photonix.photos.utils.redis import redis_connection

from .test_raw_processing import build_synthetic_dng
from .test_storage_ingest import (aws, attach, clear_crypto_caches, keys, make_jpeg,  # noqa: F401
                                  reset_backoff, run_pipeline, source)
from .test_storage_setup import BUCKET


@pytest.fixture(autouse=True)
def dirs(settings, tmp_path):
    settings.THUMBNAIL_ROOT = str(tmp_path / 'cache' / 'thumbnails')
    settings.CACHE_DIR = str(tmp_path / 'cache')
    settings.SCRATCH_DIR = str(tmp_path / 'scratch')
    for key in redis_connection.scan_iter('photonix:storage-manifest:*'):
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


@pytest.fixture
def lib(aws, source):  # noqa: F811
    """A remote library with a JPEG and a raw file imported, verified and swept."""
    library, location = attach()
    make_jpeg(source)
    build_synthetic_dng(str(source / 'synthetic.dng'))
    import_photos_to_remote_library(str(source), library)
    run_pipeline()
    sweep_spool()
    rows = {os.path.basename(pf.path): pf for pf in PhotoFile.objects.filter(photo__library=library)}
    assert {pf.storage_state for pf in rows.values()} == {'V'}
    return library, location, rows, get_backend(location)


def orig_key(library, pf):
    return object_key(library.id, 'originals', pf.id)


def put_object(aws, key, body=b'junk'):
    aws.put_object(Bucket=BUCKET, Key=key, Body=body)


@contextmanager
def listing_times(shift):
    """Make the bucket listing report later (or earlier) write times: shift(key) -> timedelta or None."""
    from photonix.storage.backends import S3Backend
    real = S3Backend.list

    def patched(self, prefix=''):
        for info in real(self, prefix):
            delta = shift(info.key)
            yield replace(info, last_modified=info.last_modified + delta) if delta else info

    with mock.patch.object(S3Backend, 'list', patched):
        yield


def manifests_later(days=2):
    """Pretend every manifest was written `days` after the objects around it."""
    return listing_times(lambda key: timedelta(days=days) if '/manifest/' in key else None)


def row_snapshot():
    return list(PhotoFile.objects.order_by('id').values())


# --- fsck -------------------------------------------------------------------

@pytest.mark.django_db
def test_clean_library_passes_shallow_and_deep(lib):
    library, *_ = lib
    code, out, err = run('storage_fsck', str(library.id))
    assert code == 0, out + err
    assert 'OK' in out
    code, out, err = run('storage_fsck', str(library.id), '--deep')
    assert code == 0, out + err
    assert '2 originals deep-checked' in out


@pytest.mark.django_db
def test_reports_a_deleted_object_and_a_deleted_derivative(aws, lib):
    library, _, rows, backend = lib
    pf = rows['tree.jpg']
    backend.delete(orig_key(library, pf))
    derived = next(k for k in keys(aws) if f'/derived/{rows["synthetic.dng"].id}/' in k)
    aws.delete_object(Bucket=BUCKET, Key=derived)
    before = row_snapshot()
    code, out, err = run('storage_fsck', str(library.id))
    assert code == 1
    assert 'Objects missing from the bucket: 1' in out and str(pf.id) in out
    assert 'Derivatives missing from the bucket: 1' in out
    assert row_snapshot() == before  # fsck only reports


@pytest.mark.django_db
def test_reports_a_truncated_object(aws, lib):
    library, _, rows, _ = lib
    key = orig_key(library, rows['tree.jpg'])
    body = aws.get_object(Bucket=BUCKET, Key=key)['Body'].read()
    put_object(aws, key, body[:len(body) // 2])
    code, out, _ = run('storage_fsck', str(library.id))
    assert code == 1
    assert 'Objects whose size differs from the database: 1' in out


@pytest.mark.django_db
def test_reports_an_orphan_but_never_deletes_young_ones(aws, lib):
    library, *_ = lib
    orphan = f'{library.id}/originals/{uuid.uuid4()}.age'
    put_object(aws, orphan)
    code, out, _ = run('storage_fsck', str(library.id))
    assert code == 1 and 'Orphan objects' in out and orphan in out
    # Dry run by default, and a fresh object is under the grace period anyway
    run('storage_manifest', str(library.id))  # deleting orphans needs a readable manifest
    code, out, _ = run('storage_fsck', str(library.id), '--delete-orphans')
    assert 'Dry run' in out and orphan in keys(aws)
    code, out, _ = run('storage_fsck', str(library.id), '--delete-orphans', '--yes')
    assert orphan in keys(aws) and code == 1


@pytest.mark.django_db
def test_delete_orphans_needs_yes_and_only_quarantines_old_unreferenced_objects(aws, lib):
    library, _, rows, _ = lib
    old_orphan = f'{library.id}/originals/{uuid.uuid4()}.age'
    old_derived_orphan = f'{library.id}/derived/{uuid.uuid4()}/256x256_cover_q50.jpg.age'
    manifest = None
    stray = f'{library.id}/notes.txt'
    # The row exists in state S: its object (even an old one) is never an orphan
    spooled = rows['tree.jpg']
    PhotoFile.objects.filter(pk=spooled.pk).update(storage_state='S')
    integrity.write_manifest(library)
    for key in (old_orphan, old_derived_orphan, stray):
        put_object(aws, key)
    future = timezone.now() + timedelta(days=3)
    before = row_snapshot()

    with manifests_later():
        report = integrity.fsck(library, delete_orphans=True, confirm=False, now=future)
    assert sorted(k for _, k in report.would_delete) == sorted([old_orphan, old_derived_orphan])
    assert {old_orphan, old_derived_orphan, stray} <= set(keys(aws))

    with manifests_later():
        report = integrity.fsck(library, delete_orphans=True, confirm=True, now=future)
    assert sorted(report.quarantined) == sorted([old_orphan, old_derived_orphan])
    remaining = set(keys(aws))
    assert old_orphan not in remaining and old_derived_orphan not in remaining
    day = f'{future:%Y%m%d}'
    assert f'{library.id}/quarantine/{day}/originals/{old_orphan.rsplit("/", 1)[1]}' in remaining
    assert f'{library.id}/quarantine/{day}/derived/{old_derived_orphan.split("/derived/", 1)[1]}' in remaining
    assert stray in remaining and any('/manifest/' in k for k in remaining)
    assert orig_key(library, spooled) in remaining
    assert row_snapshot() == [r for r in before]  # no row touched
    assert 'Unrecognised objects' in run('storage_fsck', str(library.id))[1]


@pytest.mark.django_db
def test_orphan_of_another_library_prefix_is_not_listed_or_deleted(aws, lib):
    library, *_ = lib
    other = f'{uuid.uuid4()}/originals/{uuid.uuid4()}.age'
    put_object(aws, other)
    integrity.write_manifest(library)
    report = integrity.fsck(library, delete_orphans=True, confirm=True, now=timezone.now() + timedelta(days=3))
    assert other in keys(aws) and not report.found['orphan']


@pytest.mark.django_db
def test_row_referenced_by_another_library_keeps_its_object(aws, lib):
    library, location, rows, _ = lib
    # An object with this library's prefix whose id belongs to a row of some other library
    other_library, _ = attach()
    foreign_id = uuid.uuid4()
    key = f'{library.id}/originals/{foreign_id}.age'
    put_object(aws, key)
    from .factories import PhotoFactory
    photo = PhotoFactory(library=other_library)
    PhotoFile.objects.filter(photo=photo).delete()
    PhotoFile.objects.create(
        id=foreign_id, photo=photo, path='x/y.jpg', file_modified_at=timezone.now(), bytes=1,
        storage_state='S')
    integrity.write_manifest(library)
    report = integrity.fsck(library, delete_orphans=True, confirm=True, now=timezone.now() + timedelta(days=3))
    assert key in keys(aws) and key not in report.quarantined


@pytest.mark.django_db
def test_row_stuck_in_u_is_reported(lib):
    library, _, rows, _ = lib
    PhotoFile.objects.filter(pk=rows['tree.jpg'].pk).update(
        storage_state='U', updated_at=timezone.now() - timedelta(hours=3))
    code, out, _ = run('storage_fsck', str(library.id))
    assert code == 1 and 'Rows stuck in S or U: 1' in out
    # A row that was updated a moment ago is just in flight
    PhotoFile.objects.filter(pk=rows['tree.jpg'].pk).update(updated_at=timezone.now())
    assert run('storage_fsck', str(library.id))[0] == 0


@pytest.mark.django_db
def test_deep_catches_an_object_replaced_by_another_valid_age_file(aws, lib, tmp_path):
    library, _, rows, _ = lib
    pf = rows['tree.jpg']
    key = orig_key(library, pf)
    other = tmp_path / 'other'
    other.write_bytes(os.urandom(pf.bytes))  # same length, so the same ciphertext size
    forged = tmp_path / 'forged.age'
    crypto.encrypt_file(str(other), str(forged), library)
    # age ciphertext length depends only on plaintext length
    assert forged.stat().st_size == pf.stored_bytes
    put_object(aws, key, forged.read_bytes())
    assert run('storage_fsck', str(library.id))[0] == 0  # sizes agree: shallow can't tell
    code, out, _ = run('storage_fsck', str(library.id), '--deep')
    assert code == 1 and 'Originals that fail the deep check: 1' in out and str(pf.id) in out


@pytest.mark.django_db
def test_listing_failure_is_an_error_not_a_pile_of_missing_objects(lib):
    library, *_ = lib
    with mock.patch('photonix.storage.backends.S3Backend.list', side_effect=RuntimeError('boom')):
        code, out, err = run('storage_fsck', str(library.id))
    assert code == 1 and 'Could not read the bucket' in err and 'missing' not in out


# --- manifest ---------------------------------------------------------------

def decrypt_manifest(aws, library, key, tmp_path):
    enc = tmp_path / 'm.age'
    enc.write_bytes(aws.get_object(Bucket=BUCKET, Key=key)['Body'].read())
    crypto.decrypt_file(str(enc), str(tmp_path / 'm.jsonl'), library)
    return [json.loads(line) for line in (tmp_path / 'm.jsonl').read_text().splitlines()]


@pytest.mark.django_db
def test_manifest_decrypts_and_lists_every_object(aws, lib, tmp_path):
    library, _, rows, _ = lib
    bucket_keys = set(keys(aws))
    code, out, _ = run('storage_manifest', str(library.id))
    assert code == 0
    manifest_keys = [k for k in keys(aws) if '/manifest/' in k]
    assert len(manifest_keys) == 1 and manifest_keys[0].endswith('.jsonl.age')
    lines = decrypt_manifest(aws, library, manifest_keys[0], tmp_path)
    assert {line['key'] for line in lines} == bucket_keys
    originals = {line['photofile_id']: line for line in lines if line['role'] == 'original'}
    pf = rows['tree.jpg']
    entry = originals[str(pf.id)]
    assert entry['path'] == pf.path and entry['sha256'] == pf.sha256 and entry['bytes'] == pf.bytes
    assert entry['photo_id'] == str(pf.photo_id) and entry['mimetype'] == pf.mimetype
    assert set(entry) >= {'key', 'role', 'photo_id', 'photofile_id', 'path', 'sha256', 'bytes', 'mimetype', 'taken_at'}
    # The manifest itself is not an orphan and doesn't upset fsck
    assert run('storage_fsck', str(library.id))[0] == 0
    # Without the right key it doesn't decrypt
    other, _ = attach()
    with pytest.raises(crypto.AgeError):
        enc = tmp_path / 'm.age'
        crypto.decrypt_file(str(enc), str(tmp_path / 'no'), other)


@pytest.mark.django_db
def test_manifest_keeps_the_newest_seven_and_a_same_day_rerun_never_overwrites(aws, lib):
    library, *_ = lib
    base = datetime(2026, 3, 1, 12, tzinfo=dt_timezone.utc)
    for i in range(9):
        integrity.write_manifest(library, today=base + timedelta(days=i))
    integrity.write_manifest(library, today=base + timedelta(days=8))
    names = sorted(k.rsplit('/', 1)[1] for k in keys(aws) if '/manifest/' in k)
    # The newest seven, and the oldest of the month
    assert names == [f'manifest-202603{d:02d}T120000Z.jsonl.age' for d in (1, 4, 5, 6, 7, 8, 9)] + [
        'manifest-20260309T120001Z.jsonl.age']


@pytest.mark.django_db
def test_nightly_manifest_runs_once_per_day_per_library(lib):
    library, *_ = lib
    now = timezone.now()
    with mock.patch.object(integrity, 'write_manifest', return_value=('k', 1)) as write:
        integrity.run_nightly_manifests(now=now)
        integrity.run_nightly_manifests(now=now + timedelta(minutes=5))
        assert write.call_count == 1
        integrity.run_nightly_manifests(now=now + timedelta(days=1))
        assert write.call_count == 2


@pytest.mark.django_db
def test_nightly_manifest_failure_is_logged_and_retried_later_not_every_run(lib, caplog):
    library, *_ = lib
    with mock.patch.object(integrity, 'write_manifest', side_effect=RuntimeError('bucket down')) as write:
        integrity.run_nightly_manifests()
        integrity.run_nightly_manifests()
    assert write.call_count == 1 and 'writing the manifest of library' in caplog.text


@pytest.mark.django_db
def test_housekeeping_carries_on_when_the_manifest_fails(lib, caplog, monkeypatch):
    from photonix.photos.management.commands.housekeeping import Command

    def boom(*a, **k):
        raise RuntimeError('boom')

    monkeypatch.setattr(integrity, 'run_nightly_manifests', boom)
    Command().housekeeping()
    assert 'writing the library manifests failed' in caplog.text


@pytest.mark.django_db
def test_housekeeping_writes_the_manifest(aws, lib):
    from photonix.photos.management.commands.housekeeping import Command

    Command().housekeeping()
    assert any('/manifest/' in k for k in keys(aws))


# --- export -----------------------------------------------------------------

@pytest.mark.django_db
def test_export_writes_verified_files_and_is_resumable(lib, tmp_path):
    library, _, rows, _ = lib
    dest = tmp_path / 'out'
    code, out, err = run('export_library', str(library.id), '--to', str(dest))
    assert code == 0, out + err
    for pf in rows.values():
        written = dest / pf.path
        assert written.stat().st_size == pf.bytes
        assert integrity.sha256_file(str(written)) == pf.sha256
    assert not [p for p in dest.iterdir() if p.name.startswith('.photonix-export-')]
    code, out, _ = run('export_library', str(library.id), '--to', str(dest))
    assert code == 0 and 'Exported 0 file(s)' in out and '2 already present' in out


@pytest.mark.django_db
def test_export_never_escapes_to_and_never_overwrites(aws, lib, tmp_path):
    library, _, rows, _ = lib
    (tmp_path / 'deep').mkdir()
    dest = tmp_path / 'deep' / 'out'
    outside = tmp_path / 'deep' / 'escape.jpg'
    jpeg, dng = rows['tree.jpg'], rows['synthetic.dng']
    PhotoFile.objects.filter(pk=jpeg.pk).update(path='../escape.jpg')
    PhotoFile.objects.filter(pk=dng.pk).update(path=f'{tmp_path}/abs/synthetic.dng')
    before = {p for p in tmp_path.rglob('*')}
    code, out, err = run('export_library', str(library.id), '--to', str(dest))
    assert code == 0, out + err
    assert '2 with an unsafe stored path' in out
    assert not outside.exists() and not (tmp_path / 'abs').exists()
    for pf, name in ((jpeg, 'escape.jpg'), (dng, 'synthetic.dng')):
        assert (dest / '_unsafe-paths' / str(pf.id) / name).is_file()
    new = {p for p in tmp_path.rglob('*')} - before
    assert all(str(dest) in str(p) for p in new)

    # A symlink inside --to that points outside is not followed
    link_target = tmp_path / 'elsewhere'
    link_target.mkdir()
    dest2 = tmp_path / 'out2'
    dest2.mkdir()
    (dest2 / 'link').symlink_to(link_target)
    PhotoFile.objects.filter(pk=jpeg.pk).update(path='link/tree.jpg')
    run('export_library', str(library.id), '--to', str(dest2))
    assert list(link_target.iterdir()) == []
    assert (dest2 / '_unsafe-paths' / str(jpeg.id) / 'tree.jpg').is_file()

    # An existing file with other content is left alone and reported
    dest3 = tmp_path / 'out3'
    (dest3 / 'a').mkdir(parents=True)
    PhotoFile.objects.filter(pk=jpeg.pk).update(path='a/tree.jpg')
    (dest3 / 'a' / 'tree.jpg').write_bytes(b'mine')
    code, out, err = run('export_library', str(library.id), '--to', str(dest3))
    assert code == 1 and 'left alone' in out
    assert (dest3 / 'a' / 'tree.jpg').read_bytes() == b'mine'


@pytest.mark.django_db
def test_export_reports_a_missing_object_and_a_wrong_hash(aws, lib, tmp_path):
    library, _, rows, backend = lib
    backend.delete(orig_key(library, rows['tree.jpg']))
    PhotoFile.objects.filter(pk=rows['synthetic.dng'].pk).update(sha256='0' * 64)
    code, out, _ = run('export_library', str(library.id), '--to', str(tmp_path / 'out'))
    assert code == 1 and 'Failures: 2' in out
    assert not [p for p in (tmp_path / 'out').rglob('*') if p.is_file()]


@pytest.mark.django_db
def test_safe_destination_unit(tmp_path):
    root = str(tmp_path)
    for bad in ('../x.jpg', 'a/../../x.jpg', '/etc/passwd', '..', '', 'a/..'):
        dest, redirected = integrity.safe_destination(root, bad, 'id1')
        assert redirected and dest.startswith(str(tmp_path) + os.sep)
    dest, redirected = integrity.safe_destination(root, '2024/01/02/a.jpg', 'id1')
    assert not redirected and dest == str(tmp_path / '2024/01/02/a.jpg')


# --- recovery ---------------------------------------------------------------

SCRIPT = os.path.join(os.path.dirname(__file__), '..', 'system', 'recover_library.sh')


def copy_bucket(aws, target):
    """Stand in for `rclone copy remote:bucket target`: a plain copy of every object."""
    for key in keys(aws):
        path = target / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(aws.get_object(Bucket=BUCKET, Key=key)['Body'].read())


@pytest.mark.django_db
@pytest.mark.parametrize('reader', ['jq', 'python3'])
def test_recovery_script_rebuilds_the_tree_from_the_manifest_and_age_only(aws, lib, tmp_path, reader):
    """The script runs as its own process with no Django, no database and no
    photonix on its path: only the key file and a directory holding what
    `rclone copy` would have produced (a local directory stands in for
    rclone, which only copies the objects)."""
    library, _, rows, _ = lib
    run('storage_manifest', str(library.id))
    copy = tmp_path / 'copy'
    copy_bucket(aws, copy)
    key_file = tmp_path / 'key.txt'
    key_file.write_text(crypto.library_identity(library) + '\n')
    restore = tmp_path / 'restore'
    # A PATH holding only the tools the script documents (and the one JSON reader under test)
    tools = tmp_path / 'bin'
    tools.mkdir()
    needed = ['age', 'bash', 'cp', 'sha256sum', 'base64', 'ls', 'sort', 'tail', 'mkdir', 'mktemp', 'rm', 'mv',
              'cut', 'head', 'dirname', 'basename', 'cat', 'pwd', reader]
    for name in needed:
        found = shutil.which(name)
        if not found and name == 'jq':
            pytest.skip('jq is not installed in this image; the python3 reader is tested')
        assert found, name
        (tools / name).symlink_to(found)
    env = {'PATH': str(tools), 'HOME': str(tmp_path)}
    result = subprocess.run(
        [shutil.which('bash'), SCRIPT, str(copy / str(library.id)), str(key_file), str(restore)],
        env=env, capture_output=True, text=True, cwd=str(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'Recovered 2 file(s)' in result.stdout
    for pf in rows.values():
        assert integrity.sha256_file(str(restore / pf.path)) == pf.sha256

    # Re-running skips what is there; a wrong key fails without writing
    result = subprocess.run(
        [shutil.which('bash'), SCRIPT, str(copy / str(library.id)), str(key_file), str(restore)],
        env=env, capture_output=True, text=True, cwd=str(tmp_path))
    assert result.returncode == 0 and 'skipped 2' in result.stdout
    wrong = tmp_path / 'wrong.txt'
    wrong.write_text(crypto.generate_identity()[0] + '\n')
    result = subprocess.run(
        [shutil.which('bash'), SCRIPT, str(copy / str(library.id)), str(wrong), str(tmp_path / 'restore2')],
        env=env, capture_output=True, text=True, cwd=str(tmp_path))
    assert result.returncode != 0
    assert not [p for p in (tmp_path / 'restore2').rglob('*') if p.is_file()]


def test_recovery_script_does_not_use_photonix_or_the_database():
    text = open(SCRIPT).read()
    code = '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('#'))
    for forbidden in ('import photonix', 'manage.py', 'DJANGO', 'psql', 'redis'):
        assert forbidden not in code


# --- review fixes: orphans, manifests, fsck ---------------------------------

def manifest_names(aws):
    return sorted(k.rsplit('/', 1)[1] for k in keys(aws) if '/manifest/' in k)


@pytest.mark.django_db
def test_delete_orphans_without_yes_keeps_an_old_orphan_and_yes_quarantines_it(aws, lib):
    library, *_ = lib
    run('storage_manifest', str(library.id))
    orphan = f'{library.id}/originals/{uuid.uuid4()}.age'
    put_object(aws, orphan)
    with mock.patch('photonix.photos.management.commands.storage_fsck.ORPHAN_GRACE', timedelta(0)), \
            manifests_later():
        code, out, _ = run('storage_fsck', str(library.id), '--delete-orphans')
        assert 'would quarantine 1' in out and orphan in keys(aws)
        run('storage_fsck', str(library.id), '--delete-orphans', '--yes')
    assert orphan not in keys(aws)


@pytest.mark.django_db
def test_restored_database_never_loses_objects_a_manifest_lists(aws, lib):
    library, _, rows, _ = lib
    run('storage_manifest', str(library.id))
    before = set(keys(aws))
    PhotoFile.objects.filter(photo__library=library).delete()  # as if restored from an older backup
    with mock.patch('photonix.photos.management.commands.storage_fsck.ORPHAN_GRACE', timedelta(0)):
        code, out, _ = run('storage_fsck', str(library.id), '--delete-orphans', '--yes')
    assert code == 1
    assert set(keys(aws)) == before
    assert 'in a manifest but not in the database' in out
    assert 'Quarantined 0 orphan' in out
    report = integrity.fsck(library, delete_orphans=True, confirm=True, now=timezone.now() + timedelta(days=3))
    assert report.quarantined == [] and len(report.found['in_manifest']) == 8 and not report.found['orphan']


@pytest.mark.django_db
def test_delete_orphans_refuses_without_a_readable_manifest(aws, lib):
    library, *_ = lib
    orphan = f'{library.id}/originals/{uuid.uuid4()}.age'
    put_object(aws, orphan)
    with mock.patch('photonix.photos.management.commands.storage_fsck.ORPHAN_GRACE', timedelta(0)):
        code, out, err = run('storage_fsck', str(library.id), '--delete-orphans', '--yes')
    assert code == 1 and 'Refusing to delete orphans' in err and orphan in keys(aws)
    put_object(aws, f'{library.id}/manifest/manifest-20200101.jsonl.age')  # present but unreadable
    code, out, err = run('storage_fsck', str(library.id), '--delete-orphans', '--yes')
    assert code == 1 and 'Refusing' in err and orphan in keys(aws)


@pytest.mark.django_db
def test_one_unreadable_manifest_refuses_deletion_even_with_readable_ones(aws, lib):
    from photonix.storage.integrity import OrphanDeleteRefused

    library, *_ = lib
    integrity.write_manifest(library)
    orphan = f'{library.id}/originals/{uuid.uuid4()}.age'
    put_object(aws, orphan)
    put_object(aws, f'{library.id}/manifest/manifest-20200101.jsonl.age')  # junk, not decryptable
    with manifests_later(), pytest.raises(OrphanDeleteRefused, match='every manifest'):
        integrity.fsck(library, delete_orphans=True, confirm=True, now=timezone.now() + timedelta(days=3))
    # A transient GET failure counts the same
    aws.delete_object(Bucket=BUCKET, Key=f'{library.id}/manifest/manifest-20200101.jsonl.age')
    with manifests_later(), mock.patch.object(integrity, '_manifest_scan', return_value=None), \
            pytest.raises(OrphanDeleteRefused):
        integrity.fsck(library, delete_orphans=True, confirm=True, now=timezone.now() + timedelta(days=3))
    assert orphan in keys(aws)


def _dng_keys(aws, library, rows):
    return {k for k in keys(aws) if str(rows['synthetic.dng'].id) in k}


@pytest.mark.django_db
def test_restore_then_a_shrunken_nightly_manifest_deletes_nothing(aws, lib):
    library, _, rows, _ = lib
    dng = rows['synthetic.dng']
    # Manifest A lists only the jpeg; the dng's objects were uploaded after it
    PhotoFile.objects.filter(pk=dng.pk).update(storage_state='S')
    integrity.write_manifest(library)
    PhotoFile.objects.filter(pk=dng.pk).update(storage_state='V')
    PhotoFile.objects.filter(photo__library=library).delete()   # the restore: rows are gone
    integrity.write_manifest(library, today=timezone.now() + timedelta(days=1))   # the next night: empty, shrunken
    dng_keys = _dng_keys(aws, library, rows)
    assert dng_keys

    manifest_a = sorted(k for k in keys(aws) if '/manifest/' in k)[0]

    def shift(key):
        if key in dng_keys:
            return timedelta(days=1)      # uploaded after manifest A
        if '/manifest/' in key and key != manifest_a:
            return timedelta(days=2)      # the post-restore manifest, written after the objects existed
        return None

    with listing_times(shift):
        report = integrity.fsck(library, delete_orphans=True, confirm=True, now=timezone.now() + timedelta(days=5))
    assert report.quarantined == [] and report.would_delete == []
    assert set(report.skipped_uncovered) == dng_keys
    assert any('not covered by a usable (non-shrunken) manifest; not quarantined' in item for item in report.found['orphan'])
    assert dng_keys <= set(keys(aws))


@pytest.mark.django_db
def test_object_newer_than_the_newest_manifest_is_kept(aws, lib):
    library, *_ = lib
    integrity.write_manifest(library)
    orphan = f'{library.id}/originals/{uuid.uuid4()}.age'
    put_object(aws, orphan)
    report = integrity.fsck(library, delete_orphans=True, confirm=True, now=timezone.now() + timedelta(days=3))
    assert report.quarantined == [] and orphan in keys(aws) and report.skipped_uncovered == [orphan]


@pytest.mark.django_db
def test_an_old_object_that_never_got_a_row_is_quarantined_after_normal_manifests(aws, lib):
    library, *_ = lib
    orphan = f'{library.id}/originals/{uuid.uuid4()}.age'
    put_object(aws, orphan)
    base = timezone.now()
    for i in range(3):
        integrity.write_manifest(library, today=base + timedelta(days=i))
    with manifests_later():
        report = integrity.fsck(library, delete_orphans=True, confirm=True, now=base + timedelta(days=5))
    assert report.quarantined == [orphan] and orphan not in keys(aws)


@pytest.mark.django_db
def test_include_manifest_listed_quarantines_objects_of_deleted_rows(aws, lib):
    library, *_ = lib
    base = timezone.now()
    integrity.write_manifest(library, today=base)
    before = set(keys(aws))
    PhotoFile.objects.filter(photo__library=library).delete()
    now = base + timedelta(days=3)
    # Default: reported, never quarantined
    report = integrity.fsck(library, delete_orphans=True, confirm=True, now=now)
    assert report.quarantined == [] and set(keys(aws)) == before
    # Flag without --yes: dry run
    report = integrity.fsck(library, delete_orphans=True, include_manifest_listed=True, now=now)
    assert report.quarantined == [] and report.would_delete and len(report.found['in_manifest']) == 8
    # Within the grace period nothing moves
    report = integrity.fsck(library, delete_orphans=True, confirm=True, include_manifest_listed=True,
                            now=base + timedelta(minutes=5))
    assert report.quarantined == [] and set(keys(aws)) == before
    report = integrity.fsck(library, delete_orphans=True, confirm=True, include_manifest_listed=True, now=now)
    assert len(report.quarantined) == 8 and quarantine_keys(aws)
    assert not [k for k in report.quarantined if k in keys(aws)]


@pytest.mark.django_db
def test_include_manifest_listed_still_spares_objects_with_a_row(aws, lib):
    library, *_ = lib
    integrity.write_manifest(library)
    before = set(keys(aws))
    report = integrity.fsck(library, delete_orphans=True, confirm=True, include_manifest_listed=True,
                            now=timezone.now() + timedelta(days=3))
    assert report.quarantined == [] and set(keys(aws)) == before


@pytest.mark.django_db
def test_include_manifest_listed_needs_delete_orphans(lib):
    library, *_ = lib
    code, out, err = run('storage_fsck', str(library.id), '--include-manifest-listed')
    assert code == 1 and '--delete-orphans' in err


@pytest.mark.django_db
def test_non_canonical_key_ids_are_not_orphans_of_existing_rows(aws, lib):
    library, _, rows, _ = lib
    pf = rows['tree.jpg']
    integrity.write_manifest(library)
    upper = f'{library.id}/originals/{str(pf.id).upper()}.age'
    bare = f'{library.id}/originals/{pf.id.hex}.age'
    put_object(aws, upper)
    put_object(aws, bare)
    report = integrity.fsck(library, delete_orphans=True, confirm=True, now=timezone.now() + timedelta(days=3))
    assert not report.found['orphan'] and report.quarantined == []
    assert {upper, bare} <= set(keys(aws))


@pytest.mark.django_db
def test_rows_changed_during_the_check_are_not_judged(aws, lib):
    library, _, rows, _ = lib
    pf = rows['tree.jpg']
    real = integrity._list_library

    def racing(backend, lib_):
        listing = real(backend, lib_)
        listing.pop(orig_key(library, pf), None)  # the object was not there at listing time...
        PhotoFile.objects.filter(pk=pf.pk).update(updated_at=timezone.now())  # ...the row changed since
        return listing

    with mock.patch.object(integrity, '_list_library', racing):
        report = integrity.fsck(library)
    assert report.found['missing'] == [] and len(report.changed_during) == 1


@pytest.mark.django_db
def test_deep_aborts_in_an_outage_and_resumes(aws, lib):
    from photonix.storage.backends import BucketUnreachable

    library, _, rows, _ = lib
    with mock.patch('photonix.storage.backends.S3Backend.get_to_file', side_effect=RuntimeError('boom')), \
            mock.patch.object(integrity, 'DEEP_MAX_CONSECUTIVE_ERRORS', 2):
        code, out, err = run('storage_fsck', str(library.id), '--deep')
    assert code == 1 and 'Aborting the deep check' in err and '--resume-after' in err
    with mock.patch('photonix.storage.backends.S3Backend.get_to_file', side_effect=BucketUnreachable('down')):
        code, out, err = run('storage_fsck', str(library.id), '--deep')
    assert code == 1 and 'Aborting the deep check' in err and 'Originals that could not be read' not in out
    first = sorted(pf.id for pf in rows.values())[0]
    code, out, err = run('storage_fsck', str(library.id), '--deep', '--resume-after', str(first))
    assert code == 0, out + err
    assert '1 originals deep-checked' in out


def test_leftover_staging_dirs_are_pruned_after_an_hour(settings, tmp_path):
    import time
    from photonix.storage.library import prune_fetch_leftovers

    tmp = tmp_path / 'scratch' / 'tmp'
    tmp.mkdir(parents=True)
    old = time.time() - 7200
    for name in ('fsck-abc', 'manifest-abc', 'fsck-new'):
        (tmp / name).mkdir()
        (tmp / name / 'plain').write_bytes(b'x')
    for name in ('fsck-abc', 'manifest-abc'):
        for path in (tmp / name / 'plain', tmp / name):
            os.utime(path, (old, old))
    prune_fetch_leftovers()
    assert sorted(p.name for p in tmp.iterdir()) == ['fsck-new']


# --- manifest retention -----------------------------------------------------

def test_manifest_retention_keeps_the_oldest_of_each_month_for_a_year():
    today = datetime(2026, 12, 20, tzinfo=dt_timezone.utc)
    days = ['20250101', '20251110', '20251125', '20260105', '20260120', '20260203', '20261201', '20261202',
            '20261203', '20261204', '20261205', '20261206', '20261207', '20261208', '20261209']
    names = [f'L/manifest/manifest-{d}.jsonl.age' for d in days]
    kept = integrity._manifests_to_keep(names, today)
    dropped = {n[-18:-10] for n in names if n not in kept}
    # Months before 2026-01 are out of the window; second-of-month entries and 1202 go
    assert dropped == {'20250101', '20251110', '20251125', '20260120', '20261202'}


def test_retention_reads_old_date_only_names_and_orders_them_before_same_day_timestamps():
    today = datetime(2026, 12, 20, tzinfo=dt_timezone.utc)
    names = ['L/manifest/manifest-20261210T080000Z.jsonl.age', 'L/manifest/manifest-20261210.jsonl.age',
             'L/manifest/manifest-20261211.jsonl']
    assert sorted(names) == [names[1], names[0], names[2]]
    assert sorted(names, key=integrity._manifest_order) == [names[1], names[0], names[2]]
    assert integrity._manifests_to_keep(names, today, keep=1) == {names[2], names[1]}


@pytest.mark.django_db
def test_old_manifests_survive_a_restore_while_their_objects_exist_then_rotate(aws, lib):
    library, *_ = lib
    base = datetime(2026, 3, 1, 12, tzinfo=dt_timezone.utc)
    for i in range(9):
        integrity.write_manifest(library, today=base + timedelta(days=i))
    assert len(manifest_names(aws)) == 8
    oldest_dropped_candidate = 'manifest-20260303T120000Z.jsonl.age'
    PhotoFile.objects.filter(photo__library=library).delete()   # database lost every row
    for i in range(9, 14):
        integrity.write_manifest(library, today=base + timedelta(days=i))
    names = manifest_names(aws)
    # Rotation would have removed the older ones long ago; their objects are still in the bucket
    assert 'manifest-20260301T120000Z.jsonl.age' in names and oldest_dropped_candidate in names
    assert len(names) == 14 - 1   # only the day-2 manifest, long rotated before the loss, is gone
    # The objects really go away: now they rotate
    for key in [k for k in keys(aws) if '/manifest/' not in k]:
        aws.delete_object(Bucket=BUCKET, Key=key)
    integrity.write_manifest(library, today=base + timedelta(days=14))
    names = manifest_names(aws)
    assert oldest_dropped_candidate not in names
    assert len(names) == 8


# --- export fixes -----------------------------------------------------------

@pytest.mark.django_db
def test_export_without_hard_links_still_never_overwrites(lib, tmp_path):
    import errno

    library, _, rows, _ = lib
    dest = tmp_path / 'out'
    with mock.patch('photonix.storage.integrity.os.link', side_effect=OSError(errno.EPERM, 'no links')):
        code, out, err = run('export_library', str(library.id), '--to', str(dest))
    assert code == 0, out + err
    for pf in rows.values():
        assert integrity.sha256_file(str(dest / pf.path)) == pf.sha256
    assert not [p for p in dest.rglob('*') if p.name.endswith('.partial')]
    assert not list(dest.glob(integrity.LOCK_NAME))
    # A destination that appears meanwhile is never replaced
    target = dest / rows['tree.jpg'].path
    target.write_bytes(b'mine')
    code, out, _ = run('export_library', str(library.id), '--to', str(dest))
    assert code == 1 and target.read_bytes() == b'mine'


@pytest.mark.django_db
def test_export_puts_colliding_names_aside_and_cleans_old_leftovers(lib, tmp_path):
    library, _, rows, _ = lib
    jpeg, dng = rows['tree.jpg'], rows['synthetic.dng']
    PhotoFile.objects.filter(pk=jpeg.pk).update(path='Pics/Tree.jpg')
    PhotoFile.objects.filter(pk=dng.pk).update(path='pics/tree.JPG')
    dest = tmp_path / 'out'
    (dest / 'pics').mkdir(parents=True)
    leftover = dest / 'pics' / f'.x.{uuid.uuid4().hex}.partial'
    leftover.write_bytes(b'old')
    (dest / '.photonix-export-dead').mkdir()
    code, out, err = run('export_library', str(library.id), '--to', str(dest))
    assert code == 0, out + err
    assert '1 name collision' in out
    assert (dest / 'Pics' / 'Tree.jpg').is_file()
    assert (dest / '_collisions' / str(dng.id) / 'tree.JPG').is_file()
    assert not leftover.exists() and not (dest / '.photonix-export-dead').exists()


@pytest.mark.django_db
def test_export_copies_local_files_verified(lib, tmp_path):
    from .factories import PhotoFactory

    library, *_ = lib
    local = tmp_path / 'disk' / 'local.jpg'
    local.parent.mkdir()
    local.write_bytes(b'local bytes')
    photo = PhotoFactory(library=library)
    PhotoFile.objects.filter(photo=photo).delete()
    PhotoFile.objects.create(photo=photo, path=str(local), file_modified_at=timezone.now(), bytes=11,
                             sha256=integrity.sha256_file(str(local)), storage_state='L')
    dest = tmp_path / 'out'
    code, out, err = run('export_library', str(library.id), '--to', str(dest))
    assert code == 0, out + err
    assert '1 local file(s) copied' in out
    assert (dest / '_local' / str(local).lstrip('/')).read_bytes() == b'local bytes'
    # A recorded hash that doesn't match is a failure, nothing written
    PhotoFile.objects.filter(photo=photo).update(sha256='0' * 64)
    dest2 = tmp_path / 'out2'
    code, out, _ = run('export_library', str(library.id), '--to', str(dest2))
    assert code == 1 and not (dest2 / '_local').exists()


# --- recovery script fixes --------------------------------------------------

def recover(tmp_path, libdir, key_file, restore, reader='python3'):
    tools = tmp_path / 'bin'
    tools.mkdir(exist_ok=True)
    for name in ['age', 'bash', 'cp', 'sha256sum', 'base64', 'sort', 'mkdir', 'mktemp', 'rm', 'mv',
                 'head', 'dirname', 'basename', 'cat', reader]:
        found = shutil.which(name)
        assert found, name
        if not (tools / name).exists():
            (tools / name).symlink_to(found)
    return subprocess.run(
        [shutil.which('bash'), SCRIPT, str(libdir), str(key_file), str(restore)],
        env={'PATH': str(tools), 'HOME': str(tmp_path)}, capture_output=True, text=True, cwd=str(tmp_path))


@pytest.fixture
def recovery(aws, lib, tmp_path):
    library, _, rows, _ = lib
    run('storage_manifest', str(library.id))
    copy = tmp_path / 'copy'
    copy_bucket(aws, copy)
    key_file = tmp_path / 'key.txt'
    key_file.write_text(crypto.library_identity(library) + '\n')
    return library, rows, copy / str(library.id), key_file, tmp_path / 'restore'


def tree(path):
    return {str(p) for p in path.rglob('*')}


@pytest.mark.django_db
def test_recovery_refuses_an_object_replaced_by_another_valid_age_file(recovery, tmp_path):
    library, rows, libdir, key_file, restore = recovery
    pf = rows['tree.jpg']
    other = tmp_path / 'other'
    other.write_bytes(os.urandom(pf.bytes))
    crypto.encrypt_file(str(other), str(libdir / 'originals' / f'{pf.id}.age'), library)
    result = recover(tmp_path, libdir, key_file, restore)
    assert result.returncode == 1, result.stdout + result.stderr
    assert not (restore / pf.path).exists()
    assert (restore / rows['synthetic.dng'].path).is_file()


@pytest.mark.django_db
def test_recovery_leaves_a_different_existing_file_alone(recovery, tmp_path):
    library, rows, libdir, key_file, restore = recovery
    pf = rows['tree.jpg']
    (restore / pf.path).parent.mkdir(parents=True)
    (restore / pf.path).write_bytes(b'mine')
    result = recover(tmp_path, libdir, key_file, restore)
    assert result.returncode == 1 and 'left alone' in result.stderr
    assert (restore / pf.path).read_bytes() == b'mine'


def write_manifest_file(library, libdir, entries, name='manifest-29990101.jsonl.age'):
    plain = libdir / 'plain.jsonl'
    plain.write_text(''.join(json.dumps(e) + '\n' for e in entries))
    crypto.encrypt_file(str(plain), str(libdir / 'manifest' / name), library)
    plain.unlink()


@pytest.mark.django_db
def test_recovery_cannot_be_steered_outside_the_restore_dir(recovery, tmp_path):
    library, rows, libdir, key_file, restore = recovery
    pf = rows['tree.jpg']
    entry = {'key': f'{library.id}/originals/{pf.id}.age', 'role': 'original', 'photofile_id': str(pf.id),
             'path': 'x', 'sha256': pf.sha256}
    outside = tmp_path / 'abs'
    entries = [
        dict(entry, path=f'{outside}/evil.jpg'),
        dict(entry, path='../esc.jpg', photofile_id=str(uuid.uuid4())),
        dict(entry, path='a/../../esc2.jpg', photofile_id=str(uuid.uuid4())),
        dict(entry, photofile_id='../../evil'),
        dict(entry, key=f'{library.id}/originals/../originals/{pf.id}.age', photofile_id=str(uuid.uuid4())),
        dict(entry, key=f'other-library/originals/{pf.id}.age', photofile_id=str(uuid.uuid4())),
    ]
    write_manifest_file(library, libdir, entries)
    before = tree(tmp_path) - tree(libdir) - {str(libdir)}
    result = recover(tmp_path, libdir, key_file, restore)
    assert result.returncode == 1, result.stdout + result.stderr
    after = tree(tmp_path) - tree(libdir) - {str(libdir)}
    new = after - before
    bin_dir = tmp_path / 'bin'
    assert all(p.startswith(str(restore)) or p.startswith(str(bin_dir)) for p in new), new
    assert not outside.exists() and not (tmp_path / 'esc.jpg').exists() and not (tmp_path / 'esc2.jpg').exists()
    assert len(list((restore / '_unsafe-paths').rglob('*.jpg'))) == 3
    assert not (restore / '_unsafe-paths' / '..').is_symlink()
    assert result.stderr.count('FAILED') == 3


@pytest.mark.django_db
def test_recovery_reports_a_directory_it_cannot_create(recovery, tmp_path):
    library, rows, libdir, key_file, restore = recovery
    restore.mkdir()
    dng = rows['synthetic.dng']
    top = dng.path.split('/')[0] if '/' in dng.path else None
    if top is None:
        pytest.skip('flat path')
    (restore / top).write_bytes(b'a file where a directory should be')
    result = recover(tmp_path, libdir, key_file, restore)
    assert result.returncode == 1 and 'cannot' in result.stderr
    assert not [p for p in restore.iterdir() if p.name.startswith('.recover-')]


@pytest.mark.django_db
def test_recovery_aborts_on_an_unreadable_manifest_before_restoring_anything(recovery, tmp_path):
    library, rows, libdir, key_file, restore = recovery
    for m in (libdir / 'manifest').iterdir():
        m.write_bytes(m.read_bytes()[:40])  # truncated
    result = recover(tmp_path, libdir, key_file, restore)
    assert result.returncode == 1 and 'nothing restored' in result.stderr
    assert not [p for p in restore.rglob('*') if p.is_file()]
    # Decrypts but is not JSON
    plain = tmp_path / 'junk'
    plain.write_text('this is not json\n')
    for m in (libdir / 'manifest').iterdir():
        crypto.encrypt_file(str(plain), str(m), library)
    result = recover(tmp_path, libdir, key_file, restore)
    assert result.returncode == 1 and 'nothing restored' in result.stderr
    assert not [p for p in restore.rglob('*') if p.is_file()]


@pytest.mark.django_db
def test_recovery_falls_back_to_an_older_manifest_and_says_which(recovery, tmp_path):
    library, rows, libdir, key_file, restore = recovery
    (libdir / 'manifest' / 'manifest-29990101.jsonl.age').write_bytes(b'garbage')
    result = recover(tmp_path, libdir, key_file, restore)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'Using manifest' in result.stdout and '29990101' not in result.stdout
    assert 'Recovered 2 file(s)' in result.stdout


@pytest.mark.django_db
def test_recovery_keeps_odd_names_and_resumes(aws, recovery, tmp_path):
    library, rows, libdir, key_file, restore = recovery
    names = {'tree.jpg': 'odd\\name.jpg', 'synthetic.dng': 'trailing.dng\n'}
    for base, new in names.items():
        PhotoFile.objects.filter(pk=rows[base].pk).update(path=new)
    integrity.write_manifest(library)  # same day: replaces today's manifest
    copy_bucket(aws, tmp_path / 'copy')
    result = recover(tmp_path, libdir, key_file, restore)
    assert result.returncode == 0, result.stdout + result.stderr
    for new in names.values():
        assert os.path.isfile(os.path.join(str(restore), new)), new
    result = recover(tmp_path, libdir, key_file, restore)
    assert result.returncode == 0 and 'skipped 2' in result.stdout


@pytest.mark.django_db
def test_recovery_restores_originals_the_manifest_does_not_list(aws, recovery, tmp_path):
    library, rows, libdir, key_file, restore = recovery
    # Drop one row's entry from the newest manifest; the older manifest still knows its extension
    pf = rows['tree.jpg']
    older = sorted((libdir / 'manifest').iterdir())[-1]
    plain = tmp_path / 'older.jsonl'
    crypto.decrypt_file(str(older), str(plain), library)
    older.rename(libdir / 'manifest' / 'manifest-20200101.jsonl.age')
    lines = [json.loads(line) for line in plain.read_text().splitlines()]
    write_manifest_file(library, libdir, [e for e in lines if e['photofile_id'] != str(pf.id)])
    result = recover(tmp_path, libdir, key_file, restore)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'Unmapped originals' in result.stdout and ': 1 (' in result.stdout
    unmapped = restore / '_unmapped' / f'{pf.id}.jpg'
    assert unmapped.is_file() and integrity.sha256_file(str(unmapped)) == pf.sha256
    # Resume: nothing new, nothing overwritten
    result = recover(tmp_path, libdir, key_file, restore)
    assert result.returncode == 0 and 'skipped 1' in result.stdout and '1 already present' in result.stdout


@pytest.mark.django_db
def test_recovery_places_colliding_names_aside(recovery, tmp_path):
    library, rows, libdir, key_file, restore = recovery
    jpeg, dng = rows['tree.jpg'], rows['synthetic.dng']
    out = []
    for pf, path in ((jpeg, 'Pics/Tree.jpg'), (dng, 'pics/tree.JPG')):
        out.append({'key': f'{library.id}/originals/{pf.id}.age', 'role': 'original',
                    'photofile_id': str(pf.id), 'path': path, 'sha256': pf.sha256})
    write_manifest_file(library, libdir, out)
    result = recover(tmp_path, libdir, key_file, restore)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (restore / 'Pics' / 'Tree.jpg').is_file()
    assert (restore / '_collisions' / str(dng.id) / 'tree.JPG').is_file()
    assert '_collisions' in result.stdout


@pytest.mark.django_db
def test_plain_library_round_trip(aws, source, tmp_path):
    library, location = attach(encrypted=False)
    make_jpeg(source)
    import_photos_to_remote_library(str(source), library)
    run_pipeline()
    sweep_spool()
    pf = PhotoFile.objects.get(photo__library=library)
    assert run('storage_manifest', str(library.id))[0] == 0
    assert any(k.endswith('.jsonl') for k in keys(aws))
    assert run('storage_fsck', str(library.id), '--deep')[0] == 0
    copy = tmp_path / 'copy'
    copy_bucket(aws, copy)
    key_file = tmp_path / 'unused.txt'
    key_file.write_text('not a key\n')
    result = recover(tmp_path, copy / str(library.id), key_file, tmp_path / 'restore')
    assert result.returncode == 0, result.stdout + result.stderr
    assert integrity.sha256_file(str(tmp_path / 'restore' / pf.path)) == pf.sha256


@pytest.mark.django_db
def test_export_without_hard_links_renames_a_single_copy_into_place(lib, tmp_path):
    import errno

    library, _, rows, _ = lib
    dest = tmp_path / 'out'
    real_copy = shutil.copyfile
    with mock.patch('photonix.storage.integrity.os.link', side_effect=OSError(errno.EPERM, 'no links')), \
            mock.patch('photonix.storage.integrity.shutil.copyfile', side_effect=real_copy) as copy:
        code, out, err = run('export_library', str(library.id), '--to', str(dest))
    assert code == 0, out + err
    assert copy.call_count == len(rows)   # one copy per file, no second pass


@pytest.mark.django_db
def test_export_refuses_while_another_export_holds_the_lock(lib, tmp_path):
    library, *_ = lib
    dest = tmp_path / 'out'
    dest.mkdir()
    (dest / integrity.LOCK_NAME).write_text(f'tok {integrity.socket.gethostname()} {os.getpid()}\n')
    dead = dest / '.photonix-export-other'
    dead.mkdir()
    code, out, err = run('export_library', str(library.id), '--to', str(dest))
    assert code == 1 and 'another export holds' in err
    assert dead.exists() and (dest / integrity.LOCK_NAME).exists()   # nothing cleaned, lock untouched
    # A fresh lock of a dead pid is still respected (it may be another host's)
    (dest / integrity.LOCK_NAME).write_text('tok otherhost 4194999\n')
    assert run('export_library', str(library.id), '--to', str(dest))[0] == 1


@pytest.mark.django_db
def test_export_takes_over_a_lock_untouched_for_a_day(lib, tmp_path):
    library, *_ = lib
    dest = tmp_path / 'out'
    dest.mkdir()
    lock = dest / integrity.LOCK_NAME
    lock.write_text('tok otherhost 4194999\n')
    old = timezone.now().timestamp() - 2 * 86400
    os.utime(lock, (old, old))
    (dest / '.photonix-export-dead').mkdir()
    code, out, err = run('export_library', str(library.id), '--to', str(dest))
    assert code == 0, out + err
    assert not lock.exists() and not (dest / '.photonix-export-dead').exists()


def test_export_lock_is_refreshed_and_released_only_by_its_holder(tmp_path):
    lock = integrity._acquire_export_lock(str(tmp_path))
    path, token = lock
    old = timezone.now().timestamp() - 3600
    os.utime(path, (old, old))
    integrity._refresh_export_lock(lock)
    assert os.stat(path).st_mtime > old + 1800
    # Another holder took over: neither refresh nor release touches its lock
    with open(path, 'w') as f:
        f.write('othertoken host 1\n')
    os.utime(path, (old, old))
    integrity._refresh_export_lock(lock)
    assert os.stat(path).st_mtime == pytest.approx(old, abs=1)
    integrity._release_export_lock(lock)
    assert os.path.exists(path)
    # Ours: released
    os.unlink(path)
    lock = integrity._acquire_export_lock(str(tmp_path))
    integrity._release_export_lock(lock)
    assert not os.path.exists(path)


@pytest.mark.django_db
def test_export_refreshes_its_lock_while_working(lib, tmp_path):
    library, *_ = lib
    with mock.patch.object(integrity, 'LOCK_REFRESH_FILES', 1), \
            mock.patch.object(integrity, '_refresh_export_lock', wraps=integrity._refresh_export_lock) as refresh:
        integrity.export_library(library, str(tmp_path / 'out'))
    assert refresh.call_count >= 1


# --- quarantine ---------------------------------------------------------------

def quarantine_keys(aws):
    return [k for k in keys(aws) if '/quarantine/' in k]


def make_old_orphan(aws, library, body=b'junk'):
    orphan = f'{library.id}/originals/{uuid.uuid4()}.age'
    put_object(aws, orphan, body)
    return orphan


@pytest.mark.django_db
def test_quarantine_moves_the_object_verifies_size_and_keeps_the_bytes(aws, lib, tmp_path):
    library, *_ = lib
    plain = tmp_path / 'secret.bin'
    plain.write_bytes(b'precious photo bytes' * 50)
    encrypted = tmp_path / 'secret.age'
    crypto.encrypt_file(str(plain), str(encrypted), library)
    orphan = make_old_orphan(aws, library, encrypted.read_bytes())
    integrity.write_manifest(library)
    now = timezone.now() + timedelta(days=3)
    with manifests_later():
        report = integrity.fsck(library, delete_orphans=True, confirm=True, now=now)
    assert report.quarantined == [orphan] and report.quarantine_failed == []
    target = f'{library.id}/quarantine/{now:%Y%m%d}/originals/{orphan.rsplit("/", 1)[1]}'
    assert orphan not in keys(aws) and target in keys(aws)
    body = aws.get_object(Bucket=BUCKET, Key=target)['Body'].read()
    assert body == encrypted.read_bytes()
    out = tmp_path / 'out'
    (tmp_path / 'q.age').write_bytes(body)
    crypto.decrypt_file(str(tmp_path / 'q.age'), str(out), library)
    assert out.read_bytes() == plain.read_bytes()


@pytest.mark.django_db
def test_quarantine_keeps_the_original_when_the_copy_size_is_wrong(aws, lib):
    library, location, *_ = lib
    orphan = make_old_orphan(aws, library, b'x' * 100)
    integrity.write_manifest(library)
    from photonix.storage.backends import S3Backend
    real = S3Backend.copy

    def short_copy(self, src, dst):
        real(self, src, dst)
        aws.put_object(Bucket=BUCKET, Key=self._full_key(dst), Body=b'x')

    with manifests_later(), mock.patch.object(S3Backend, 'copy', short_copy):
        report = integrity.fsck(library, delete_orphans=True, confirm=True, now=timezone.now() + timedelta(days=3))
    assert report.quarantined == [] and len(report.quarantine_failed) == 1
    assert orphan in keys(aws)
    assert report.problem_count() >= 1


@pytest.mark.django_db
def test_quarantine_dry_run_without_yes_changes_nothing(aws, lib):
    library, *_ = lib
    make_old_orphan(aws, library)
    integrity.write_manifest(library)
    before = keys(aws)
    with manifests_later():
        report = integrity.fsck(library, delete_orphans=True, confirm=False, now=timezone.now() + timedelta(days=3))
    assert len(report.would_delete) == 1 and report.quarantined == []
    assert keys(aws) == before


@pytest.mark.django_db
def test_fsck_reports_quarantine_but_does_not_treat_it_as_orphan_or_problem(aws, lib):
    library, *_ = lib
    run('storage_manifest', str(library.id))
    old = f'{library.id}/quarantine/20250101/originals/{uuid.uuid4()}.age'
    new = f'{library.id}/quarantine/20250102/originals/{uuid.uuid4()}.age'
    put_object(aws, old, b'abc')
    put_object(aws, new, b'abcdef')
    report = integrity.fsck(library, delete_orphans=True, confirm=True, now=timezone.now() + timedelta(days=30))
    assert not report.found['orphan'] and not report.found['unrecognised']
    assert report.quarantine == {'20250101': [1, 3], '20250102': [1, 6]} and report.quarantined == []
    code, out, _ = run('storage_fsck', str(library.id))
    assert code == 0 and '20250101: 1 object(s), 3 bytes' in out
    assert old in keys(aws) and new in keys(aws)


@pytest.mark.django_db
def test_manifest_ignores_quarantine(aws, lib):
    library, *_ = lib
    stray = f'{library.id}/quarantine/20250101/originals/{uuid.uuid4()}.age'
    put_object(aws, stray)
    assert all('/quarantine/' not in e['key'] for e in integrity.manifest_lines(library))
    key, _ = integrity.write_manifest(library, today=timezone.now() + timedelta(days=400))
    assert stray in keys(aws) and key in keys(aws)


@pytest.mark.django_db
def test_purge_refuses_less_than_30_days_and_dry_runs_without_yes(aws, lib):
    library, *_ = lib
    old = f'{library.id}/quarantine/20200101/originals/{uuid.uuid4()}.age'
    put_object(aws, old)
    code, _, err = run('storage_fsck', str(library.id), '--purge-quarantine-older-than', '29', '--yes')
    assert code == 1 and 'at least 30' in err and old in keys(aws)
    with pytest.raises(integrity.QuarantineError):
        integrity.purge_quarantine(library, 5, confirm=True)
    code, out, _ = run('storage_fsck', str(library.id), '--purge-quarantine-older-than', '30')
    assert code == 0 and 'Dry run: would permanently delete 1' in out and old in keys(aws)


@pytest.mark.django_db
def test_purge_deletes_only_old_date_folders_and_nothing_else(aws, lib):
    library, *_ = lib
    today = timezone.now()
    old_day = f'{today - timedelta(days=45):%Y%m%d}'
    recent_day = f'{today - timedelta(days=10):%Y%m%d}'
    old = f'{library.id}/quarantine/{old_day}/originals/{uuid.uuid4()}.age'
    old_derived = f'{library.id}/quarantine/{old_day}/derived/{uuid.uuid4()}/256x256_cover_q50.jpg.age'
    recent = f'{library.id}/quarantine/{recent_day}/originals/{uuid.uuid4()}.age'
    for key in (old, old_derived, recent):
        put_object(aws, key)
    before = set(keys(aws))
    code, out, _ = run('storage_fsck', str(library.id), '--purge-quarantine-older-than', '30', '--yes')
    assert code == 0 and 'Permanently deleted 2' in out
    assert set(keys(aws)) == before - {old, old_derived}
    # a normal orphan run never touches quarantine
    integrity.write_manifest(library)
    with manifests_later():
        integrity.fsck(library, delete_orphans=True, confirm=True, now=today + timedelta(days=90))
    assert recent in keys(aws)


@pytest.mark.django_db
def test_recovery_restores_quarantined_originals(aws, recovery, tmp_path):
    library, rows, libdir, key_file, restore = recovery
    pf = rows['tree.jpg']
    src = libdir / 'originals' / f'{pf.id}.age'
    quarantined = libdir / 'quarantine' / '20261201' / 'originals' / f'{pf.id}.age'
    quarantined.parent.mkdir(parents=True)
    quarantined.write_bytes(src.read_bytes())
    result = recover(tmp_path, libdir, key_file, restore)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'Quarantined originals restored to' in result.stdout and ': 1 (' in result.stdout.split('Quarantined originals')[1]
    restored = restore / '_quarantine' / '20261201' / str(pf.id)   # no older manifest, so no extension
    assert restored.is_file() and integrity.sha256_file(str(restored)) == pf.sha256
    result = recover(tmp_path, libdir, key_file, restore)
    assert result.returncode == 0 and '1 already present' in result.stdout.split('Quarantined originals')[1]


def test_local_backend_copy(tmp_path):
    from photonix.storage.backends import LocalBackend, ObjectNotFound
    backend = LocalBackend(str(tmp_path / 'root'))
    (tmp_path / 'f').write_bytes(b'hello')
    backend.put_file(str(tmp_path / 'f'), 'a/b')
    backend.copy('a/b', 'c/d')
    assert backend.head('c/d').size == 5 and backend.head('a/b').size == 5
    with pytest.raises(ObjectNotFound):
        backend.copy('nope', 'x')
