import json
from datetime import timedelta
from unittest import mock

import pytest
from django.core.management import call_command
from django.utils import timezone

from photonix.classifiers.face.model import EMBEDDING_SIZE
from photonix.photos.models import Library, PhotoTag

from .factories import LibraryFactory, PhotoFactory, PhotoTagFactory, TagFactory


@pytest.fixture
def model_dir(settings, tmp_path):
    settings.MODEL_DIR = str(tmp_path)
    (tmp_path / 'face').mkdir()
    # The index is built from stored embeddings, so no model files are needed
    with mock.patch('photonix.classifiers.face.model.FaceModel.ensure_downloaded'):
        yield tmp_path / 'face'


def add_face(library):
    return PhotoTagFactory(
        photo=PhotoFactory(library=library),
        tag=TagFactory(library=library, type='F'),
        confidence=1.0,
        extra_data=json.dumps({'face_embedding': [0.1] * EMBEDDING_SIZE}))


def indexed_tag_ids(model_dir, library):
    return json.loads((model_dir / f'{library.id}_faces_tag_ids.json').read_text())


def test_library_with_nothing_new_does_not_stop_later_libraries(db, model_dir):
    LibraryFactory()
    LibraryFactory()
    first, second = Library.objects.all()  # Same order as the command
    first_face = add_face(first)
    second_face = add_face(second)
    PhotoTag.objects.update(updated_at=timezone.now() - timedelta(days=1))

    call_command('retrain_face_similarity_index')
    assert indexed_tag_ids(model_dir, first) == [str(first_face.tag_id)]
    assert indexed_tag_ids(model_dir, second) == [str(second_face.tag_id)]
    first_index_mtime = (model_dir / f'{first.id}_faces.ann').stat().st_mtime_ns

    new_face = add_face(second)
    call_command('retrain_face_similarity_index')

    assert sorted(indexed_tag_ids(model_dir, second)) == sorted(
        [str(second_face.tag_id), str(new_face.tag_id)])
    assert (model_dir / f'{first.id}_faces.ann').stat().st_mtime_ns == first_index_mtime


def test_library_without_faces_is_not_indexed(db, model_dir):
    LibraryFactory()
    LibraryFactory()
    first, second = Library.objects.all()
    add_face(second)

    call_command('retrain_face_similarity_index')

    assert not list(model_dir.glob(f'{first.id}_*'))
    assert indexed_tag_ids(model_dir, second)
