import datetime
import time
from threading import Event
from unittest import mock

import pytest
from django.db import OperationalError, connection, connections, models
from django.test import override_settings
from django.utils import timezone

from django_goals.models import (
    AllDone, Goal, GoalState, Handler, PreconditionFailureBehavior,
    PreconditionsMode, current_goal, schedule,
)
from django_goals.worker import (
    Lane, WorkHangs, ensure_connected, handle_transitions, worker,
)
from example_app.models import GoalRelatedModel

from .factories import GoalFactory, GoalProgressFactory


@pytest.mark.django_db
def test_nothing_to_do() -> None:
    assert handle_transitions() == 0
    worker(once=True)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('failure_mode', 'expected_state', 'progress_count'),
    [
        (PreconditionFailureBehavior.PROCEED, GoalState.ACHIEVED, 1),
        (PreconditionFailureBehavior.BLOCK, GoalState.NOT_GOING_TO_HAPPEN_SOON, 0),
    ],
)
@override_settings(GOALS_GIVE_UP_AT=1)
def test_proceed_at_failure_mode_do_work(failure_mode: PreconditionFailureBehavior, expected_state: GoalState, progress_count: int) -> None:
    precond = schedule(fail)
    goal = schedule(
        noop,
        precondition_goals=[precond],
        precondition_failure_behavior=failure_mode,
    )
    worker(once=True)
    precond.refresh_from_db()
    assert precond.state == GoalState.GIVEN_UP
    goal.refresh_from_db()
    assert goal.state == expected_state
    assert goal.progress.count() == progress_count


@pytest.mark.django_db
def test_once_does_not_hide_database_errors() -> None:
    with (
        mock.patch('django_goals.worker.ensure_connected', side_effect=OperationalError),
        pytest.raises(OperationalError),
    ):
        worker(once=True)


class StopWorker(Handler):
    stop_event: Event

    def work(self) -> None:
        self.stop_event.set()
        time.sleep(0.3)

    def finish(self) -> AllDone:
        return AllDone()


@pytest.mark.django_db
@pytest.mark.parametrize(('stop_timeout_seconds', 'expected_state', 'expected_message'), [
    (0, GoalState.WAITING_FOR_WORKER, 'Worker was stopped'),
    (10, GoalState.ACHIEVED, ''),
])
def test_stop_during_work(stop_timeout_seconds: float, expected_state: GoalState, expected_message: str) -> None:
    StopWorker.stop_event = Event()
    goal = GoalFactory.create(
        state=GoalState.WAITING_FOR_WORKER,
        handler=f'{__name__}.StopWorker',
        # woken up by another precondition, which must not be forgotten
        preconditions_mode=PreconditionsMode.ANY,
        waiting_for_not_achieved_count=1,
        precondition_goals=[GoalFactory.create()],
    )
    worker(stop_event=StopWorker.stop_event, stop_timeout_seconds=stop_timeout_seconds, poll_seconds=0.05)
    goal.refresh_from_db()
    assert goal.state == expected_state
    assert goal.waiting_for_count == 0
    progress = goal.progress.get()
    assert progress.success
    assert progress.message == expected_message


class Hang(Handler):
    work_time_limit = datetime.timedelta(seconds=0.2)
    release: Event

    def work(self) -> None:
        self.release.wait()

    def finish(self) -> AllDone:
        raise AssertionError('Should not be called')


class Slow(Handler):
    def work(self) -> None:
        time.sleep(0.6)

    def finish(self) -> AllDone:
        return AllDone()


@pytest.mark.django_db
@pytest.mark.parametrize(('stop_timeout_seconds', 'expected_state'), [
    (0, GoalState.WAITING_FOR_WORKER),
    (float('inf'), GoalState.ACHIEVED),
])
def test_hung_work_stops_worker(stop_timeout_seconds: float, expected_state: GoalState) -> None:
    Hang.release = Event()
    # started in this order, because of default deadlines
    hung, slow, not_started = schedule(Hang), schedule(Slow), schedule(noop)
    try:
        with pytest.raises(WorkHangs):
            worker(lanes=[Lane(2)], stop_timeout_seconds=stop_timeout_seconds, poll_seconds=0.05)
    finally:
        Hang.release.set()
    hung.refresh_from_db()
    assert hung.state == GoalState.WAITING_FOR_DATE
    assert hung.progress.get().success is False
    slow.refresh_from_db()
    assert slow.state == expected_state
    assert slow.progress.get().success
    assert not not_started.progress.exists()


@pytest.mark.django_db
@override_settings(GOALS_RESERVATION_SECONDS=0.3)
def test_reservation_is_renewed_during_work() -> None:
    """ However rarely the worker polls. """
    goal = schedule(Slow)
    worker(once=True, poll_seconds=10)
    progress = goal.progress.get()
    assert progress.success
    assert progress.expires_at is not None
    assert progress.expires_at > progress.created_at + datetime.timedelta(seconds=0.6)


def slow_function(goal: Goal) -> AllDone:  # pylint: disable=unused-argument
    time.sleep(0.5)
    return AllDone()


@pytest.mark.django_db
@override_settings(GOALS_RESERVATION_SECONDS=0.3)
def test_slow_transaction_does_not_take_own_goals() -> None:
    working = schedule(Slow)
    schedule(slow_function)
    worker(lanes=[Lane(2)], once=True, poll_seconds=0.05)
    assert working.progress.get().success


@pytest.mark.django_db
def test_all_goals_of_dead_worker_are_taken_at_once() -> None:
    for _ in range(3):
        GoalProgressFactory.create(
            goal=GoalFactory.create(state=GoalState.WORKING),
            success=None,
            expires_at=timezone.now(),
        )
    assert handle_transitions() == 3
    assert not Goal.objects.filter(state=GoalState.WORKING).exists()


@pytest.mark.django_db(transaction=True)
def test_ensure_connected() -> None:
    other_connection = connection.copy(alias='other')
    with connection.cursor() as cursor, pytest.raises(OperationalError):
        cursor.execute('SELECT pg_terminate_backend(pg_backend_pid())')

    with mock.patch.object(connections, 'all', return_value=[connection, other_connection]):
        with mock.patch.object(connection, 'get_new_connection', side_effect=OperationalError):
            for _ in range(2):  # as long as the database is down
                with pytest.raises(OperationalError):
                    ensure_connected()
        ensure_connected()
    assert connection.is_usable()
    assert other_connection.connection is None  # not opened, when nobody uses it


def noop(goal: Goal) -> AllDone:  # pylint: disable=unused-argument
    return AllDone()


def fail(goal: Goal) -> AllDone:  # pylint: disable=unused-argument
    raise Exception('I failed!')


def trigger_database_error(goal: Goal) -> AllDone:
    Goal.objects.create(id=goal.id)  # violates unique constraint
    return AllDone()  # never reached due to IntegrityError


@pytest.mark.django_db(transaction=True)
def test_transaction_error_in_goal() -> None:
    goal = schedule(trigger_database_error)
    worker(max_progress_count=1)
    goal.refresh_from_db()
    assert goal.state == GoalState.WAITING_FOR_DATE
    # progress record is created
    assert goal.progress.exists()
    assert current_goal.get() is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('days_ago', 'state', 'expect_deleted'),
    [
        (31, GoalState.ACHIEVED, True),
        (1, GoalState.ACHIEVED, False),
        (31, GoalState.WAITING_FOR_WORKER, False),
        (31, GoalState.GIVEN_UP, False),
    ],
)
def test_old_achieved_goal_is_deleted(days_ago: int, state: GoalState, expect_deleted: bool) -> None:
    goal = GoalFactory.create(
        state=state,
        created_at=timezone.now() - datetime.timedelta(days=days_ago),
    )
    GoalProgressFactory.create(goal=goal)
    dependent_goal = GoalFactory.create(precondition_goals=[goal])

    handle_transitions()

    exists_after = Goal.objects.filter(id=goal.id).exists()
    assert exists_after is not expect_deleted

    # dependecy is removed
    dependent_goal.refresh_from_db()
    assert dependent_goal.precondition_goals.exists() is not expect_deleted


@pytest.mark.django_db
def test_protected_old_achieved_goal() -> None:
    goal = GoalFactory.create(
        state=GoalState.ACHIEVED,
        created_at=timezone.now() - datetime.timedelta(days=31),
    )
    GoalRelatedModel.objects.create(goal=goal)

    # check we can't delete the goal
    with pytest.raises(models.ProtectedError):
        goal.delete()

    # worker turn doesn't crash, but emits a warning
    with mock.patch('django_goals.models.logger.warning') as warning:
        handle_transitions()
    assert warning.call_count == 1
    assert 'old goals' in warning.call_args[0][0]
    assert 'protected' in str(warning.call_args[0][1])


def schedule_another(goal: Goal) -> AllDone:
    schedule(noop, blocked=True)
    return AllDone()


@pytest.mark.django_db
def test_deadline_is_inherited() -> None:
    goal = schedule(schedule_another, deadline=timezone.now() + datetime.timedelta(days=1))
    worker(once=True)
    another_goal = Goal.objects.exclude(id=goal.id).get()
    assert another_goal.deadline == goal.deadline
