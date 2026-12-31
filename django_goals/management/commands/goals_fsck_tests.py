from contextlib import AbstractContextManager
from typing import Callable

import pytest
from django.core.management import call_command

from django_goals.factories import GoalFactory
from django_goals.models import Goal, GoalState


@pytest.mark.django_db
def test_goals_fsck(goal: Goal) -> None:
    goal.precondition_goals.add(
        GoalFactory.create(state=GoalState.ACHIEVED),
        GoalFactory.create(state=GoalState.WAITING_FOR_WORKER),
        GoalFactory.create(state=GoalState.NOT_GOING_TO_HAPPEN_SOON),
    )
    call_command('goals_fsck')
    goal.refresh_from_db()
    assert goal.waiting_for_not_achieved_count == 2
    assert goal.waiting_for_failed_count == 1


@pytest.mark.django_db(transaction=True)
def test_goals_fsck_does_not_wait_for_preconditions(locked: Callable[[Goal], AbstractContextManager[None]]) -> None:
    precondition = GoalFactory.create()
    goal = GoalFactory.create(precondition_goals=[precondition])
    with locked(precondition):
        call_command('goals_fsck')
    goal.refresh_from_db()
    assert goal.waiting_for_not_achieved_count == 1
