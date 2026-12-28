"""Cross-user authorization tests.

A second user ("attacker") with their own library must not be able to read
or mutate anything belonging to another user's library via the GraphQL API.
Thumbnail and original-download URLs are deliberately not covered here: they
are protected by unguessable per-photo uuid4 capability URLs instead of
session authorization.
"""
import json
from pathlib import Path

import pytest

from photonix.photos.models import Library, LibraryPath, LibraryUser, Lens, Photo, PhotoTag, Tag
from photonix.photos.utils.db import record_photo
from photonix.web.settings import parse_library_path_roots
from .conftest import ApiClient
from .factories import LibraryUserFactory, UserFactory
from .utils import get_graphql_content


def get_graphql_errors(response):
    """The inverse of get_graphql_content - the request must have errored."""
    import json
    content = json.loads(response.content.decode('utf8'))
    assert 'errors' in content, 'Expected the request to be denied but it succeeded'
    return content


@pytest.fixture
def victim(db):
    library_user = LibraryUserFactory()
    snow_path = str(Path(__file__).parent / 'photos' / 'snow.jpg')
    photo = record_photo(snow_path, library_user.library)
    return {
        'user': library_user.user,
        'library': library_user.library,
        'photo': photo,
        'photo_file': photo.files.first(),
    }


@pytest.fixture
def attacker_client(db):
    library_user = LibraryUserFactory()
    tree_path = str(Path(__file__).parent / 'photos' / 'tree.jpg')
    photo = record_photo(tree_path, library_user.library)
    client = ApiClient(user=library_user.user)
    client.photo = photo
    client.library = library_user.library
    return client


def test_cannot_read_another_users_photo(victim, attacker_client):
    query = """
        query PhotoQuery($id: UUID) {
            photo(id: $id) { id }
        }
    """
    response = attacker_client.post_graphql(query, {'id': str(victim['photo'].id)})
    content = get_graphql_errors(response)
    assert content['data']['photo'] is None

    # The same query for the attacker's own photo must still work
    response = attacker_client.post_graphql(query, {'id': str(attacker_client.photo.id)})
    data = get_graphql_content(response)
    assert data['data']['photo']['id'] == str(attacker_client.photo.id)


def test_all_photos_excludes_other_libraries(victim, attacker_client):
    Photo.objects.update(thumbnailed_version=1)  # allPhotos hides unthumbnailed photos
    query = """
        {
            allPhotos {
                edges { node { id } }
            }
        }
    """
    response = attacker_client.post_graphql(query)
    data = get_graphql_content(response)
    ids = [edge['node']['id'] for edge in data['data']['allPhotos']['edges']]
    assert ids == [str(attacker_client.photo.id)]


def test_cannot_read_another_users_photos_around(victim, attacker_client):
    """photosAround must not leak a target photo's id/rotation to a user who
    has no access to its library (regression for P0.4)."""
    query = """
        query PhotosAround($photoId: UUID!) {
            photosAround(photoId: $photoId) { photoIds currentIndex }
        }
    """
    response = attacker_client.post_graphql(query, {'photoId': str(victim['photo'].id)})
    data = get_graphql_content(response)
    assert data['data']['photosAround'] is None

    # The attacker's own photo is still navigable
    response = attacker_client.post_graphql(query, {'photoId': str(attacker_client.photo.id)})
    data = get_graphql_content(response)
    assert str(attacker_client.photo.id) in data['data']['photosAround']['photoIds']
    assert str(victim['photo'].id) not in data['data']['photosAround']['photoIds']


def test_cannot_read_another_users_photo_file_metadata(victim, attacker_client):
    query = """
        query PhotoFileMetadata($photoFileId: UUID) {
            photoFileMetadata(photoFileId: $photoFileId) { ok data }
        }
    """
    response = attacker_client.post_graphql(query, {'photoFileId': str(victim['photo_file'].id)})
    data = get_graphql_content(response)
    assert data['data']['photoFileMetadata']['ok'] is False
    assert not data['data']['photoFileMetadata']['data']


def test_cannot_read_another_users_camera_or_lens(victim, attacker_client):
    lens = Lens.objects.create(
        library=victim['library'], name='Secret Lens',
        earliest_photo=victim['photo'].taken_at, latest_photo=victim['photo'].taken_at)

    response = attacker_client.post_graphql(
        'query Camera($id: UUID) { camera(id: $id) { make model } }',
        {'id': str(victim['photo'].camera.id)})
    get_graphql_errors(response)

    response = attacker_client.post_graphql(
        'query Lens($id: UUID) { lens(id: $id) { name } }',
        {'id': str(lens.id)})
    get_graphql_errors(response)


def test_cannot_read_or_update_another_users_library(victim, attacker_client):
    query = """
        query LibrarySetting($libraryId: UUID) {
            librarySetting(libraryId: $libraryId) { sourceFolder }
        }
    """
    response = attacker_client.post_graphql(query, {'libraryId': str(victim['library'].id)})
    get_graphql_errors(response)

    mutation = """
        mutation updateStyleEnabled($classificationStyleEnabled: Boolean!, $libraryId: ID) {
            updateStyleEnabled(
                input: {classificationStyleEnabled: $classificationStyleEnabled, libraryId: $libraryId}
            ) { classificationStyleEnabled }
        }
    """
    response = attacker_client.post_graphql(
        mutation, {'classificationStyleEnabled': False, 'libraryId': str(victim['library'].id)})
    get_graphql_errors(response)
    victim['library'].refresh_from_db()
    assert victim['library'].classification_style_enabled is True


def test_cannot_rate_another_users_photo(victim, attacker_client):
    mutation = """
        mutation photoRating($photoId: ID!, $starRating: Int!) {
            photoRating(photoId: $photoId, starRating: $starRating) { ok }
        }
    """
    response = attacker_client.post_graphql(
        mutation, {'photoId': str(victim['photo'].id), 'starRating': 1})
    get_graphql_errors(response)
    victim['photo'].refresh_from_db()
    assert victim['photo'].star_rating is None


def test_cannot_tag_another_users_photo(victim, attacker_client):
    mutation = """
        mutation createGenericTag($name: String!, $photoId: ID!) {
            createGenericTag(name: $name, photoId: $photoId) { ok }
        }
    """
    response = attacker_client.post_graphql(
        mutation, {'name': 'gotcha', 'photoId': str(victim['photo'].id)})
    get_graphql_errors(response)
    assert not Tag.objects.filter(library=victim['library'], name='gotcha').exists()


def test_cannot_remove_tags_from_another_users_photo(victim, attacker_client):
    tag = Tag.objects.create(library=victim['library'], name='keep-me', type='G', source='H')
    PhotoTag.objects.create(photo=victim['photo'], tag=tag, confidence=1.0)

    mutation = """
        mutation removeGenericTag($tagId: ID!, $photoId: ID!) {
            removeGenericTag(tagId: $tagId, photoId: $photoId) { ok }
        }
    """
    response = attacker_client.post_graphql(
        mutation, {'tagId': str(tag.id), 'photoId': str(victim['photo'].id)})
    get_graphql_errors(response)
    assert PhotoTag.objects.filter(photo=victim['photo'], tag=tag).exists()


def test_cannot_edit_another_users_face_tags(victim, attacker_client):
    tag = Tag.objects.create(library=victim['library'], name='Alice', type='F', source='C')
    photo_tag = PhotoTag.objects.create(
        photo=victim['photo'], tag=tag, confidence=0.9, verified=False, source='C')

    for mutation, variables in [
        ("""mutation editFaceTag($photoTagId: ID!, $newName: String!) {
                editFaceTag(photoTagId: $photoTagId, newName: $newName) { ok }
            }""", {'photoTagId': str(photo_tag.id), 'newName': 'Mallory'}),
        ("""mutation blockFaceTag($photoTagId: ID!) {
                blockFaceTag(photoTagId: $photoTagId) { ok }
            }""", {'photoTagId': str(photo_tag.id)}),
        ("""mutation verifyPhoto($photoTagId: ID!) {
                verifyPhoto(photoTagId: $photoTagId) { ok }
            }""", {'photoTagId': str(photo_tag.id)}),
    ]:
        response = attacker_client.post_graphql(mutation, variables)
        get_graphql_errors(response)

    photo_tag.refresh_from_db()
    assert photo_tag.tag.name == 'Alice'
    assert photo_tag.verified is False
    assert photo_tag.deleted is False


def test_cannot_delete_or_bulk_tag_another_users_photos(victim, attacker_client):
    mutation = """
        mutation setPhotosDeleted($photoIds: String!) {
            setPhotosDeleted(photoIds: $photoIds) { ok }
        }
    """
    attacker_client.post_graphql(mutation, {'photoIds': str(victim['photo'].id)})
    victim['photo'].refresh_from_db()
    assert victim['photo'].deleted is False

    mutation = """
        mutation assignTagToPhotos($name: String!, $photoIds: String!, $tagType: String!) {
            assignTagToPhotos(name: $name, photoIds: $photoIds, tagType: $tagType) { ok }
        }
    """
    response = attacker_client.post_graphql(
        mutation, {'name': 'gotcha', 'photoIds': str(victim['photo'].id), 'tagType': 'A'})
    get_graphql_errors(response)
    assert not Tag.objects.filter(library=victim['library'], name='gotcha').exists()


def test_cannot_change_another_users_photo_file(victim, attacker_client):
    mutation = """
        mutation changePreferredPhotoFile($selectedPhotoFileId: ID!) {
            changePreferredPhotoFile(selectedPhotoFileId: $selectedPhotoFileId) { ok }
        }
    """
    response = attacker_client.post_graphql(
        mutation, {'selectedPhotoFileId': str(victim['photo_file'].id)})
    get_graphql_errors(response)
    victim['photo'].refresh_from_db()
    assert victim['photo'].preferred_photo_file is None

    mutation = """
        mutation savePhotoFileRotation($photoFileId: ID!, $rotation: Int!) {
            savePhotoFileRotation(photoFileId: $photoFileId, rotation: $rotation) { ok }
        }
    """
    response = attacker_client.post_graphql(
        mutation, {'photoFileId': str(victim['photo_file'].id), 'rotation': 90})
    get_graphql_errors(response)
    victim['photo_file'].refresh_from_db()
    assert victim['photo_file'].user_rotation == 0


def test_anonymous_cannot_run_onboarding_mutations_for_existing_user(victim):
    """Onboarding mutations must not act on a client-supplied user id.

    Before being locked down, createLibrary/PhotoImporting/imageAnalysis
    trusted the userId/libraryId arguments from unauthenticated callers,
    allowing an anonymous attacker to attach libraries and import paths to
    any account and to be logged in as any not-yet-onboarded user.
    """
    from django.contrib.auth.models import AnonymousUser

    client = ApiClient(user=AnonymousUser())
    victim_path = LibraryPath.objects.create(
        library=victim['library'], type='St', backend_type='Lo',
        path='/data/photos')

    mutation = """
        mutation ($name: String!, $backendType: String!, $path: String!, $userId: ID!) {
            createLibrary(input: {name: $name, backendType: $backendType, path: $path, userId: $userId}) {
                ok
            }
        }
    """
    response = client.post_graphql(mutation, {
        'name': 'evil', 'backendType': 'Lo', 'path': '/data/photos',
        'userId': str(victim['user'].id)})
    get_graphql_errors(response)
    assert Library.objects.filter(users__user=victim['user']).count() == 1

    mutation = """
        mutation ($watchForChanges: Boolean!, $addAnotherPath: Boolean!, $importPath: String!,
                  $deleteAfterImport: Boolean!, $userId: ID!, $libraryId: ID!, $libraryPathId: ID!) {
            PhotoImporting(input: {watchForChanges: $watchForChanges, addAnotherPath: $addAnotherPath,
                                   importPath: $importPath, deleteAfterImport: $deleteAfterImport,
                                   userId: $userId, libraryId: $libraryId, libraryPathId: $libraryPathId}) {
                ok
            }
        }
    """
    response = client.post_graphql(mutation, {
        'watchForChanges': True, 'addAnotherPath': True,
        'importPath': '/data/photos', 'deleteAfterImport': True,
        'userId': str(victim['user'].id),
        'libraryId': str(victim['library'].id),
        'libraryPathId': str(victim_path.id)})
    get_graphql_errors(response)
    victim_path.refresh_from_db()
    assert victim_path.watch_for_changes is False
    assert victim['library'].paths.filter(type='Im').count() == 0

    victim['user'].has_configured_image_analysis = False
    victim['user'].save()
    mutation = """
        mutation ($userId: ID!, $libraryId: ID!) {
            imageAnalysis(input: {classificationColorEnabled: false,
                                  classificationStyleEnabled: false,
                                  classificationObjectEnabled: false,
                                  classificationLocationEnabled: false,
                                  classificationFaceEnabled: false,
                                  classificationEventEnabled: false,
                                  classificationClipEnabled: false,
                                  userId: $userId, libraryId: $libraryId}) {
                ok
            }
        }
    """
    response = client.post_graphql(mutation, {
        'userId': str(victim['user'].id), 'libraryId': str(victim['library'].id)})
    get_graphql_errors(response)
    assert not response.wsgi_request.user.is_authenticated
    victim['user'].refresh_from_db()
    victim['library'].refresh_from_db()
    assert victim['user'].has_configured_image_analysis is False
    assert victim['library'].classification_color_enabled is True


def test_cannot_hijack_another_users_onboarding(victim, attacker_client):
    """An authenticated user must not complete image analysis onboarding (and
    thereby be logged in) as a different, not-yet-onboarded user."""
    victim['user'].has_configured_image_analysis = False
    victim['user'].save()

    mutation = """
        mutation ($userId: ID!, $libraryId: ID!) {
            imageAnalysis(input: {classificationColorEnabled: true,
                                  classificationStyleEnabled: true,
                                  classificationObjectEnabled: true,
                                  classificationLocationEnabled: true,
                                  classificationFaceEnabled: true,
                                  classificationEventEnabled: true,
                                  classificationClipEnabled: true,
                                  userId: $userId, libraryId: $libraryId}) {
                ok
            }
        }
    """
    response = attacker_client.post_graphql(mutation, {
        'userId': str(victim['user'].id),
        'libraryId': str(attacker_client.library.id)})
    get_graphql_errors(response)
    assert response.wsgi_request.user != victim['user']
    victim['user'].refresh_from_db()
    assert victim['user'].has_configured_image_analysis is False


def test_anonymous_user_cannot_read_or_mutate(victim):
    from django.contrib.auth.models import AnonymousUser

    client = ApiClient(user=AnonymousUser())

    response = client.post_graphql(
        'query PhotoQuery($id: UUID) { photo(id: $id) { id } }',
        {'id': str(victim['photo'].id)})
    get_graphql_errors(response)

    mutation = """
        mutation photoRating($photoId: ID!, $starRating: Int!) {
            photoRating(photoId: $photoId, starRating: $starRating) { ok }
        }
    """
    response = client.post_graphql(
        mutation, {'photoId': str(victim['photo'].id), 'starRating': 1})
    get_graphql_errors(response)
    victim['photo'].refresh_from_db()
    assert victim['photo'].star_rating is None


def test_cannot_load_original_of_another_users_photo(victim, attacker_client):
    from photonix.photos.models import Task

    mutation = """
        mutation loadOriginal($photoId: ID!) {
            loadOriginal(photoId: $photoId) { ok pending tileMaxDimension }
        }
    """
    response = attacker_client.post_graphql(mutation, {'photoId': str(victim['photo'].id)})
    get_graphql_errors(response)
    assert not Task.objects.filter(type='load_original').exists()

    # The owner's own photo is fine (a local photo has nothing to load)
    owner = ApiClient(user=victim['user'])
    content = get_graphql_content(owner.post_graphql(mutation, {'photoId': str(victim['photo'].id)}))
    assert content['data']['loadOriginal']['ok'] is True


def test_photo_tile_max_dimension_is_not_exposed_across_libraries(victim, attacker_client):
    query = """
        query photo($id: UUID!) { photo(id: $id) { tileMaxDimension } }
    """
    response = attacker_client.post_graphql(query, {'id': str(victim['photo'].id)})
    content = json.loads(response.content.decode('utf8'))
    assert not (content.get('data') or {}).get('photo')


# Library folders: only site admins choose them, and only inside allowed roots

CREATE_LIBRARY = """
    mutation ($input: CreateLibraryInput!) {
        createLibrary(input: $input) { ok libraryId }
    }
"""

UPDATE_LIBRARY = """
    mutation ($input: UpdateLibraryInput!) {
        updateLibrary(input: $input) { ok }
    }
"""

UPDATE_SOURCE_FOLDER = """
    mutation ($sourceFolder: String!, $libraryId: ID) {
        updateSourceFolder(input: {sourceFolder: $sourceFolder, libraryId: $libraryId}) {
            ok sourceFolder
        }
    }
"""

PHOTO_IMPORTING = """
    mutation ($addAnotherPath: Boolean!, $importPath: String, $userId: ID!,
              $libraryId: ID!, $libraryPathId: ID!) {
        PhotoImporting(input: {watchForChanges: true, addAnotherPath: $addAnotherPath,
                               importPath: $importPath, userId: $userId,
                               libraryId: $libraryId, libraryPathId: $libraryPathId}) { ok }
    }
"""


@pytest.fixture
def data_root(settings):
    settings.LIBRARY_PATH_ROOTS = ['/data']


def make_library(is_staff=False, owner=True, source='/data/photos', **user_fields):
    membership = LibraryUserFactory(
        owner=owner, user=UserFactory(is_staff=is_staff, **user_fields))
    store = LibraryPath.objects.create(
        library=membership.library, type='St', backend_type='Lo', path=source)
    return membership.user, membership.library, store


def folder_state():
    return (
        sorted(Library.objects.values_list('id', 'name')),
        sorted(LibraryPath.objects.values_list(
            'id', 'type', 'path', 'watch_for_changes', 'delete_after_import')),
        sorted(LibraryUser.objects.values_list('id', 'user_id', 'owner')),
    )


def assert_refused(user, query, variables, message):
    before = folder_state()
    content = get_graphql_errors(ApiClient(user=user).post_graphql(query, variables))
    assert message in content['errors'][0]['message']
    assert folder_state() == before


def create_input(path, user=None, backend_type='Lo'):
    data = {'name': 'New library', 'backendType': backend_type, 'path': path}
    if user:
        data['userId'] = str(user.pk)
    return {'input': data}


def update_input(library, **fields):
    return {'input': {'libraryId': str(library.id), **fields}}


def importing_input(user, library, store, import_path='/data/import', add=True):
    variables = {
        'addAnotherPath': add, 'userId': str(user.pk),
        'libraryId': str(library.id), 'libraryPathId': str(store.id)}
    if import_path is not None:
        variables['importPath'] = import_path
    return variables


@pytest.mark.parametrize('owner', [True, False])
@pytest.mark.parametrize('with_user_id', [True, False])
def test_non_staff_cannot_create_a_library(db, data_root, owner, with_user_id):
    user, _, _ = make_library(owner=owner)
    for backend_type in ('Lo', 'S3'):
        assert_refused(
            user, CREATE_LIBRARY,
            create_input('/data/photos', user if with_user_id else None, backend_type),
            'Only admins can create libraries!')


@pytest.mark.parametrize('fields', [
    {'sourceFolder': '/data/elsewhere'},
    {'importPath': '/data/import'},
    {'importPath': ''},
    {'importPath': '/data/old-import', 'deleteAfterImport': True},
])
def test_non_staff_owner_cannot_change_folders(db, data_root, fields):
    user, library, _ = make_library()
    LibraryPath.objects.create(
        library=library, type='Im', backend_type='Lo', path='/data/old-import')
    assert_refused(
        user, UPDATE_LIBRARY, update_input(library, name='Renamed', **fields),
        'Only admins can change library folders!')


def test_non_staff_cannot_use_other_folder_mutations(db, data_root):
    user, library, store = make_library()
    assert_refused(
        user, UPDATE_SOURCE_FOLDER,
        {'sourceFolder': '/data/elsewhere', 'libraryId': str(library.id)},
        'Only admins can change library folders!')
    assert_refused(
        user, PHOTO_IMPORTING, importing_input(user, library, store),
        'Only admins can change library folders!')

    member = UserFactory()
    LibraryUser.objects.create(library=library, user=member, owner=False)
    assert_refused(
        member, PHOTO_IMPORTING, importing_input(member, library, store),
        'Only admins can change library folders!')
    assert_refused(
        member, UPDATE_LIBRARY, update_input(library, sourceFolder='/data/elsewhere'),
        'not the owner')


def test_non_staff_owner_can_still_manage_their_library(db, data_root):
    # Paths stored outside the roots keep working as long as they are unchanged
    user, library, store = make_library(source='/mnt/legacy')
    import_path = LibraryPath.objects.create(
        library=library, type='Im', backend_type='Lo', path='/mnt/incoming',
        delete_after_import=True)
    client = ApiClient(user=user)
    get_graphql_content(client.post_graphql(UPDATE_LIBRARY, update_input(
        library, name='Renamed', classificationColorEnabled=False, watchPhotos=True,
        sourceFolder='/mnt/legacy', importPath='/mnt/incoming', deleteAfterImport=True)))
    library.refresh_from_db()
    store.refresh_from_db()
    import_path.refresh_from_db()
    assert library.name == 'Renamed'
    assert library.classification_color_enabled is False
    assert store.watch_for_changes is True
    assert store.path == '/mnt/legacy'
    assert import_path.path == '/mnt/incoming'
    assert import_path.delete_after_import is True


def test_resending_the_source_folder_is_not_a_change(db, data_root):
    user, library, store = make_library(source='/mnt/legacy')
    content = get_graphql_content(ApiClient(user=user).post_graphql(
        UPDATE_SOURCE_FOLDER, {'sourceFolder': '/mnt/legacy', 'libraryId': str(library.id)}))
    assert content['data']['updateSourceFolder']['ok'] is True
    store.refresh_from_db()
    assert store.path == '/mnt/legacy'


def test_non_staff_can_finish_importing_without_an_extra_folder(db, data_root):
    user, library, store = make_library(has_configured_importing=False)
    get_graphql_content(ApiClient(user=user).post_graphql(
        PHOTO_IMPORTING, importing_input(user, library, store, import_path=None, add=False)))
    store.refresh_from_db()
    assert store.watch_for_changes is True


@pytest.mark.parametrize('path', [
    '/etc', 'relative/path', '/data/../etc', '/data/photos/../photos', '/database', '/data/bad\x00name'])
def test_staff_cannot_leave_the_allowed_roots(db, data_root, path):
    user, library, store = make_library(is_staff=True)
    message = 'Folder must be an absolute path inside: /data'
    assert_refused(user, CREATE_LIBRARY, create_input(path), message)
    assert_refused(user, CREATE_LIBRARY, create_input(path, user), message)
    assert_refused(user, UPDATE_LIBRARY, update_input(library, name='Renamed', sourceFolder=path), message)
    assert_refused(user, UPDATE_LIBRARY, update_input(library, name='Renamed', importPath=path), message)
    assert_refused(
        user, UPDATE_SOURCE_FOLDER, {'sourceFolder': path, 'libraryId': str(library.id)}, message)
    assert_refused(user, PHOTO_IMPORTING, importing_input(user, library, store, path), message)


@pytest.mark.parametrize('import_path', [None, '', '   '])
def test_missing_import_path_is_refused(db, data_root, import_path):
    user, library, store = make_library(is_staff=True)
    assert_refused(
        user, PHOTO_IMPORTING, importing_input(user, library, store, import_path),
        'Folder must be an absolute path inside: /data')


def test_symlink_leading_out_of_a_root_is_refused(db, settings, tmp_path):
    (tmp_path / 'root').mkdir()
    (tmp_path / 'outside').mkdir()
    (tmp_path / 'root' / 'link').symlink_to(tmp_path / 'outside')
    settings.LIBRARY_PATH_ROOTS = [str(tmp_path / 'root')]
    user, _, _ = make_library(is_staff=True)
    assert_refused(
        user, CREATE_LIBRARY, create_input(str(tmp_path / 'root' / 'link')),
        'Folder must be an absolute path inside')


def test_each_configured_root_is_allowed_and_paths_are_stripped(db, settings):
    settings.LIBRARY_PATH_ROOTS = ['/data', '/photos']
    user, library, store = make_library(is_staff=True)
    client = ApiClient(user=user)
    content = get_graphql_content(client.post_graphql(CREATE_LIBRARY, create_input(' /photos/new ')))
    created = LibraryPath.objects.get(library_id=content['data']['createLibrary']['libraryId'])
    assert created.path == '/photos/new'
    get_graphql_content(client.post_graphql(UPDATE_LIBRARY, update_input(
        library, sourceFolder=' /data/moved ', importPath=' /photos/import ')))
    store.refresh_from_db()
    assert store.path == '/data/moved'
    assert library.paths.get(type='Im').path == '/photos/import'
    get_graphql_content(client.post_graphql(
        UPDATE_SOURCE_FOLDER, {'sourceFolder': ' /photos/again ', 'libraryId': str(library.id)}))
    assert LibraryPath.objects.filter(library=library, path='/photos/again').exists()
    assert_refused(
        user, CREATE_LIBRARY, create_input('/etc'),
        'Folder must be an absolute path inside: /data, /photos')


def test_demo_signup_can_onboard_inside_the_roots(db, data_root, monkeypatch):
    monkeypatch.setattr('photonix.web.utils.demo_mode_enabled', lambda: True)
    user = UserFactory(
        has_created_library=False, has_configured_importing=False,
        has_configured_image_analysis=False)
    client = ApiClient(user=user)

    # Without the wizard's userId this is not onboarding
    assert_refused(user, CREATE_LIBRARY, create_input('/data/photos'), 'Only admins')
    assert_refused(user, CREATE_LIBRARY, create_input('/etc', user), 'Folder must be')

    content = get_graphql_content(client.post_graphql(
        CREATE_LIBRARY, create_input('/data/photos', user)))
    library = Library.objects.get(id=content['data']['createLibrary']['libraryId'])
    store = library.paths.get(type='St')
    # Going back in the wizard and resubmitting the step works
    get_graphql_content(client.post_graphql(CREATE_LIBRARY, create_input('/data/photos', user)))

    assert_refused(
        user, PHOTO_IMPORTING, importing_input(user, library, store, '/etc'), 'Folder must be')
    for _ in range(2):
        get_graphql_content(client.post_graphql(
            PHOTO_IMPORTING, importing_input(user, library, store)))

    user.has_configured_image_analysis = True
    user.save()
    assert_refused(user, CREATE_LIBRARY, create_input('/data/more', user), 'Only admins')
    assert_refused(user, PHOTO_IMPORTING, importing_input(user, library, store), 'Only admins')


def test_relative_path_is_refused_even_if_it_resolves_inside_a_root(
        db, settings, tmp_path, monkeypatch):
    (tmp_path / 'photos').mkdir()
    monkeypatch.chdir(tmp_path)
    settings.LIBRARY_PATH_ROOTS = [str(tmp_path)]
    user, _, _ = make_library(is_staff=True)
    assert_refused(
        user, CREATE_LIBRARY, create_input('photos'), 'Folder must be an absolute path inside')


def test_unfinished_wizard_gives_no_exemption_outside_demo_mode(db, data_root):
    user, library, store = make_library(
        has_set_personal_info=False, has_created_library=False,
        has_configured_importing=False, has_configured_image_analysis=False)
    assert_refused(
        user, CREATE_LIBRARY, create_input('/data/photos', user),
        'Only admins can create libraries!')
    assert_refused(
        user, PHOTO_IMPORTING, importing_input(user, library, store),
        'Only admins can change library folders!')


@pytest.mark.parametrize('owner_is_staff', [True, False])
def test_update_source_folder_writes_the_store_row(db, data_root, owner_is_staff):
    membership = LibraryUserFactory(user=UserFactory(is_staff=owner_is_staff))
    user, library = membership.user, membership.library
    import_path = LibraryPath.objects.create(
        library=library, type='Im', backend_type='Lo', path='/data/import')
    store = LibraryPath.objects.create(
        library=library, type='St', backend_type='Lo', path='/data/photos')
    new_path = '/data/moved' if owner_is_staff else '/data/photos'
    content = get_graphql_content(ApiClient(user=user).post_graphql(
        UPDATE_SOURCE_FOLDER, {'sourceFolder': new_path, 'libraryId': str(library.id)}))
    assert content['data']['updateSourceFolder'] == {'ok': True, 'sourceFolder': new_path}
    store.refresh_from_db()
    import_path.refresh_from_db()
    assert store.path == new_path
    assert import_path.path == '/data/import'


def test_update_source_folder_without_a_store_row(db, data_root):
    membership = LibraryUserFactory(user=UserFactory(is_staff=True))
    content = get_graphql_content(ApiClient(user=membership.user).post_graphql(
        UPDATE_SOURCE_FOLDER,
        {'sourceFolder': '/data/moved', 'libraryId': str(membership.library.id)}))
    assert content['data']['updateSourceFolder']['ok'] is False
    assert not membership.library.paths.exists()


def test_too_long_path_is_refused_before_anything_is_saved(db, data_root):
    user, library, store = make_library(is_staff=True)
    path = '/data/' + 'a' * 123  # one over the column size
    message = 'Folder path is too long (maximum 128 characters)!'
    assert_refused(user, CREATE_LIBRARY, create_input(path), message)
    assert_refused(
        user, UPDATE_LIBRARY, update_input(library, name='Renamed', sourceFolder=path), message)
    assert_refused(
        user, UPDATE_LIBRARY, update_input(library, name='Renamed', importPath=path), message)
    assert_refused(
        user, UPDATE_SOURCE_FOLDER, {'sourceFolder': path, 'libraryId': str(library.id)}, message)
    assert_refused(user, PHOTO_IMPORTING, importing_input(user, library, store, path), message)
    get_graphql_content(ApiClient(user=user).post_graphql(CREATE_LIBRARY, create_input(path[:-1])))


@pytest.mark.parametrize('value, expected', [
    (None, ['/data']),
    ('  ', ['/data']),
    (' /data , /mnt/photos ', ['/data', '/mnt/photos']),
    (',,', ['/data']),
])
def test_library_path_roots_from_environment(value, expected):
    assert parse_library_path_roots(value, '/data') == expected
