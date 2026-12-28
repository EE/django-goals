import datetime
import threading

import pytest
from django.db import connection
from django.utils import timezone

from .factories import GoalFactory
from .legacy import own_connection
from .models import (
    AllDone, Goal, GoalState, Outcome, RetryMeLaterException, schedule,
)
from .worker import Lane, worker


both_working = threading.Barrier(2)


@own_connection(work_time_limit=datetime.timedelta(hours=1))
def schedule_another(goal: Goal, *, name: str) -> Outcome:
    both_working.wait(10)
    schedule(name, blocked=True)
    return AllDone()


@pytest.mark.django_db(transaction=True)
def test_functions_run_at_once() -> None:
    deadline = timezone.now() + datetime.timedelta(days=1)
    for name in ['a', 'b']:
        schedule(schedule_another, kwargs={'name': name}, deadline=deadline)
    worker(lanes=[Lane(2)], once=True)
    assert Goal.objects.filter(state=GoalState.ACHIEVED).count() == 2
    # and scheduled goals inherit the deadline, like in other handlers
    assert set(Goal.objects.filter(state=GoalState.BLOCKED).values_list('handler', 'deadline')) == {
        ('a', deadline), ('b', deadline),
    }
    with connection.cursor() as cursor:
        cursor.execute('SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()')
        assert cursor.fetchone() == (1,)


@own_connection()
def retry(goal: Goal) -> Outcome:
    GoalFactory.create(state=GoalState.BLOCKED)
    raise RetryMeLaterException(message='asdf')


@own_connection()
def fail(goal: Goal) -> Outcome:
    GoalFactory.create(state=GoalState.BLOCKED)
    raise Exception('Too bad')


@own_connection()
def no_outcome(goal: Goal) -> Outcome:
    GoalFactory.create(state=GoalState.BLOCKED)
    return None  # type: ignore[return-value]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(('handler', 'expected_success'), [(retry, True), (fail, False), (no_outcome, False)])
def test_saves_unless_failed(handler: type, expected_success: bool) -> None:
    goal = schedule(handler)
    worker(max_progress_count=1)
    assert goal.progress.get().success is expected_success
    assert Goal.objects.filter(state=GoalState.BLOCKED).exists() is expected_success
