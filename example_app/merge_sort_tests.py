import random

import pytest

from django_goals.models import schedule
from django_goals.utils import is_goal_completed
from django_goals.worker import Lane, worker

from .merge_sort import MergeSort, ensure_sorted


@pytest.mark.django_db
@pytest.mark.parametrize('threads', [1, 4])
def test_merge_sort(threads: int) -> None:
    numbers = [random.randint(0, 100) for _ in range(10)]
    merge_sort = MergeSort.objects.create(
        numbers=numbers,
        goal=schedule(ensure_sorted),
    )
    worker(lanes=[Lane(threads)], once=True)
    merge_sort.refresh_from_db()
    assert is_goal_completed(merge_sort.goal)
    assert merge_sort.sorted_numbers == sorted(numbers)
