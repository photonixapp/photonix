import datetime as dt

import pytest

from photonix.photos.models import Photo

from .factories import (
    LibraryUserFactory, PhotoFactory, PhotoTagFactory, TagFactory)
from .utils import get_graphql_content

TAKEN_AT = dt.datetime(2020, 1, 1, tzinfo=dt.timezone.utc)

ALL_PHOTOS = """
    query Photos($filters: String, $first: Int, $after: String) {
        allPhotos(multiFilter: $filters, first: $first, after: $after) {
            pageInfo { endCursor hasNextPage }
            edges { node { id } }
        }
    }
"""


@pytest.fixture
def library(db, api_client):
    library_user = LibraryUserFactory()
    api_client.set_user(library_user.user)
    return library_user.library


def make_photo(library, *tags, days=0, **kwargs):
    photo = PhotoFactory(
        library=library, taken_at=TAKEN_AT + dt.timedelta(days=days),
        thumbnailed_version=1, **kwargs)
    for tag in tags:
        PhotoTagFactory(photo=photo, tag=tag, confidence=1.0)
    return photo


def make_tags(library, *names):
    return [TagFactory(library=library, name=name, type='O') for name in names]


def search(api_client, library, words='', field='allPhotos'):
    query = ALL_PHOTOS
    if field == 'mapPhotos':
        query = 'query Photos($filters: String) { mapPhotos(multiFilter: $filters) { edges { node { id } } } }'
    data = get_graphql_content(api_client.post_graphql(
        query, {'filters': f'library_id:{library.id} {words}'.strip()}))
    return [edge['node']['id'] for edge in data['data'][field]['edges']]


def ids(*photos):
    return [str(photo.id) for photo in photos]


@pytest.mark.parametrize('words', ['a', 'apple', 'a an', 'apple banana', 'tag:{apple}', 'tag:{apple} an'])
def test_photo_with_several_matching_tags_comes_back_once(api_client, library, words):
    apple, banana = make_tags(library, 'apple', 'banana')
    photo = make_photo(library, apple, banana, latitude=1, longitude=1)
    PhotoTagFactory(photo=photo, tag=apple, confidence=1.0)  # eg. the same person twice
    words = words.format(apple=apple.id)

    assert search(api_client, library, words) == ids(photo)
    assert search(api_client, library, words, field='mapPhotos') == ids(photo)


def test_selected_tag_matches_come_first_then_newest(api_client, library):
    # The first tag by name matching the word is the selected one
    apple, banana = make_tags(library, 'apple', 'banana')
    old_selected = make_photo(library, apple, banana, days=1)
    new_selected = make_photo(library, apple, days=2)
    old_other = make_photo(library, banana, days=3)
    new_other = make_photo(library, banana, days=4)

    assert search(api_client, library, 'a') == ids(new_selected, old_selected, new_other, old_other)


@pytest.mark.parametrize('words', ['', 'a'])
def test_pages_return_every_photo_exactly_once(api_client, library, words):
    apple, banana = make_tags(library, 'apple', 'banana')
    # Created in ascending id order, all taken at the same time
    photos = [
        make_photo(library, *([apple, banana] if i % 2 else [banana]),
                   id=f'00000000-0000-4000-8000-{i:012d}')
        for i in range(7)]

    seen, after = [], None
    while True:
        data = get_graphql_content(api_client.post_graphql(ALL_PHOTOS, {
            'filters': f'library_id:{library.id} {words}'.strip(), 'first': 2, 'after': after}))
        page = data['data']['allPhotos']
        seen += [edge['node']['id'] for edge in page['edges']]
        after = page['pageInfo']['endCursor']
        if not page['pageInfo']['hasNextPage']:
            break

    newest_id_first = photos[::-1]
    if words:  # Photos 1, 3 and 5 have the selected tag
        newest_id_first.sort(key=lambda p: not p.photo_tags.filter(tag=apple).exists())
    assert seen == ids(*newest_id_first)


@pytest.mark.parametrize('argument', ['', 'photoTags_Tag_Name_Icontains: "a", '])
def test_tag_arguments_and_unfiltered_lists_are_distinct_and_stable(api_client, library, argument):
    apple, banana = make_tags(library, 'apple', 'banana')
    photos = [make_photo(library, apple, banana, id=f'00000000-0000-4000-8000-{i:012d}') for i in range(3)]

    data = get_graphql_content(api_client.post_graphql(
        f'query {{ allPhotos({argument}first: 10) {{ edges {{ node {{ id }} }} }} }}'))

    assert [e['node']['id'] for e in data['data']['allPhotos']['edges']] == ids(*photos[::-1])


@pytest.mark.parametrize('words', [None, 'a'])
def test_photos_around_lists_each_photo_once_in_grid_order(api_client, library, words):
    apple, banana = make_tags(library, 'apple', 'banana')
    photos = [make_photo(library, apple, banana, id=f'00000000-0000-4000-8000-{i:012d}') for i in range(5)]
    assert Photo.objects.count() == 5

    data = get_graphql_content(api_client.post_graphql(
        'query Around($id: UUID!, $filters: String) {'
        ' photosAround(photoId: $id, multiFilter: $filters) { photoIds currentIndex } }',
        {'id': str(photos[2].id),
         'filters': words and f'library_id:{library.id} {words}'}))

    assert data['data']['photosAround']['photoIds'] == ids(*photos[::-1])
    assert data['data']['photosAround']['currentIndex'] == 2
