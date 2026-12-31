import os
import signal
import subprocess
import time
from datetime import timedelta
from typing import NoReturn
from urllib.parse import urlparse, urlunparse

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.utils.timezone import now

from django_goals.models import (
    AllDone, AnyHandler, Goal, GoalProgress, GoalState, Handler, Outcome,
    RetryMeLater, schedule,
)
from django_goals.pursuit import handle_expired_reservations


def achieve(goal: Goal) -> AllDone:
    return AllDone()


@pytest.mark.django_db(transaction=True)
def test_achieving_goals() -> None:
    goal = schedule(achieve)
    call_command('goals_worker', '--threads=2', '--once')
    goal.refresh_from_db()
    assert goal.state == GoalState.ACHIEVED


@pytest.mark.parametrize(
    ('threads_spec', 'expected_goal_state'),
    [
        (['1:1m'], GoalState.WAITING_FOR_WORKER),
        (['1:1m', '1:2d'], GoalState.ACHIEVED),
        (['1:2d', '1:1m'], GoalState.ACHIEVED),
        (['1:0s'], GoalState.WAITING_FOR_WORKER),
    ],
)
@pytest.mark.django_db(transaction=True)
def test_deadline_horizon(threads_spec: list[str], expected_goal_state: GoalState) -> None:
    """ Worker should pick up goals with deadline within the deadline horizon """
    goal = schedule(achieve, deadline=now() + timedelta(days=1))
    call_command('goals_worker', *[f'--threads={spec}' for spec in threads_spec], '--once')
    goal.refresh_from_db()
    assert goal.state == expected_goal_state


def retry_immediately(goal: Goal) -> RetryMeLater:
    return RetryMeLater()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('handler', [achieve, retry_immediately])
def test_max_progress_count(handler: AnyHandler) -> None:
    for _ in range(10):
        schedule(handler)
    call_command('goals_worker', '--threads=3', '--max-progress-count=5')
    assert GoalProgress.objects.count() == 5


@pytest.mark.parametrize('spec', ['0', '-1', 'x', '1:', '1:5', '1:5y', '1:999999w', '1:9999999999w'])
def test_wrong_threads(spec: str) -> None:
    with pytest.raises(CommandError):
        call_command('goals_worker', f'--threads={spec}')


def exit_goal(goal: Goal) -> NoReturn:
    os._exit(0)  # Exit the process immediately


class ExitInWork(Handler):
    def work(self) -> None:
        os._exit(0)

    def finish(self) -> Outcome:
        return AllDone()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('handler', [exit_goal, ExitInWork])
def test_goal_killing_workers_is_given_up(settings: object, handler: AnyHandler) -> None:
    """The worker dies without a trace, except for the reservation."""
    settings.GOALS_GIVE_UP_AT = 1  # type: ignore[attr-defined]
    goal = schedule(handler)
    assert start_worker('--once').wait(timeout=30) == 0
    goal.refresh_from_db()
    assert goal.state == GoalState.WORKING
    progress = goal.progress.get()
    assert progress.success is None
    expires_at = progress.expires_at
    assert expires_at is not None

    assert handle_expired_reservations(expires_at - timedelta(seconds=1)) == 0
    assert handle_expired_reservations(expires_at) == 1
    goal.refresh_from_db()
    assert goal.state == GoalState.GIVEN_UP
    assert not goal.progress.get().success


class HangInWork(Handler):
    def prepare(self, seconds: float) -> None:
        self.work_time_limit = timedelta(seconds=seconds)

    def work(self) -> None:
        time.sleep(60)

    def finish(self) -> Outcome:
        return AllDone()


@pytest.mark.django_db(transaction=True)
def test_hung_work_ends_process() -> None:
    goal = schedule(HangInWork, args=[0.5])
    assert start_worker().wait(timeout=30) == 1
    assert goal.progress.get().success is False


@pytest.mark.django_db(transaction=True)
def test_stopped_process_does_not_wait_for_hung_work() -> None:
    goal = schedule(HangInWork, args=[60])
    process = start_worker('--stop-timeout-seconds=0')
    while not goal.progress.exists():
        assert process.poll() is None
        time.sleep(0.1)
    process.send_signal(signal.SIGTERM)
    assert process.wait(timeout=30) == 0
    assert goal.progress.get().message == 'Worker was stopped'


def start_worker(*args: str) -> 'subprocess.Popen[bytes]':
    return subprocess.Popen(
        ['python', 'manage.py', 'goals_worker', *args],
        env={
            **os.environ,
            'DATABASE_URL': get_current_database_url(),
        },
    )


def get_current_database_url() -> str:
    current_database_url = os.environ.get('DATABASE_URL') or ''
    parsed = urlparse(current_database_url)
    parsed = parsed._replace(path=connection.settings_dict['NAME'])
    return str(urlunparse(parsed))
