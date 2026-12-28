"""
The default GOALS_RETRY_STRATEGY.
"""
import datetime
import random

from django.conf import settings

from .models import Goal


def exponential_backoff(goal: Goal) -> datetime.timedelta | None:
    """
    How long to wait before pursuing a goal that just failed, or None to give up.
    """
    failures = goal.progress.filter(success=False).count()
    if failures >= getattr(settings, 'GOALS_GIVE_UP_AT', 4):
        return None
    # Random, so that goals which failed together, like in a crash caused by one of them, part ways.
    return datetime.timedelta(seconds=10 * 2 ** (failures - 1) * random.uniform(1, 2))
