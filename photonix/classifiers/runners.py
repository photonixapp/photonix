import os
import re
from uuid import UUID


def get_or_create_tag(library, name, type, source, parent=None, ordering=None):
    # Only look up by the fields in the unique_together constraint
    # (library, name, type, source) - including parent/ordering in the lookup
    # would attempt to create a duplicate row and fail forever with an
    # IntegrityError whenever a matching tag exists with a different parent
    # or ordering.
    from django.db import IntegrityError
    from photonix.photos.models import Tag

    try:
        tag, _ = Tag.objects.get_or_create(
            library=library, name=name, type=type, source=source,
            defaults={'parent': parent, 'ordering': ordering})
    except IntegrityError:
        # Another thread created the same tag between our get and create
        tag = Tag.objects.get(library=library, name=name, type=type, source=source)
    return tag


def get_photo_by_any_type(photo_id, model=None):
    is_photo_instance = False
    photo = None

    if isinstance(photo_id, UUID):
        is_photo_instance = True
    elif isinstance(photo_id, str):
        if re.match(r'\b[0-9a-f]{8}\b-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-\b[0-9a-f]{12}\b', photo_id):  # Is UUID
            is_photo_instance = True
    elif hasattr(photo_id, 'id'):
        photo = photo_id

    # Is an individual filename so return the prediction
    if not is_photo_instance:
        return None

    # Is a Photo model instance so needs saving
    if not photo:
        # Handle running scripts from command line and Photo IDs
        if not os.environ.get('DJANGO_SETTINGS_MODULE'):
            os.environ.setdefault("DJANGO_SETTINGS_MODULE", "photonix.web.settings")
            import django
            django.setup()

        from photonix.photos.models import Photo
        photo = Photo.objects.get(id=photo_id)

    return is_photo_instance and photo or None


def results_for_model_on_photo(model, photo_id, source_path=None):
    """Run model on a photo. source_path, when given, is the image the caller
    already resolved with analysis_source (so it isn't resolved twice)."""
    photo = get_photo_by_any_type(photo_id, model)
    if photo and getattr(model, 'metadata_from_database', False) and photo.base_file.is_remote:
        # Location and event read GPS and date from the database (taken from
        # the original at ingest), so no image is needed or fetched
        results = model.predict(None, photo_file=photo.base_file)
    elif photo and source_path:
        results = model.predict(source_path, photo_file=photo.base_file)
    elif photo:
        from photonix.storage.library import analysis_source

        with analysis_source(photo.base_file) as path:
            results = model.predict(path, photo_file=photo.base_file)
    else:
        results = model.predict(photo_id)
    return photo, results


def run_classifier_on_photo(classifier_name, model_class, photo_id, tag_type,
                            save_tags, has_results=None, model_kwargs=None):
    """Shared template for classifier run_on_photo() implementations.

    Fetches the model via the ModelManager, runs prediction, then (when given
    a Photo rather than a bare file path) clears the classifier's previous
    tags and calls save_tags(photo, results, model) to store the new ones.

    has_results, if given, decides from the prediction results whether
    existing tags should be replaced - e.g. style returns None for
    unsupported file formats, which must not wipe previously created tags.
    """
    from photonix.classifiers.model_manager import get_model_manager

    model = get_model_manager().get_model(classifier_name, model_class, **(model_kwargs or {}))
    photo, results = results_for_model_on_photo(model, photo_id)

    if photo and (has_results is None or has_results(results)):
        photo.clear_tags(source='C', type=tag_type)
        save_tags(photo, results, model)

    return photo, results
