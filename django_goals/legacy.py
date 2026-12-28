"""
Help with moving from versions where handlers were only functions.
"""
import datetime
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from typing import Any, Callable

from django.db import connections, transaction

from .models import Handler, Outcome, RetryMeLaterException
from .pursuit import require_outcome


def own_connection(work_time_limit: datetime.timedelta | None = None) -> Callable[[Callable[..., Outcome]], type[Handler]]:
    """
    Make a handler of a function which is slow and uses the database at the same time,
    until somebody splits it into prepare(), work() and finish().

    It runs in another thread, in its own transaction, so it doesn't stop the worker, but takes a connection.
    The transaction ends before the goal moves to its next state.
    So the function can be called again after it succeeded, if the worker dies in between.
    """
    def decorate(function: Callable[..., Outcome]) -> type[Handler]:
        # The same name, so that goals which are already scheduled find it.
        return type(function.__name__, (_FunctionWithConnection,), {
            '__module__': function.__module__,
            '__doc__': function.__doc__,
            'function': staticmethod(function),
            'work_time_limit': work_time_limit,
        })
    return decorate


class _FunctionWithConnection(Handler):
    function: Callable[..., Outcome]

    def prepare(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs

    def work(self) -> None:
        # This thread can't use the database, but one started by it can.
        with ThreadPoolExecutor(max_workers=1) as executor:
            self.outcome = executor.submit(copy_context().run, self._call_function).result()

    def finish(self) -> Outcome:
        return self.outcome

    def _call_function(self) -> Outcome:
        try:
            with transaction.atomic():
                try:
                    return require_outcome(self.goal, self.function(self.goal, *self.args, **self.kwargs))
                except RetryMeLaterException as e:
                    return e
        finally:
            connections.close_all()
