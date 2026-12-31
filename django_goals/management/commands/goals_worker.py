import atexit
import contextlib
import logging
import multiprocessing
import os
import re
import signal
import sys
import threading
from argparse import ArgumentParser, ArgumentTypeError
from datetime import timedelta
from typing import Any, Callable, Iterator, NoReturn

from django.core.management.base import BaseCommand
from django.utils import timezone

from django_goals.worker import Lane, WorkHangs, worker


logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Run the worker'

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument(
            '--threads',
            action='append',  # This allows multiple instances of --threads
            type=parse_lane,
            help='Number of threads and optional deadline horizon (e.g., "3", "2:30m")',
        )
        parser.add_argument(
            '--max-progress-count',
            type=int,
            default=float('inf'),
            help='Exit after pursuing this many goals',
        )
        parser.add_argument(
            '--once',
            action='store_true',
            help='Exit when no work is available',
        )
        parser.add_argument(
            '--stop-timeout-seconds',
            type=float,
            default=float('inf'),
            help='When stopped, give back goals not finished in this time',
        )
        parser.add_argument(
            '--poll-seconds',
            type=float,
            default=1,
            help='How often to look for goals when there are none',
        )

    def handle(  # type: ignore
        self, *args, threads: list[Lane] | None, max_progress_count: float, once: bool,
        stop_timeout_seconds: float, poll_seconds: float, **options,
    ) -> None:
        status = 0
        with stop_signal_handler() as stop_event:
            try:
                worker(
                    lanes=threads or [Lane(1)],
                    stop_event=stop_event,
                    max_progress_count=max_progress_count,
                    once=once,
                    stop_timeout_seconds=stop_timeout_seconds,
                    poll_seconds=poll_seconds,
                )
            except WorkHangs:
                status = 1
            if stop_event.is_set():
                exit_now(status)


def exit_now(status: int) -> NoReturn:
    """
    Exit like Python does, but without waiting for threads and processes with interrupted work.
    """
    for process in multiprocessing.active_children():
        process.kill()
    # For example, Sentry sends errors then. There is no public way to call it.
    atexit._run_exitfuncs()  # pylint: disable=protected-access
    sys.stdout.flush()
    os._exit(status)


def parse_lane(spec: str) -> Lane:
    """
    Parse "N" or "N:HORIZON", where the horizon is like "30m", "2h", "1d" or "none".
    """
    match = re.fullmatch(r'(\d+)(?::(?:(\d+)([smhdw])|none))?', spec.lower())
    if not match or int(match[1]) == 0:
        raise ArgumentTypeError(f"'{spec}' is not like '3', '2:30m', '2:1d' or '2:none'")
    count, value, unit = match.groups()
    if value is None:
        return Lane(int(count))
    units = {
        's': 'seconds',
        'm': 'minutes',
        'h': 'hours',
        'd': 'days',
        'w': 'weeks',
    }
    try:
        horizon = timedelta(**{units[unit]: int(value)})
        timezone.now() + horizon  # That's what the worker does with it.
    except OverflowError as e:
        raise ArgumentTypeError(f"The horizon in '{spec}' is too long, use 'none' instead") from e
    return Lane(int(count), horizon)


@contextlib.contextmanager
def stop_signal_handler() -> Iterator[threading.Event]:
    stop_event = threading.Event()

    def handler(signum: int, frame: Any) -> None:
        signal_str = signal.Signals(signum).name
        logger.info('Received signal %s, stopping', signal_str)
        stop_event.set()

    with (
        set_signal_handler(signal.SIGINT, handler),
        set_signal_handler(signal.SIGTERM, handler),
    ):
        yield stop_event


@contextlib.contextmanager
def set_signal_handler(signum: int, handler: Callable[[int, Any], None]) -> Iterator[None]:
    old_handler = signal.signal(signum, handler)
    try:
        yield
    finally:
        signal.signal(signum, old_handler)
