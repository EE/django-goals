import contextlib
from typing import Iterator

import sentry_sdk

from .models import Goal
from .pursuit import Attempt


@contextlib.contextmanager
def trace(attempt: Attempt) -> Iterator[None]:
    """
    Add it to GOALS_MIDDLEWARE.
    """
    goal = attempt.progress.goal
    headers = (goal.instructions or {}).get('sentry', {})
    # The worker switches between attempts, so each needs its own scope.
    with sentry_sdk.isolation_scope():
        transaction = sentry_sdk.continue_trace(
            headers,
            op='queue.process',
            name=goal.handler,
        )
        with sentry_sdk.start_transaction(transaction):
            transaction.set_data('messaging.message.id', str(goal.id))
            transaction.set_data('messaging.destination.name', goal.handler)
            yield
            progress = attempt.progress
            if progress.success is not None:
                transaction.set_data('goal.final_state', progress.goal.state)
                transaction.set_data('goal.progress.success', progress.success)
                transaction.set_data('goal.progress.message', progress.message)
                transaction.set_data(
                    'goal.progress.time_taken',
                    progress.time_taken.total_seconds() if progress.time_taken else None,
                )


@contextlib.contextmanager
def trace_schedule(goal: Goal) -> Iterator[None]:
    """
    Add it to GOALS_SCHEDULE_MIDDLEWARE.
    """
    goal.instructions = goal.instructions or {}
    goal.instructions['sentry'] = {
        "sentry-trace": sentry_sdk.get_traceparent(),
        "baggage": sentry_sdk.get_baggage(),
    }
    with sentry_sdk.start_span(
        op='queue.schedule',
        name='Django Goals schedule',
    ) as span:
        span.set_data('messaging.message.id', str(goal.id))
        span.set_data('messaging.destination.name', goal.handler)
        yield
