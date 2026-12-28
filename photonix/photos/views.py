import hashlib
import math
import os
import re
from pathlib import Path
from urllib.parse import quote

from django.conf import settings
from django.http import HttpResponse, HttpResponseNotFound, HttpResponseRedirect, FileResponse
from django.utils.http import content_disposition_header
from django.shortcuts import get_object_or_404
from PIL import Image, ImageFile

from photonix.photos.utils.thumbnails import get_thumbnail
from photonix.photos.models import Library, Photo, PhotoFile
from photonix.storage.library import OriginalNotLocal, StorageError


# Where nginx's internal locations point (system/nginx_*.conf). X-Accel-Redirect
# is only used when the directory the app writes to is that very directory
NGINX_CACHE_ALIAS = '/data/cache'
NGINX_ORIGINALS_ALIAS = '/data/scratch/originals'


def _accel_path(real_path, alias_dir, url_prefix):
    """The X-Accel-Redirect URL for a file, or None if nginx's alias for
    `url_prefix` is not the directory the file is really in."""
    real_path = os.path.realpath(real_path)
    alias_real = os.path.realpath(alias_dir)
    if os.path.commonpath([real_path, alias_real]) != alias_real:
        return None
    relative = os.path.relpath(real_path, alias_real)
    # What nginx will open must be this file, whatever symlinks are involved
    if os.path.realpath(os.path.join(alias_dir, relative)) != real_path:
        return None
    return url_prefix + quote(relative)


def _queue_regeneration_for(photo_file_id, photo_id):
    from photonix.storage.library import queue_regeneration

    photo_file = None
    if photo_file_id:
        photo_file = PhotoFile.objects.select_related('photo__library').filter(id=photo_file_id).first()
    elif photo_id:
        photo = Photo.objects.filter(id=photo_id).first()
        photo_file = photo.base_file if photo else None
    if photo_file is not None and photo_file.is_remote:
        queue_regeneration(photo_file)


def thumbnailer(request, type, id, width, height, crop, quality):
    width = int(width)
    height = int(height)
    quality = int(quality)

    thumbnail_size_index = None
    force_accurate = False
    for i, thumbnail_size in enumerate(settings.THUMBNAIL_SIZES):
        if width == thumbnail_size[0] and height == thumbnail_size[1] and crop == thumbnail_size[2] and quality == thumbnail_size[3]:
            thumbnail_size_index = i
            force_accurate = thumbnail_size[5]
            break

    if thumbnail_size_index is None:
        return HttpResponseNotFound('No photo thumbnail with these parameters')

    photo_id = None
    photo_file_id = None
    if type == 'photo':
        photo_id = id
    elif type == 'photofile':
        photo_file_id = id

    try:
        # Never fetch an original inside a web request: if the bucket has no
        # derivative and no source is on this machine, remake it in a task
        path = get_thumbnail(photo_file=photo_file_id, photo=photo_id, width=width, height=height, crop=crop, quality=quality, return_type='url', force_accurate=force_accurate, allow_original_fetch=False)
    except OriginalNotLocal:
        _queue_regeneration_for(photo_file_id, photo_id)
        return HttpResponseNotFound('Thumbnail not available yet')
    except StorageError:
        return HttpResponseNotFound('Thumbnail not available')
    response = HttpResponseRedirect(path)
    # Cache the redirect for 7 days - thumbnail URLs are immutable (based on photo ID)
    response['Cache-Control'] = 'public, max-age=604800, immutable'
    return response


def photo_download(request, photo_id):
    # Originals are served via this unguessable (uuid4) per-photo URL rather than
    # their real, enumerable filename. Nginx serves the file directly through an
    # internal X-Accel-Redirect so large originals don't stream through the app.
    photo = get_object_or_404(Photo, id=photo_id)
    base_file = photo.base_file
    if base_file and base_file.is_remote:
        return remote_download(base_file)
    if not base_file or not str(base_file.path).startswith('/data'):
        return HttpResponseNotFound('Photo not available for download')
    real_path = str(base_file.path)
    filename = os.path.basename(real_path)

    if os.environ.get('ENV') == 'test':
        # No Nginx in the test harness, so stream the file directly.
        return FileResponse(open(real_path, 'rb'), as_attachment=True, filename=filename)

    # The internal /photos Nginx location maps the /data-relative path to disk.
    internal_url = quote(real_path.split('/data', 1)[1])
    response = HttpResponse(content_type='')
    response['X-Accel-Redirect'] = internal_url
    response['Content-Disposition'] = 'attachment; filename="{}"'.format(filename)
    return response


PREPARING_PAGE = (
    '<!doctype html><html><head><meta charset="utf-8">'
    '<meta http-equiv="refresh" content="3">'
    '<meta name="viewport" content="width=device-width, initial-scale=1">'
    '<title>Preparing your download</title>'
    '<style>body{font-family:system-ui,sans-serif;display:flex;align-items:center;'
    'justify-content:center;min-height:100vh;margin:0;color:#333}</style></head>'
    '<body><p>Preparing your download&hellip;</p></body></html>'
)
UNAVAILABLE_MESSAGE = 'The original is not available right now. Please try again in a few minutes.'


def remote_download(photo_file):
    """Serve the original of a file kept in object storage.

    An original can be gigabytes and the provider can be slow, so it is never
    fetched inside the request. If it is on this machine already (spooled
    during import, or fetched earlier) it is sent; otherwise a fetch_original
    task is queued for the storage processor and the answer is a small page
    that reloads itself until the file is ready.
    """
    from photonix.storage.library import request_original

    if photo_file.storage_state != 'V' and not (photo_file.spool_path and os.path.isfile(photo_file.spool_path)):
        return HttpResponseNotFound('Photo not available for download')
    try:
        local_path, state = request_original(photo_file)
    except Exception:
        return _download_unavailable()
    if state == 'failed':
        return _download_unavailable()
    if local_path is None:
        response = HttpResponse(PREPARING_PAGE, status=202, content_type='text/html; charset=utf-8')
        response['Retry-After'] = '3'
        response['Cache-Control'] = 'no-store'
        return response

    filename = os.path.basename(str(photo_file.path))
    accel = None
    if os.environ.get('ENV') != 'test':
        accel = _accel_path(local_path, NGINX_ORIGINALS_ALIAS, '/_scratch/originals/')
    if accel is None:
        # No nginx in the test harness; a spool file, or a scratch directory
        # nginx doesn't alias, is not under an internal location either, so
        # stream the file from the app
        response = FileResponse(open(local_path, 'rb'), as_attachment=True, filename=filename)
        response['Cache-Control'] = 'no-store'
        return response
    response = HttpResponse(content_type='')
    response['X-Accel-Redirect'] = accel
    response['Content-Disposition'] = content_disposition_header(True, filename)
    return response


def _download_unavailable():
    response = HttpResponse(UNAVAILABLE_MESSAGE, status=503, content_type='text/plain; charset=utf-8')
    response['Retry-After'] = '60'
    response['Cache-Control'] = 'no-store'
    return response


def remote_derivative_path(size_name, photo_file_id):
    """Fetch a remote file's derivative into the cache; its path or None.

    None for a derivative the bucket doesn't have too (a task is queued to
    remake it) and for any trouble reaching the bucket (nothing is queued, and
    the object isn't retried for a minute).
    """
    from photonix.storage.library import derivative_size, ensure_derivative_local, queue_regeneration

    try:
        dimensions, crop, quality = size_name.split('_')
        width, height = (int(n) for n in dimensions.split('x'))
        size = derivative_size(width, height, crop, int(quality.lstrip('q')))
    except ValueError:
        return None
    if size is None:
        return None
    photo_file = PhotoFile.objects.select_related('photo__library').filter(id=photo_file_id).first()
    if photo_file is None or not photo_file.is_remote:
        return None
    try:
        path = ensure_derivative_local(photo_file, size)
    except Exception:
        return None
    if path is None and photo_file.storage_state == 'V':
        try:
            queue_regeneration(photo_file)
        except Exception:
            pass
    return path


def derivative_fetch(request, size_name, photo_file_id):
    # nginx falls back here when a derivative isn't in the cache. Fetch and
    # decrypt it, then have nginx send the cached file from an internal alias.
    path = remote_derivative_path(size_name, photo_file_id)
    if not path:
        return HttpResponseNotFound('No such thumbnail')
    accel = _accel_path(path, NGINX_CACHE_ALIAS, '/_cache/')
    if accel is None:
        # nginx's alias isn't where this cache lives: send the file ourselves
        response = FileResponse(open(path, 'rb'), content_type='image/jpeg')
    else:
        response = HttpResponse(content_type='')
        response['X-Accel-Redirect'] = accel
    response['Cache-Control'] = 'public, max-age=604800, immutable'
    return response


def dummy_thumbnail_response(request, path):
    # Only used during testing to return thumbnail images. Everywhere else, Nginx handles these requests.
    match = re.match(r'photofile/([0-9]+x[0-9]+_(?:cover|contain)_q[0-9]+)/([0-9a-f-]{36})\.jpg$', path)
    if match:
        # Stand-in for nginx's fall back to the fetch view on a cache miss
        remote_derivative_path(*match.groups())
    path = str(Path(settings.THUMBNAIL_ROOT) / path)
    if not os.path.isfile(path):
        return HttpResponseNotFound('No such thumbnail')
    with open(path, 'rb') as f:
        return HttpResponse(f.read(), content_type='image/jpeg')


# Tile cache directory (used by tests)
TILE_CACHE_ROOT = Path(settings.THUMBNAIL_ROOT) / 'tiles'


def photo_tile(request, photo_id, z, x, y):
    """
    Generate a tile for deep zoom viewing on-the-fly.

    Uses a SQUARE tiling scheme to match Leaflet CRS.Simple:
    - The image is mapped to a square coordinate space based on largest dimension
    - Non-square images are centered with grey padding on shorter dimension
    - At zoom N: the square is divided into 2^N x 2^N tiles

    Example for 640x448 landscape image:
    - Square size = 640 (max dimension)
    - Image is centered: padding_y = (640-448)/2 = 96px on top and bottom
    - At zoom 0: one tile covers the entire 640x640 square
    - Tile (0,0) at zoom 0 shows: full image centered with grey padding

    Coordinates:
    - X increases left-to-right (0 = leftmost column)
    - Y increases top-to-bottom (0 = topmost row) - matches PIL/web convention

    The frontend uses Leaflet CRS.Simple which has Y increasing upward,
    but this is handled by the frontend (no TMS flip here).

    ROTATION: Tiles are generated with rotation already applied (EXIF + user rotation).
    This ensures panning coordinates match visual coordinates in Leaflet.
    """
    z, x, y = int(z), int(x), int(y)
    tile_size = 256

    # JPEG quality from query param (default 75)
    quality_param = request.GET.get('q', '75')
    try:
        jpeg_quality = max(1, min(100, int(quality_param)))
    except ValueError:
        jpeg_quality = 75

    # Return blue tile for negative coordinates or zoom (for debugging)
    if z < 0 or x < 0 or y < 0:
        tile = Image.new('RGB', (tile_size, tile_size), (0, 100, 200))  # Blue for invalid coords
        response = HttpResponse(content_type='image/jpeg')
        tile.save(response, 'JPEG', quality=jpeg_quality)
        response['Cache-Control'] = 'no-cache'
        return response

    num_tiles = 2 ** z

    photo = get_object_or_404(Photo, id=photo_id)
    photo_file = photo.base_file

    if not photo_file:
        return HttpResponseNotFound('Photo has no base file')

    # Open the source image
    ImageFile.LOAD_TRUNCATED_IMAGES = True
    if photo_file.is_remote:
        # No local base image: the original if it has been loaded, else the
        # 3840 working copy. Both are in the camera's orientation, so the
        # rotation below (EXIF + user, from the database) applies to either.
        from photonix.storage.library import StorageUnavailable, tile_source
        try:
            source_path, _ = tile_source(photo_file)
        except StorageUnavailable:
            return HttpResponse('Storage unavailable', status=503, content_type='text/plain')
        except StorageError:
            return HttpResponseNotFound('Source image not found')
    else:
        source_path = photo_file.base_image_path
    try:
        im = Image.open(source_path)
    except FileNotFoundError:
        return HttpResponseNotFound('Source image not found')

    if im.mode != 'RGB':
        im = im.convert('RGB')

    # Apply rotation BEFORE tiling
    # Use rotation from query parameter if provided (for real-time preview)
    # Otherwise fall back to stored EXIF + user rotation
    rotation_param = request.GET.get('rotation')
    if rotation_param is not None:
        total_rotation = int(rotation_param) % 360
    else:
        exif_rotation = getattr(photo_file, 'exif_rotation', 0) or 0
        user_rotation = getattr(photo_file, 'user_rotation', 0) or 0
        total_rotation = (exif_rotation + user_rotation) % 360

    if total_rotation == 90:
        im = im.transpose(Image.ROTATE_270)  # PIL rotates counter-clockwise, we want clockwise
    elif total_rotation == 180:
        im = im.transpose(Image.ROTATE_180)
    elif total_rotation == 270:
        im = im.transpose(Image.ROTATE_90)  # PIL rotates counter-clockwise, we want clockwise

    img_width, img_height = im.size

    # SQUARE COORDINATE SYSTEM:
    # Map image to a square based on largest dimension
    # Image is centered within the square
    max_dim = max(img_width, img_height)

    # Calculate padding (where the image sits within the square)
    padding_x = (max_dim - img_width) // 2
    padding_y = (max_dim - img_height) // 2

    # Check for out-of-bounds tile coordinates (num_tiles already calculated above)
    if x >= num_tiles or y >= num_tiles:
        tile = Image.new('RGB', (tile_size, tile_size), (0, 150, 100))  # Green for out-of-bounds
        response = HttpResponse(content_type='image/jpeg')
        tile.save(response, 'JPEG', quality=jpeg_quality)
        response['Cache-Control'] = 'no-cache'
        return response

    # Calculate pixel bounds for this tile IN THE SQUARE COORDINATE SPACE
    # Each tile covers (max_dim / num_tiles) pixels of the square
    square_tile_size = max_dim / num_tiles

    # Tile bounds in the square coordinate space (0,0 to max_dim,max_dim)
    square_left = x * square_tile_size
    square_right = (x + 1) * square_tile_size
    square_top = y * square_tile_size
    square_bottom = (y + 1) * square_tile_size

    # Convert to image pixel coordinates (accounting for padding)
    # Image starts at (padding_x, padding_y) in the square
    img_left = square_left - padding_x
    img_right = square_right - padding_x
    img_top = square_top - padding_y
    img_bottom = square_bottom - padding_y

    # Create tile canvas (dark background for padding areas)
    tile = Image.new('RGB', (tile_size, tile_size), (29, 29, 29))

    # Calculate the intersection with actual image bounds
    crop_left = max(0, img_left)
    crop_top = max(0, img_top)
    crop_right = min(img_width, img_right)
    crop_bottom = min(img_height, img_bottom)

    # Check if tile intersects with the actual image
    if crop_left < crop_right and crop_top < crop_bottom:
        # Crop the portion of the image that falls within this tile
        crop = im.crop((int(crop_left), int(crop_top), int(crop_right), int(crop_bottom)))

        # Calculate where to paste in the tile (0-255 coordinates)
        # Scale factor: tile_size pixels per square_tile_size image pixels
        scale_factor = tile_size / square_tile_size

        # Position in tile where the cropped region should go
        # Use int() for position - truncating down is correct here
        paste_x = int((crop_left - img_left) * scale_factor)
        paste_y = int((crop_top - img_top) * scale_factor)

        # Size of the cropped region in tile pixels
        # Use round() instead of int() to avoid truncation of 255.999... to 255
        # This fixes the 1-pixel gap that shows magenta background
        paste_width = round((crop_right - crop_left) * scale_factor)
        paste_height = round((crop_bottom - crop_top) * scale_factor)

        # Ensure minimum size of 1 pixel and maximum of remaining tile space
        paste_width = max(1, min(paste_width, tile_size - paste_x))
        paste_height = max(1, min(paste_height, tile_size - paste_y))

        # Resize the crop to fit the tile
        resized = crop.resize((paste_width, paste_height), Image.BICUBIC)

        # Paste into the tile
        tile.paste(resized, (paste_x, paste_y))

    # Return the tile
    response = HttpResponse(content_type='image/jpeg')
    tile.save(response, 'JPEG', quality=jpeg_quality)
    response['Cache-Control'] = 'no-cache'  # Disable caching for debugging
    return response
