"""
An attempt to achieve a goal is a reservation and three steps:

1. Handler.prepare() reads, in a transaction,
2. Handler.work() does slow things, without the database,
3. Handler.finish() writes, in a transaction.

An attempt ends with the first step that gives an outcome or raises. Functions are only the last one.

A reservation is an unfinished GoalProgress. It expires soon, unless the worker keeps renewing it.
Both transactions check that it's still there, and move the goal to its next state when the attempt ends.
Goals of workers that stopped renewing are taken back by handle_expired_reservations().
"""
import contextlib
import datetime
import logging
import time
from concurrent.futures import Executor, Future
from contextvars import copy_context
from functools import partial
from typing import Callable, Iterable, Iterator, NoReturn, cast

from django.conf import settings
from django.db import connection, connections, models, transaction
from django.utils import timezone
from django.utils.module_loading import import_string

from .middleware import middleware
from .models import (
    AllDone, Failed, Goal, GoalProgress, GoalState, Handler, Outcome,
    PreconditionFailureBehavior, PreconditionsMode, RetryMeLater,
    RetryMeLaterException, add_precondition_goals, current_goal,
    mark_as_failed,
)
from .notifications import notify_goal_progress


logger = logging.getLogger(__name__)


class Misuse(Exception):
    """
    A handler does something it should not do.
    """


# durable, because a reservation protects nothing until it's committed
@transaction.atomic(durable=True)
def reserve(deadline_horizon: datetime.timedelta | None = None) -> GoalProgress | None:
    """
    Reserve a goal waiting for a worker, if there is one. The caller must make an Attempt right away.
    """
    now = timezone.now()
    qs = Goal.objects.filter(state=GoalState.WAITING_FOR_WORKER).order_by('deadline')
    if deadline_horizon is not None:
        qs = qs.filter(deadline__lte=now + deadline_horizon)
    goal = qs.select_for_update(skip_locked=True, no_key=True).first()
    if goal is None:
        return None
    check_consistency(goal)
    goal.state = GoalState.WORKING
    goal.save(update_fields=['state'])
    return goal.progress.create(success=None, expires_at=now + get_reservation_time())


def renew_reservations(attempts: 'Iterable[Attempt]') -> None:
    """
    Also those that expired, if nobody took the goal yet.
    """
    GoalProgress.objects.filter(
        id__in=[attempt.progress.id for attempt in attempts],
        success__isnull=True,
    ).update(expires_at=timezone.now() + get_reservation_time())


def get_reservation_time() -> datetime.timedelta:
    return datetime.timedelta(seconds=getattr(settings, 'GOALS_RESERVATION_SECONDS', 60))


class Attempt:
    """
    An attempt to achieve a reserved goal.
    Call prepare(), and if it tells to go on, work() and finish().
    """
    def __init__(self, progress: GoalProgress) -> None:
        # With its goal, as they were when reserved, and then as they were left by the attempt.
        self.progress = progress
        # The worker switches between attempts, so each has its own context.
        self.context = copy_context()
        self.context.run(current_goal.set, progress.goal)
        self.middleware = middleware('GOALS_MIDDLEWARE', self)
        self.context.run(self.middleware.__enter__)

    def prepare(self) -> bool:
        """
        Returns whether to go on.
        """
        def call_prepare(progress: GoalProgress) -> Outcome | None:
            goal = progress.goal
            handler = import_string(goal.handler)
            instructions = goal.instructions or {}
            args, kwargs = instructions.get('args', ()), instructions.get('kwargs', {})
            if not (isinstance(handler, type) and issubclass(handler, Handler)):
                # There is nothing to prepare for, so it's already the last step.
                function = cast(Callable[..., Outcome], handler)
                return require_outcome(goal, function(goal, *args, **kwargs))
            self.handler = handler(progress)
            with read_only():
                outcome = self.handler.prepare(*args, **kwargs)
            time_limit = self.handler.work_time_limit
            if time_limit is None:
                time_limit = datetime.timedelta(seconds=getattr(settings, 'GOALS_WORK_TIME_LIMIT_SECONDS', 10 * 60))
            self.overdue_at = time.monotonic() + time_limit.total_seconds()
            return outcome

        logger.info('Just about to pursue goal %s: %s', self.progress.goal.id, self.progress.goal.handler)
        return self._step(call_prepare)

    def work(self, executor: Executor) -> Future[Handler]:
        # in the context, so that monitoring can follow it to another thread
        return self.context.run(executor.submit, run_work, self.handler)

    def is_overdue(self) -> bool:
        return time.monotonic() >= self.overdue_at

    def finish(self, work: Future[Handler]) -> None:
        """
        Call it when the work is done or overdue. Work which isn't done is a failure like any other.
        """
        def call_finish(progress: GoalProgress) -> Outcome:
            # The same handler, or its copy if the work was done in another process.
            handler = work.result(timeout=0)
            handler.progress = progress
            return require_outcome(progress.goal, handler.finish())

        self._step(call_finish)

    def give_back(self) -> None:
        """
        End the attempt without waiting for the work, so that another worker can start over.
        """
        self._step(lambda progress: RetryMeLater(precondition_goals=None, message='Worker was stopped'))

    def _step(self, method: Callable[[GoalProgress], Outcome | None]) -> bool:
        """
        Call a method of the handler in a transaction. Returns whether to go on.
        """
        go_on = False
        try:
            go_on = self._transaction(partial(get_outcome, method))
        except (Exception, SystemExit):  # pylint: disable=broad-except
            # in the context, so that monitoring can tell attempts apart
            self.context.run(logger.exception, 'Goal %s failed', self.progress.goal.id)
            self._transaction(lambda progress: Failed())
        finally:
            if not go_on:
                self.context.run(self.middleware.__exit__, None, None, None)
        return go_on

    @transaction.atomic(durable=True)
    def _transaction(self, method: Callable[[GoalProgress], Outcome | None]) -> bool:
        progress = lock_unfinished(GoalProgress.objects.filter(id=self.progress.id))
        if progress is None:
            logger.error(
                'Goal %s (%s) was taken from us, so its result is lost. '
                'Either it was blocked, deleted or given back, or its reservation expired.',
                self.progress.goal.id, self.progress.goal.handler,
            )
            return False

        outcome = self.context.run(method, progress)
        if outcome is None:
            return True
        if isinstance(outcome, RetryMeLater):
            # Was a precondition achieved during the attempt? Possibly after the handler checked it.
            woken_up = progress.goal.waiting_for_count < self.progress.goal.waiting_for_count
            add_precondition_goals(progress.goal, outcome.precondition_goals, woken_up)
        conclude(progress, outcome)
        self.progress = progress
        return False


def lock_unfinished(progresses: 'models.QuerySet[GoalProgress]', skip_locked: bool = False) -> GoalProgress | None:
    """
    Get one of unfinished progresses, with its goal locked.
    """
    progresses = progresses.filter(success__isnull=True)
    goal = Goal.objects.filter(
        id__in=progresses.values('goal'),
    ).select_for_update(
        skip_locked=skip_locked,
        no_key=True,
    ).first()
    # Look again, because it could have been finished before we locked the goal.
    return progresses.filter(goal=goal).select_related('goal').first() if goal else None


def get_outcome(method: Callable[[GoalProgress], Outcome | None], progress: GoalProgress) -> Outcome | None:
    with warn_if_slow(progress.goal):
        try:
            outcome = method(progress)
        except RetryMeLaterException as e:
            return e
    return None if outcome is None else require_outcome(progress.goal, outcome)


def require_outcome(goal: Goal, outcome: object) -> Outcome:
    if not isinstance(outcome, (AllDone, RetryMeLater, Failed)):
        raise Misuse(f'Handler {goal.handler} must return AllDone(), RetryMeLater() or Failed(), not {outcome!r}')
    return outcome


@contextlib.contextmanager
def read_only() -> Iterator[None]:
    """
    Make Postgres refuse writes and row locks in a part of a transaction.
    """
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute('SET TRANSACTION READ ONLY')  # until the end of the savepoint
        yield


def run_work(handler: Handler) -> Handler:
    """
    Runs in the executor. Returns the handler, because in another process it's a copy.
    """
    # Connections belong to threads, so these are not the ones used by the worker.
    for any_connection in connections.all():
        setattr(any_connection, 'connect', refuse_to_connect)
    current_goal.set(handler.goal)
    result: object = handler.work()
    if result is not None:
        raise Misuse(f'{type(handler).__name__}.work() returned something. Keep it in an attribute instead.')
    return handler


def refuse_to_connect() -> NoReturn:
    raise Misuse('Handler.work() used the database. Do it in prepare() or finish().')


@contextlib.contextmanager
def warn_if_slow(goal: Goal) -> Iterator[None]:
    start_time = time.monotonic()
    yield
    duration = time.monotonic() - start_time
    if duration > getattr(settings, 'GOALS_TRANSACTION_WARNING_SECONDS', 1):
        logger.warning(
            'Handler %s of goal %s took %.1f s in a transaction, and the worker did nothing else then. '
            'Do slow things in Handler.work().',
            goal.handler, goal.id, duration,
        )


def check_consistency(goal: Goal) -> None:
    if timezone.now() < goal.precondition_date:
        logger.warning('Precondition date bug in goal %s. Precondition date is in the future', goal.id)
    if (
        goal.preconditions_mode == PreconditionsMode.ALL and
        goal.waiting_for_count != 0
    ):
        logger.warning('Waiting-for bug in goal %s. Expected 0, got %s', goal.id, goal.waiting_for_count)
    if (
        goal.preconditions_mode == PreconditionsMode.ANY and
        goal.waiting_for_count > 0
    ):
        logger.warning('Waiting-for (ANY mode) bug in goal %s. Expected 0 or less, got %s', goal.id, goal.waiting_for_count)
    if goal.waiting_for_failed_count < 0:
        logger.warning('Waiting-for-failed bug in goal %s. Expected 0 or more, got %s', goal.id, goal.waiting_for_failed_count)
    if (
        goal.precondition_failure_behavior == PreconditionFailureBehavior.BLOCK and
        goal.waiting_for_failed_count != 0
    ):
        logger.warning('Waiting-for-failed (BLOCK mode) bug in goal %s. Expected 0, got %s', goal.id, goal.waiting_for_failed_count)


def conclude(progress: GoalProgress, outcome: Outcome) -> None:
    """
    Finish an attempt and move the goal to its next state.
    You must be in a transaction and have a lock on the goal.
    """
    goal = progress.goal
    progress.success = not isinstance(outcome, Failed)
    progress.time_taken = timezone.now() - progress.created_at
    progress.message = outcome.message
    progress.save(update_fields=['success', 'time_taken', 'message'])

    goal.state = GoalState.WAITING_FOR_DATE
    if isinstance(outcome, AllDone):
        logger.info('Goal %s was achieved', goal.id)
        goal.state = GoalState.ACHIEVED
    elif isinstance(outcome, RetryMeLater):
        logger.info('Goal %s needs to be retried later. Message: %s', goal.id, outcome.message)
        if outcome.precondition_date is not None:
            goal.precondition_date = max(goal.precondition_date, outcome.precondition_date)
    else:
        logger.info('Attempt to achieve goal %s failed. Message: %s', goal.id, outcome.message)
        retry_strategy = import_string(getattr(
            settings, 'GOALS_RETRY_STRATEGY', 'django_goals.retries.exponential_backoff',
        ))
        retry_delay = retry_strategy(goal)
        if retry_delay is None:
            goal.state = GoalState.GIVEN_UP
        else:
            goal.precondition_date = timezone.now() + retry_delay

    max_progress_count = getattr(settings, 'GOALS_MAX_PROGRESS_COUNT', 100)
    if (
        max_progress_count is not None and
        goal.state != GoalState.ACHIEVED and
        goal.progress.count() >= max_progress_count
    ):
        logger.warning('Goal %s reached max progress count, giving up', goal.id)
        goal.state = GoalState.GIVEN_UP

    goal.save(update_fields=['state', 'precondition_date'])

    # update waiting-for counters in dependent goals
    if goal.state == GoalState.ACHIEVED:
        Goal.objects.filter(
            precondition_goals=goal,
        ).update(
            waiting_for_count=models.F('waiting_for_count') - 1,
            waiting_for_not_achieved_count=models.F('waiting_for_not_achieved_count') - 1,
        )
    elif goal.state == GoalState.GIVEN_UP:
        mark_as_failed([goal.id], target_state=GoalState.GIVEN_UP)

    notify_goal_progress(goal.id, goal.state)


def handle_expired_reservations(now: datetime.datetime | None = None, batch_size: int = 100) -> int:
    """
    Take goals back from workers that died or hang. It counts as a failure,
    so goals that kill workers are given up like any others.
    """
    if now is None:
        now = timezone.now()
    count = 0
    while count < batch_size and _handle_expired_reservation(now):
        count += 1
    return count


# one at a time, not to hold locks of many goals
@transaction.atomic
def _handle_expired_reservation(now: datetime.datetime) -> bool:
    progress = lock_unfinished(GoalProgress.objects.filter(expires_at__lte=now), skip_locked=True)
    if progress is None:
        return False
    logger.error(
        'Reservation of goal %s (%s) expired. Its worker died, hangs or lost its connection',
        progress.goal.id, progress.goal.handler,
    )
    conclude(progress, Failed('Worker died or stopped responding'))
    return True
