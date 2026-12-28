import threading
from contextlib import AbstractContextManager, contextmanager
from typing import Callable, Iterator

import pytest
from django.db import connection, transaction

from .factories import GoalFactory
from .models import Goal


@pytest.fixture(name='goal')
def goal_fixture(request: pytest.FixtureRequest) -> Goal:
    return GoalFactory.create(
        **getattr(request, 'param', {}),
    )


@pytest.fixture(name='locked')
def locked_fixture() -> Callable[[Goal], AbstractContextManager[None]]:
    """
    Keeps a goal locked like a worker saving it, in another transaction.
    Queries waiting for it fail instead.
    """
    @contextmanager
    def _locked(goal: Goal) -> Iterator[None]:
        is_locked = threading.Event()
        release = threading.Event()

        def save() -> None:
            with transaction.atomic():
                Goal.objects.select_for_update(no_key=True).get(id=goal.id)
                is_locked.set()
                release.wait(10)
            connection.close()

        worker = threading.Thread(target=save)
        worker.start()
        assert is_locked.wait(10)
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '1s'")
        try:
            yield
        finally:
            release.set()
            worker.join()
            with connection.cursor() as cursor:
                cursor.execute('RESET lock_timeout')
    return _locked
