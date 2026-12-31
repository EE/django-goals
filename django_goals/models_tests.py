import datetime
import threading
import time
from contextlib import AbstractContextManager
from typing import Callable

import pytest
from django.db import connection, transaction

from .factories import GoalFactory, is_ready
from .models import (
    AllDone, Goal, GoalState, PreconditionFailureBehavior, PreconditionsMode,
    block_goal, handle_deadline_propagation, handle_unblocked_goals,
    handle_waiting_for_failed_preconditions, handle_waiting_for_preconditions,
    schedule, unblock_retry_goal,
)
from .worker import worker


@pytest.mark.django_db
@pytest.mark.parametrize(
    'goal',
    [{'state': GoalState.GIVEN_UP}],
    indirect=True,
)
def test_retry(goal: Goal) -> None:
    unblock_retry_goal(goal.id)
    goal.refresh_from_db()
    assert goal.state == GoalState.WAITING_FOR_DATE


@pytest.mark.django_db
@pytest.mark.parametrize('goal', [{'state': GoalState.GIVEN_UP}], indirect=True)
def test_retry_dependent_on(goal: Goal) -> None:
    next_goal = GoalFactory.create(
        state=GoalState.NOT_GOING_TO_HAPPEN_SOON,
        precondition_goals=[goal],
    )
    unblock_retry_goal(goal.id)
    handle_unblocked_goals()
    next_goal.refresh_from_db()
    assert next_goal.state == GoalState.WAITING_FOR_DATE


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('mode', 'expected_ready'),
    [
        (PreconditionsMode.ALL, False),
        (PreconditionsMode.ANY, True),  # a wake-up is not taken back
    ],
)
def test_unblock_precondition_proceed_mode(mode: PreconditionsMode, expected_ready: bool) -> None:
    preconds = GoalFactory.create_batch(2, state=GoalState.WAITING_FOR_DATE)
    goal = schedule(
        noop,
        precondition_goals=preconds,
        preconditions_mode=mode,
        precondition_failure_behavior=PreconditionFailureBehavior.PROCEED,
    )
    block_goal(preconds[0].id)
    unblock_retry_goal(preconds[0].id)
    goal.refresh_from_db()
    assert is_ready(goal) == expected_ready
    assert goal.waiting_for_failed_count == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('mode', 'expected_state'),
    [
        (PreconditionsMode.ALL, GoalState.WAITING_FOR_PRECONDITIONS),
        (PreconditionsMode.ANY, GoalState.WAITING_FOR_WORKER),  # a wake-up is not taken back
    ],
)
def test_unblock_precondition_of_goal_waiting_for_worker(mode: PreconditionsMode, expected_state: GoalState) -> None:
    precond = GoalFactory.create(state=GoalState.WAITING_FOR_DATE)
    goal = schedule(
        noop,
        precondition_goals=[precond],
        preconditions_mode=mode,
        precondition_failure_behavior=PreconditionFailureBehavior.PROCEED,
    )
    block_goal(precond.id)
    handle_waiting_for_preconditions()
    goal.refresh_from_db()
    assert goal.state == GoalState.WAITING_FOR_WORKER

    unblock_retry_goal(precond.id)
    goal.refresh_from_db()
    assert goal.state == expected_state


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('mode', 'states', 'expected_state'),
    [
        (PreconditionsMode.ALL, [GoalState.GIVEN_UP, GoalState.WAITING_FOR_DATE], GoalState.NOT_GOING_TO_HAPPEN_SOON),
        (PreconditionsMode.ANY, [GoalState.GIVEN_UP, GoalState.WAITING_FOR_DATE], GoalState.WAITING_FOR_PRECONDITIONS),
        (PreconditionsMode.ANY, [GoalState.GIVEN_UP, GoalState.BLOCKED], GoalState.NOT_GOING_TO_HAPPEN_SOON),
        # the achieved one doesn't count, because that happened before scheduling, see TODO.md
        (PreconditionsMode.ANY, [GoalState.GIVEN_UP, GoalState.ACHIEVED], GoalState.NOT_GOING_TO_HAPPEN_SOON),
    ],
)
def test_failed_preconditions(mode: PreconditionsMode, states: list[GoalState], expected_state: GoalState) -> None:
    goal = schedule(
        noop,
        precondition_goals=[GoalFactory.create(state=state) for state in states],
        preconditions_mode=mode,
    )
    handle_waiting_for_failed_preconditions()
    handle_unblocked_goals()
    goal.refresh_from_db()
    assert goal.state == expected_state


@pytest.mark.django_db
def test_failure_does_not_take_back_wake_up() -> None:
    preconds = [schedule(noop), GoalFactory.create(state=GoalState.WAITING_FOR_DATE)]
    goal = schedule(noop, precondition_goals=preconds, preconditions_mode=PreconditionsMode.ANY)
    worker(max_progress_count=1)
    block_goal(preconds[1].id)
    assert handle_waiting_for_failed_preconditions() == 0
    goal.refresh_from_db()
    assert goal.waiting_for_failed_count == 1
    assert is_ready(goal)


@pytest.mark.django_db
def test_preconditions_fail_and_unblock_together() -> None:
    failed_goal = GoalFactory.create(state=GoalState.GIVEN_UP)
    preconds = [schedule(noop, precondition_goals=[failed_goal]) for _ in range(2)]
    goal, other_goal = [
        schedule(
            noop,
            precondition_goals=goal_preconds,
            precondition_failure_behavior=PreconditionFailureBehavior.PROCEED,
        )
        for goal_preconds in [preconds, preconds[:1]]
    ]

    assert handle_waiting_for_failed_preconditions() == 2
    goal.refresh_from_db()
    other_goal.refresh_from_db()
    assert (is_ready(goal), goal.waiting_for_failed_count) == (True, 2)
    assert (is_ready(other_goal), other_goal.waiting_for_failed_count) == (True, 1)

    unblock_retry_goal(failed_goal.id)
    assert handle_unblocked_goals() == 2
    goal.refresh_from_db()
    other_goal.refresh_from_db()
    assert (is_ready(goal), goal.waiting_for_failed_count) == (False, 0)
    assert (is_ready(other_goal), other_goal.waiting_for_failed_count) == (False, 0)


def noop(goal: Goal) -> AllDone:  # pylint: disable=unused-argument
    return AllDone()


@pytest.mark.django_db
def test_schedule_accepts_string_handler() -> None:
    # A string is stored verbatim; it is not imported until the goal is
    # pursued, so it need not be resolvable at schedule time.
    goal = schedule('not.importable.yet.handler')
    assert goal.handler == 'not.importable.yet.handler'


def deadline_of(goal: Goal) -> datetime.datetime:
    return Goal.objects.values_list('deadline', flat=True).get(id=goal.id)


def propagate_deadlines() -> None:
    for _ in range(10):
        if not handle_deadline_propagation():
            return
    raise AssertionError('Deadline propagation does not settle')


@pytest.mark.django_db
def test_schedule_updates_deadline() -> None:
    now = datetime.datetime(2024, 11, 6, 11, 41, 0, tzinfo=datetime.timezone.utc)
    sooner = now - datetime.timedelta(minutes=1)
    urgent = now - datetime.timedelta(minutes=2)
    goal_a = GoalFactory.create(deadline=now)
    goal_b = GoalFactory.create(deadline=now, precondition_goals=[goal_a])
    achieved_goal = GoalFactory.create(state=GoalState.ACHIEVED, deadline=now)
    urgent_goal = GoalFactory.create(deadline=urgent)
    schedule(
        noop,
        deadline=sooner,
        precondition_goals=[goal_b, achieved_goal, urgent_goal],
    )

    handle_deadline_propagation()
    assert deadline_of(goal_b) == sooner
    assert deadline_of(goal_a) == now  # one level at a time

    propagate_deadlines()
    assert deadline_of(goal_a) == sooner
    assert deadline_of(achieved_goal) == now
    assert deadline_of(urgent_goal) == urgent


@pytest.mark.django_db(transaction=True)
def test_deadline_propagation_does_not_wait_for_locked_goal(locked: Callable[[Goal], AbstractContextManager[None]]) -> None:
    now = datetime.datetime(2024, 11, 6, 11, 41, 0, tzinfo=datetime.timezone.utc)
    sooner = now - datetime.timedelta(minutes=1)
    goal_a = GoalFactory.create(state=GoalState.WAITING_FOR_WORKER, deadline=now)
    goal_b = GoalFactory.create(deadline=now, precondition_goals=[goal_a])
    with locked(goal_a):
        schedule(noop, deadline=sooner, precondition_goals=[goal_b])
        propagate_deadlines()

    assert deadline_of(goal_a) == now
    propagate_deadlines()
    assert deadline_of(goal_a) == sooner


@pytest.mark.django_db(transaction=True)
def test_schedule_sees_precondition_achieved_meanwhile() -> None:
    goal = GoalFactory.create(state=GoalState.WAITING_FOR_WORKER)
    achieved = threading.Event()

    def achieve_goal() -> None:
        with transaction.atomic(), connection.cursor() as cursor:
            Goal.objects.filter(id=goal.id).update(state=GoalState.ACHIEVED)
            achieved.set()
            for _ in range(100):  # commit once schedule() waits for us
                cursor.execute('SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted)')
                if cursor.fetchone() == (True,):
                    break
                time.sleep(0.01)
        connection.close()

    worker = threading.Thread(target=achieve_goal)
    worker.start()
    assert achieved.wait(10)
    # the worker updates dependents before commit, so it misses this one
    next_goal = schedule(noop, precondition_goals=[goal])
    worker.join()

    assert is_ready(next_goal)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('goal', 'expected_waiting_for', 'expected_waiting_for_failed_count'),
    [
        ({'state': GoalState.WAITING_FOR_WORKER}, 1, 0),
        ({'state': GoalState.ACHIEVED}, 0, 0),
        ({'state': GoalState.GIVEN_UP}, 1, 1),
        ({'state': GoalState.NOT_GOING_TO_HAPPEN_SOON}, 1, 1),
    ],
    indirect=['goal'],
)
@pytest.mark.parametrize('mode', [PreconditionsMode.ALL, PreconditionsMode.ANY])
def test_schedule_updates_waiting_for_count(goal: Goal, expected_waiting_for: int, expected_waiting_for_failed_count: int, mode: PreconditionsMode) -> None:
    next_goal = schedule(noop, precondition_goals=[goal], preconditions_mode=mode)
    assert next_goal.waiting_for_not_achieved_count == expected_waiting_for
    assert next_goal.waiting_for_failed_count == expected_waiting_for_failed_count
    assert next_goal.preconditions_mode == mode


@pytest.mark.django_db
@pytest.mark.parametrize(
    'failure_mode',
    [
        PreconditionFailureBehavior.PROCEED,
        PreconditionFailureBehavior.BLOCK,
    ],
)
def test_schedule_any_mode_waits(failure_mode: PreconditionFailureBehavior) -> None:
    preconds = GoalFactory.create_batch(2, state=GoalState.WAITING_FOR_WORKER)
    next_goal = schedule(
        noop,
        precondition_goals=preconds,
        preconditions_mode=PreconditionsMode.ANY,
        precondition_failure_behavior=failure_mode,
    )
    assert not is_ready(next_goal)
    assert next_goal.precondition_goals.count() == 2


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('failure_mode', 'expected_ready'),
    [
        (PreconditionFailureBehavior.PROCEED, True),
        (PreconditionFailureBehavior.BLOCK, False),
    ],
)
@pytest.mark.parametrize('mode', [PreconditionsMode.ALL, PreconditionsMode.ANY])
def test_schedule_failed_precond(failure_mode: PreconditionFailureBehavior, expected_ready: bool, mode: PreconditionsMode) -> None:
    failed_goal = GoalFactory.create(
        state=GoalState.GIVEN_UP,
    )
    goal = schedule(
        noop,
        precondition_goals=[failed_goal],
        preconditions_mode=mode,
        precondition_failure_behavior=failure_mode,
    )
    assert goal.state == GoalState.WAITING_FOR_PRECONDITIONS
    assert is_ready(goal) == expected_ready
    assert goal.waiting_for_failed_count == 1
    assert goal.waiting_for_not_achieved_count == 1


@pytest.mark.django_db
@pytest.mark.parametrize('blocked', [True, False])
def test_schedule_blocked(blocked: bool) -> None:
    goal = GoalFactory.create(state=GoalState.WAITING_FOR_WORKER)
    next_goal = schedule(noop, precondition_goals=[goal], blocked=blocked)
    assert next_goal.state == (
        GoalState.BLOCKED if blocked
        else GoalState.WAITING_FOR_PRECONDITIONS
    )
