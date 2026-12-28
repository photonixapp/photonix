import os
import shutil
from datetime import datetime
from hashlib import md5
from io import BytesIO

from PIL import Image
from redis_lock import Lock

from photonix.photos.models import LibraryPath, PhotoFile
from photonix.photos.utils.db import record_photo, record_remote_photo
from photonix.photos.utils.fs import (determine_destination,
                                      find_new_file_name, mkdir_p)
from photonix.photos.utils.metadata import get_datetime
from photonix.photos.utils.redis import redis_connection


SYNOLOGY_THUMBNAILS_DIR_NAME = '/@eaDir'


class FileHashCache(object):
    '''
    Used with determine_same_file() function. Can keep hold of the previously
    opened orig and dest file contents. Can keep hold of all file-based and
    image-based hashes per file.
    '''
    file_hash_cache = {}
    file_data = {'orig': (None, None), 'dest': (None, None)}

    def reset(self):
        self.file_hash_cache = {}

    def get_file_hash(self, fn, hash_type):
        if fn in self.file_hash_cache and hash_type in self.file_hash_cache[fn]:
            return self.file_hash_cache[fn][hash_type]
        return None

    def set_file_hash(self, fn, hash_type, hash_val):
        if fn not in self.file_hash_cache:
            self.file_hash_cache[fn] = {}
        self.file_hash_cache[fn][hash_type] = hash_val

    def get_file(self, fn, file_type):
        if self.file_data[file_type][0] != fn:
            self.file_data[file_type] = (fn, open(fn, 'rb').read())
        return self.file_data[file_type][1]


def determine_same_file(origpath, destpath, fhc=None):
    '''
    First check if hashes of the two files match. If they don't match, they
    could still be the same image if metadata has changed so open the pixel
    data using PIL and compare hashes of that.
    '''
    if not fhc:
        fhc = FileHashCache()

    if len(fhc.file_hash_cache) > 1000:
        fhc.reset()

    orig_hash = fhc.get_file_hash(origpath, 'file')
    if not orig_hash:
        orig_hash = md5(fhc.get_file(origpath, 'orig')).hexdigest()
        fhc.set_file_hash(origpath, 'file', orig_hash)

    dest_hash = fhc.get_file_hash(destpath, 'file')
    if not dest_hash:
        dest_hash = md5(fhc.get_file(destpath, 'dest')).hexdigest()
        fhc.set_file_hash(destpath, 'file', dest_hash)

    if orig_hash == dest_hash:
        return True

    # Try matching on image data (ignoring EXIF)
    if os.path.splitext(origpath)[1][1:].lower() in ['jpg', 'jpeg', 'png', ]:
        orig_hash = fhc.get_file_hash(origpath, 'image')
        if not orig_hash:
            orig_hash = md5(Image.open(BytesIO(fhc.get_file(origpath, 'orig'))).tobytes()).hexdigest()
            fhc.set_file_hash(origpath, 'image', orig_hash)

        dest_hash = fhc.get_file_hash(destpath, 'image')
        if not dest_hash:
            dest_hash = md5(Image.open(BytesIO(fhc.get_file(destpath, 'dest'))).tobytes()).hexdigest()
            fhc.set_file_hash(destpath, 'image', dest_hash)

        if orig_hash == dest_hash:
            return True
    # TODO: Convert raw photos into temp jpgs to do proper comparison
    return False


def blacklisted_type(file):
    ext = file.split('.')[-1].lower()
    if ext in ['mov', 'mp4', 'mkv', 'xmp']:
        return True
    if file == '.DS_Store':
        return True
    return False

def import_photos_from_dir(orig, library, move=False):
    imported = 0
    were_duplicates = 0
    were_bad = 0

    for r, d, f in os.walk(orig):
        if SYNOLOGY_THUMBNAILS_DIR_NAME in r:
            continue
        for fn in sorted(f):
            filepath = os.path.join(r, fn)
            dest = determine_destination(filepath)
            if blacklisted_type(fn):
                # Blacklisted type
                were_bad += 1
            elif not dest:
                # No filters match this file type
                pass
            else:
                t = get_datetime(filepath)
                if t:
                    destpath = '%02d/%02d/%02d' % (t.year, t.month, t.day)
                    destpath = os.path.join(dest, destpath)
                    mkdir_p(destpath)
                    destpath = os.path.join(destpath, fn)

                    if filepath == destpath:
                        # File is already in the right place so be very careful not to do anything like delete it
                        pass
                    elif not os.path.exists(destpath):
                        if move:
                            shutil.move(filepath, destpath)
                        else:
                            shutil.copyfile(filepath, destpath)
                        record_photo(destpath, library)
                        imported += 1
                        print('IMPORTED  {} -> {}'.format(filepath, destpath))
                    else:
                        print('PATH EXISTS  {} -> {}'.format(filepath, destpath))
                        same = determine_same_file(filepath, destpath)
                        if same:
                            print('PHOTO IS THE SAME')
                            if move:
                                os.remove(filepath)
                                were_duplicates += 1
                                print('DELETED FROM SOURCE')
                        else:
                            print('NEED TO IMPORT UNDER DIFFERENT NAME')
                            destpath = find_new_file_name(destpath)
                            if move:
                                shutil.move(filepath, destpath)
                            else:
                                shutil.copyfile(filepath, destpath)
                            record_photo(destpath, library)
                            imported += 1
                            print('IMPORTED  {} -> {}'.format(filepath, destpath))

                else:
                    print('ERROR READING DATE: {}'.format(filepath))
                    were_bad += 1

    if imported or were_duplicates:
        print('\n{} PHOTOS IMPORTED\n{} WERE DUPLICATES\n{} WERE BAD'.format(imported, were_duplicates, were_bad))


def find_new_logical_path(library_id, logical_path):
    '''Like find_new_file_name, but a remote file's name is free when no
    PhotoFile in the library has it, not when no file exists on disk.'''
    counter = 1
    fn, extension = os.path.splitext(logical_path)
    attempt = logical_path
    while PhotoFile.objects.filter(photo__library_id=library_id, path=attempt).exists():
        attempt = '{}_{}{}'.format(fn, counter, extension)
        counter += 1
    return attempt


def remote_import_lock(library_id):
    # auto_renewal keeps the lock for as long as one file takes but lets it
    # expire if the process is killed
    return Lock(redis_connection, f'remote_import_{library_id}', expire=60, auto_renewal=True)


def _import_one_remote_file(filepath, fn, library, sha256, delete_after_import):
    '''
    Record one file in a remote library. Must be called with the library's
    remote import lock held. Returns 'imported', 'bad', 'duplicate'
    or 'duplicate_pending'.
    '''
    # This path is the source of another row that has not been swept yet and
    # that row is for different bytes (the file was replaced since): taking it
    # would put two rows on one source file, and the sweep of either could
    # delete the other's only copy
    if PhotoFile.objects.filter(spool_path__in=[filepath, os.path.realpath(filepath)]).exclude(sha256=sha256).exists():
        print('SKIPPED (PATH IS STILL RECORDED AS THE SOURCE OF A DIFFERENT FILE; the storage processor releases it once that file is stored, then import again)  {}'.format(filepath))
        return 'bad'

    existing = PhotoFile.objects.filter(photo__library=library, sha256=sha256).first()
    if existing:
        from photonix.storage.library import reattach_lost_original
        # Bytes the library has a row for but no longer has: this file is the
        # copy to store, not a duplicate
        try:
            repaired = reattach_lost_original(existing, filepath, delete_source=delete_after_import)
        except Exception as e:
            print('DUPLICATE (COULD NOT CHECK THE STORED COPY: {})  {}'.format(e, filepath))
            return 'duplicate_pending'
        if repaired:
            print('IMPORTED (REPLACES A LOST ORIGINAL)  {} -> {}'.format(filepath, existing.path))
            return 'imported'
        same_file = bool(existing.spool_path) and os.path.exists(existing.spool_path) and os.path.samefile(existing.spool_path, filepath)
        if delete_after_import and existing.storage_state == 'V' and not same_file:
            from photonix.storage.library import source_safe_to_delete, verified_object_present
            # The hash was taken before the lock: the helper hashes again now,
            # and refuses if another row (any library) still needs this file
            try:
                safe = (verified_object_present(existing)
                        and source_safe_to_delete(filepath, sha256, existing.bytes))
            except Exception as e:
                print('Could not verify the stored copy of {}: {}'.format(filepath, e))
                safe = False
            if safe:
                try:
                    os.remove(filepath)
                except FileNotFoundError:
                    pass  # the sweep removed it in the meantime
                print('DUPLICATE (DELETED FROM SOURCE)  {}'.format(filepath))
                return 'duplicate'
            print('DUPLICATE  {}'.format(filepath))
            return 'duplicate_pending'
        print('DUPLICATE  {}'.format(filepath))
        if delete_after_import and not same_file:
            # The stored copy is not verified yet, so this file may still be needed
            return 'duplicate_pending'
        return 'duplicate'

    t = get_datetime(filepath)
    if not t:
        # Same fallback as the metadata reader: the file's own date
        t = datetime.fromtimestamp(os.stat(filepath).st_mtime)
    logical_path = '%02d/%02d/%02d/%s' % (t.year, t.month, t.day, fn)
    logical_path = find_new_logical_path(library.id, logical_path)

    photo = record_remote_photo(filepath, library, logical_path, sha256, delete_source=delete_after_import)
    if photo:
        print('IMPORTED  {} -> {}'.format(filepath, logical_path))
        return 'imported'
    return 'bad'


def import_photos_to_remote_library(orig, library, delete_after_import=False):
    '''
    Import every file under `orig` into a library kept in object storage.

    Nothing is copied: each file is hashed, recorded in state 'S' with its
    own path as the spool, and queued for upload. The source is deleted
    later, by the storage processor, only if delete_after_import is set and
    only once the upload is verified. A file whose bytes are already in the
    library is skipped; its source is deleted (with the flag) only when the
    existing copy is itself verified and is not this very file. If the library
    has a row for the bytes but has lost them (the source went away before the
    upload, or the object is gone), the file becomes that row's new source.
    '''
    from photonix.storage.library import sha256_file

    imported = 0
    were_duplicates = 0
    were_bad = 0
    pending_duplicates = 0

    for r, d, f in os.walk(orig):
        if SYNOLOGY_THUMBNAILS_DIR_NAME in r:
            continue
        d.sort()
        for fn in sorted(f):
            filepath = os.path.abspath(os.path.join(r, fn))
            if blacklisted_type(fn):
                were_bad += 1
                continue

            sha256 = sha256_file(filepath)

            # One import at a time per library from the duplicate check to the
            # new row: otherwise two runs could both find the bytes or the
            # logical path free and each create a row for them. Hashing stays
            # outside the lock because it is the slow part.
            with remote_import_lock(library.id):
                outcome = _import_one_remote_file(filepath, fn, library, sha256, delete_after_import)
            if outcome == 'imported':
                imported += 1
            elif outcome == 'bad':
                were_bad += 1
            elif outcome == 'duplicate':
                were_duplicates += 1
            elif outcome == 'duplicate_pending':
                were_duplicates += 1
                pending_duplicates += 1

    print('\n{} PHOTOS IMPORTED\n{} WERE DUPLICATES\n{} WERE BAD'.format(imported, were_duplicates, were_bad))
    if pending_duplicates:
        print('{} DUPLICATES KEPT: their stored copy is not verified yet, import again later with --delete-after-import'.format(pending_duplicates))
    return imported, were_duplicates, were_bad


def import_photos_in_place(library_path, quiet=True):
    orig = library_path.path
    imported = 0
    already_imported = 0
    were_bad = 0

    for r, d, f in os.walk(orig):
        if SYNOLOGY_THUMBNAILS_DIR_NAME in r:
            continue
        for fn in sorted(f):
            filepath = os.path.join(r, fn)
            if blacklisted_type(fn):
                # Blacklisted type
                were_bad += 1
            else:
                result = record_photo(filepath, library_path.library)
                if result == 'SKIPPED':
                    already_imported += 1
                elif result:
                    imported += 1
                    if not quiet:
                        print('IMPORTED  {}'.format(filepath))

    if imported or already_imported:
        print('\n{} PHOTOS IMPORTED\n{} ALREADY IMPORTED\n{} WERE BAD'.format(imported, already_imported, were_bad))


def rescan_photo_libraries(paths=[]):
    library_paths = LibraryPath.objects.filter(type='St', backend_type='Lo')
    if paths:
        library_paths = library_paths.filter(path__in=paths)

    for library_path in library_paths:
        print(f'Searching path for changes {library_path.path}')
        library_path.rescan()
