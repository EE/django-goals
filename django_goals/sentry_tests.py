import time
from typing import Any, Iterator

import pytest
import sentry_sdk

from .models import AllDone, Handler, schedule
from .worker import Lane, worker


class CreateSpans(Handler):
    def work(self) -> None:
        with sentry_sdk.start_span(op='test', name=f'work {self.goal.id}'):
            time.sleep(0.2)  # so that attempts interleave

    def finish(self) -> AllDone:
        with sentry_sdk.start_span(op='test', name=f'finish {self.goal.id}'):
            return AllDone()


class Fail(CreateSpans):
    def finish(self) -> AllDone:
        raise Exception('Too bad')


@pytest.fixture
def events(settings: Any) -> Iterator[list[Any]]:
    """ What was sent to Sentry. """
    settings.GOALS_MIDDLEWARE = ['django_goals.sentry.trace']
    settings.GOALS_SCHEDULE_MIDDLEWARE = ['django_goals.sentry.trace_schedule']
    captured: list[Any] = []

    def capture(event: Any, hint: Any) -> None:
        captured.append(event)

    with sentry_sdk.isolation_scope():
        sentry_sdk.init(
            'http://x@localhost/1', traces_sample_rate=1, before_send=capture, before_send_transaction=capture,
        )
        yield captured
        sentry_sdk.init()


@pytest.mark.django_db
def test_traces_of_interleaved_goals(events: list[Any]) -> None:
    goals = [schedule(CreateSpans) for _ in range(3)]
    traceparent = sentry_sdk.get_traceparent()
    worker(lanes=[Lane(3)], max_progress_count=3)
    assert {
        event['contexts']['trace']['data']['messaging.message.id']: [
            span['description'] for span in event['spans'] if span['op'] == 'test'
        ]
        for event in events
    } == {str(goal.id): [f'work {goal.id}', f'finish {goal.id}'] for goal in goals}
    for event in events:
        trace = event['contexts']['trace']
        assert trace['data']['goal.final_state'] == 'achieved'
        # it belongs to the trace which scheduled the goal
        assert traceparent is not None
        assert trace['trace_id'] == traceparent.split('-')[0]


@pytest.mark.django_db
def test_errors_belong_to_attempts(events: list[Any]) -> None:
    for _ in range(2):
        schedule(Fail)
    worker(lanes=[Lane(2)], max_progress_count=2)
    spans: dict[str, set[str]] = {'error': set(), 'transaction': set()}
    for event in events:
        spans[event.get('type') or 'error'].add(event['contexts']['trace']['span_id'])
    assert len(spans['error']) == 2
    assert spans['error'] == spans['transaction']
