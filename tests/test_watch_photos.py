"""The photo watcher, driven by real inotify events on a temporary folder.

Test code that writes files without awaiting anything in between is guaranteed
to have finished before the watcher sees the first event, which is the "copied
in one go" case.
"""
import asyncio
import os
import shutil
import subprocess
import threading
import time
from datetime import timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from asyncinotify import Inotify, Mask
from django.db import OperationalError
from django.utils import timezone
from redis.exceptions import RedisError
from redis_lock import Lock

from photonix.photos.management.commands import watch_photos
from photonix.photos.management.commands.watch_photos import Watcher
from photonix.photos.models import LibraryPath, Photo, PhotoFile, PhotoTag, Tag, Task
from photonix.photos.utils import db
from photonix.photos.utils.classification import process_classify_images_tasks
from photonix.photos.utils.organise import import_photos_in_place, rescan_photo_libraries
from photonix.photos.utils.redis import redis_connection
from photonix.photos.utils.raw import ensure_raw_processing_tasks
from photonix.photos.utils.thumbnails import get_thumbnail, process_generate_thumbnails_tasks

from .factories import LibraryFactory, LibraryUserFactory, UserFactory


SNOW = Path(__file__).parent / 'photos' / 'snow.jpg'
TREE = Path(__file__).parent / 'photos' / 'tree.jpg'

pytestmark = pytest.mark.django_db


def add_photos(folder, *names):
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        shutil.copyfile(SNOW, folder / name)
    return [str(folder / name) for name in names]


def make_library(path, watch=True, **owner):
    library = LibraryFactory()
    LibraryUserFactory(library=library, user=UserFactory(**owner))
    return LibraryPath.objects.create(
        library=library, type='St', backend_type='Lo',
        path=str(path), watch_for_changes=watch)


make_library_async = sync_to_async(make_library)


def recorded():
    return set(PhotoFile.objects.values_list('path', flat=True))


async def wait_for(condition, timeout=20):
    deadline = asyncio.get_running_loop().time() + timeout
    while not await sync_to_async(condition)():
        assert asyncio.get_running_loop().time() < deadline, f'Timed out, recorded: {await sync_to_async(recorded)()}'
        await asyncio.sleep(0.02)


async def wait_for_paths(paths):
    await wait_for(lambda: set(paths) <= recorded())


def run_watcher(scenario):
    """Runs scenario(watcher) alongside a watcher of the libraries in the database."""
    async def main():
        with Inotify() as inotify:
            watcher = Watcher(inotify, poll_interval=0.05)
            task = asyncio.create_task(watcher.run())
            try:
                expected = await sync_to_async(
                    lambda: LibraryPath.objects.filter(watch_for_changes=True).count())()
                await wait_for(lambda: watcher.known_paths is not None
                               and len(watcher.watching_libraries) >= expected)
                await scenario(watcher)
                assert not task.done(), 'The watcher stopped'
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async_to_sync(main)()


@pytest.fixture
def root(tmp_path):
    root = tmp_path / 'photos'
    root.mkdir()
    return root


def test_folder_created_with_files_in_one_go(root):
    make_library(root)

    async def scenario(watcher):
        paths = add_photos(root / 'Trips', 'a.jpg', 'b.jpg', 'c.jpg')
        await wait_for_paths(paths)

    run_watcher(scenario)
    assert PhotoFile.objects.count() == 3


def test_nested_folders_created_in_one_go(root):
    make_library(root)

    async def scenario(watcher):
        paths = add_photos(root / 'a' / 'b' / 'c', 'deep.jpg')
        paths += add_photos(root / 'a', 'top.jpg')
        paths += add_photos(root / 'a' / 'd', 'side.jpg')
        await wait_for_paths(paths)
        # The nested folders are being watched too
        await wait_for_paths(add_photos(root / 'a' / 'b' / 'c', 'later.jpg'))

    run_watcher(scenario)


def test_folder_moved_into_the_library(root, tmp_path):
    make_library(root)

    async def scenario(watcher):
        add_photos(tmp_path / 'outside' / 'sub', 'a.jpg')
        add_photos(tmp_path / 'outside', 'b.jpg')
        (tmp_path / 'outside').rename(root / 'inside')
        await wait_for_paths([str(root / 'inside' / 'sub' / 'a.jpg'), str(root / 'inside' / 'b.jpg')])
        await wait_for_paths(add_photos(root / 'inside', 'later.jpg'))

    run_watcher(scenario)


def test_folder_renamed_within_the_library(root):
    make_library(root)

    async def scenario(watcher):
        await wait_for_paths(add_photos(root / 'old', 'a.jpg'))
        (root / 'old').rename(root / 'new')
        await wait_for(lambda: recorded() == {str(root / 'new' / 'a.jpg')})
        later = add_photos(root / 'new', 'later.jpg')
        await wait_for_paths(later)

    run_watcher(scenario)


def test_folder_that_arrives_straight_after_a_file_is_moved_out(root, tmp_path):
    make_library(root)

    async def scenario(watcher):
        await wait_for_paths(add_photos(root, 'leaving.jpg'))
        (root / 'leaving.jpg').rename(tmp_path / 'left.jpg')
        paths = add_photos(root / 'arriving', 'a.jpg')
        await wait_for(lambda: recorded() == set(paths))

    run_watcher(scenario)


def test_temporary_file_renamed_before_it_is_read(root):
    make_library(root)

    async def scenario(watcher):
        # As rsync does. The first events are for a name that no longer exists
        temporary, = add_photos(root, '.a.jpg.Xy12')
        os.rename(temporary, root / 'a.jpg')
        await wait_for_paths([str(root / 'a.jpg')])

    run_watcher(scenario)


def test_files_go_to_the_right_library_when_names_share_a_prefix(tmp_path):
    first = tmp_path / 'photos'
    second = tmp_path / 'photos2'
    first.mkdir()
    second.mkdir()
    # Longer name first so that a plain startswith() match picks the wrong one
    second_library = make_library(second).library
    make_library(first)

    async def scenario(watcher):
        await wait_for_paths(add_photos(second / 'new', 'a.jpg'))

    run_watcher(scenario)
    assert Photo.objects.get().library == second_library


def test_bad_file_does_not_end_the_import(root, monkeypatch):
    make_library(root)
    record_photo = watch_photos.record_photo

    def record_or_raise(path, *args):
        if path.endswith('b.jpg'):
            raise ValueError('Unreadable metadata')
        return record_photo(path, *args)

    monkeypatch.setattr(watch_photos, 'record_photo', record_or_raise)

    async def scenario(watcher):
        add_photos(root / 'mixed', 'a.jpg', 'b.jpg', 'c.jpg')
        await wait_for_paths([str(root / 'mixed' / 'c.jpg')])

    run_watcher(scenario)
    assert recorded() == {str(root / 'mixed' / 'a.jpg'), str(root / 'mixed' / 'c.jpg')}


def test_only_files_that_a_rescan_would_count(root):
    make_library(root)

    async def scenario(watcher):
        add_photos(root / 'new' / '@eaDir', 'thumbnail.jpg')
        add_photos(root / 'new', 'video.mov')
        await wait_for_paths(add_photos(root / 'new', 'z.jpg'))
        await wait_for(lambda: not watcher.unfinished_imports)

    run_watcher(scenario)
    assert recorded() == {str(root / 'new' / 'z.jpg')}


def test_events_are_handled_during_a_big_import(root):
    make_library(root)

    async def scenario(watcher):
        paths = add_photos(root / 'big', *[f'{n:02}.jpg' for n in range(20)])
        await wait_for(lambda: PhotoFile.objects.exists())
        loose = add_photos(root, 'loose.jpg')
        await wait_for_paths(loose)
        assert await sync_to_async(PhotoFile.objects.count)() < 1 + len(paths)
        await wait_for_paths(paths)

    run_watcher(scenario)


def test_import_stops_when_the_library_is_deleted(root):
    library = make_library(root).library

    async def scenario(watcher):
        add_photos(root / 'big', *[f'{n:02}.jpg' for n in range(20)])
        await wait_for(lambda: PhotoFile.objects.exists())
        await sync_to_async(library.delete)()
        await wait_for(lambda: not watcher.unfinished_imports)

    run_watcher(scenario)
    assert not PhotoFile.objects.exists()


@pytest.mark.parametrize('has_camera_date', [True, False])
def test_file_still_being_written_is_completed_later(root, tmp_path, has_camera_date):
    make_library(root)
    source = tmp_path / 'source.jpg'
    shutil.copyfile(SNOW, source)
    if not has_camera_date:
        # The date then comes from the file system and changes as it's written
        subprocess.run(['exiftool', '-all=', '-overwrite_original', str(source)], check=True)
    data = source.read_bytes()
    path = root / 'new' / 'slow.jpg'

    async def scenario(watcher):
        path.parent.mkdir()
        with open(path, 'wb') as f:
            f.write(data[:len(data) // 2])
            f.flush()
            os.utime(path, (1000000000, 1000000000))
            await wait_for_paths([str(path)])
            f.write(data[len(data) // 2:])
        await wait_for(lambda: PhotoFile.objects.get().bytes == len(data))

    run_watcher(scenario)
    assert Photo.objects.count() == 1
    assert PhotoFile.objects.get().photo == Photo.objects.get()


def undated_photo(path, mtime=1000000000, source=SNOW):
    """A photo without a camera date, whose date then comes from the file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, path)
    subprocess.run(['exiftool', '-all=', '-overwrite_original', str(path)], check=True)
    os.utime(path, (mtime, mtime))
    return str(path)


def rate_and_tag_named(photo, name):
    photo.star_rating = 3
    photo.save()
    tag = Tag.objects.create(library=photo.library, name=name, type='A', source='H')
    PhotoTag.objects.create(photo=photo, tag=tag, source='H', confidence=1)


def rate_and_tag(photo):
    photo.star_rating = 5
    photo.save()
    tag = Tag.objects.create(library=photo.library, name='Holiday', type='A', source='H')
    PhotoTag.objects.create(photo=photo, tag=tag, source='H', confidence=1)


def test_editing_an_undated_photo_keeps_what_the_user_added(tmp_path):
    path = undated_photo(tmp_path / 'a.jpg')
    library = LibraryFactory()
    photo = db.record_photo(path, library)
    taken_at = photo.taken_at
    rate_and_tag(photo)

    os.utime(path, (1100000000, 1100000000))
    db.record_photo(path, library)

    edited = Photo.objects.get()
    assert edited.id == photo.id
    assert edited.taken_at > taken_at
    assert edited.star_rating == 5
    assert PhotoTag.objects.filter(photo=edited, tag__name='Holiday').exists()


def test_a_new_date_matching_another_photo_joins_it(tmp_path):
    library = LibraryFactory()
    first = db.record_photo(undated_photo(tmp_path / 'one' / 'a.jpg'), library)
    other = undated_photo(tmp_path / 'two' / 'a.jpg', mtime=1100000000, source=TREE)
    db.record_photo(other, library)

    os.utime(other, (1000000000, 1000000000))
    db.record_photo(other, library)

    assert PhotoFile.objects.get(path=other).photo_id == first.id


def test_another_librarys_photo_is_left_alone(tmp_path):
    path = undated_photo(tmp_path / 'a.jpg')
    mine, theirs = LibraryFactory(), LibraryFactory()
    photo = db.record_photo(path, theirs)
    rate_and_tag(photo)

    os.utime(path, (1100000000, 1100000000))
    db.record_photo(path, mine)

    unchanged = Photo.objects.get(library=theirs)
    assert (unchanged.id, unchanged.taken_at, unchanged.star_rating) == (photo.id, photo.taken_at, 5)


def test_changed_content_gets_new_thumbnails_and_analysis(tmp_path):
    path = tmp_path / 'a.jpg'
    shutil.copyfile(SNOW, path)
    os.utime(path, (1000000000, 1000000000))
    library = LibraryFactory()

    def process():
        ensure_raw_processing_tasks()
        process_generate_thumbnails_tasks()

    db.record_photo(str(path), library)
    process()
    photo_file = PhotoFile.objects.get()
    thumbnail = Path(get_thumbnail(photo_file=photo_file, width=256, height=256, crop='cover', quality=50))
    before = thumbnail.read_bytes()
    Task.objects.filter(type='classify_images').update(status='C')

    shutil.copyfile(TREE, path)
    subprocess.run(['exiftool', '-overwrite_original', '-tagsfromfile', str(SNOW), str(path)], check=True)
    db.record_photo(str(path), library)
    process()

    after = get_thumbnail(photo_file=photo_file, width=256, height=256, crop='cover', quality=50)
    assert Path(after).read_bytes() != before
    assert list(Task.objects.filter(type='classify_images').values_list('status', flat=True)) == ['P']


def test_finished_classifiers_run_again_on_changed_content(tmp_path):
    path = undated_photo(tmp_path / 'a.jpg')
    library = LibraryFactory()
    photo = db.record_photo(path, library)
    parent = Task.objects.create(type='classify_images', subject_id=photo.id, library=library, status='S')
    for status in ['C', 'S']:
        Task.objects.create(type='classify.color', subject_id=photo.id, parent=parent, library=library, status=status)

    os.utime(path, (1100000000, 1100000000))
    db.record_photo(path, library)

    assert sorted(parent.children.values_list('status', flat=True)) == ['P', 'S']


def test_checks_again_once_it_has_the_lock(tmp_path, monkeypatch):
    path = undated_photo(tmp_path / 'a.jpg')
    library = LibraryFactory()

    class BeatenToIt:
        """Another process records the file while we wait for the lock."""
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            db._record_photo_locked(path, library.id)

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(db, 'Lock', BeatenToIt)

    assert db.record_photo(path, library) == 'SKIPPED'
    assert PhotoFile.objects.count() == 1


def test_recording_holds_the_librarys_lock(tmp_path, monkeypatch):
    path = undated_photo(tmp_path / 'a.jpg')
    library = LibraryFactory()
    held = []
    get_mimetype = db.get_mimetype

    def check(path):
        held.append(db.library_lock(library.id).locked())
        return get_mimetype(path)

    monkeypatch.setattr(db, 'get_mimetype', check)
    db.record_photo(path, library)
    assert held == [True]

    # A file that's already known is skipped without waiting for it
    monkeypatch.setattr(db, 'library_lock', None)
    assert db.record_photo(path, library) == 'SKIPPED'


def test_saving_over_a_photo_through_a_temporary_file(root):
    library = make_library(root).library

    async def scenario(watcher):
        await wait_for_paths(add_photos(root, 'a.jpg'))
        await sync_to_async(lambda: rate_and_tag(Photo.objects.get()))()
        shutil.copyfile(TREE, root / 'a.tmp')
        await wait_for_paths([str(root / 'a.tmp')])
        os.rename(root / 'a.tmp', root / 'a.jpg')
        await wait_for(lambda: [f.bytes for f in PhotoFile.objects.all()] == [TREE.stat().st_size])

    run_watcher(scenario)
    assert recorded() == {str(root / 'a.jpg')}
    assert Photo.objects.get(files__isnull=False).star_rating == 5
    os.utime(root / 'a.jpg')
    rescan_photo_libraries()


def test_deleting_a_folder_spares_ones_that_start_with_its_name(tmp_path):
    library = LibraryFactory()
    gone, kept = add_photos(tmp_path / '2019', 'a.jpg') + add_photos(tmp_path / '2019 Summer', 'b.jpg')
    db.record_photo(gone, library)
    db.record_photo(kept, library)

    db.delete_child_dir_all_photos(tmp_path / '2019', library.id)

    assert recorded() == {kept}


def test_symlink_added_to_a_watched_folder(root):
    make_library(root)
    (root / 'real' / 'sub').mkdir(parents=True)

    async def scenario(watcher):
        await wait_for_paths(add_photos(root / 'real' / 'sub', 'a.jpg'))
        os.symlink(root / 'real', root / 'alias')
        # Handled after the symlink, and still reported under the real folder
        await wait_for_paths(add_photos(root / 'real' / 'sub', 'b.jpg'))
        os.unlink(root / 'real' / 'sub' / 'a.jpg')
        await wait_for(lambda: recorded() == {str(root / 'real' / 'sub' / 'b.jpg')})

    run_watcher(scenario)


def test_symlink_that_sorts_before_its_target(root, tmp_path):
    make_library(root)

    async def scenario(watcher):
        add_photos(tmp_path / 'outside' / 'real', 'a.jpg')
        os.symlink('real', tmp_path / 'outside' / 'alias')
        (tmp_path / 'outside').rename(root / 'inside')
        await wait_for_paths([str(root / 'inside' / 'real' / 'a.jpg')])
        await wait_for(lambda: not watcher.unfinished_imports)

    run_watcher(scenario)
    assert recorded() == {str(root / 'inside' / 'real' / 'a.jpg')}


def test_folder_that_cannot_be_watched_is_still_imported(root, monkeypatch):
    make_library(root)
    add_watch = Inotify.add_watch

    def refuse(self, path, mask):
        if Path(path).name == 'refused':
            raise OSError(28, 'No space left on device')
        return add_watch(self, path, mask)

    monkeypatch.setattr(Inotify, 'add_watch', refuse)

    async def scenario(watcher):
        paths = add_photos(root / 'refused', 'a.jpg') + add_photos(root / 'refused' / 'sub', 'b.jpg')
        await wait_for_paths(paths)
        await wait_for_paths(add_photos(root / 'refused' / 'sub', 'later.jpg'))

    run_watcher(scenario)


def test_many_new_folders_do_not_hold_up_events(root, monkeypatch):
    make_library(root)
    done = []

    def slow_record(path, *args):
        time.sleep(0.01)
        done.append(os.path.basename(path))

    monkeypatch.setattr(watch_photos, 'record_photo', slow_record)

    async def scenario(watcher):
        for n in range(30):
            add_photos(root / f'{n:02}', *[f'{m}.jpg' for m in range(5)])
        await wait_for(lambda: len(done) >= 5)
        before = len(done)
        add_photos(root, 'loose.jpg')
        await wait_for(lambda: 'loose.jpg' in done)
        assert done.index('loose.jpg') - before < 10
        await wait_for(lambda: not watcher.unfinished_imports)

    run_watcher(scenario)


def test_lists_the_libraries_again_when_events_are_lost(root, monkeypatch):
    make_library(root)
    done = set()
    monkeypatch.setattr(watch_photos, 'record_photo', lambda path, *args: done.add(str(path)))
    queue_size = int(Path('/proc/sys/fs/inotify/max_queued_events').read_text())
    busy = add_photos(root / 'busy', 'a.jpg', 'b.jpg')

    async def scenario(watcher):
        # Each write is at least two events, so these overflow the queue.
        # Alternating between files stops the kernel merging them
        for n in range(queue_size):
            Path(busy[n % 2]).write_bytes(b'x')
        late = add_photos(root / 'late', 'a.jpg')
        await wait_for(lambda: set(late) <= done, timeout=60)
        # And the folder whose creation went unnoticed is watched now
        later = add_photos(root / 'late', 'b.jpg')
        await wait_for(lambda: set(later) <= done, timeout=60)

    run_watcher(scenario)


def rename_over(source, target, library):
    """What the watcher does when one file is renamed onto another."""
    os.rename(source, target)
    if db.move_or_rename_photo(source, target, library.id) is True:
        db.record_photo(target, library)


def album(photo, name):
    tag = Tag.objects.create(library=photo.library, name=name, type='A', source='H')
    PhotoTag.objects.create(photo=photo, tag=tag, source='H', confidence=1)


def album_names(photo):
    return set(photo.photo_tags.filter(tag__type='A').values_list('tag__name', flat=True))


def test_temporary_file_with_the_same_time_keeps_the_rating(tmp_path):
    library = LibraryFactory()
    path = undated_photo(tmp_path / 'a.jpg')
    Photo.objects.filter(id=db.record_photo(path, library).id).update(star_rating=5)
    temporary = undated_photo(tmp_path / 't.jpg')
    db.record_photo(temporary, library)

    rename_over(temporary, path, library)

    assert Photo.objects.get().star_rating == 5


@pytest.mark.parametrize('rated_in_file', [True, False])
def test_saving_over_a_trashed_and_rotated_photo_leaves_it_so(tmp_path, rated_in_file):
    library = LibraryFactory()
    path = undated_photo(tmp_path / 'a.jpg')
    photo = db.record_photo(path, library)
    Photo.objects.filter(id=photo.id).update(deleted=True)
    photo.files.update(user_rotation=90)
    temporary = undated_photo(tmp_path / 't.jpg')
    # An editor's own rating in the file makes this record the one that is kept
    if rated_in_file:
        subprocess.run(['exiftool', '-XMP:Rating=4', '-overwrite_original', temporary], check=True)
    os.utime(temporary, (1100000000, 1100000000))
    db.record_photo(temporary, library)

    rename_over(temporary, path, library)

    assert Photo.objects.get().deleted
    assert PhotoFile.objects.get().user_rotation == 90


def test_album_photo_renamed_over_a_rated_one_keeps_both(tmp_path):
    library = LibraryFactory()
    path = undated_photo(tmp_path / 'a.jpg')
    Photo.objects.filter(id=db.record_photo(path, library).id).update(star_rating=2)
    other = undated_photo(tmp_path / 'b.jpg', mtime=1100000000, source=TREE)
    album(db.record_photo(other, library), 'Holiday')

    rename_over(other, path, library)

    photo = Photo.objects.get()
    assert (photo.star_rating, album_names(photo)) == (2, {'Holiday'})


def join_two_photos(tmp_path, set_up_first, set_up_second):
    """An edit gives a second photo the date of a first, which it then joins."""
    library = LibraryFactory()
    first = db.record_photo(undated_photo(tmp_path / 'one' / 'a.jpg'), library)
    other = undated_photo(tmp_path / 'two' / 'a.jpg', mtime=1100000000, source=TREE)
    set_up_first(first)
    set_up_second(db.record_photo(other, library))
    os.utime(other, (1000000000, 1000000000))
    db.record_photo(other, library)
    return Photo.objects.get()


def trash(photo):
    Photo.objects.filter(id=photo.id).update(deleted=True)


def rate(photo):
    Photo.objects.filter(id=photo.id).update(star_rating=5)


def test_trashed_copy_joining_a_live_photo_leaves_it_live(tmp_path):
    photo = join_two_photos(tmp_path, rate, trash)

    assert (photo.deleted, photo.star_rating) == (False, 5)


def test_live_photo_joining_a_trashed_one_stays_live(tmp_path):
    photo = join_two_photos(tmp_path, trash, rate)

    assert (photo.deleted, photo.star_rating) == (False, 5)


def test_long_recorded_photo_renamed_over_a_trashed_one_stays_live(tmp_path):
    library = LibraryFactory()
    path = undated_photo(tmp_path / 'a.jpg')
    trash(db.record_photo(path, library))
    edited = undated_photo(tmp_path / 'a-edited.jpg', mtime=1100000000, source=TREE)
    rate(db.record_photo(edited, library))
    PhotoFile.objects.filter(path=edited).update(created_at=timezone.now() - timedelta(minutes=6))

    rename_over(edited, path, library)

    photo = Photo.objects.get()
    assert (photo.deleted, photo.star_rating) == (False, 5)


def test_saving_over_one_file_of_a_pair_does_not_split_it(tmp_path):
    library = LibraryFactory()

    def dated(path, *tags):
        # Unlike a file's own time, a date in EXIF lasts through an edit
        subprocess.run(['exiftool', '-DateTimeOriginal=2020:01:01 12:00:00', *tags,
                        '-overwrite_original', path], check=True)
        return path

    path = undated_photo(tmp_path / 'a.jpg')
    trash(db.record_photo(dated(path), library))
    other = str(tmp_path / 'a.png')
    shutil.copy(path, other)
    os.utime(other, (1000000000, 1000000000))
    db.record_photo(other, library)
    temporary = undated_photo(tmp_path / 't.jpg')
    dated(temporary, '-XMP:Rating=4')
    os.utime(temporary, (1100000000, 1100000000))
    db.record_photo(temporary, library)

    rename_over(temporary, path, library)

    photo = Photo.objects.get()
    assert sorted(file.path for file in photo.files.all()) == [path, other]
    assert (photo.deleted, photo.star_rating) == (True, 4)


def faces_of(photo):
    return sorted(photo.photo_tags.filter(tag__type='F').values_list('tag__name', 'verified', 'deleted'))


def test_joining_photos_keeps_confirmed_and_blocked_faces(tmp_path):
    def detected(photo):
        face(photo, 'Unknown person 1')  # The same face as Alice's
        face(photo, 'Unknown person 2')
        PhotoTag.objects.filter(tag__name='Unknown person 2').update(position_x=0.9)

    def decided(photo):
        face(photo, 'Alice', verified=True)
        face(photo, 'Not a face', deleted=True)
        PhotoTag.objects.filter(tag__name='Not a face').update(position_x=0.1)

    photo = join_two_photos(tmp_path, detected, decided)

    assert faces_of(photo) == [
        ('Alice', True, False), ('Not a face', False, True), ('Unknown person 2', False, False)]


def test_joining_photos_keeps_the_survivors_confirmed_faces(tmp_path):
    photo = join_two_photos(
        tmp_path,
        lambda photo: face(photo, 'Bob', verified=True),
        lambda photo: face(photo, 'Alice', verified=True))

    assert faces_of(photo) == [('Bob', True, False)]


def test_only_the_newest_run_of_a_classifier_is_repeated(tmp_path):
    library = LibraryFactory()
    path = undated_photo(tmp_path / 'a.jpg')
    photo = db.record_photo(path, library)
    face(photo, 'Alice', verified=True)
    Task.objects.all().delete()
    older = [Task.objects.create(type='classify.object', subject_id=photo.id, library=library, status='C')
             for _ in range(3)]
    newest = Task.objects.create(type='classify.object', subject_id=photo.id, library=library, status='C')

    os.utime(path, (1100000000, 1100000000))
    db.record_photo(path, library)

    pending = Task.objects.filter(type='classify.object', status='P')
    assert [task.id for task in pending] == [newest.id]
    assert Task.objects.filter(id__in=[task.id for task in older], status='C').count() == 3


@pytest.mark.parametrize('model', [PhotoFile, Task])
def test_a_failed_recording_leaves_nothing_behind(tmp_path, monkeypatch, model):
    library = LibraryFactory()
    path = undated_photo(tmp_path / 'a.jpg')

    def fail(*args, **kwargs):
        raise OperationalError('server closed the connection')

    monkeypatch.setattr(model, 'save', fail)
    with pytest.raises(OperationalError):
        db.record_photo(path, library)

    assert not Photo.objects.exists()
    assert not PhotoFile.objects.exists()


def test_photo_moved_out_with_nothing_else_happening(root, tmp_path):
    make_library(root)

    async def scenario(watcher):
        await wait_for_paths(add_photos(root, 'a.jpg'))
        (root / 'a.jpg').rename(tmp_path / 'gone.jpg')
        await wait_for(lambda: not recorded())

    run_watcher(scenario)


def test_listing_the_watched_folders_raises_no_events(root):
    (root / 'a' / 'b').mkdir(parents=True)
    make_library(root)

    async def scenario(watcher):
        handle = watcher.handle_inotify_event
        seen = []

        async def note(event):
            seen.append(event.mask)
            await handle(event)

        watcher.handle_inotify_event = note
        await wait_for_paths(add_photos(root, 'first.jpg'))
        seen.clear()
        watcher.relist_libraries()
        await asyncio.sleep(0.5)  # Nothing to wait on when nothing happens
        await wait_for(lambda: not watcher.unfinished_imports)
        assert not seen

    run_watcher(scenario)


def test_relists_are_spaced_out(root):
    make_library(root)
    overflow = SimpleNamespace(mask=Mask.Q_OVERFLOW, path=None)

    async def scenario(watcher):
        watcher.relist_gap = 1
        relisted = []
        relist = watcher.relist_library

        async def note(*args):
            relisted.append(asyncio.get_running_loop().time())
            await relist(*args)

        watcher.relist_library = note
        await watcher.handle_inotify_event(overflow)
        await wait_for(lambda: len(relisted) == 1)
        for _ in range(3):
            await watcher.handle_inotify_event(overflow)
        await wait_for(lambda: len(relisted) == 2)
        assert relisted[1] - relisted[0] > 0.9
        await asyncio.sleep(1.5)  # Nothing to wait on when nothing happens
        assert len(relisted) == 2

    run_watcher(scenario)


def face(photo, name, **kwargs):
    tag = Tag.objects.create(library=photo.library, name=name, type='F', source='C')
    return PhotoTag.objects.create(
        photo=photo, tag=tag, source='F', confidence=1, position_x=0.5,
        position_y=0.5, size_x=0.1, size_y=0.1, **kwargs)


def classifier_tasks(photo, status):
    return set(Task.objects.filter(
        subject_id=photo.id, type__startswith='classify.', status=status).values_list('type', flat=True))


@pytest.mark.parametrize('decision', [{'verified': True}, {'deleted': True}, {}])
@pytest.mark.parametrize('parent_status', ['C', 'S', 'P', None])
def test_changed_content_leaves_faces_the_user_decided_on(tmp_path, decision, parent_status):
    path = undated_photo(tmp_path / 'a.jpg')
    library = LibraryFactory()
    photo = db.record_photo(path, library)
    face(photo, 'Alice', **decision)
    Task.objects.all().delete()
    parent = parent_status and Task.objects.create(
        type='classify_images', subject_id=photo.id, library=library, status=parent_status)
    if parent_status in ['C', 'S']:
        for name in ['color', 'face']:
            Task.objects.create(type=f'classify.{name}', subject_id=photo.id, parent=parent,
                                library=library, status='C')

    os.utime(path, (1100000000, 1100000000))
    db.record_photo(path, library)
    # What the thumbnail and scheduling steps do next
    ensure_raw_processing_tasks()
    process_generate_thumbnails_tasks()
    process_classify_images_tasks()

    queued = classifier_tasks(photo, 'P')
    assert 'classify.color' in queued
    assert ('classify.face' in queued) == (not decision)


@pytest.mark.parametrize('rated', ['neither', 'renamed', 'replaced', 'both'])
def test_renaming_a_photo_over_another(tmp_path, rated):
    library = LibraryFactory()
    renamed, replaced = add_photos(tmp_path, 'renamed.jpg') + add_photos(tmp_path, 'replaced.jpg')
    shutil.copyfile(TREE, renamed)
    os.utime(renamed, (1000000000, 1000000000))
    photos = {'renamed': db.record_photo(renamed, library), 'replaced': db.record_photo(replaced, library)}
    for name, photo in photos.items():
        if rated in [name, 'both']:
            rate_and_tag_named(photo, name)

    os.rename(renamed, replaced)
    if db.move_or_rename_photo(renamed, replaced, library.id) is True:
        db.record_photo(replaced, library)

    kept = photos['renamed' if rated == 'renamed' else 'replaced']
    assert PhotoFile.objects.get().photo_id == kept.id
    assert PhotoFile.objects.get().path == replaced
    assert PhotoFile.objects.get().bytes == TREE.stat().st_size
    assert Photo.objects.get().id == kept.id


def test_renaming_onto_a_record_of_the_same_file(tmp_path):
    library = LibraryFactory()
    old, = add_photos(tmp_path, 'old.jpg')
    original = db.record_photo(old, library)
    rate_and_tag(original)
    new = str(tmp_path / 'new.jpg')
    os.rename(old, new)
    # Listed under its new name before the rename event was handled
    listed = db.record_photo(new, library)
    listed.star_rating = 1  # Even if the user has got to it already
    listed.save()

    db.move_or_rename_photo(old, new, library.id)

    photo_file = PhotoFile.objects.get()
    assert (photo_file.path, photo_file.photo_id) == (new, original.id)
    assert Photo.objects.get().star_rating == 5


@pytest.mark.parametrize('other_rating', [None, 2])
def test_edit_that_joins_another_photo_takes_the_users_data_along(tmp_path, other_rating):
    library = LibraryFactory()
    first = db.record_photo(undated_photo(tmp_path / 'one' / 'a.jpg'), library)
    Photo.objects.filter(id=first.id).update(star_rating=other_rating)
    other = undated_photo(tmp_path / 'two' / 'a.jpg', mtime=1100000000, source=TREE)
    rate_and_tag(db.record_photo(other, library))

    os.utime(other, (1000000000, 1000000000))
    db.record_photo(other, library)

    joined = Photo.objects.get()
    assert joined.id == first.id
    assert joined.star_rating == (other_rating or 5)
    assert PhotoTag.objects.get(tag__name='Holiday').photo_id == first.id


async def polls(watcher, count=4):
    """Waits for the watcher to have checked the libraries again."""
    seen = 0
    check = watcher.check_libraries_once

    async def counted():
        nonlocal seen
        await check()
        seen += 1

    watcher.check_libraries_once = counted
    try:
        await wait_for(lambda: seen >= count)
    finally:
        watcher.check_libraries_once = check


@pytest.mark.parametrize('watch', [True, False])
def test_library_added_while_running_imports_what_is_there(root, watch):
    async def scenario(watcher):
        paths = add_photos(root, 'a.jpg') + add_photos(root / 'Trips' / 'sea', 'b.jpg')
        add_photos(root / '@eaDir', 'thumbnail.jpg')
        await make_library_async(root, watch=watch)
        await wait_for_paths(paths)
        await wait_for(lambda: not watcher.unfinished_imports)
        assert await sync_to_async(recorded)() == set(paths)

    run_watcher(scenario)


def test_folders_present_at_start_are_left_to_the_rescan(root):
    make_library(root)
    add_photos(root, 'a.jpg')

    async def scenario(watcher):
        await polls(watcher)
        assert not watcher.unfinished_imports

    run_watcher(scenario)
    assert not PhotoFile.objects.exists()


@pytest.mark.parametrize('watch', [True, False])
def test_changed_path_imports_the_new_folder(tmp_path, watch):
    first, second, third = tmp_path / 'first', tmp_path / 'second', tmp_path / 'third'
    old = add_photos(first / 'sub', 'old.jpg')
    there = add_photos(second, 'there.jpg')
    also_there = add_photos(third, 'also_there.jpg')
    library_path = make_library(first, watch=watch)

    async def change_path(path):
        library_path.path = str(path)
        await sync_to_async(library_path.save)()

    async def scenario(watcher):
        await change_path(second)
        await wait_for_paths(there)
        # A second change still works, and only the current folder is watched
        await change_path(third)
        await wait_for_paths(also_there)
        await polls(watcher)
        assert {w.path for w in watcher.watches.values()} == ({third} if watch else set())
        assert set(watcher.watching_libraries) == ({str(third)} if watch else set())

    run_watcher(scenario)
    assert not set(old) & recorded()


def test_watch_switched_off_and_on_again(root):
    library_path = make_library(root)
    (root / 'sub').mkdir()

    async def switch(watch):
        library_path.watch_for_changes = watch
        await sync_to_async(library_path.save)()

    async def scenario(watcher):
        for _ in range(2):
            await switch(False)
            await wait_for(lambda: not watcher.watching_libraries and not watcher.watches)
            await polls(watcher)
            await switch(True)
            await wait_for(lambda: len(watcher.watches) == 2)
        await wait_for_paths(add_photos(root / 'sub', 'a.jpg'))

    run_watcher(scenario)


def test_folder_that_appears_after_its_library(root):
    async def scenario(watcher):
        await make_library_async(root / 'later', watch=False)
        await polls(watcher)
        # Moved in complete, as nothing is watching it
        add_photos(root / 'staging', 'a.jpg')
        (root / 'staging').rename(root / 'later')
        await wait_for_paths([str(root / 'later' / 'a.jpg')])

    run_watcher(scenario)


def test_import_waits_for_the_setup_wizard_to_finish(root):
    paths = add_photos(root, 'a.jpg')

    async def scenario(watcher):
        library_path = await make_library_async(
            root, has_created_library=True, has_configured_image_analysis=False)
        await polls(watcher)
        assert not watcher.unfinished_imports
        assert not await sync_to_async(recorded)()
        user = await sync_to_async(lambda: library_path.library.users.get().user)()
        user.has_configured_image_analysis = True
        await sync_to_async(user.save)()
        await wait_for_paths(paths)

    run_watcher(scenario)


def test_import_waits_for_a_rescan_to_finish(root):
    paths = add_photos(root, 'a.jpg')
    rescan = Lock(redis_connection, 'rescan_photos')

    async def scenario(watcher):
        rescan.acquire()
        try:
            await make_library_async(root, watch=False)
            await polls(watcher)
            await asyncio.sleep(0.5)  # Nothing to wait on when nothing happens
            assert not await sync_to_async(recorded)()
        finally:
            rescan.release()
        await wait_for_paths(paths)
        await wait_for(lambda: not watcher.unfinished_imports)

    run_watcher(scenario)
    # And the lock is handed back
    assert rescan.acquire(blocking=False)
    rescan.release()


def test_bad_file_does_not_end_a_library_import(root, monkeypatch):
    record_photo = watch_photos.record_photo

    def record_or_raise(path, *args):
        if path.endswith('b.jpg'):
            raise ValueError('Unreadable metadata')
        return record_photo(path, *args)

    monkeypatch.setattr(watch_photos, 'record_photo', record_or_raise)
    good = add_photos(root, 'a.jpg', 'b.jpg', 'c.jpg')

    async def scenario(watcher):
        await make_library_async(root, watch=False)
        await wait_for_paths([good[0], good[2]])

    run_watcher(scenario)


@pytest.mark.parametrize('change', ['delete', 'repoint'])
def test_library_changed_in_the_middle_of_its_import(tmp_path, change):
    big, other = tmp_path / 'big', tmp_path / 'other'
    paths = add_photos(big, *[f'{n:02}.jpg' for n in range(20)])
    there = add_photos(other, 'there.jpg')

    async def scenario(watcher):
        library_path = await make_library_async(big, watch=False)
        await wait_for(lambda: PhotoFile.objects.exists())
        if change == 'delete':
            await sync_to_async(library_path.library.delete)()
        else:
            library_path.path = str(other)
            await sync_to_async(library_path.save)()
            await wait_for_paths(there)
        await wait_for(lambda: not watcher.unfinished_imports)

    run_watcher(scenario)
    assert len(recorded() & set(paths)) < len(paths)


def test_folder_missing_at_start_is_imported_when_it_appears(root, tmp_path):
    make_library(root / 'mount', watch=False)

    async def scenario(watcher):
        add_photos(tmp_path / 'share', 'a.jpg')
        (tmp_path / 'share').rename(root / 'mount')
        await wait_for_paths([str(root / 'mount' / 'a.jpg')])

    run_watcher(scenario)


def test_failed_library_import_is_tried_again_once(root, monkeypatch):
    record_photo = watch_photos.record_photo
    calls = []

    def fail_first(path, *args):
        calls.append(os.path.basename(path))
        if len(calls) == 1:
            raise OperationalError('server closed the connection unexpectedly')
        time.sleep(0.2)  # Several polls go by during the retry
        return record_photo(path, *args)

    monkeypatch.setattr(watch_photos, 'record_photo', fail_first)
    paths = add_photos(root, 'a.jpg', 'b.jpg')

    async def scenario(watcher):
        await make_library_async(root, watch=False)
        await wait_for_paths(paths)
        await wait_for(lambda: not watcher.unfinished_imports)
        await polls(watcher)

    run_watcher(scenario)
    assert calls == ['a.jpg', 'a.jpg', 'b.jpg']


def test_library_that_cannot_be_watched_is_tried_again(root, monkeypatch):
    add_watch = Inotify.add_watch
    refusing = True

    def refuse(self, path, mask):
        if refusing:
            raise OSError(28, 'No space left on device')
        return add_watch(self, path, mask)

    monkeypatch.setattr(Inotify, 'add_watch', refuse)

    async def scenario(watcher):
        nonlocal refusing
        await make_library_async(root)
        await polls(watcher)
        assert not watcher.watching_libraries
        refusing = False
        await wait_for(lambda: watcher.watching_libraries)
        await wait_for_paths(add_photos(root, 'a.jpg'))

    run_watcher(scenario)


def test_waiting_for_a_rescan_logs_no_warnings(root, caplog):
    add_photos(root, 'a.jpg')
    rescan = Lock(redis_connection, 'rescan_photos')

    async def scenario(watcher):
        rescan.acquire()
        try:
            await make_library_async(root, watch=False)
            await polls(watcher)
        finally:
            rescan.release()
        await wait_for_paths([str(root / 'a.jpg')])

    run_watcher(scenario)
    assert not [r for r in caplog.records if r.levelname == 'WARNING']


def test_import_in_place_counts(root, capsys):
    add_photos(root / '@eaDir', 'thumbnail.jpg')
    add_photos(root, 'a.jpg', 'video.mov')
    library_path = make_library(root)

    import_photos_in_place(library_path)
    import_photos_in_place(library_path)

    out = capsys.readouterr().out
    assert '1 PHOTOS IMPORTED\n0 ALREADY IMPORTED\n1 WERE BAD' in out
    assert '0 PHOTOS IMPORTED\n1 ALREADY IMPORTED\n1 WERE BAD' in out


def test_old_database_connections_are_dropped_around_queries(root, monkeypatch):
    events = []
    record_photo = watch_photos.record_photo

    def record(path, *args):
        events.append(('record', threading.get_ident()))
        return record_photo(path, *args)

    monkeypatch.setattr(watch_photos, 'record_photo', record)
    monkeypatch.setattr(watch_photos, 'close_old_connections',
                        lambda: events.append(('close', threading.get_ident())))
    make_library(root)

    async def scenario(watcher):
        await wait_for_paths(add_photos(root, 'a.jpg'))

    run_watcher(scenario)
    at = [name for name, _ in events].index('record')
    # On the thread that runs the query, before and after it
    assert events[at - 1] == events[at + 1] == ('close', events[at][1])


@pytest.mark.parametrize('job', ['new_folder', 'relist'])
def test_outage_loses_none_of_the_folder_being_imported(root, monkeypatch, job):
    make_library(root)
    record_photo = watch_photos.record_photo
    failures = [OperationalError('server closed the connection'), RedisError('gone')]

    def record(path, *args):
        if str(path).endswith('b.jpg') and failures:
            raise failures.pop()
        return record_photo(path, *args)

    monkeypatch.setattr(watch_photos, 'record_photo', record)

    async def scenario(watcher):
        if job == 'new_folder':
            paths = add_photos(root / 'new', 'a.jpg', 'b.jpg', 'c.jpg')
        else:
            paths = add_photos(root, 'a.jpg', 'b.jpg', 'c.jpg')
            watcher.queue_import(partial(watcher.relist_library, str(root), library_id))
        await wait_for_paths(paths)

    library_id = LibraryPath.objects.get().library_id
    if job == 'relist':
        # Only the relist, not the events for the new files, may record them
        async def ignore(event):
            pass
        monkeypatch.setattr(Watcher, 'handle_inotify_event', lambda self, event: ignore(event))

    run_watcher(scenario)
    assert not failures


def test_a_file_that_keeps_failing_does_not_hold_up_the_rest(root, monkeypatch):
    make_library(root)
    monkeypatch.setattr(watch_photos, 'IMPORT_ATTEMPTS', 3)
    record_photo = watch_photos.record_photo
    attempts = []

    def record(path, *args):
        if str(path).endswith('a.jpg'):
            attempts.append(path)
            raise OperationalError('index row size exceeds maximum')
        return record_photo(path, *args)

    monkeypatch.setattr(watch_photos, 'record_photo', record)

    async def scenario(watcher):
        add_photos(root / 'new', 'a.jpg', 'b.jpg')
        await wait_for_paths([str(root / 'new' / 'b.jpg')])

    run_watcher(scenario)
    assert len(attempts) >= 3


def test_new_folders_are_imported_while_a_rescan_runs(root, tmp_path):
    make_library(root)
    rescan = Lock(redis_connection, 'rescan_photos')
    other = tmp_path / 'other'
    there = add_photos(other, 'there.jpg')

    async def scenario(watcher):
        rescan.acquire()
        try:
            await make_library_async(other, watch=False)
            await polls(watcher)
            await wait_for_paths(add_photos(root / 'new', 'a.jpg'))
            assert not set(there) & await sync_to_async(recorded)()
        finally:
            rescan.release()
        await wait_for_paths(there)

    run_watcher(scenario)


def test_rescan_lock_is_not_held_while_the_import_is_queued(root, tmp_path, monkeypatch):
    make_library(root)
    other = tmp_path / 'other'
    there = add_photos(other, 'there.jpg')
    record_photo = watch_photos.record_photo

    def slow_record(path, *args):
        time.sleep(0.1)
        return record_photo(path, *args)

    monkeypatch.setattr(watch_photos, 'record_photo', slow_record)

    async def scenario(watcher):
        paths = add_photos(root / 'new', *[f'{n}.jpg' for n in range(10)])
        await wait_for(lambda: watcher.unfinished_imports)
        await make_library_async(other, watch=False)
        await wait_for(lambda: watcher.importing)
        assert not Lock(redis_connection, 'rescan_photos').locked()
        await wait_for_paths(paths + there)

    run_watcher(scenario)
