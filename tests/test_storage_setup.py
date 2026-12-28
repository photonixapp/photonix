import io
import json
import os
import shutil
from pathlib import Path
from unittest import mock

import boto3
import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from moto import mock_aws

from photonix.photos.models import Library, LibraryPath, Photo, PhotoFile, StorageLocation
from photonix.photos.utils.db import cleanup_orphaned_photofiles, record_photo
from photonix.storage import crypto
from photonix.storage.crypto import ensure_library_keys, library_identity, open_secret, recipient_for

from .conftest import ApiClient
from .factories import LibraryFactory, LibraryUserFactory, PhotoFactory, PhotoFileFactory
from .utils import get_graphql_content


PHOTOS_DIR = Path(__file__).parent / 'photos'
BUCKET = 'photonix-setup-test'
SECRET = 'SUPERSECRETACCESSKEYVALUE1234567890abcdef'
ACCESS_KEY = 'AKIATESTACCESSKEY0001'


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


def make_location(**kwargs):
    defaults = dict(
        name='dev bucket', backend='S3', bucket=BUCKET, region='us-east-1',
        access_key_id=ACCESS_KEY, secret_access_key_enc=crypto.seal_secret(SECRET))
    defaults.update(kwargs)
    return StorageLocation.objects.create(**defaults)


def run(*args, stdin=None):
    out, err = io.StringIO(), io.StringIO()
    try:
        if stdin is not None:
            with mock.patch('sys.stdin', io.StringIO(stdin)):
                call_command(*args, stdout=out, stderr=err)
        else:
            call_command(*args, stdout=out, stderr=err)
        code = 0
    except CommandError as e:
        # manage.py prints the message to stderr and exits 1
        code = 1
        err.write(str(e))
    return code, out.getvalue(), err.getvalue()


# --- Migration -------------------------------------------------------------

@pytest.mark.django_db(transaction=True)
def test_migration_leaves_existing_rows_local():
    executor = MigrationExecutor(connection)
    executor.migrate([('photos', '0022_merge_20261220')])
    old_apps = executor.loader.project_state([('photos', '0022_merge_20261220')]).apps
    OldLibrary = old_apps.get_model('photos', 'Library')
    OldPhoto = old_apps.get_model('photos', 'Photo')
    OldPhotoFile = old_apps.get_model('photos', 'PhotoFile')
    from django.utils import timezone
    now = timezone.now()
    library = OldLibrary.objects.create(name='old', created_at=now, updated_at=now)
    photo = OldPhoto.objects.create(library=library, created_at=now, updated_at=now)
    old_file = OldPhotoFile.objects.create(
        photo=photo, path='/data/photos/a.jpg', bytes=123, file_modified_at=now,
        created_at=now, updated_at=now)

    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())

    migrated = PhotoFile.objects.get(pk=old_file.pk)
    assert migrated.storage_state == 'L'
    assert not migrated.is_remote
    assert migrated.bytes == 123
    assert migrated.sha256 == '' and migrated.spool_path == '' and migrated.stored_bytes is None
    assert Library.objects.get(pk=library.pk).age_recipient == ''


def _reverse_function():
    import importlib
    return importlib.import_module('photonix.photos.migrations.0023_object_storage').refuse_if_remote_files


@pytest.mark.django_db
@pytest.mark.parametrize('state', ['S', 'U', 'V'])
def test_migration_reverse_refuses_when_remote_files_exist(state):
    from django.apps import apps

    PhotoFileFactory(photo=PhotoFactory(library=LibraryFactory()), path='2020/01/01/r.jpg', storage_state=state)
    with pytest.raises(RuntimeError, match='object storage'):
        _reverse_function()(apps, None)


@pytest.mark.django_db
def test_migration_reverse_passes_with_only_local_files():
    from django.apps import apps

    PhotoFileFactory(photo=PhotoFactory(library=LibraryFactory()), path='/data/photos/a.jpg')
    _reverse_function()(apps, None)


# --- Guards (section 4.4) --------------------------------------------------

@pytest.mark.django_db
def test_verified_remote_file_with_missing_path_survives_housekeeping():
    from photonix.photos.management.commands.housekeeping import Command

    library = LibraryFactory()
    photo = PhotoFactory(library=library)
    remote = [
        PhotoFileFactory(photo=PhotoFactory(library=library), path=f'2020/01/0{i}/x{i}.jpg', storage_state=state)
        for i, state in enumerate(['V', 'U', 'S'], start=1)]
    del photo

    Command().housekeeping()

    for photo_file in remote:
        assert PhotoFile.objects.filter(pk=photo_file.pk).exists(), photo_file.storage_state
        assert Photo.objects.filter(pk=photo_file.photo_id).exists()
    assert cleanup_orphaned_photofiles() == 0


@pytest.mark.django_db
def test_local_file_with_missing_path_is_still_removed():
    from photonix.photos.management.commands.housekeeping import Command

    library = LibraryFactory()
    local = PhotoFileFactory(photo=PhotoFactory(library=library), path='/data/photos/gone.jpg')
    remote = PhotoFileFactory(photo=PhotoFactory(library=library), path='2020/01/01/r.jpg', storage_state='V')

    Command().housekeeping()

    assert not PhotoFile.objects.filter(pk=local.pk).exists()
    assert not Photo.objects.filter(pk=local.photo_id).exists()
    assert PhotoFile.objects.filter(pk=remote.pk).exists()


@pytest.mark.django_db
def test_record_photo_sibling_cleanup_only_removes_local_files(tmp_path):
    library = LibraryFactory()
    first_dir, second_dir = tmp_path / 'a', tmp_path / 'b'
    first_dir.mkdir()
    second_dir.mkdir()
    shutil.copy2(PHOTOS_DIR / 'snow.jpg', first_dir / 'snow.jpg')
    shutil.copy2(PHOTOS_DIR / 'snow.jpg', second_dir / 'snow.jpg')
    assert record_photo(str(first_dir / 'snow.jpg'), library)
    photo = Photo.objects.get(library=library)
    local_gone = photo.files.get()
    remote = PhotoFileFactory(photo=photo, path='2020/01/01/snow.jpg', storage_state='V')
    (first_dir / 'snow.jpg').unlink()

    record_photo(str(second_dir / 'snow.jpg'), library)

    assert not PhotoFile.objects.filter(pk=local_gone.pk).exists()
    assert PhotoFile.objects.filter(pk=remote.pk).exists()
    assert PhotoFile.objects.filter(photo=photo, path=str(second_dir / 'snow.jpg')).exists()


@pytest.mark.django_db
def test_inotify_delete_ignores_remote_rows():
    library = LibraryFactory()
    remote = PhotoFileFactory(photo=PhotoFactory(library=library), path='/data/photos/same.jpg', storage_state='V')
    assert record_photo('/data/photos/same.jpg', library, inotify_event_type='DELETE') is True
    assert PhotoFile.objects.filter(pk=remote.pk).exists()


@pytest.fixture
def output_dirs(tmp_path, settings):
    """Point every directory delete_all_photos clears at tmp_path."""
    dirs = {name: tmp_path / name for name in ('photos', 'thumbs', 'raw')}
    for path in dirs.values():
        path.mkdir()
        (path / 'keep.jpg').write_text('x')
    settings.PHOTO_OUTPUT_DIRS = [{'EXTENSIONS': ['jpg'], 'PATH': str(dirs['photos'])}]
    settings.THUMBNAIL_ROOT = str(dirs['thumbs'])
    settings.PHOTO_RAW_PROCESSED_DIR = str(dirs['raw'])
    return dirs


@pytest.mark.django_db
@pytest.mark.parametrize('state', ['S', 'U', 'V'])
def test_delete_all_photos_refuses_remote_files_without_flag(state, output_dirs):
    library = LibraryFactory()
    PhotoFileFactory(photo=PhotoFactory(library=library), path='2020/01/01/r.jpg', storage_state=state)

    with pytest.raises(CommandError, match='--include-remote'):
        call_command('delete_all_photos')
    assert PhotoFile.objects.count() == 1
    assert all((path / 'keep.jpg').exists() for path in output_dirs.values())

    code, out, err = run('delete_all_photos', '--include-remote')
    assert PhotoFile.objects.count() == 0
    assert 'left in place' in out
    assert not any((path / 'keep.jpg').exists() for path in output_dirs.values())


@pytest.mark.django_db
def test_delete_all_photos_still_works_for_local_only(output_dirs):
    library = LibraryFactory()
    PhotoFileFactory(photo=PhotoFactory(library=library), path='/data/photos/a.jpg')
    call_command('delete_all_photos')
    assert PhotoFile.objects.count() == 0
    # The directories that were cleared are the tmp ones
    assert not any((path / 'keep.jpg').exists() for path in output_dirs.values())


@pytest.mark.django_db
@pytest.mark.parametrize('state', ['S', 'U', 'V'])
def test_delete_child_dir_all_photos_leaves_remote_rows(state):
    from photonix.photos.utils.db import delete_child_dir_all_photos

    library = LibraryFactory()
    remote = PhotoFileFactory(photo=PhotoFactory(library=library), path='/data/photos/gone/r.jpg', storage_state=state)
    local = PhotoFileFactory(photo=PhotoFactory(library=library), path='/data/photos/gone/l.jpg')

    delete_child_dir_all_photos('/data/photos/gone', library.id)

    assert PhotoFile.objects.filter(pk=remote.pk).exists()
    assert Photo.objects.filter(pk=remote.photo_id).exists()
    assert not PhotoFile.objects.filter(pk=local.pk).exists()


CREATE_LIBRARY = """
mutation ($input: CreateLibraryInput!) {
    createLibrary(input: $input) { ok libraryId }
}
"""


@pytest.mark.django_db
def test_create_library_rejects_s3():
    user = LibraryUserFactory(user__is_staff=True).user
    client = ApiClient(user=user)
    before = Library.objects.count()
    response = client.post_graphql(CREATE_LIBRARY, {'input': {'name': 'Remote', 'backendType': 'S3', 'path': 'bucket'}})
    content = json.loads(response.content.decode('utf8'))
    assert content['errors'][0]['message'] == (
        'Only local filesystem libraries can be created here. '
        'Object storage is set up with the attach_library_storage command.')
    assert Library.objects.count() == before
    assert not LibraryPath.objects.filter(backend_type='S3').exists()


@pytest.mark.django_db
def test_create_library_input_has_no_s3_arguments():
    client = ApiClient(user=LibraryUserFactory().user)
    response = client.post_graphql('{ __type(name: "CreateLibraryInput") { inputFields { name } } }')
    names = {f['name'] for f in get_graphql_content(response)['data']['__type']['inputFields']}
    assert names == {'name', 'backendType', 'path', 'userId'}


@pytest.mark.django_db
def test_create_library_local_still_works():
    client = ApiClient(user=LibraryUserFactory(user__is_staff=True).user)
    response = client.post_graphql(CREATE_LIBRARY, {'input': {'name': 'Local', 'backendType': 'Lo', 'path': '/data/photos'}})
    assert get_graphql_content(response)['data']['createLibrary']['ok']
    assert LibraryPath.objects.get(library__name='Local').backend_type == 'Lo'


# --- ensure_library_keys race ----------------------------------------------

@pytest.mark.django_db
def test_ensure_library_keys_nested_race_keeps_one_pair():
    library = LibraryFactory()
    loser = Library.objects.get(pk=library.pk)
    winner = Library.objects.get(pk=library.pk)
    real_generate = crypto.generate_identity
    calls = []

    def generate_then_lose_race():
        pair = real_generate()
        calls.append(pair)
        if len(calls) == 1:
            # Another caller finishes its whole first call while this one
            # is between generating a pair and storing it
            ensure_library_keys(winner)
        return pair

    with mock.patch.object(crypto, 'generate_identity', side_effect=generate_then_lose_race):
        ensure_library_keys(loser)

    assert len(calls) == 2
    stored = Library.objects.get(pk=library.pk)
    assert loser.age_recipient == winner.age_recipient == stored.age_recipient
    assert loser.age_identity_enc == winner.age_identity_enc == stored.age_identity_enc
    # The recipient that callers encrypt to is the one whose identity is stored
    assert recipient_for(library_identity(stored)) == loser.age_recipient
    # The losing pair was discarded
    assert calls[0][1] != stored.age_recipient and calls[1][1] == stored.age_recipient


@pytest.mark.django_db
def test_ensure_library_keys_does_not_write_other_stale_fields():
    library = LibraryFactory(name='Original')
    stale = Library.objects.get(pk=library.pk)
    Library.objects.filter(pk=library.pk).update(name='Renamed elsewhere')
    ensure_library_keys(stale)
    assert Library.objects.get(pk=library.pk).name == 'Renamed elsewhere'


@pytest.mark.django_db
def test_stale_library_save_does_not_wipe_keys():
    library = LibraryFactory(name='Original')
    stale = Library.objects.get(pk=library.pk)
    other = Library.objects.get(pk=library.pk)
    ensure_library_keys(other)
    assert Library.objects.get(pk=library.pk).age_recipient

    stale.name = 'Renamed'
    stale.save()

    stored = Library.objects.get(pk=library.pk)
    assert stored.name == 'Renamed'
    assert stored.age_recipient == other.age_recipient and stored.age_recipient
    assert stored.age_identity_enc == other.age_identity_enc and stored.age_identity_enc


@pytest.mark.django_db
def test_ensure_library_keys_age_error_when_identity_missing():
    library = LibraryFactory()
    Library.objects.filter(pk=library.pk).update(age_recipient='age1pq1stored', age_identity_enc='')
    broken = Library.objects.get(pk=library.pk)
    with pytest.raises(crypto.AgeError, match='no stored identity'):
        ensure_library_keys(broken)
    # The existing recipient is not replaced
    assert Library.objects.get(pk=library.pk).age_recipient == 'age1pq1stored'


# --- Commands --------------------------------------------------------------

@pytest.mark.django_db
def test_create_storage_location_reads_secret_from_stdin_and_never_prints_it(aws):
    code, out, err = run(
        'create_storage_location', '--name', 'dev', '--bucket', BUCKET, '--region', 'us-east-1',
        '--prefix', 'photos', '--access-key-id', ACCESS_KEY, stdin=SECRET + '\n')

    assert code == 0, out + err
    assert 'Connection test passed' in out
    location = StorageLocation.objects.get()
    assert location.prefix == 'photos/'
    assert location.encrypted is True and location.library is None
    assert location.secret_access_key_enc != SECRET and SECRET not in location.secret_access_key_enc
    assert open_secret(location.secret_access_key_enc) == SECRET
    assert SECRET not in out + err


@pytest.mark.django_db
def test_create_storage_location_from_file_for_one_library_plain(aws, tmp_path):
    library = LibraryFactory()
    secret_file = tmp_path / 'secret'
    secret_file.write_text(SECRET + '\n')
    code, out, err = run(
        'create_storage_location', '--name', 'plain', '--bucket', BUCKET, '--region', 'us-east-1',
        '--access-key-id', ACCESS_KEY, '--secret-access-key-file', str(secret_file),
        '--library', str(library.id), '--plain')
    assert code == 0, out + err
    location = StorageLocation.objects.get()
    assert location.library == library and location.encrypted is False
    assert SECRET not in out + err


@pytest.mark.django_db
@pytest.mark.parametrize('flag', ['--secret-access-key', '--secret'])
def test_create_storage_location_has_no_secret_argument(flag):
    out, err = io.StringIO(), io.StringIO()
    with pytest.raises(CommandError, match='unrecognized arguments') as excinfo:
        call_command('create_storage_location', '--name', 'x', '--bucket', 'b', '--access-key-id', 'k',
                     flag, SECRET, stdout=out, stderr=err)
    assert SECRET not in str(excinfo.value) + out.getvalue() + err.getvalue()
    assert not StorageLocation.objects.exists()


@pytest.mark.django_db
def test_unreadable_secret_file_error_does_not_echo_path(tmp_path):
    missing = tmp_path / f'{SECRET}-missing'
    with pytest.raises(CommandError) as excinfo:
        call_command('create_storage_location', '--name', 'x', '--bucket', 'b', '--access-key-id', 'k',
                     '--secret-access-key-file', str(missing))
    assert SECRET not in str(excinfo.value)
    assert 'Cannot read the secret file' in str(excinfo.value)


@pytest.mark.parametrize('command', ['create_storage_location', 'test_storage_location', 'attach_library_storage', 'export_library_key'])
def test_commands_refuse_abbreviated_options(command):
    from django.core.management import load_command_class

    parser = load_command_class('photonix.photos', command).create_parser('manage.py', command)
    assert parser.allow_abbrev is False


class FailingBackend:
    def test_connection(self):
        return False, f'403 Forbidden for key {ACCESS_KEY} secret {SECRET}'


@pytest.mark.django_db
def test_create_storage_location_redacts_secret_from_failure_message(aws, monkeypatch):
    from photonix.photos.management.commands import create_storage_location

    monkeypatch.setattr(create_storage_location, 'get_backend', lambda location: FailingBackend())
    code, out, err = run(
        'create_storage_location', '--name', 'bad', '--bucket', BUCKET, '--region', 'us-east-1',
        '--access-key-id', ACCESS_KEY, stdin=SECRET)
    assert code == 1
    assert 'connection test failed' in out and 'python manage.py test_storage_location' in out
    assert '***' in out
    assert SECRET not in out + err
    assert StorageLocation.objects.filter(name='bad').exists()


@pytest.mark.django_db
def test_test_storage_location_redacts_secret_from_failure_message(aws, monkeypatch):
    from photonix.photos.management.commands import test_storage_location

    monkeypatch.setattr(test_storage_location, 'get_backend', lambda location: FailingBackend())
    location = make_location()
    code, out, err = run('test_storage_location', str(location.id))
    assert code == 1 and 'FAILED' in err and '***' in err
    assert SECRET not in out + err
    assert ACCESS_KEY not in out + err


@pytest.mark.django_db
def test_create_storage_location_failure_saves_row_and_exits_nonzero(aws):
    code, out, err = run(
        'create_storage_location', '--name', 'bad', '--bucket', 'no-such-bucket', '--region', 'us-east-1',
        '--access-key-id', ACCESS_KEY, stdin=SECRET)
    assert code == 1
    assert 'connection test failed' in out
    assert 'test_storage_location' in out
    assert StorageLocation.objects.filter(name='bad').exists()
    assert SECRET not in out + err


@pytest.mark.django_db
def test_create_storage_location_rejects_empty_secret(aws):
    with mock.patch('sys.stdin', io.StringIO('\n')):
        with pytest.raises(CommandError, match='empty'):
            call_command('create_storage_location', '--name', 'x', '--bucket', BUCKET, '--access-key-id', 'k')
    assert not StorageLocation.objects.exists()


@pytest.mark.django_db
def test_test_storage_location_success_and_failure(aws):
    good = make_location()
    code, out, err = run('test_storage_location', str(good.id))
    assert code == 0 and out.startswith('OK')
    assert aws.list_objects_v2(Bucket=BUCKET).get('KeyCount', 0) == 0   # nothing left behind

    bad = make_location(name='bad', bucket='no-such-bucket')
    code, out, err = run('test_storage_location', str(bad.id))
    assert code == 1 and err.startswith('FAILED')
    assert SECRET not in out + err


@pytest.mark.django_db
def test_attach_library_storage_creates_paths_and_keys(aws):
    library = LibraryFactory()
    LibraryPath.objects.create(library=library, type='St', backend_type='Lo', path='/data/photos')
    originals = make_location()
    derivatives = make_location(name='derived', prefix='d/')

    code, out, err = run(
        'attach_library_storage', str(library.id), '--originals', str(originals.id),
        '--derivatives', str(derivatives.id))

    assert code == 0, out + err
    library.refresh_from_db()
    assert library.age_recipient.startswith('age1pq1') and library.age_recipient in out
    store = library.paths.get(type='St')
    assert (store.backend_type, store.storage_location) == ('S3', originals)
    assert library.paths.filter(type='St').count() == 1
    assert library.paths.get(type='Th').storage_location == derivatives
    identity = library_identity(library)
    assert identity not in out + err
    assert 'AGE-SECRET-KEY' not in out + err


@pytest.mark.django_db
def test_attach_library_storage_refuses_library_with_photos(aws):
    library = LibraryFactory()
    PhotoFileFactory(photo=PhotoFactory(library=library), path='/data/photos/a.jpg')
    location = make_location()

    with pytest.raises(CommandError, match='already has photos'):
        call_command('attach_library_storage', str(library.id), '--originals', str(location.id))

    library.refresh_from_db()
    assert library.age_recipient == ''
    assert not LibraryPath.objects.filter(library=library, backend_type='S3').exists()


@pytest.mark.django_db
def test_attach_library_storage_refuses_other_librarys_location(aws):
    library, other = LibraryFactory(), LibraryFactory()
    location = make_location(library=other)
    with pytest.raises(CommandError, match='different library'):
        call_command('attach_library_storage', str(library.id), '--originals', str(location.id))


@pytest.mark.django_db
def test_attach_library_storage_twice_is_refused(aws):
    library = LibraryFactory()
    location = make_location()
    call_command('attach_library_storage', str(library.id), '--originals', str(location.id), stdout=io.StringIO())
    with pytest.raises(CommandError, match='already has object storage'):
        call_command('attach_library_storage', str(library.id), '--originals', str(location.id))


@pytest.mark.django_db
def test_attach_without_instance_identity_changes_nothing(aws, settings):
    library = LibraryFactory()
    location = make_location()
    settings.STORAGE_IDENTITY = ''
    with pytest.raises(CommandError, match='PHOTONIX_STORAGE_IDENTITY is not set'):
        call_command('attach_library_storage', str(library.id), '--originals', str(location.id))
    assert not library.paths.exists()


@pytest.mark.django_db
def test_export_library_key_prints_identity_with_warning(aws):
    library = LibraryFactory()
    ensure_library_keys(library)
    code, out, err = run('export_library_key', str(library.id))
    assert code == 0
    identity = out.strip()
    assert identity == library_identity(library) and identity.startswith('AGE-SECRET-KEY-PQ-1')
    assert 'WARNING' in err and identity not in err


@pytest.mark.django_db
def test_export_library_key_without_keys():
    library = LibraryFactory()
    with pytest.raises(CommandError, match='no storage keys'):
        call_command('export_library_key', str(library.id))


# --- Secrets stay out of admin and GraphQL ---------------------------------

@pytest.mark.django_db
def test_secret_never_in_admin_html():
    location = make_location()
    library = LibraryFactory()
    ensure_library_keys(library)
    superuser = get_user_model().objects.create_superuser(username='root', email='r@example.com', password='x' * 12)
    client = Client()
    client.force_login(superuser)

    pages = [
        reverse('admin:photos_storagelocation_changelist'),
        reverse('admin:photos_storagelocation_change', args=[location.id]),
        reverse('admin:photos_storagelocation_add'),
        reverse('admin:photos_library_change', args=[library.id]),
        reverse('admin:photos_library_changelist'),
    ]
    for url in pages:
        response = client.get(url)
        assert response.status_code == 200, url
        html = response.content.decode()
        assert SECRET not in html
        assert location.secret_access_key_enc.strip().splitlines()[1] not in html
        assert 'secret_access_key' not in html
        assert library.age_identity_enc.strip().splitlines()[1] not in html
        assert 'age_identity_enc' not in html
    assert ACCESS_KEY in client.get(pages[1]).content.decode()   # non-secret fields are shown


@pytest.mark.django_db
def test_no_graphql_type_exposes_secrets_or_storage_internals():
    membership = LibraryUserFactory()
    ensure_library_keys(membership.library)
    make_location(library=membership.library)
    client = ApiClient(user=membership.user)
    response = client.post_graphql('{ __schema { types { name fields { name } inputFields { name } } } }')
    types = get_graphql_content(response)['data']['__schema']['types']
    names = {t['name'] for t in types}
    assert not {n for n in names if 'StorageLocation' in n or 'LibraryPath' in n}
    for t in types:
        for field in (t['fields'] or []) + (t['inputFields'] or []):
            lowered = field['name'].lower()
            assert 'secret' not in lowered, (t['name'], field['name'])
            assert 'identity' not in lowered, (t['name'], field['name'])
            assert 'spoolpath' not in lowered, (t['name'], field['name'])
            assert 'accesskeyid' not in lowered, (t['name'], field['name'])


@pytest.mark.django_db
def test_graphql_library_and_photofile_queries_return_no_secrets():
    membership = LibraryUserFactory()
    library = membership.library
    ensure_library_keys(library)
    make_location(library=library)
    PhotoFileFactory(photo=PhotoFactory(library=library), spool_path='/tmp/spool/x.jpg', path='a/b.jpg', storage_state='S')
    client = ApiClient(user=membership.user)
    response = client.post_graphql('{ allLibraries { id name ageRecipient } }')
    body = response.content.decode()
    assert library.age_recipient in body   # public recipient is fine
    assert library.age_identity_enc.strip().splitlines()[1] not in body
    assert SECRET not in body
    response = client.post_graphql('{ allLibraries { id name ageIdentityEnc } }')
    assert 'errors' in json.loads(response.content.decode())


# --- Settings UI and admin cannot rewrite object storage identity -----------

UPDATE_LIBRARY = """
mutation ($input: UpdateLibraryInput!) {
    updateLibrary(input: $input) { ok librarySetting { sourceFolder watchPhotos } }
}
"""


@pytest.mark.django_db
@pytest.mark.parametrize('change', [{'sourceFolder': 'other-bucket'}, {'watchPhotos': True}])
def test_update_library_refuses_source_or_watch_change_for_s3_library(change):
    membership = LibraryUserFactory(owner=True)
    location = make_location()
    path = LibraryPath.objects.create(
        library=membership.library, type='St', backend_type='S3', path=BUCKET, storage_location=location)
    client = ApiClient(user=membership.user)

    response = client.post_graphql(UPDATE_LIBRARY, {'input': {'libraryId': str(membership.library.id), **change}})

    content = json.loads(response.content.decode('utf8'))
    assert 'object storage' in content['errors'][0]['message']
    path.refresh_from_db()
    assert path.path == BUCKET and path.watch_for_changes is False


@pytest.mark.django_db
def test_update_library_ui_shaped_save_works_for_s3_library():
    membership = LibraryUserFactory(owner=True, user__is_staff=True)
    path = LibraryPath.objects.create(
        library=membership.library, type='St', backend_type='S3', path=BUCKET, storage_location=make_location())
    client = ApiClient(user=membership.user)

    # Same shape as the settings Storage & Import form: current sourceFolder, no watch flag.
    response = client.post_graphql(UPDATE_LIBRARY, {'input': {
        'libraryId': str(membership.library.id), 'sourceFolder': BUCKET,
        'importPath': '/data/incoming', 'deleteAfterImport': True}})

    assert get_graphql_content(response)['data']['updateLibrary']['ok']
    path.refresh_from_db()
    assert path.path == BUCKET and path.watch_for_changes is False
    import_path = membership.library.paths.get(type='Im')
    assert import_path.path == '/data/incoming' and import_path.delete_after_import is True

    # Resending the current watch value is also fine.
    response = client.post_graphql(UPDATE_LIBRARY, {'input': {
        'libraryId': str(membership.library.id), 'sourceFolder': BUCKET, 'watchPhotos': False}})
    assert get_graphql_content(response)['data']['updateLibrary']['ok']


@pytest.mark.django_db
def test_update_library_still_renames_s3_library():
    membership = LibraryUserFactory(owner=True)
    LibraryPath.objects.create(
        library=membership.library, type='St', backend_type='S3', path=BUCKET, storage_location=make_location())
    client = ApiClient(user=membership.user)
    response = client.post_graphql(UPDATE_LIBRARY, {'input': {'libraryId': str(membership.library.id), 'name': 'New name'}})
    assert get_graphql_content(response)['data']['updateLibrary']['ok']
    assert Library.objects.get(pk=membership.library.pk).name == 'New name'


@pytest.mark.django_db
def test_storage_location_key_fields_read_only_once_in_use():
    from django.contrib.admin.sites import site
    from photonix.photos.admin import StorageLocationAdmin

    admin_obj = StorageLocationAdmin(StorageLocation, site)
    location = make_location()
    unused = admin_obj.get_readonly_fields(None, location)
    assert 'bucket' not in unused and 'prefix' not in unused
    assert 'bucket' not in admin_obj.get_readonly_fields(None, None)

    LibraryPath.objects.create(
        library=LibraryFactory(), type='St', backend_type='S3', path=BUCKET, storage_location=location)
    locked = admin_obj.get_readonly_fields(None, location)
    for name in ('backend', 'endpoint_url', 'region', 'bucket', 'prefix', 'addressing_style', 'encrypted'):
        assert name in locked
    assert 'name' not in locked and 'access_key_id' not in locked


# --- Deleting a library that holds the only stored key ---

@pytest.mark.django_db
@pytest.mark.parametrize('dedicated', [True, False])
def test_library_with_remote_files_cannot_be_deleted(dedicated):
    from django.db.models import ProtectedError

    library, location = LibraryFactory(), make_location()
    if dedicated:
        StorageLocation.objects.filter(pk=location.pk).update(library=library)
    LibraryPath.objects.create(library=library, type='St', backend_type='S3', path=BUCKET, storage_location=location)
    photo = Photo.objects.create(library=library)
    PhotoFile.objects.create(photo=photo, path='2020/01/01/a.jpg', mimetype='image/jpeg', bytes=1,
                             file_modified_at=timezone.now(), storage_state='V')
    for delete in (library.delete, Library.objects.filter(pk=library.pk).delete):
        with pytest.raises(ProtectedError, match='export_library_key'), transaction.atomic():
            delete()
    assert PhotoFile.objects.count() == 1

    # Without remote files it goes, with a location of its own but not a shared one
    PhotoFile.objects.update(storage_state='L')
    Library.objects.get(pk=library.pk).delete()
    assert StorageLocation.objects.filter(pk=location.pk).exists() is not dedicated


@pytest.mark.django_db
def test_location_in_use_cannot_be_deleted():
    from django.db.models import RestrictedError

    library, location = LibraryFactory(), make_location()
    LibraryPath.objects.create(library=library, type='St', backend_type='S3', path=BUCKET, storage_location=location)
    with pytest.raises(RestrictedError):
        location.delete()


@pytest.mark.django_db
def test_admin_explains_why_a_remote_library_cannot_be_deleted(admin_client):
    library = LibraryFactory()
    photo = Photo.objects.create(library=library)
    PhotoFile.objects.create(photo=photo, path='2020/01/01/a.jpg', mimetype='image/jpeg', bytes=1,
                             file_modified_at=timezone.now(), storage_state='V')
    url = f'/admin/photos/library/{library.pk}/delete/'
    page = admin_client.get(url).content.decode()
    assert 'export_library_key' in page and 'name="post"' not in page
    assert admin_client.post(url, {'post': 'yes'}).status_code == 200
    action = {'action': 'delete_selected', '_selected_action': str(library.pk), 'post': 'yes'}
    assert admin_client.post('/admin/photos/library/', action).status_code == 200
    assert Library.objects.filter(pk=library.pk).exists()
