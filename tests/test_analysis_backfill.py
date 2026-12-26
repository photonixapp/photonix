"""Turning an analysis type on analyses photos already in the library."""
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from photonix.photos.management.commands import housekeeping
from photonix.photos.management.commands.housekeeping import BACKFILL_TAG_TYPES, Command
from photonix.photos.models import Library
from photonix.photos.utils.classification import CLASSIFIERS
from photonix.photos.utils.demo import DEMO_LIBRARY_NAME

from .factories import (
    LibraryFactory, LibraryUserFactory, PhotoFactory, PhotoTagFactory, TagFactory, TaskFactory,
    UserFactory)
from .test_graphql import ApiClient, get_graphql_content

TYPES = sorted(BACKFILL_TAG_TYPES)


def make_library(*enabled, **kwargs):
    toggles = {f'classification_{c}_enabled': c in enabled for c in CLASSIFIERS}
    return LibraryFactory(**toggles, **kwargs)


def imported_photo(library, status='C', complete_with_children=False, **kwargs):
    photo = PhotoFactory(library=library, **kwargs)
    TaskFactory(type='classify_images', subject_id=photo.id, library=library,
                status=status, complete_with_children=complete_with_children)
    return photo


def backfill_tasks():
    from photonix.photos.models import Task
    return Task.objects.filter(type__startswith='classify.')


def run():
    before = backfill_tasks().count()
    Command().schedule_missing_classifications()
    return backfill_tasks().count() - before


def test_every_tag_classifier_is_covered():
    assert set(BACKFILL_TAG_TYPES) == set(CLASSIFIERS) - {'clip'}


@pytest.mark.parametrize('classifier', TYPES)
def test_schedules_missing_type_once(db, classifier):
    library = make_library(classifier)
    photo = imported_photo(library)

    assert run() == 1
    task = backfill_tasks().get()
    assert (task.type, task.subject_id, task.library, task.status, task.parent) == (
        f'classify.{classifier}', photo.id, library, 'P', None)
    assert task.priority > 0
    assert run() == 0


def test_housekeeping_runs_backfill(db):
    imported_photo(make_library('color'))
    Command().housekeeping()
    assert backfill_tasks().filter(type='classify.color').count() == 1


def test_nothing_when_type_off_or_photo_deleted(db):
    imported_photo(make_library())
    imported_photo(make_library(*TYPES), deleted=True)
    assert run() == 0


@pytest.mark.parametrize('status', ['P', 'S', 'C', 'F', 'M', 'D'])
def test_existing_task_in_any_status_is_not_repeated(db, status):
    library = make_library('color')
    photo = imported_photo(library)
    TaskFactory(type='classify.color', subject_id=photo.id, library=library, status=status)
    assert run() == 0


@pytest.mark.parametrize('classifier', TYPES)
def test_stored_results_are_kept(db, classifier):
    library = make_library(classifier)
    photo = imported_photo(library)
    tag = TagFactory(library=library, type=BACKFILL_TAG_TYPES[classifier], source='C')
    PhotoTagFactory(photo=photo, tag=tag, confidence=1,
                    source='F' if classifier == 'face' else 'C')
    assert run() == 0


def test_human_tag_is_not_a_result(db):
    library = make_library('object')
    photo = imported_photo(library)
    tag = TagFactory(library=library, type='O', source='H')
    PhotoTagFactory(photo=photo, tag=tag, source='H', confidence=1)
    assert run() == 1


@pytest.mark.parametrize('status,with_children,expected', [
    ('P', False, 0),  # Not expanded yet
    ('S', False, 0),  # Being expanded
    ('S', True, 1),  # Expanded, waiting on the other classifiers
])
def test_parent_state(db, status, with_children, expected):
    imported_photo(make_library('color'), status=status, complete_with_children=with_children)
    assert run() == expected


def test_photo_still_being_imported_is_left_to_the_scheduler(db):
    PhotoFactory(library=make_library('color'))
    assert run() == 0


def test_demo_library_is_left_alone_in_demo_mode(db, monkeypatch):
    imported_photo(make_library('color', name=DEMO_LIBRARY_NAME))
    imported_photo(make_library('color'))
    monkeypatch.setattr(housekeeping, 'demo_mode_enabled', lambda: True)
    assert run() == 1


def test_query_count_does_not_grow_with_photos(db):
    library = make_library(*TYPES)

    def queries_when_done():
        run()
        with CaptureQueriesContext(connection) as context:
            assert run() == 0
        return len(context)

    imported_photo(library)
    one = queries_when_done()
    for _ in range(10):
        imported_photo(library)
    assert queries_when_done() == one


CREATE_LIBRARY = """
    mutation CreateLibrary($input: CreateLibraryInput!) {
        createLibrary(input: $input) { ok libraryId }
    }
"""


def create_library(user, **extra):
    response = ApiClient(user=user).post_graphql(CREATE_LIBRARY, {'input': {
        'name': 'New', 'backendType': 'Lo', 'path': '/data/new/', **extra}})
    return Library.objects.get(id=get_graphql_content(response)['data']['createLibrary']['libraryId'])


def toggles(library):
    return {c: getattr(library, f'classification_{c}_enabled') for c in CLASSIFIERS}


def test_library_made_in_settings_has_setup_defaults(db):
    user = LibraryUserFactory().user
    user.is_staff = True
    user.save()
    library = create_library(user)
    assert all(toggles(library).values())
    assert library.paths.get().watch_for_changes is True


def test_onboarding_library_is_unchanged(db):
    user = UserFactory(is_staff=True, has_configured_image_analysis=False, has_created_library=False)
    library = create_library(user, userId=str(user.id))
    assert not any(toggles(library).values())
    assert library.paths.get().watch_for_changes is False
