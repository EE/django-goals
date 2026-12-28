from django.db import models

from .models import (
    NOT_GOING_TO_HAPPEN_SOON_STATES, PROCESSING_STATES, Goal, GoalState,
)


def is_goal_completed(goal: Goal | None) -> bool:
    return (
        goal is None or  # completed some time ago and the goal was garbage collected
        goal.state == GoalState.ACHIEVED
    )


def is_goal_processing(goal: Goal | None) -> bool:
    return goal is not None and goal.state in PROCESSING_STATES


def is_goal_error(goal: Goal | None) -> bool:
    return goal is not None and goal.state in NOT_GOING_TO_HAPPEN_SOON_STATES


class GoalRelatedMixin(models.Model):
    class Meta:
        abstract = True

    processed_goal = models.OneToOneField(
        to=Goal,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    @property
    def is_completed(self) -> bool:
        return is_goal_completed(self.processed_goal)

    is_done = is_completed

    @property
    def is_processing(self) -> bool:
        return is_goal_processing(self.processed_goal)

    @property
    def is_error(self) -> bool:
        return is_goal_error(self.processed_goal)
