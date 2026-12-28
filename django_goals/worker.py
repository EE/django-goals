"""
The worker uses the database only in its main thread, so it needs a single connection.
Handler.work() runs in an executor, usually threads, without access to the database.
"""
import datetime
import logging
import time
from concurrent.futures import (
    FIRST_COMPLETED, Executor, Future, ThreadPoolExecutor, wait,
)
from threading import Event
from typing import Callable, NamedTuple, Sequence

from django.conf import settings
from django.db import Error, connection, connections
from django.utils.module_loading import import_string

from .models import (
    Handler, handle_deadline_propagation, handle_unblocked_goals,
    handle_waiting_for_date, handle_waiting_for_failed_preconditions,
    handle_waiting_for_preconditions, remove_old_goals,
)
from .pursuit import Attempt, handle_expired_reservation, reserve


logger = logging.getLogger(__name__)


class Lane(NamedTuple):
    """
    How many goals with a deadline within the horizon to pursue at once.
    """
    threads: int
    deadline_horizon: datetime.timedelta | None = None


class WorkHangs(Exception):
    """
    The process should exit, because nothing else can interrupt a thread.
    """


def worker(
    lanes: Sequence[Lane] = (Lane(1),),
    stop_event: Event | None = None,
    max_progress_count: float = float('inf'),
    once: bool = False,
    stop_timeout_seconds: float = float('inf'),
    poll_seconds: float = 1,
) -> None:
    """
    Pursue goals until stopped, or until nothing can be done now if `once` is set.
    A stopped worker gives back goals it can't finish within `stop_timeout_seconds`.
    When some work is overdue, the worker stops as if it was told to, and raises WorkHangs.
    That work can be still running in its thread afterwards.
    """
    if stop_event is None:
        stop_event = Event()
    # The most restricted lanes choose first, leaving goals they can't pursue to others.
    lanes = sorted(lanes, key=lambda lane: lane.deadline_horizon or datetime.timedelta.max)
    working: dict[Future[Handler], tuple[Attempt, Lane]] = {}
    started_count = 0
    transitions_at = time.monotonic()
    give_back_at = float('inf')
    work_hangs = False

    def is_stopping() -> bool:
        return stop_event.is_set() or started_count >= max_progress_count

    logger.info('Worker started')
    executor = create_executor(sum(lane.threads for lane in lanes))
    try:
        while True:
            if is_stopping() and not working:
                break

            if stop_event.is_set():
                give_back_at = min(give_back_at, time.monotonic() + stop_timeout_seconds)

            did_something = False
            try:
                # First, because finished work would be lost without a database.
                ensure_connected()
                for future, (attempt, _) in list(working.items()):
                    if not future.done() and not attempt.is_overdue():
                        continue
                    if not future.done():
                        logger.error(
                            'Work on goal %s (%s) is overdue and probably hangs. Stopping the worker',
                            attempt.progress.goal.id, attempt.progress.goal.handler,
                        )
                        work_hangs = True
                        stop_event.set()
                    del working[future]
                    attempt.finish(future)
                    did_something = True

                if time.monotonic() >= give_back_at:
                    while working:
                        _, (attempt, _) = working.popitem()
                        attempt.give_back()

                # Start one goal at a time, so that finished ones don't wait.
                for lane in lanes if not is_stopping() else ():
                    if sum(used is lane for _, used in working.values()) >= lane.threads:
                        continue
                    progress = reserve(lane.deadline_horizon)
                    if progress is not None:
                        started_count += 1
                        attempt = Attempt(progress)
                        if attempt.prepare():
                            working[attempt.work(executor)] = (attempt, lane)
                        did_something = True
                        break

                # When busy, don't look for transitions after each goal.
                if not did_something or time.monotonic() - transitions_at > poll_seconds:
                    transitions_at = time.monotonic()
                    did_something = handle_transitions() > 0 or did_something
            except Error:
                if once and not working:
                    raise  # Exiting quietly would look like there was nothing to do.
                logger.exception('Database error, trying again soon')
                did_something = False
                time.sleep(1)

            if did_something:
                continue
            if working:
                wait(working, timeout=poll_seconds, return_when=FIRST_COMPLETED)
            elif once:
                break
            else:
                stop_event.wait(poll_seconds)
    finally:
        executor.shutdown(wait=False)  # Nobody needs results of what still runs.
    logger.info('Worker exiting')
    if work_hangs:
        raise WorkHangs


def create_executor(max_workers: int) -> Executor:
    path = getattr(settings, 'GOALS_EXECUTOR', None)
    factory: Callable[..., Executor] = ThreadPoolExecutor if path is None else import_string(path)
    return factory(max_workers=max_workers)


def ensure_connected() -> None:
    """
    Raises an error if the database of goals is not available.
    """
    for any_connection in connections.all(initialized_only=True):
        if (
            any_connection.connection is not None and
            not any_connection.in_atomic_block and
            not any_connection.is_usable()
        ):
            any_connection.close()  # Django opens it again when it's used.
    connection.ensure_connection()


def handle_transitions() -> int:
    """
    Do everything there is to do with goals except pursuing them.
    """
    return sum([
        handle_expired_reservation(),
        handle_waiting_for_date(),
        handle_waiting_for_preconditions(),
        handle_waiting_for_failed_preconditions(),
        handle_unblocked_goals(),
        handle_deadline_propagation(),
        remove_old_goals(),
    ])
