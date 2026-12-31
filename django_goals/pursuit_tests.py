import datetime
import os
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import NoReturn
from unittest import mock

import psycopg
import pytest
from django.db import OperationalError, connection, transaction
from django.utils import timezone

from .factories import GoalFactory, is_ready
from .models import (
    AllDone, AnyHandler, Failed, Goal, GoalProgress, GoalState, Handler,
    Outcome, PreconditionFailureBehavior, PreconditionsMode, RetryMeLater,
    RetryMeLaterException, block_goal, handle_waiting_for_preconditions,
    schedule, unblock_retry_goal,
)
from .pursuit import (
    Attempt, handle_expired_reservations, lock_unfinished, renew_reservations,
    reserve,
)
from .retries import exponential_backoff
from .worker import Lane, ensure_connected, worker


@pytest.mark.django_db
@pytest.mark.parametrize('goal', [
    {'state': GoalState.WAITING_FOR_DATE},
    {'state': GoalState.WAITING_FOR_PRECONDITIONS},
    {'state': GoalState.WAITING_FOR_WORKER},
    {'state': GoalState.ACHIEVED},
    {'state': GoalState.GIVEN_UP},
], indirect=True)
def test_reserve_only_waiting_for_worker(goal: Goal) -> None:
    progress = reserve()
    assert (progress is not None) is (goal.state == GoalState.WAITING_FOR_WORKER)


@pytest.mark.django_db
@pytest.mark.parametrize('goal', [{
    'state': GoalState.WAITING_FOR_WORKER,
    'handler': 'os.path.join',
    'instructions': {
        'args': [1, 2],
        'kwargs': {'a': 'b'},
    },
}], indirect=True)
def test_pursue_success(goal: Goal) -> None:
    dependent_goal = GoalFactory.create(
        waiting_for_not_achieved_count=42,
        precondition_goals=[goal],
    )

    with mock.patch('os.path.join') as func:
        func.return_value = AllDone()
        worker(max_progress_count=1)

    assert func.call_count == 1
    assert func.call_args == mock.call(goal, 1, 2, a='b')

    goal.refresh_from_db()
    assert goal.state == GoalState.ACHIEVED

    progress = goal.progress.get()
    assert progress.success
    assert progress.time_taken is not None
    assert progress.time_taken > datetime.timedelta(0)

    # dependent goal is updated
    dependent_goal.refresh_from_db()
    assert dependent_goal.waiting_for_not_achieved_count == 41


@pytest.mark.django_db
@pytest.mark.parametrize('goal', [{
    'state': GoalState.WAITING_FOR_WORKER,
    'handler': 'os.path.join',
    'precondition_date': timezone.now() - datetime.timedelta(days=1),
}], indirect=True)
def test_pursue_failure(goal: Goal) -> None:
    now = timezone.now()
    with mock.patch('os.path.join') as handler:
        handler.side_effect = Exception
        worker(max_progress_count=1)

    goal.refresh_from_db()
    assert goal.state == GoalState.WAITING_FOR_DATE
    assert goal.precondition_date > now

    progress = goal.progress.get()
    assert not progress.success


@pytest.mark.django_db
@pytest.mark.parametrize('goal', [{
    'state': GoalState.WAITING_FOR_WORKER,
    'handler': 'os.path.join',
}], indirect=True)
def test_pursue_retry(goal: Goal) -> None:
    other_goals = GoalFactory.create_batch(2, state=GoalState.WAITING_FOR_WORKER)
    failed_goals = GoalFactory.create_batch(1, state=GoalState.GIVEN_UP)
    precondition_date = timezone.now() + datetime.timedelta(days=1)
    with mock.patch('os.path.join') as handler:
        handler.return_value = RetryMeLater(
            precondition_date=precondition_date,
            precondition_goals=other_goals + failed_goals,
        )
        worker(max_progress_count=1)

    goal.refresh_from_db()
    assert goal.state == GoalState.WAITING_FOR_DATE
    assert goal.precondition_date == precondition_date
    assert set(goal.precondition_goals.all()) == set(other_goals + failed_goals)
    assert goal.waiting_for_not_achieved_count == 3
    assert goal.waiting_for_failed_count == 1

    progress = goal.progress.get()
    assert progress.success


@pytest.mark.django_db
@pytest.mark.parametrize('goal', [{
    'state': GoalState.WAITING_FOR_WORKER,
    'handler': 'os.path.join',
}], indirect=True)
@pytest.mark.parametrize('already_present', [True, False])
def test_pursue_retry_precond_already_present(goal: Goal, already_present: bool) -> None:
    precondition_goal = GoalFactory.create(state=GoalState.ACHIEVED)
    if already_present:
        goal.precondition_goals.add(precondition_goal)
    with mock.patch('os.path.join') as handler:
        handler.return_value = RetryMeLater(
            precondition_goals=[precondition_goal],
        )
        worker(max_progress_count=1)

    goal.refresh_from_db()
    assert goal.state == GoalState.WAITING_FOR_DATE
    assert goal.precondition_goals.get() == precondition_goal
    assert is_ready(goal)


@pytest.mark.django_db
@pytest.mark.parametrize('goal', [{
    'state': GoalState.WAITING_FOR_WORKER,
    'handler': 'os.path.join',
}], indirect=True)
def test_pursue_retry_by_exception(goal: Goal) -> None:
    precondition_date = timezone.now() + datetime.timedelta(days=1)
    with mock.patch('os.path.join') as handler:
        handler.side_effect = RetryMeLaterException(
            precondition_date=precondition_date,
            message='asdf',
        )
        worker(max_progress_count=1)

    goal.refresh_from_db()
    assert goal.state == GoalState.WAITING_FOR_DATE
    assert goal.precondition_date == precondition_date

    progress = goal.progress.get()
    assert progress.success
    assert progress.message == 'asdf'


@pytest.mark.django_db
@pytest.mark.parametrize('goal', [{
    'state': GoalState.WAITING_FOR_WORKER,
    'handler': 'os.path.join',
    'preconditions_mode': PreconditionsMode.ANY,
    'woken_up': True,
    'waiting_for_not_achieved_count': 1,
}], indirect=True)
@pytest.mark.parametrize(
    ('precondition_goals', 'expected_ready'),
    [
        ([], False),
        (None, True),  # means "retry immediately"
    ],
)
def test_pursue_any_mode_retry(goal: Goal, precondition_goals: list[Goal] | None, expected_ready: bool) -> None:
    """
    In ANY preconditions mode, we should wait
    even if RetryMeLater does not contain any new goals.
    """
    achieved_precond = GoalFactory.create(state=GoalState.ACHIEVED)
    waiting_precond = GoalFactory.create(state=GoalState.WAITING_FOR_DATE)
    goal.precondition_goals.add(achieved_precond, waiting_precond)

    with mock.patch('os.path.join') as handler:
        handler.return_value = RetryMeLater(precondition_goals=precondition_goals)
        worker(max_progress_count=1)

    goal.refresh_from_db()
    assert goal.state == GoalState.WAITING_FOR_DATE
    assert is_ready(goal) == expected_ready
    assert goal.waiting_for_not_achieved_count == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('precond_state', 'expected_ready'),
    [
        (GoalState.ACHIEVED, True),
        (GoalState.WAITING_FOR_DATE, False),
    ],
)
def test_pursue_any_mode_retry_without_goals(precond_state: GoalState, expected_ready: bool) -> None:
    """
    In ANY mode, retry with precondition_goals=[] should wait for any not-achieved precondition.
    If all preconditions are achieved, we retry immediately.
    """
    precond = GoalFactory.create(state=precond_state)
    goal = GoalFactory.create(
        state=GoalState.WAITING_FOR_WORKER,
        handler='os.path.join',
        preconditions_mode=PreconditionsMode.ANY,
        woken_up=True,
        waiting_for_not_achieved_count=1 if precond_state == GoalState.WAITING_FOR_DATE else 0,
    )
    goal.precondition_goals.add(precond)

    with mock.patch('os.path.join') as handler:
        handler.return_value = RetryMeLater(precondition_goals=[])
        worker(max_progress_count=1)

    goal.refresh_from_db()
    assert goal.state == GoalState.WAITING_FOR_DATE
    assert is_ready(goal) == expected_ready


@pytest.mark.django_db
@pytest.mark.parametrize('goal', [{
    'state': GoalState.WAITING_FOR_WORKER,
    'handler': 'os.path.join',
    'preconditions_mode': PreconditionsMode.ANY,
    'woken_up': True,
    'waiting_for_not_achieved_count': 1,
}], indirect=True)
def test_pursue_any_mode_all_done(goal: Goal) -> None:
    """
    In ANY preconditions mode, we can achieve the goal even if some preconditions are not met.
    """
    achieved_precond = GoalFactory.create(state=GoalState.ACHIEVED)
    waiting_precond = GoalFactory.create(state=GoalState.WAITING_FOR_DATE)
    goal.precondition_goals.add(achieved_precond, waiting_precond)

    with mock.patch('os.path.join') as handler:
        handler.return_value = AllDone()
        worker(max_progress_count=1)

    goal.refresh_from_db()
    assert goal.state == GoalState.ACHIEVED
    assert goal.waiting_for_not_achieved_count == 1


@pytest.mark.django_db
@pytest.mark.parametrize('goal', [{
    'state': GoalState.WAITING_FOR_WORKER,
    'handler': 'os.path.join',
    'preconditions_mode': PreconditionsMode.ANY,
    'woken_up': True,
    'waiting_for_not_achieved_count': 1,
}], indirect=True)
@pytest.mark.parametrize(
    ('local_precond_state', 'expected_ready'),
    [
        (GoalState.ACHIEVED, False),
        (GoalState.WAITING_FOR_DATE, True),
    ],
)
def test_pursue_any_mode_retry_with_stale_goal_state(goal: Goal, local_precond_state: GoalState, expected_ready: bool) -> None:
    """
    In ANY preconditions mode, we retry immediately if the precondition goal was achieved during handler execution.
    """
    old_precond = GoalFactory.create(state=GoalState.WAITING_FOR_DATE)
    goal.precondition_goals.add(old_precond)

    new_precond = GoalFactory.create(state=GoalState.ACHIEVED)
    new_precond.state = local_precond_state  # simulate we have stale state

    with mock.patch('os.path.join') as handler:
        handler.return_value = RetryMeLater(precondition_goals=[new_precond])
        worker(max_progress_count=1)

    goal.refresh_from_db()
    assert goal.state == GoalState.WAITING_FOR_DATE
    assert is_ready(goal) == expected_ready
    assert goal.waiting_for_not_achieved_count == 1


@pytest.mark.django_db
def test_pursue_retry_after_failed_precond() -> None:
    """
    In PROCEED mode, an old failed precondition doesn't make us skip waiting for a new one.
    """
    failed_precond = GoalFactory.create(state=GoalState.GIVEN_UP)
    goal = schedule(
        'os.path.join',
        precondition_goals=[failed_precond],
        precondition_failure_behavior=PreconditionFailureBehavior.PROCEED,
    )
    handle_waiting_for_preconditions()
    new_precond = GoalFactory.create(state=GoalState.WAITING_FOR_DATE)

    with mock.patch('os.path.join') as handler:
        handler.return_value = RetryMeLater(precondition_goals=[new_precond])
        worker(max_progress_count=1)

    goal.refresh_from_db()
    assert goal.state == GoalState.WAITING_FOR_DATE
    assert not is_ready(goal)
    assert goal.waiting_for_failed_count == 1


@pytest.mark.django_db
@pytest.mark.parametrize('goal', [{'state': GoalState.WAITING_FOR_WORKER, 'handler': 'os.path.join'}], indirect=True)
def test_pursue_max_progress_exceeded(goal: Goal, settings: object) -> None:
    dependent_goal = GoalFactory.create(
        waiting_for_failed_count=122,
        precondition_goals=[goal],
    )

    settings.GOALS_MAX_PROGRESS_COUNT = 1  # type: ignore[attr-defined]
    with mock.patch('os.path.join') as handler:
        handler.return_value = RetryMeLater()
        worker(max_progress_count=1)
    goal.refresh_from_db()
    assert goal.state == GoalState.GIVEN_UP
    assert goal.progress.count() == 1

    # dependent goal is updated
    dependent_goal.refresh_from_db()
    assert dependent_goal.waiting_for_failed_count == 123


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('goal', 'expected_state'),
    [
        ({
            'state': GoalState.WAITING_FOR_PRECONDITIONS,
        }, GoalState.WAITING_FOR_WORKER),
        ({
            'state': GoalState.WAITING_FOR_PRECONDITIONS,
            'waiting_for_not_achieved_count': 1,
        }, GoalState.WAITING_FOR_PRECONDITIONS),
        ({
            'state': GoalState.WAITING_FOR_PRECONDITIONS,
            'waiting_for_not_achieved_count': -1,
        }, GoalState.WAITING_FOR_WORKER),
        ({
            'state': GoalState.WAITING_FOR_DATE,
        }, GoalState.WAITING_FOR_DATE),
    ],
    indirect=['goal'],
)
def test_handle_waiting_for_preconditions(goal: Goal, expected_state: GoalState) -> None:
    handle_waiting_for_preconditions()

    goal.refresh_from_db()
    assert goal.state == expected_state


# Misuse and concurrency


def create_goal(**kwargs: object) -> Goal:
    return GoalFactory.create(state=GoalState.WAITING_FOR_WORKER, handler='os.path.join', **kwargs)


class Double(Handler):
    """ Does everything right. """
    def prepare(self, number: int = 1) -> Outcome | None:
        assert Goal.objects.get(id=self.goal.id) == self.goal
        assert self.goal.progress.get(success__isnull=True) == self.progress
        self.number = number
        return None

    def work(self) -> None:
        self.doubled = 2 * self.number

    def finish(self) -> Outcome:
        assert self.goal.state == GoalState.WORKING
        assert self.goal.progress.get(success__isnull=True) == self.progress
        GoalFactory.create(state=GoalState.BLOCKED, handler=f'finished {self.doubled}')
        return AllDone(message='done')


def get_written(goal: Goal) -> set[str]:
    return set(Goal.objects.exclude(id=goal.id).values_list('handler', flat=True))


@pytest.mark.parametrize('real_transactions', [
    pytest.param(False, marks=pytest.mark.django_db),
    pytest.param(True, marks=pytest.mark.django_db(transaction=True)),
])
def test_handler_class(real_transactions: bool) -> None:
    goal = schedule(Double, args=[21])
    worker(once=True)
    goal.refresh_from_db()
    assert goal.state == GoalState.ACHIEVED
    assert goal.progress.get().message == 'done'
    assert get_written(goal) == {'finished 42'}


class NothingToDo(Double):
    def prepare(self, number: int = 1) -> Outcome:
        return AllDone()

    def work(self) -> None:
        raise Exception('Should not be called')


class RetryInPrepare(NothingToDo):
    def prepare(self, number: int = 1) -> Outcome:
        raise RetryMeLaterException(message='asdf')


class RetryInFinish(Double):
    def finish(self) -> Outcome:
        raise RetryMeLaterException(message='asdf')


@pytest.mark.django_db
@pytest.mark.parametrize(('handler', 'expected_message'), [
    (NothingToDo, ''),
    (RetryInPrepare, 'asdf'),
    (RetryInFinish, 'asdf'),
])
def test_early_and_retry_outcomes(handler: type[Handler], expected_message: str) -> None:
    goal = schedule(handler)
    worker(max_progress_count=1)
    progress = goal.progress.get()
    assert progress.success
    assert progress.message == expected_message


class WriteInPrepare(Double):
    def prepare(self, number: int = 1) -> Outcome | None:
        schedule('other', blocked=True)
        return super().prepare(number)


class LockInPrepare(Double):
    def prepare(self, number: int = 1) -> Outcome | None:
        Goal.objects.select_for_update().get(id=self.goal.id)
        return super().prepare(number)


class FailInWork(Double):
    def work(self) -> None:
        raise Exception('Too bad')


class FailInFinish(Double):
    def finish(self) -> Outcome:
        super().finish()
        raise Exception('Too bad')


class DatabaseInWork(Double):
    def work(self) -> None:
        Goal.objects.exists()


class ResultOfPrepare(Double):
    def prepare(self, number: int = 1) -> Outcome | None:
        super().prepare(number)
        return number  # type: ignore[return-value]


class ResultOfWork(Double):
    def work(self) -> None:
        return 2 * self.number  # type: ignore[return-value]


class NoOutcome(Double):
    def finish(self) -> Outcome:
        super().finish()
        return None  # type: ignore[return-value]


class NoFinish(Handler):
    def work(self) -> None:
        pass


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(('handler', 'expected_error'), [
    (NoFinish, "abstract method 'finish'"),  # before doing the work
    (WriteInPrepare, 'cannot execute INSERT in a read-only transaction'),
    (LockInPrepare, 'cannot execute SELECT FOR UPDATE in a read-only transaction'),
    (FailInWork, 'Too bad'),
    (FailInFinish, 'Too bad'),
    (DatabaseInWork, 'used the database'),
    (ResultOfPrepare, 'must return AllDone()'),
    (ResultOfWork, 'Keep it in an attribute'),
    (NoOutcome, 'must return AllDone()'),
])
def test_failures(handler: type[Handler], expected_error: str, caplog: pytest.LogCaptureFixture) -> None:
    goal = schedule(handler)
    worker(max_progress_count=1)
    goal.refresh_from_db()
    assert goal.state == GoalState.WAITING_FOR_DATE
    assert not goal.progress.get().success
    assert get_written(goal) == set()
    assert expected_error in caplog.text


class SaveFailure(Double):
    def finish(self) -> Outcome:
        super().finish()
        return Failed(message='Too bad')


@pytest.mark.django_db
def test_failed_outcome() -> None:
    """ It's a failure, but unlike after an exception, what the handler wrote is saved. """
    goal = schedule(SaveFailure)
    worker(max_progress_count=1)
    progress = goal.progress.get()
    assert progress.success is False
    assert progress.message == 'Too bad'
    assert get_written(goal) == {'finished 2'}


class Meet(Handler):
    barrier = threading.Barrier(11)

    def work(self) -> None:
        self.barrier.wait(10)
        self.barrier.wait(10)

    def finish(self) -> Outcome:
        return AllDone()


def test_single_connection(transactional_db: None) -> None:
    """ However many goals are pursued at once. """
    for _ in range(10):
        schedule(Meet)

    def count_connections() -> None:
        Meet.barrier.wait(10)  # all goals are being worked on
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT count(*) FROM pg_stat_activity '
                'WHERE datname = current_database() AND pid <> pg_backend_pid()',
            )
            counts.append(cursor.fetchone()[0])
        connection.close()
        Meet.barrier.wait(10)

    counts: list[int] = []
    counter = threading.Thread(target=count_connections)
    counter.start()
    worker(lanes=[Lane(10)], once=True)
    counter.join()
    assert counts == [1]
    assert Goal.objects.filter(state=GoalState.ACHIEVED).count() == 10


class SlowWork(Double):
    def work(self) -> None:
        time.sleep(0.2)
        super().work()


class SlowFinish(Double):
    def finish(self) -> Outcome:
        time.sleep(0.2)
        return super().finish()


@pytest.mark.django_db
@pytest.mark.parametrize(('handler', 'expect_warning'), [(SlowWork, False), (SlowFinish, True)])
def test_slow_transaction(settings: object, caplog: pytest.LogCaptureFixture, handler: type[Handler], expect_warning: bool) -> None:
    settings.GOALS_TRANSACTION_WARNING_SECONDS = 0.1  # type: ignore[attr-defined]
    goal = schedule(handler)
    worker(max_progress_count=1)
    assert goal.progress.get().success
    assert ('Do slow things in Handler.work()' in caplog.text) is expect_warning


@pytest.mark.django_db
@pytest.mark.parametrize('result', [None, AllDone])
def test_function_without_outcome(result: object, caplog: pytest.LogCaptureFixture) -> None:
    goal = create_goal()
    with mock.patch('os.path.join', return_value=result):
        worker(max_progress_count=1)
    assert not goal.progress.get().success
    assert 'must return AllDone()' in caplog.text


@pytest.mark.django_db
def test_failure_when_ending() -> None:
    """ Not only errors of the handler itself are reported. """
    goal = create_goal()
    with (
        mock.patch('os.path.join', return_value=RetryMeLater()),
        mock.patch('django_goals.pursuit.add_precondition_goals', side_effect=Exception),
    ):
        worker(max_progress_count=1)
    assert not goal.progress.get().success


def test_reserve_in_transaction_is_refused(transactional_db: None) -> None:
    with pytest.raises(RuntimeError), transaction.atomic():
        reserve()


def start_working() -> Attempt:
    progress = reserve()
    assert progress is not None
    attempt = Attempt(progress)
    assert attempt.prepare()
    return attempt


def finish(attempt: Attempt) -> GoalProgress | None:
    with ThreadPoolExecutor() as executor:
        attempt.finish(attempt.work(executor))
    return attempt.progress if attempt.progress.success is not None else None


@pytest.mark.django_db
def test_goal_blocked_before_prepare() -> None:
    goal = schedule(Double)
    progress = reserve()
    assert progress is not None
    block_goal(goal.id)
    attempt = Attempt(progress)
    assert not attempt.prepare()
    assert attempt.progress.success is None
    assert not goal.progress.exists()


@pytest.mark.django_db
def test_goal_blocked_during_work(caplog: pytest.LogCaptureFixture) -> None:
    goal = schedule(Double)
    attempt = start_working()
    block_goal(goal.id)
    assert finish(attempt) is None
    goal.refresh_from_db()
    assert goal.state == GoalState.BLOCKED
    assert not goal.progress.exists()
    assert get_written(goal) == set()
    assert 'was taken from us' in caplog.text


class LongWork(Double):
    work_time_limit = datetime.timedelta(hours=1)


@pytest.mark.django_db
@pytest.mark.parametrize(('handler', 'minutes'), [(Double, 10), (LongWork, 60)])
def test_work_time_limit(handler: type[Handler], minutes: int) -> None:
    schedule(handler)
    attempt = start_working()
    assert attempt.overdue_at - time.monotonic() == pytest.approx(minutes * 60, abs=5)


@pytest.mark.django_db
def test_renew_reservations() -> None:
    schedule(Double)
    schedule(Double)
    renewed, abandoned = start_working(), start_working()
    now = timezone.now()
    GoalProgress.objects.update(expires_at=now)
    renew_reservations([renewed])
    assert handle_expired_reservations(now) == 1
    assert handle_expired_reservations(now + datetime.timedelta(seconds=59)) == 0
    assert finish(renewed) is not None
    assert finish(abandoned) is None


@pytest.mark.django_db
def test_late_worker_does_not_finish() -> None:
    """ A worker which lost the goal can't finish it, even though another one works on it now. """
    goal = schedule(Double)
    attempt = start_working()
    handle_expired_reservations(attempt.progress.created_at + datetime.timedelta(days=1))
    Goal.objects.filter(id=goal.id).update(state=GoalState.WAITING_FOR_WORKER)
    later_attempt = start_working()
    assert finish(attempt) is None
    assert finish(later_attempt) is not None
    goal.refresh_from_db()
    assert goal.state == GoalState.ACHIEVED


@pytest.mark.django_db
@pytest.mark.parametrize('mode', PreconditionsMode)
def test_precondition_achieved_during_work(mode: PreconditionsMode) -> None:
    """
    The handler could have missed it, so in ANY mode it must be called again.
    """
    achieved_meanwhile, waiting = GoalFactory.create_batch(2, state=GoalState.WAITING_FOR_DATE, handler='os.path.join')
    goal = GoalFactory.create(
        state=GoalState.WAITING_FOR_WORKER,
        handler=f'{__name__}.RetryInFinish',
        preconditions_mode=mode,
        woken_up=True,
        waiting_for_not_achieved_count=2,
        precondition_goals=[achieved_meanwhile, waiting],
    )
    attempt = start_working()
    Goal.objects.filter(id=achieved_meanwhile.id).update(state=GoalState.WAITING_FOR_WORKER)
    with mock.patch('os.path.join', return_value=AllDone()):
        other_progress = reserve()
        assert other_progress is not None
        assert not Attempt(other_progress).prepare()
    finish(attempt)
    goal.refresh_from_db()
    assert goal.waiting_for_not_achieved_count == 1
    assert is_ready(goal) == (mode == PreconditionsMode.ANY)


@pytest.mark.django_db
@pytest.mark.parametrize(('delay', 'expected_state'), [
    (datetime.timedelta(days=1), GoalState.WAITING_FOR_DATE),
    (None, GoalState.GIVEN_UP),
])
def test_retry_strategy(settings: object, delay: datetime.timedelta | None, expected_state: GoalState) -> None:
    settings.GOALS_RETRY_STRATEGY = 'os.path.split'  # type: ignore[attr-defined]
    goal = create_goal()
    with mock.patch('os.path.join', side_effect=Exception), mock.patch('os.path.split', return_value=delay) as strategy:
        worker(max_progress_count=1)
    assert strategy.call_args == mock.call(goal)
    goal.refresh_from_db()
    assert goal.state == expected_state
    if delay:
        assert goal.precondition_date > timezone.now() + datetime.timedelta(hours=23)


@pytest.mark.django_db
def test_exponential_backoff() -> None:
    goal = create_goal()
    delays = []
    for _ in range(4):
        goal.progress.create(success=False)
        delays.append(exponential_backoff(goal))
    for delay, base in zip(delays, [10, 20, 40]):
        assert delay is not None
        assert base <= delay.total_seconds() <= 2 * base
    assert delays[3] is None


class ScheduleAnother(SlowWork):
    def finish(self) -> Outcome:
        schedule('other', args=[str(self.goal.id)], blocked=True)
        return AllDone()


@pytest.mark.django_db
def test_attempts_have_separate_contexts() -> None:
    """ Goals scheduled by interleaved handlers inherit deadlines from the right ones. """
    goals = [
        schedule(ScheduleAnother, deadline=timezone.now() + datetime.timedelta(days=days))
        for days in range(3)
    ]
    worker(lanes=[Lane(3)], max_progress_count=3)
    for goal in goals:
        assert Goal.objects.get(handler='other', instructions__args=[str(goal.id)]).deadline == goal.deadline


class UseMemory(Double):
    def work(self) -> None:
        self.doubled = len(b'x' * 1024 * 1024 * self.number)


@pytest.mark.django_db
def test_executor(settings: object, caplog: pytest.LogCaptureFixture) -> None:
    """ Other executors can be plugged in, for example to limit memory. """
    settings.GOALS_EXECUTOR = 'example_project.executor.create_executor'  # type: ignore[attr-defined]
    small, big = [schedule(UseMemory, args=[mebibytes]) for mebibytes in [1, 1024]]
    worker(max_progress_count=2)
    assert small.progress.get().success
    # attributes set in another process got back
    assert Goal.objects.filter(handler='finished 1048576').exists()
    assert not big.progress.get().success
    assert 'MemoryError' in caplog.text


def exit_goal(goal: Goal) -> NoReturn:
    sys.exit()


class ExitInWork(Double):
    def work(self) -> None:
        sys.exit()


@pytest.mark.django_db
@pytest.mark.parametrize('handler', [exit_goal, ExitInWork])
def test_exit_does_not_stop_worker(handler: AnyHandler) -> None:
    goals = [schedule(handler), schedule(Double)]
    worker(max_progress_count=2)
    assert [goal.progress.get().success for goal in goals] == [False, True]


class LoseConnection(Double):
    def prepare(self, number: int = 1) -> Outcome | None:
        self.pid = connection.connection.info.backend_pid
        return super().prepare(number)

    def work(self) -> None:
        super().work()
        with psycopg.connect(os.environ['DATABASE_URL'], autocommit=True) as other_connection:
            other_connection.execute('SELECT pg_terminate_backend(%s)', [self.pid])


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('failures', [0, 1])
def test_connection_lost_during_work(failures: int) -> None:
    """ Work is saved when the database is available again. """
    goal = schedule(LoseConnection)
    errors: list[Exception | None] = [None] + [OperationalError()] * failures

    def flaky_ensure_connected() -> None:
        error = errors.pop(0) if errors else None
        if error:
            raise error
        ensure_connected()

    with mock.patch('django_goals.worker.ensure_connected', flaky_ensure_connected):
        worker(max_progress_count=1)
    goal.refresh_from_db()
    assert goal.state == GoalState.ACHIEVED
    assert get_written(goal) == {'finished 2'}


@pytest.mark.django_db
def test_no_false_alarms(caplog: pytest.LogCaptureFixture) -> None:
    """ Counters of a reserved goal can change. """
    precondition_goal = GoalFactory.create(state=GoalState.WAITING_FOR_DATE)
    GoalFactory.create(
        state=GoalState.WAITING_FOR_WORKER,
        handler=f'{__name__}.Double',
        preconditions_mode=PreconditionsMode.ANY,
        woken_up=True,
        waiting_for_not_achieved_count=1,
        precondition_goals=[precondition_goal],
    )
    progress = reserve()
    assert progress is not None
    block_goal(precondition_goal.id)
    assert Attempt(progress).prepare()
    assert 'bug in goal' not in caplog.text


@pytest.mark.django_db(transaction=True)
def test_progress_finished_when_waiting_for_lock() -> None:
    schedule(Double)
    progress = reserve()
    assert progress is not None
    is_locked = threading.Event()

    def finish_progress() -> None:
        with transaction.atomic():
            Goal.objects.select_for_update().get(id=progress.goal_id)
            GoalProgress.objects.update(success=False)
            is_locked.set()
            time.sleep(0.3)
        connection.close()

    thread = threading.Thread(target=finish_progress)
    thread.start()
    assert is_locked.wait(10)
    with transaction.atomic():
        assert lock_unfinished(GoalProgress.objects.all(), skip_locked=True) is None
        assert lock_unfinished(GoalProgress.objects.all()) is None
    thread.join()


@pytest.mark.django_db
def test_handler_retries_failed_precondition() -> None:
    """
    It changes counters of the goal being pursued, so they must not be overwritten by those from before.
    """
    precond = GoalFactory.create(state=GoalState.GIVEN_UP)
    goal = schedule(
        'os.path.join',
        precondition_goals=[precond],
        precondition_failure_behavior=PreconditionFailureBehavior.PROCEED,
    )
    handle_waiting_for_preconditions()

    def retry_precond(goal: Goal) -> RetryMeLater:
        unblock_retry_goal(precond.id)
        return RetryMeLater()

    with mock.patch('os.path.join', retry_precond):
        worker(max_progress_count=1)

    goal.refresh_from_db()
    assert not is_ready(goal)
    assert goal.waiting_for_not_achieved_count == 1
    assert goal.waiting_for_failed_count == 0


@pytest.mark.django_db
def test_failed_precondition_retried_during_work() -> None:
    """
    In ALL mode, a goal given back waits for it like a goal that nobody picked yet.
    """
    precond = GoalFactory.create(state=GoalState.GIVEN_UP)
    goal = schedule(
        Double,
        precondition_goals=[precond],
        precondition_failure_behavior=PreconditionFailureBehavior.PROCEED,
    )
    handle_waiting_for_preconditions()
    attempt = start_working()
    unblock_retry_goal(precond.id)
    attempt.give_back()
    goal.refresh_from_db()
    assert goal.state == GoalState.WAITING_FOR_DATE
    assert not is_ready(goal)


@pytest.mark.django_db
@pytest.mark.parametrize('ending', ['expire', 'fail', 'block'])
def test_wake_up_is_not_lost(ending: str) -> None:
    """
    An attempt that didn't get to its end has not dealt with what woke the goal up.
    """
    achieved, waiting = GoalFactory.create_batch(2, state=GoalState.WAITING_FOR_DATE)
    goal = GoalFactory.create(
        state=GoalState.WAITING_FOR_WORKER,
        handler=f'{__name__}.Double',
        preconditions_mode=PreconditionsMode.ANY,
        woken_up=True,
        waiting_for_not_achieved_count=1,
        precondition_goals=[achieved, waiting],
    )
    attempt = start_working()
    assert not is_ready(goal)
    if ending == 'expire':
        handle_expired_reservations(timezone.now() + datetime.timedelta(days=1))
    elif ending == 'fail':
        attempt.finish(failed_work())
    else:
        block_goal(goal.id)
        unblock_retry_goal(goal.id)
    goal.refresh_from_db()
    assert goal.state == GoalState.WAITING_FOR_DATE
    assert is_ready(goal)


def failed_work() -> Future[Handler]:
    work: Future[Handler] = Future()
    work.set_exception(ValueError())
    return work
