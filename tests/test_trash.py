"""Deleted photos go to Trash and can be restored."""
from datetime import timedelta

import numpy as np
import pytest
from django.utils import timezone

from photonix.classifiers.clip.model import (
    EMBEDDING_SIZE, retrain_clip_similarity_index, semantic_search_embeddings)
from photonix.photos.models import Photo, PhotoEmbedding, PhotoTag, Task
from photonix.photos.utils import thumbnails
from .conftest import ApiClient
from .factories import LibraryUserFactory, PhotoFactory, PhotoFileFactory, PhotoTagFactory, TagFactory
from .utils import get_graphql_content

SET_DELETED = """
    mutation($photoIds: String!) {
        setPhotosDeleted(photoIds: $photoIds) { ok }
    }
"""
RESTORE = """
    mutation($photoIds: String!) {
        setPhotosDeleted(photoIds: $photoIds, deleted: false) { ok }
    }
"""
TRASH = """
    query($libraryId: UUID!, $first: Int, $after: String) {
        trashedPhotos(libraryId: $libraryId, first: $first, after: $after) {
            pageInfo { endCursor hasNextPage }
            edges { node { id } }
        }
    }
"""


def make_photo(library, days_ago=0, **kwargs):
    photo = PhotoFactory(
        library=library, thumbnailed_version=1,
        taken_at=timezone.now() - timedelta(days=days_ago), **kwargs)
    PhotoFileFactory(photo=photo)
    return photo


@pytest.fixture
def setup(db):
    library_user = LibraryUserFactory()
    library = library_user.library
    photos = [make_photo(library, days_ago=i) for i in range(3)]
    return ApiClient(user=library_user.user), library, photos


def mutate(client, query, *photos):
    ids = ','.join(str(p.id) for p in photos)
    data = get_graphql_content(client.post_graphql(query, {'photoIds': ids}))
    assert data['data']['setPhotosDeleted']['ok']


def trash(client, library, **variables):
    response = client.post_graphql(TRASH, {'libraryId': str(library.id), **variables})
    return get_graphql_content(response)['data']['trashedPhotos']


def trash_ids(client, library):
    return [e['node']['id'] for e in trash(client, library)['edges']]


def timeline_ids(client):
    data = get_graphql_content(client.post_graphql('{ allPhotos { edges { node { id } } } }'))
    return [e['node']['id'] for e in data['data']['allPhotos']['edges']]


def test_delete_and_restore(setup):
    client, library, (a, b, c) = setup
    Photo.objects.filter(id=a.id).update(star_rating=4)

    # Clients which don't send `deleted` still delete
    mutate(client, SET_DELETED, a, b)
    assert timeline_ids(client) == [str(c.id)]

    mutate(client, RESTORE, a)
    assert timeline_ids(client) == [str(a.id), str(c.id)]
    assert trash_ids(client, library) == [str(b.id)]
    a.refresh_from_db()
    assert not a.deleted
    assert a.star_rating == 4


def test_trash_lists_newest_deletion_first_in_pages(setup):
    client, library, (a, b, c) = setup
    # Deleted in an order unlike that of the dates taken
    for photo in (b, c, a):
        mutate(client, SET_DELETED, photo)
    # Deleting again doesn't move it back to the top
    mutate(client, SET_DELETED, b)

    assert trash_ids(client, library) == [str(a.id), str(c.id), str(b.id)]

    page = trash(client, library, first=2)
    assert [e['node']['id'] for e in page['edges']] == [str(a.id), str(c.id)]
    assert page['pageInfo']['hasNextPage']
    page = trash(client, library, first=2, after=page['pageInfo']['endCursor'])
    assert [e['node']['id'] for e in page['edges']] == [str(b.id)]
    assert not page['pageInfo']['hasNextPage']


def test_trash_page_size_is_limited(setup):
    client, library, _ = setup
    for _ in range(101):
        make_photo(library, deleted=True)

    assert len(trash(client, library)['edges']) == 100
    response = client.post_graphql(TRASH, {'libraryId': str(library.id), 'first': 1000})
    assert b'errors' in response.content


def test_trash_holds_only_that_library(setup):
    client, library, (a, b, c) = setup
    other = LibraryUserFactory(user=library.users.get().user).library
    elsewhere = make_photo(other)
    mutate(client, SET_DELETED, a, elsewhere)

    assert trash_ids(client, library) == [str(a.id)]
    assert trash_ids(client, other) == [str(elsewhere.id)]


def test_non_member_cannot_see_delete_or_restore(setup):
    client, library, (a, b, c) = setup
    mutate(client, SET_DELETED, a)
    outsider = ApiClient(user=LibraryUserFactory().user)

    assert trash_ids(outsider, library) == []
    for query, photo in ((RESTORE, a), (SET_DELETED, b)):
        response = outsider.post_graphql(query, {'photoIds': str(photo.id)})
        assert get_graphql_content(response)['data']['setPhotosDeleted'] == {'ok': False}
    assert trash_ids(client, library) == [str(a.id)]
    b.refresh_from_db()
    assert not b.deleted


def test_someone_elses_photo_in_a_mixed_request_is_left_alone(setup):
    client, library, (a, b, c) = setup
    theirs = make_photo(LibraryUserFactory().library, deleted=True)
    mutate(client, SET_DELETED, a)

    mutate(client, RESTORE, a, theirs)

    theirs.refresh_from_db()
    a.refresh_from_db()
    assert theirs.deleted and not a.deleted


def test_thumbnailing_leaves_the_trash_as_it_was(setup, monkeypatch):
    client, library, (a, b, c) = setup
    monkeypatch.setattr(thumbnails, 'get_thumbnail', lambda **kwargs: None)
    Photo.objects.update(thumbnailed_version=0)
    # Loaded before the deletion, as a worker's object can be
    stale = [Photo.objects.get(id=p.id) for p in (a, b, c)]
    mutate(client, SET_DELETED, a)
    mutate(client, SET_DELETED, b)
    before = dict(Photo.objects.values_list('id', 'updated_at'))

    for photo in stale:
        task = Task.objects.create(
            type='generate_thumbnails', subject_id=photo.id, library=library)
        thumbnails.generate_thumbnails_for_photo(photo, task)

    assert trash_ids(client, library) == [str(b.id), str(a.id)]
    for photo in Photo.objects.all():
        assert photo.thumbnailed_version == thumbnails.THUMBNAILER_VERSION
        assert (photo.updated_at == before[photo.id]) == photo.deleted


def test_albums_leave_out_deleted_photos(setup):
    client, library, (a, b, c) = setup
    album = TagFactory(library=library, type='A', name='Holiday')
    for photo in (a, b):
        PhotoTagFactory(photo=photo, tag=album, confidence=1)
    query = """
        query($libraryId: UUID) {
            albumList(libraryId: $libraryId) {
                edges { node { photosCount coverImage { id } } }
            }
        }
    """

    def album_node():
        response = client.post_graphql(query, {'libraryId': str(library.id)})
        return get_graphql_content(response)['data']['albumList']['edges'][0]['node']

    # The cover is the newest photo
    assert album_node() == {'photosCount': 2, 'coverImage': {'id': str(a.id)}}
    mutate(client, SET_DELETED, a)
    assert album_node() == {'photosCount': 1, 'coverImage': {'id': str(b.id)}}
    mutate(client, SET_DELETED, b)
    assert album_node() == {'photosCount': 0, 'coverImage': None}
    mutate(client, RESTORE, a, b)
    assert album_node() == {'photosCount': 2, 'coverImage': {'id': str(a.id)}}


def test_removing_the_last_visible_photo_empties_an_album(setup):
    client, library, (a, b, c) = setup
    album = TagFactory(library=library, type='A', name='Holiday')
    for photo in (a, b):
        PhotoTagFactory(photo=photo, tag=album, confidence=1)
    mutate(client, SET_DELETED, b)

    response = client.post_graphql("""
        mutation($photoIds: String!, $albumId: String!) {
            removePhotosFromAlbum(photoIds: $photoIds, albumId: $albumId) { albumEmpty }
        }
    """, {'photoIds': str(a.id), 'albumId': str(album.id)})

    assert get_graphql_content(response)['data']['removePhotosFromAlbum']['albumEmpty']


def test_restored_photo_is_found_by_an_index_built_without_it(setup, settings, tmp_path):
    client, library, (a, b, c) = setup
    settings.MODEL_DIR = str(tmp_path)
    vector = np.zeros(EMBEDDING_SIZE, dtype='<f4')
    vector[0] = 1
    for photo in (a, b):
        PhotoEmbedding.objects.create(photo=photo, type='C', embedding=vector.tobytes())
    # Older than the index, whose timestamp has whole seconds
    PhotoEmbedding.objects.update(updated_at=timezone.now() - timedelta(minutes=1))
    mutate(client, SET_DELETED, a)
    assert retrain_clip_similarity_index(library.id) == 1

    def found():
        return {photo_id for photo_id, _ in semantic_search_embeddings(library.id, vector)}

    assert found() == {str(b.id)}
    mutate(client, RESTORE, a)
    assert found() == {str(a.id), str(b.id)}


def test_undoing_a_face_rejection(setup):
    client, library, (a, b, c) = setup
    tag = TagFactory(library=library, type='F', name='Ada')
    face = PhotoTagFactory(photo=a, tag=tag, confidence=0.9, significance=0.9, verified=False)
    query = """
        mutation($photoTagId: ID!, $blocked: Boolean) {
            blockFaceTag(photoTagId: $photoTagId, blocked: $blocked) { ok }
        }
    """

    def block(user_client, **variables):
        return user_client.post_graphql(query, {'photoTagId': str(face.id), **variables})

    get_graphql_content(block(client))
    face.refresh_from_db()
    assert face.deleted

    assert b'errors' in block(ApiClient(user=LibraryUserFactory().user), blocked=False).content

    get_graphql_content(block(client, blocked=False))
    face = PhotoTag.objects.get(id=face.id)
    assert (face.deleted, face.verified, face.confidence, face.tag) == (False, False, 0.9, tag)


def test_a_late_undo_keeps_a_name_confirmed_since_the_rejection(setup):
    client, library, (a, b, c) = setup
    tag = TagFactory(library=library, type='F', name='Ada')
    face = PhotoTagFactory(photo=a, tag=tag, confidence=0.9, significance=0.9)

    for query in (
            'mutation($id: ID!) { blockFaceTag(photoTagId: $id) { ok } }',
            'mutation($id: ID!) { editFaceTag(photoTagId: $id, newName: "Grace") { ok } }',
            'mutation($id: ID!) { blockFaceTag(photoTagId: $id, blocked: false) { ok } }'):
        get_graphql_content(client.post_graphql(query, {'id': str(face.id)}))

    face = PhotoTag.objects.get(id=face.id)
    assert (face.deleted, face.verified, face.confidence, face.tag.name) == (False, True, 1, 'Grace')
