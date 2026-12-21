import queue
import threading
import traceback
from time import sleep

from django.core.management.base import BaseCommand

from photonix.photos.models import Task
from photonix.photos.utils.tasks import requeue_stuck_tasks, worker_count
from photonix.storage.library import (process_fetch_original_task, process_load_original_task,
                                      process_store_original_task,
                                      remove_stale_staging_dirs, sweep_spool)
from photonix.web.utils import logger


# A failed upload is usually a transient provider or network error, so it is
# retried after an hour rather than the 24 hours other task types wait. A
# started upload may just be a long transfer, so it keeps the default 24 hours
STORE_ORIGINAL_REQUEUE_HOURS = 1

# fetch_original tasks are made when someone asks to download a file. A failed
# one is run again by the next visit (see request_original), not on a timer;
# one that was started long ago was lost with its worker
FETCH_ORIGINAL_STUCK_HOURS = 2
TASK_TYPES = ('store_original', 'fetch_original', 'load_original')

q = queue.Queue()


def worker():
    while True:
        task = q.get()

        if task is None:
            break

        # An unhandled exception here would kill the thread and, without
        # task_done(), leave the dispatch loop blocked on q.join() forever
        try:
            if getattr(task, 'type', '') == 'fetch_original':
                process_fetch_original_task(task.subject_id, task)
            elif getattr(task, 'type', '') == 'load_original':
                process_load_original_task(task.subject_id, task)
            else:
                process_store_original_task(task.subject_id, task)
        except Exception:
            logger.error(f'Error handling {getattr(task, "type", "storage")} task of photo file {task.subject_id}')
            traceback.print_exc()
            try:
                task.failed()
            except Exception:
                logger.error(f'Could not mark task {task.id} as failed')
        finally:
            q.task_done()


class Command(BaseCommand):
    help = 'Uploads the originals of files in object-storage libraries and frees their spool files once verified.'

    def run_processors(self):
        # Each worker may hold one multipart part (64 MiB) in memory, so
        # STORAGE_WORKERS is also a memory setting
        num_workers = worker_count('STORAGE_WORKERS', 4)
        threads = []

        removed = remove_stale_staging_dirs()
        if removed:
            logger.info(f'Removed {removed} staging directories left by an interrupted upload')

        logger.info(f'Starting {num_workers} storage processor workers')

        for i in range(num_workers):
            t = threading.Thread(target=worker)
            t.start()
            threads.append(t)

        try:
            while True:
                requeue_stuck_tasks('store_original', failed_age_hours=STORE_ORIGINAL_REQUEUE_HOURS)
                requeue_stuck_tasks('fetch_original', age_hours=FETCH_ORIGINAL_STUCK_HOURS,
                                    failed_age_hours=24 * 365 * 100)
                requeue_stuck_tasks('load_original', age_hours=FETCH_ORIGINAL_STUCK_HOURS,
                                    failed_age_hours=24 * 365 * 100)

                num_remaining = Task.objects.filter(type__in=TASK_TYPES, status='P').count()
                if num_remaining:
                    logger.info(f'{num_remaining} tasks remaining for storing originals')

                # Load 'Pending' tasks onto worker threads
                # Downloads somebody is waiting for go first
                for task in Task.objects.filter(type__in=('fetch_original', 'load_original'), status='P')[:64]:
                    q.put(task)
                for task in Task.objects.filter(type='store_original', status='P')[:64]:
                    q.put(task)

                # Wait until all threads have finished
                q.join()

                swept = sweep_spool()
                if swept:
                    logger.info(f'Freed the spool of {swept} stored files')
                sleep(1)

        except KeyboardInterrupt:
            # Shut down threads cleanly
            for i in range(num_workers):
                q.put(None)
            for t in threads:
                t.join()

    def handle(self, *args, **options):
        self.run_processors()
