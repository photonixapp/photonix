from PIL import ImageOps


class DerivativePath(str):
    """The path of a derivative JPEG (the 3840 working copy of a file kept in
    object storage) used as an analysis source.

    Derivatives carry no EXIF (they are served without authentication), and
    their pixels are in the camera's orientation, exactly like the stored
    thumbnails. Rotation then comes from PhotoFile.exif_rotation instead.
    """


def _rotate_clockwise(image, degrees):
    degrees = degrees % 360
    if degrees == 90:
        # PIL rotate() goes counter-clockwise, so -90 for clockwise 90
        return image.rotate(-90, expand=True)
    if degrees == 180:
        return image.rotate(180, expand=True)
    if degrees == 270:
        return image.rotate(-270, expand=True)
    return image


def apply_photo_rotation(image, photo_file, source=None):
    """Apply combined EXIF + user rotation to an image.

    Classifiers should use this instead of just ImageOps.exif_transpose()
    so that bounding boxes are stored relative to the final displayed
    orientation (after both EXIF and user rotation are applied).

    Args:
        image: PIL Image object
        photo_file: PhotoFile instance with exif_rotation and user_rotation fields
        source: the path the image was opened from. A DerivativePath has no
            EXIF, so the stored exif_rotation is applied instead of reading
            the (absent) orientation tag.

    Returns:
        Rotated PIL Image
    """
    user_rotation = getattr(photo_file, 'user_rotation', 0) or 0
    if isinstance(source, DerivativePath):
        exif_rotation = getattr(photo_file, 'exif_rotation', 0) or 0
        return _rotate_clockwise(image, exif_rotation + user_rotation)

    # First apply EXIF rotation (handles camera orientation metadata)
    image = ImageOps.exif_transpose(image)

    # Then apply user rotation if any
    return _rotate_clockwise(image, user_rotation)
