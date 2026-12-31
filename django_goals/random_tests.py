"""
Whatever happens to goals, they must end up as promised.
It doesn't find deadlocks, because everything happens in one thread.
"""
import datetime
from concurrent.futures import Future
from random import Random
from typing import Callable

import pytest
from django.core.management import call_command
from django.utils import timezone

from .models import (
    NOT_GOING_TO_HAPPEN_SOON_STATES, PROCESSING_STATES, AllDone, Goal,
    GoalProgress, GoalState, Handler, Outcome, PreconditionFailureBehavior,
    PreconditionsMode, RetryMeLater, block_goal, handle_deadline_propagation,
    handle_unblocked_goals, handle_waiting_for_date,
    handle_waiting_for_failed_preconditions, handle_waiting_for_preconditions,
    schedule, unblock_retry_goal,
)
from .pursuit import Attempt, handle_expired_reservations, reserve


@pytest.mark.django_db
@pytest.mark.parametrize('seed', range(100))
def test_random_events(seed: int) -> None:
    random = Random(seed)
    for _ in range(5):
        schedule_goal(random)
    attempts: list[Attempt] = []
    events: list[Callable[[Random, list[Attempt]], object]] = [
        block_or_unblock, make_transitions, start_attempt, end_attempt,
    ]
    for _ in range(30):
        random.choice(events)(random, attempts)

    # Check also when some goals are still worked on, because the others must not wait for them needlessly.
    settle(random)
    check_promises()
    while attempts:
        finish(attempts.pop())
        settle(random)
        check_promises()

    goals = list(Goal.objects.values())
    call_command('goals_fsck')
    assert list(Goal.objects.values()) == goals


def settle(random: Random) -> None:
    """
    Do everything there is to do now.
    """
    for _ in range(100):
        attempts: list[Attempt] = []
        start_attempt(random, attempts, may_wait_for_more=False)
        if attempts:
            finish(attempts.pop())
        elif not make_transitions(random, attempts):
            return
    raise AssertionError('Goals never settle')


# What is promised


def check_promises() -> None:
    for goal in Goal.objects.prefetch_related('precondition_goals'):
        preconditions = list(goal.precondition_goals.all())
        if goal.state not in (GoalState.WORKING, GoalState.ACHIEVED, GoalState.BLOCKED, GoalState.GIVEN_UP):
            assert not is_enough(goal, preconditions)
            has_hope = is_enough(goal, preconditions, or_can_end=True)
            assert goal.state == (GoalState.WAITING_FOR_PRECONDITIONS if has_hope else GoalState.NOT_GOING_TO_HAPPEN_SOON)
        for precondition in preconditions:
            assert precondition.state == GoalState.ACHIEVED or precondition.deadline <= goal.deadline


def is_enough(goal: Goal, preconditions: list[Goal], or_can_end: bool = False) -> bool:
    all_or_any = all if goal.preconditions_mode == PreconditionsMode.ALL else any
    return not preconditions or all_or_any(
        has_ended(goal, precondition) or (or_can_end and precondition.state in PROCESSING_STATES)
        for precondition in preconditions
    )


def has_ended(goal: Goal, precondition: Goal) -> bool:
    return precondition.state == GoalState.ACHIEVED or (
        goal.precondition_failure_behavior == PreconditionFailureBehavior.PROCEED and
        precondition.state in NOT_GOING_TO_HAPPEN_SOON_STATES
    )


# What can happen


class Decided(Handler):
    """
    Its outcome is decided when it starts, so it doesn't know what happened later.
    """
    outcome: Outcome

    def work(self) -> None:
        pass

    def finish(self) -> Outcome:
        return self.outcome


def schedule_goal(random: Random) -> None:
    mode = random.choice(list(PreconditionsMode))
    failure_behavior = random.choice(list(PreconditionFailureBehavior))
    schedule(
        Decided,
        precondition_goals=choose_preconditions(random, Goal(
            preconditions_mode=mode,
            precondition_failure_behavior=failure_behavior,
        )),
        preconditions_mode=mode,
        precondition_failure_behavior=failure_behavior,
        blocked=random.choice([True, False]),
        deadline=timezone.now() + datetime.timedelta(days=random.randint(1, 5)),
    )


def choose_preconditions(random: Random, goal: Goal) -> list[Goal]:
    candidates = [
        # Only older ones, because goals waiting for each other would never be achieved.
        candidate for candidate in Goal.objects.filter(created_at__lt=goal.created_at)
        # ANY mode waits for a change, so it's too late for those. About schedule(), see TODO.md.
        if goal.preconditions_mode == PreconditionsMode.ALL or not has_ended(goal, candidate)
    ]
    return random.sample(candidates, random.randint(0, min(3, len(candidates))))


def block_or_unblock(random: Random, attempts: list[Attempt]) -> None:
    goals = Goal.objects.exclude(state=GoalState.ACHIEVED)
    if goals:
        goal = random.choice(goals)
        (block_goal if goal.state in PROCESSING_STATES else unblock_retry_goal)(goal.id)


def make_transitions(random: Random, attempts: list[Attempt]) -> int:
    transitions: list[Callable[[], int]] = [
        handle_expired_reservations,
        lambda: handle_waiting_for_date(timezone.now() + datetime.timedelta(days=1)),
        handle_waiting_for_preconditions,
        handle_waiting_for_failed_preconditions,
        handle_unblocked_goals,
        handle_deadline_propagation,
    ]
    random.shuffle(transitions)
    return sum(transition() for transition in transitions)


def start_attempt(random: Random, attempts: list[Attempt], may_wait_for_more: bool = True) -> None:
    progress = reserve()
    if progress is None:
        return
    goal = progress.goal
    preconditions = list(goal.precondition_goals.all())
    assert goal.preconditions_mode == PreconditionsMode.ANY or is_enough(goal, preconditions)
    attempt = Attempt(progress)
    assert attempt.prepare()
    assert isinstance(attempt.handler, Decided)
    more = choose_preconditions(random, goal) if may_wait_for_more else []
    attempt.handler.outcome = (
        AllDone() if is_enough(goal, preconditions + more)
        else RetryMeLater(precondition_goals=more)
    )
    attempts.append(attempt)


def end_attempt(random: Random, attempts: list[Attempt]) -> None:
    if attempts:
        attempt = attempts.pop(random.randrange(len(attempts)))
        random.choice([finish, fail, die, Attempt.give_back])(attempt)


def finish(attempt: Attempt) -> None:
    work: Future[Handler] = Future()
    work.set_result(attempt.handler)
    attempt.finish(work)


def fail(attempt: Attempt) -> None:
    work: Future[Handler] = Future()
    work.set_exception(ValueError())
    attempt.finish(work)


def die(attempt: Attempt) -> None:
    GoalProgress.objects.filter(id=attempt.progress.id).update(expires_at=timezone.now())
