import asyncio
import os
import traceback
from functools import partial
from pathlib import Path

from asgiref.sync import sync_to_async
from asyncinotify import Inotify, Mask
from django.core.management.base import BaseCommand
from django.db import InterfaceError, OperationalError, close_old_connections
from redis.exceptions import RedisError
from redis_lock import Lock

from photonix.photos.utils.db import record_photo, move_or_rename_photo, delete_child_dir_all_photos
from photonix.photos.utils.organise import importable_files, is_importable
from photonix.photos.utils.redis import redis_connection
from photonix.photos.models import LibraryPath, LibraryUser
from photonix.web.utils import logger


# Only what's acted on. In particular not CLOSE_NOWRITE, which listing a watched
# folder raises, so that listing them all again could overflow the event queue
WATCH_MASK = Mask.CREATE | Mask.DELETE | Mask.CLOSE_WRITE | Mask.MOVE
IMPORT_ATTEMPTS = 60  # Five minutes at the default poll interval


def database_call(func):
    """For database work from async code. A process that runs for weeks has to
    drop connections that have died, as Django only does that around requests."""
    def call(*args):
        close_old_connections()
        try:
            return func(*args)
        finally:
            close_old_connections()
    return sync_to_async(call)


def owner_in_setup(library_id):
    """Whether an owner is still in the setup wizard, so hasn't chosen which
    analysis to run yet. Photos imported now would never get any."""
    owners = LibraryUser.objects.filter(library_id=library_id, owner=True)
    # The library is saved just before its owner is
    return not owners or owners.filter(
        user__has_created_library=True, user__has_configured_image_analysis=False).exists()


@database_call
def get_libraries():
    return list(LibraryPath.objects.filter(type='St', backend_type='Lo'))


owner_in_setup_async = database_call(owner_in_setup)


@database_call
def record_photo_async(photo_path, library_id, event_mask):
    record_photo(photo_path, library_id, event_mask)


@database_call
def move_or_rename_photo_async(photo_old_path, photo_new_path, library_id):
    # True when there was no record of the old path to rename, e.g. a copy
    # tool's temporary file, or when an existing file was saved over
    if move_or_rename_photo(photo_old_path, photo_new_path, library_id) is True:
        if is_importable(str(photo_new_path)) and os.path.isfile(photo_new_path):
            record_photo(photo_new_path, library_id)


@database_call
def delete_child_dir_all_photos_async(photo_path, library_id):
    delete_child_dir_all_photos(photo_path, library_id)


@database_call
def import_file_async(path, library_path, library_id):
    """Records one file found by listing a folder. Returns False if the library
    has been deleted or moved elsewhere since, so the import should stop."""
    if not LibraryPath.objects.filter(library_id=library_id, path=library_path, type='St', backend_type='Lo').exists():
        return False
    if os.path.isfile(path):
        record_photo(path, library_id)
    return True


class Watcher:
    def __init__(self, inotify, poll_interval=5, move_timeout=1, relist_gap=60):
        self.inotify = inotify
        self.poll_interval = poll_interval
        self.move_timeout = move_timeout  # For the second half of a move
        self.relist_gap = relist_gap
        self.last_relist = float('-inf')
        self.relist_due = None
        self.move_tasks = set()
        self.watching_libraries = {}  # {library path: library id}
        self.watches = {}  # {watch descriptor: Watch}
        self.unwatchable = set()  # Library paths whose failure has been logged
        self.known_paths = None  # {LibraryPath id: path} already dealt with
        self.importing = set()  # LibraryPath ids
        self.moved_from_attr_dict = {}
        self.imports = asyncio.Queue()
        self.unfinished_imports = 0
        self.waiting_relists = set()

    def add_watch(self, directory, log_failure=True):
        """Watches one directory. Returns None if that isn't possible."""
        try:
            return self.inotify.add_watch(directory, WATCH_MASK)
        except OSError:
            if log_failure:
                logger.error(f'Could not watch directory "{directory}"')
                traceback.print_exc()

    def watch_tree(self, directory):
        """Watch a directory and everything below it. Returns the files already
        there, which will never produce an event. Each directory is watched
        before it is listed so nothing falls between."""
        files = []
        seen = set()  # To list each directory once, and stop at symlink loops
        real = [Path(directory)]
        linked = []  # Left until last, so that symlinks don't hide their targets
        if real[0].is_symlink():
            linked, real = real, []
        while real or linked:
            is_linked = not real
            current = (linked if is_linked else real).pop()
            try:
                stat = current.stat()
                if (stat.st_dev, stat.st_ino) in seen:
                    continue
                seen.add((stat.st_dev, stat.st_ino))
                watch = self.add_watch(current)
                if watch:
                    self.watches[watch.wd] = watch
                    logger.info(f'Watching new path: {current}')
                    if not is_linked:
                        # A renamed directory keeps its watch, with the old path
                        watch.path = current
                children = sorted(current.iterdir(), reverse=True)
            except OSError:
                logger.error(f'Could not list directory "{current}"')
                traceback.print_exc()
                continue
            for child in children:
                if child.is_dir():
                    (linked if is_linked or child.is_symlink() else real).append(child)
                # Symlinked folders are watched but, like the rescan, not listed
                elif not is_linked and is_importable(str(child)):
                    files.append(str(child))
        return sorted(files)

    def watch_libraries(self, libraries):
        """Makes the watches match libraries, a {library path: library id}."""
        removed = [path for path, library_id in self.watching_libraries.items()
                   if libraries.get(path) != library_id]
        for path in removed:
            logger.info(f'Removing old path: {path}')
            del self.watching_libraries[path]

        for wd, watch in list(self.watches.items()):
            if any(watch.path.is_relative_to(path) for path in removed) and not self.library_for(watch.path)[0]:
                del self.watches[wd]
                try:
                    self.inotify.rm_watch(watch)
                except OSError:
                    pass  # The folder was deleted, which removes its watch

        for path, library_id in libraries.items():
            if path in self.watching_libraries or not os.path.isdir(path):
                continue
            if not self.add_watch(path, log_failure=path not in self.unwatchable):
                self.unwatchable.add(path)  # Tried again on the next poll
                continue
            self.unwatchable.discard(path)
            self.watching_libraries[path] = library_id
            self.watch_tree(path)

    def library_for(self, path):
        """The watched library containing path, as (library path, library id)."""
        matches = [
            (library_path, library_id)
            for library_path, library_id in self.watching_libraries.items()
            if Path(path).is_relative_to(library_path)]
        return max(matches, key=lambda match: len(match[0]), default=(None, None))

    def queue_import(self, job):
        """Queues a coroutine function to run apart from the event handling."""
        self.unfinished_imports += 1
        self.imports.put_nowait(job)

    async def run_imports(self):
        # A single worker, so that an event waits behind one file at the most
        while True:
            job = await self.imports.get()
            try:
                await job()
            except Exception:
                logger.error('Error importing photos')
                traceback.print_exc()
            finally:
                self.unfinished_imports -= 1

    def relist_libraries(self):
        """For when events have been lost: watches any new folders and imports
        whatever isn't recorded yet. Not more often than every relist_gap."""
        if not self.relist_due:
            loop = asyncio.get_running_loop()
            delay = max(0, self.last_relist + self.relist_gap - loop.time())
            self.relist_due = loop.call_later(delay, self.relist_now)

    def relist_now(self):
        self.relist_due = None
        self.last_relist = asyncio.get_running_loop().time()
        for library_path, library_id in list(self.watching_libraries.items()):
            self.watch_tree(library_path)
            if library_path not in self.waiting_relists:
                self.waiting_relists.add(library_path)
                self.queue_import(partial(self.relist_library, library_path, library_id))

    async def relist_library(self, library_path, library_id):
        self.waiting_relists.discard(library_path)
        files = await asyncio.to_thread(list, importable_files(library_path))
        await self.import_files(files, library_path, library_id)

    async def import_library(self, path_id, library_path, library_id):
        """Imports everything already in a new or repointed library's folder."""
        try:
            # Shared with the rescan commands, so as not to work through the same
            # files at once. Not waited for, as a rescan can take hours and new
            # folders are queued behind this: the next poll queues it again.
            # Checked first as failing to acquire logs a warning
            lock = Lock(redis_connection, 'rescan_photos', expire=300, auto_renewal=True)
            if lock.locked() or not lock.acquire(blocking=False):
                return
            try:
                logger.info(f'Importing existing photos from "{library_path}"')
                files = await asyncio.to_thread(list, importable_files(library_path))
                await self.import_files(files, library_path, library_id)
                self.known_paths[path_id] = library_path
            finally:
                lock.release()
        finally:
            self.importing.discard(path_id)

    async def import_file(self, path, library_path, library_id):
        """As import_file_async, waiting out a database or redis outage."""
        # Limited in case it's something about this file that upsets them
        for _ in range(IMPORT_ATTEMPTS - 1):
            try:
                return await import_file_async(path, library_path, library_id)
            except (InterfaceError, OperationalError, RedisError) as e:
                logger.warning(f'Could not record "{path}", trying again: {e}')
                await asyncio.sleep(self.poll_interval)
        return await import_file_async(path, library_path, library_id)

    async def import_files(self, files, library_path, library_id):
        for path in files:
            try:
                if not await self.import_file(path, library_path, library_id):
                    logger.info(f'Stopping import, library path "{library_path}" has gone')
                    return
            except Exception:
                logger.error(f'Error importing "{path}"')
                traceback.print_exc()

    async def check_libraries(self):
        while True:
            try:
                await self.check_libraries_once()
            except Exception:
                logger.error('Error checking libraries')
                traceback.print_exc()
            await asyncio.sleep(self.poll_interval)

    async def check_libraries_once(self):
        library_paths = await get_libraries()

        # Honour the per-path "watch folder for new photos" setting, adding or
        # removing inotify watches within seconds of it changing
        self.watch_libraries({
            l.path: l.library_id for l in library_paths if l.watch_for_changes})

        # New and repointed folders are imported whether or not they're watched,
        # like the rescan does. It has those present at start-up covered
        if self.known_paths is None:
            self.known_paths = {l.id: l.path for l in library_paths if os.path.isdir(l.path)}
            return
        for l in library_paths:
            if (l.id in self.importing or self.known_paths.get(l.id) == l.path
                    or not os.path.isdir(l.path)):
                continue
            if await owner_in_setup_async(l.library_id):
                continue  # Try again on the next poll
            self.importing.add(l.id)
            self.queue_import(partial(self.import_library, l.id, l.path, l.library_id))

    async def handle_inotify_events(self):
        async for event in self.inotify:
            # An escaping exception would end the process and lose the events
            # still queued
            try:
                await self.handle_inotify_event(event)
            except Exception:
                logger.error(f'Error handling filesystem event for path "{getattr(event, "path", None)}"')
                traceback.print_exc()

    async def handle_inotify_event(self, event):
        if Mask.Q_OVERFLOW in event.mask:
            logger.warning('Filesystem events were lost, listing the libraries again')
            self.relist_libraries()
            return

        if self.moved_from_attr_dict:
            photo_moved_from_path = self.moved_from_attr_dict.get('moved_from_path')
            photo_moved_from_cookie = self.moved_from_attr_dict.get('moved_from_cookie')
            self.moved_from_attr_dict = {}
            if event.mask.name == 'MOVED_TO' and photo_moved_from_cookie == event.cookie:
                _, library_id = self.library_for(event.path)
                logger.info(f'Moving or renaming the photo "{str(event.path)}" from library "{library_id}"')
                await move_or_rename_photo_async(photo_moved_from_path, event.path, library_id)
                return
            # Moved out of the library. The current event is unrelated so
            # carry on and handle it too
            await self.remove_moved_out(photo_moved_from_path)

        if (Mask.CREATE in event.mask or Mask.MOVED_TO in event.mask) and event.path is not None and event.path.is_dir():
            library_path, library_id = self.library_for(event.path)
            if library_path:
                files = self.watch_tree(event.path)
                self.queue_import(partial(self.import_files, files, library_path, library_id))

        elif event.mask in [Mask.CLOSE_WRITE, Mask.MOVED_TO, Mask.DELETE, Mask.MOVED_FROM] or event.mask.value == 1073741888:
            photo_path = event.path
            _, library_id = self.library_for(photo_path)
            if event.mask in [Mask.DELETE, Mask.MOVED_FROM]:
                if event.mask.name == 'MOVED_FROM':
                    self.moved_from_attr_dict = {
                        'moved_from_path': event.path,
                        'moved_from_cookie': event.cookie}
                    task = asyncio.create_task(self.expire_move(self.moved_from_attr_dict))
                    self.move_tasks.add(task)
                    task.add_done_callback(self.move_tasks.discard)
                else:
                    logger.info(f'Removing photo "{photo_path}" from library "{library_id}"')
                    await record_photo_async(photo_path, library_id, event.mask.name)
            elif event.mask.value == 1073741888:
                logger.info(f'Delete child directory with its all photos "{photo_path}" to library "{library_id}"')
                await delete_child_dir_all_photos_async(photo_path, library_id)
            else:
                logger.info(f'Adding photo "{photo_path}" to library "{library_id}"')
                await record_photo_async(photo_path, library_id, event.mask.name)

    async def remove_moved_out(self, path):
        _, library_id = self.library_for(path)
        logger.info(f'Removing photo "{str(path)}" from library "{library_id}"')
        await record_photo_async(path, library_id, 'MOVED_FROM')

    async def expire_move(self, moved_from):
        """A move out of the library has no second event, and there may be no
        other event for a long time."""
        await asyncio.sleep(self.move_timeout)
        if self.moved_from_attr_dict is moved_from:
            self.moved_from_attr_dict = {}
            try:
                await self.remove_moved_out(moved_from['moved_from_path'])
            except Exception:
                logger.error(f'Error removing "{moved_from["moved_from_path"]}"')
                traceback.print_exc()

    async def run(self):
        # Each handles its own errors. Should one fail all the same, let the
        # process end so that supervisord starts a working one
        await asyncio.gather(
            self.check_libraries(), self.handle_inotify_events(), self.run_imports())


class Command(BaseCommand):
    """Management command to watch photo directory and create photo records in database."""

    help = 'Watches photo directories and creates relevant database records for all photos that are added or modified.'

    def watch_photos(self):
        """Management command to watch photo directory and create photo records in database."""
        async def run():
            with Inotify() as inotify:
                await Watcher(inotify).run()

        asyncio.run(run())

    def handle(self, *args, **options):
        try:
            self.watch_photos()
        except KeyboardInterrupt:
            logger.info('Shutting down')
            exit(0)
