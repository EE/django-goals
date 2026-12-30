import datetime
import inspect
import logging
import uuid
from abc import ABC, abstractmethod
from contextvars import ContextVar
from typing import Any, Callable, Iterable

from django.conf import settings
from django.db import models, transaction
from django.db.models.lookups import GreaterThan
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .middleware import middleware
from .notifications import listen_goal_progress
from .uuid7 import uuid7


logger = logging.getLogger(__name__)


class GoalState(models.TextChoices):
    # Goal is explicitly marked not to be pursued
    BLOCKED = 'blocked'
    # Goal cannot be pursued yet, because it is allowed only after future date
    WAITING_FOR_DATE = 'waiting_for_date'
    # Goal cannot be pursued yet, because other goals need to be achieved first
    WAITING_FOR_PRECONDITIONS = 'waiting_for_preconditions'
    # Goal is ready to be pursued. We are waiting for a worker to pick it up
    WAITING_FOR_WORKER = 'waiting_for_worker'
    # A worker reserved the goal and works on it, see GoalProgress
    WORKING = 'working'
    # The goal has been achieved
    ACHIEVED = 'achieved'
    # Too many failed attempts when pursuing the goal
    GIVEN_UP = 'given_up'
    # Goal is waiting on a precondition that wont be achieved
    NOT_GOING_TO_HAPPEN_SOON = 'not_going_to_happen_soon'


NOT_GOING_TO_HAPPEN_SOON_STATES = (
    GoalState.BLOCKED,
    GoalState.GIVEN_UP,
    GoalState.NOT_GOING_TO_HAPPEN_SOON,
)


PROCESSING_STATES = (
    GoalState.WAITING_FOR_DATE,
    GoalState.WAITING_FOR_PRECONDITIONS,
    GoalState.WAITING_FOR_WORKER,
    GoalState.WORKING,
)


class PreconditionsMode(models.TextChoices):
    ALL = 'all', _('All preconditions must be achieved before the goal can be pursued.')
    ANY = 'any', _('Goal can be pursued if any of the preconditions is achieved.')


class PreconditionFailureBehavior(models.TextChoices):
    BLOCK = 'block', _('Do not proceed if preconditions fail')
    PROCEED = 'proceed', _('Proceed with goal execution even if preconditions fail')


class Goal(models.Model):
    """
    Goal represents a state we want to achieve.
    Goal will be pursued by calling a handler function.
    """
    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    state = models.CharField(
        max_length=30,
        db_index=True,
        choices=GoalState.choices,
        default=GoalState.WAITING_FOR_DATE,
    )
    handler = models.CharField(max_length=100)
    instructions = models.JSONField(null=True)
    precondition_date = models.DateTimeField(
        default=timezone.now,
        help_text=_('Goal will not be pursued before this date.'),
    )

    precondition_goals: 'models.ManyToManyField[Goal, GoalDependency]' = models.ManyToManyField(
        to='self',
        symmetrical=False,
        related_name='dependent_goals',
        through='GoalDependency',
        blank=True,
    )
    preconditions_mode = models.CharField(
        max_length=3,
        choices=PreconditionsMode.choices,
        default=PreconditionsMode.ALL,
    )
    precondition_failure_behavior = models.CharField(
        max_length=10,
        choices=PreconditionFailureBehavior.choices,
        default=PreconditionFailureBehavior.BLOCK,
    )
    waiting_for_count = models.IntegerField(
        default=0,
        help_text=_('Number of precondition goals that must finish before this goal can be pursued.'),
    )
    waiting_for_not_achieved_count = models.IntegerField(
        default=0,
        help_text=_('Number of precondition goals that are not achieved yet.'),
    )
    waiting_for_failed_count = models.IntegerField(
        default=0,
        help_text=_('Number of precondition goals that failed.'),
    )

    deadline = models.DateTimeField(
        default=timezone.now,
        help_text=_('Goals having deadline sooner will be pursued first.'),
    )
    deadline_propagated = models.BooleanField(
        default=True,
        help_text=_('Whether the deadline got to dependencies of this goal.'),
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ('-created_at',)
        # They cover state and counters, so every change of these writes to indexes too (it's never a HOT update).
        indexes = [
            models.Index(
                fields=['precondition_date'],
                condition=models.Q(state=GoalState.WAITING_FOR_DATE),
                name='goals_waiting_for_date_idx',
            ),
            models.Index(
                models.ExpressionWrapper(
                    models.Q(waiting_for_count__lte=0),
                    output_field=models.BooleanField(),
                ),
                condition=models.Q(state=GoalState.WAITING_FOR_PRECONDITIONS),
                name='goals_waiting_for_precond_idx',
            ),
            models.Index(
                fields=['deadline'],
                condition=models.Q(state=GoalState.WAITING_FOR_WORKER),
                name='goals_waiting_for_worker_idx',
            ),
            models.Index(  # for blocking goals that are waiting for blocked preconds
                fields=['waiting_for_failed_count'],
                condition=models.Q(
                    state=GoalState.WAITING_FOR_PRECONDITIONS,
                    precondition_failure_behavior=PreconditionFailureBehavior.BLOCK,
                ),
                name='goals_waiting_for_failed_idx',
            ),
            models.Index(  # for unblocking goals when preconditions becomes unblocked
                fields=['waiting_for_failed_count'],
                condition=models.Q(state=GoalState.NOT_GOING_TO_HAPPEN_SOON),
                name='goals_unblocking_idx',
            ),
            models.Index(  # for propagating deadlines to preconditions
                fields=['deadline'],
                condition=models.Q(deadline_propagated=False),
                name='goals_deadline_propagation_idx',
            ),
            models.Index(  # for deleting old done goals
                fields=['created_at'],
                condition=models.Q(state=GoalState.ACHIEVED),
                name='goals_achieved_idx',
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    waiting_for_count__lte=1,
                    preconditions_mode=PreconditionsMode.ANY,
                ) | models.Q(
                    preconditions_mode=PreconditionsMode.ALL,
                ),
                name='goals_waiting_for_count_any',
            ),
            models.CheckConstraint(
                condition=models.Q(precondition_failure_behavior__in=PreconditionFailureBehavior.values),
                name='goals_precondition_failure_behavior',
            ),
        ]

    def __str__(self) -> str:
        return f'{self.handler} ({self.state})'


class GoalDependency(models.Model):
    """
    The GoalDependency is a many-to-many through model for Goal.
    Its purpose is to define which goals need to be achieved before another goal can be pursued.
    """
    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    dependent_goal = models.ForeignKey(
        to=Goal,
        on_delete=models.CASCADE,
        related_name='dependencies',
    )
    precondition_goal = models.ForeignKey(
        to=Goal,
        on_delete=models.PROTECT,
        related_name='dependents',
    )
    deadline_propagated = models.BooleanField(
        default=True,
        help_text=_('Whether the deadline of the dependent goal got to the precondition goal.'),
    )

    class Meta:
        unique_together = (
            ('dependent_goal', 'precondition_goal'),
        )
        indexes = [
            models.Index(
                fields=['id'],
                condition=models.Q(deadline_propagated=False),
                name='goals_dependency_deadline_idx',
            ),
        ]


class GoalProgress(models.Model):
    """
    GoalProgress represents a single attempt to achieve a goal.
    As long as it's unfinished, the goal is reserved for the worker which made it.
    """
    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    goal = models.ForeignKey(Goal, on_delete=models.CASCADE, related_name='progress')
    success = models.BooleanField(null=True, help_text=_('Empty when unfinished.'))
    expires_at = models.DateTimeField(
        null=True,
        help_text=_('When the goal will be taken from the worker, if still unfinished.'),
    )
    created_at = models.DateTimeField(default=timezone.now)
    time_taken = models.DurationField(null=True)
    message = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ('goal', '-created_at')
        constraints = [
            models.UniqueConstraint(  # also for finding expired ones
                fields=['goal'],
                condition=models.Q(success=None),
                name='goals_unfinished_progress',
            ),
        ]


@transaction.atomic
def block_goal(goal_id: uuid.UUID) -> Goal:
    """
    Mark the goal as blocked, so it will not be pursued.
    A worker working on it loses its reservation, so its finish() will not be called.
    """
    goal = Goal.objects.select_for_update().get(id=goal_id)
    if goal.state not in PROCESSING_STATES:
        raise ValueError(f'Cannot block goal in state {goal.state}')
    goal.progress.filter(success__isnull=True).delete()
    mark_as_failed([goal_id], target_state=GoalState.BLOCKED)
    return goal


@transaction.atomic
def unblock_retry_goal(goal_id: uuid.UUID) -> Goal:
    """
    Mark the goal as unblocked, so it can be pursued again.
    """
    goal = Goal.objects.select_for_update().get(id=goal_id)
    if goal.state not in NOT_GOING_TO_HAPPEN_SOON_STATES:
        raise ValueError(f'Cannot unblock/retry goal in state {goal.state}')
    _mark_as_unfailed([goal_id])
    return goal


def mark_as_failed(goal_ids: list[uuid.UUID], target_state: GoalState) -> None:
    """
    All goals must be in PROCESSING_STATES, and not reserved, see block_goal().
    You must be in a transaction and have a lock on the goals.
    """
    assert target_state in NOT_GOING_TO_HAPPEN_SOON_STATES
    if not goal_ids:
        return
    Goal.objects.filter(id__in=goal_ids).update(state=target_state)
    _update_dependents(goal_ids, failed_delta=1)


def _mark_as_unfailed(goal_ids: list[uuid.UUID]) -> None:
    """
    All goal_ids must be in NOT_GOING_TO_HAPPEN_SOON_STATES.
    You must be in a transaction and have a lock on the goals.
    """
    if not goal_ids:
        return
    Goal.objects.filter(id__in=goal_ids).update(state=GoalState.WAITING_FOR_DATE)
    _update_dependents(goal_ids, failed_delta=-1)


def _update_dependents(goal_ids: list[uuid.UUID], failed_delta: int) -> None:
    """
    Update counters of goals depending on goal_ids,
    which just failed (failed_delta=1) or stopped failing (failed_delta=-1).
    """
    # In PROCEED precond mode, failed preconditions are treated like achieved.
    # ANY mode keeps a wake-up it got - its handler copes with unmet preconditions anyway.
    proceed = models.Q(precondition_failure_behavior=PreconditionFailureBehavior.PROCEED)
    if failed_delta < 0:
        proceed &= models.Q(preconditions_mode=PreconditionsMode.ALL)

    # Group dependents by how many of goal_ids they depend on - usually all by one.
    dependencies = GoalDependency.objects.filter(
        precondition_goal__in=goal_ids,
    ).values('dependent_goal').annotate(count=models.Count('*'))
    for count in dependencies.values_list('count', flat=True).distinct():
        delta = failed_delta * count
        waiting_for_count = models.Case(
            models.When(proceed, then=models.F('waiting_for_count') - delta),
            default=models.F('waiting_for_count'),
        )
        Goal.objects.filter(
            id__in=dependencies.filter(count=count).values('dependent_goal'),
        ).update(
            waiting_for_failed_count=models.F('waiting_for_failed_count') + delta,
            waiting_for_count=waiting_for_count,
            # A goal let go by failed preconditions waits for them again when they recover.
            state=models.Case(
                models.When(
                    GreaterThan(waiting_for_count, 0),
                    state=GoalState.WAITING_FOR_WORKER,
                    then=models.Value(GoalState.WAITING_FOR_PRECONDITIONS),
                ),
                default=models.F('state'),
            ),
        )


@transaction.atomic
def handle_waiting_for_date(now: datetime.datetime | None = None) -> int:
    """
    Transition goals that are waiting for precondition date and the date has come.
    """
    if now is None:
        now = timezone.now()
    ids = _lock(Goal.objects.filter(
        state=GoalState.WAITING_FOR_DATE,
        precondition_date__lte=now,
    ))
    return Goal.objects.filter(id__in=ids).update(state=GoalState.WAITING_FOR_PRECONDITIONS)


@transaction.atomic
def handle_waiting_for_preconditions() -> int:
    """
    Transition goals that are waiting for precondition goals to be achieved
    and all (or any, depending on mode) preconditions are achieved.
    """
    ids = _lock(Goal.objects.filter(
        state=GoalState.WAITING_FOR_PRECONDITIONS,
        waiting_for_count__lte=0,
    ))
    return Goal.objects.filter(id__in=ids).update(state=GoalState.WAITING_FOR_WORKER)


@transaction.atomic
def handle_waiting_for_failed_preconditions() -> int:
    """
    if a goal is waiting for preconditions that are failed, it's not going to happen soon
    """
    ids = _lock(Goal.objects.filter(
        state=GoalState.WAITING_FOR_PRECONDITIONS,
        precondition_failure_behavior=PreconditionFailureBehavior.BLOCK,
        waiting_for_failed_count__gt=0,
    ))
    mark_as_failed(ids, target_state=GoalState.NOT_GOING_TO_HAPPEN_SOON)
    return len(ids)


@transaction.atomic
def handle_unblocked_goals() -> int:
    """
    Transition goals that have no failed preconditions, yet are marked as not going to happen soon.
    """
    ids = _lock(Goal.objects.filter(
        state=GoalState.NOT_GOING_TO_HAPPEN_SOON,
        waiting_for_failed_count__lte=0,
    ))
    _mark_as_unfailed(ids)
    return len(ids)


def _lock(goals: 'models.QuerySet[Goal]') -> list[uuid.UUID]:
    """
    Lock goals to change their state. Those locked by others are left for a later call.
    """
    return list(goals.select_for_update(skip_locked=True, no_key=True).values_list('id', flat=True))


@transaction.atomic
def handle_deadline_propagation(batch_size: int = 100) -> int:
    """
    Move deadlines of preconditions earlier, to the deadline of goals depending on them.
    Each call goes one level down the dependency graph.
    Locked goals (like the ones being saved) are left for a later call, so we never wait for them.
    """
    # goals with a moved deadline pass it to their dependencies
    goal_ids = list(Goal.objects.filter(
        deadline_propagated=False,
    ).order_by(
        'deadline',
    ).select_for_update(
        skip_locked=True,
        no_key=True,
    ).values_list('id', flat=True)[:batch_size])
    _late_dependencies().filter(dependent_goal_id__in=goal_ids).update(deadline_propagated=False)
    Goal.objects.filter(id__in=goal_ids).update(deadline_propagated=True)

    # dependencies pass it to their preconditions, if we can lock them
    dependency_ids = [dependency.id for dependency in GoalDependency.objects.filter(
        deadline_propagated=False,
    ).order_by(
        'id',
    ).select_related(
        'precondition_goal',
    ).only(
        'precondition_goal__id',
    ).select_for_update(
        skip_locked=True,
        no_key=True,
        of=('self', 'precondition_goal'),
    )[:batch_size]]
    late_dependencies = _late_dependencies().filter(id__in=dependency_ids)
    Goal.objects.filter(id__in=late_dependencies.values('precondition_goal_id')).update(
        deadline=models.Subquery(late_dependencies.filter(
            precondition_goal_id=models.OuterRef('id'),
        ).values('precondition_goal_id').annotate(
            min_deadline=models.Min('dependent_goal__deadline'),
        ).values('min_deadline')),
        # Their dependencies get marked by the next call.
        # Marking them here could deadlock with another call holding them.
        deadline_propagated=False,
    )
    GoalDependency.objects.filter(id__in=dependency_ids).update(deadline_propagated=True)
    return len(goal_ids) + len(dependency_ids)


def _late_dependencies() -> 'models.QuerySet[GoalDependency]':
    """
    Dependencies where the precondition has a later deadline than the goal depending on it.
    """
    return GoalDependency.objects.filter(
        precondition_goal__deadline__gt=models.F('dependent_goal__deadline'),
    ).exclude(
        precondition_goal__state=GoalState.ACHIEVED,
    )


# The goal whose handler is running
current_goal: ContextVar[Goal | None] = ContextVar('current_goal', default=None)


def remove_old_goals(now: datetime.datetime | None = None) -> int:
    if now is None:
        now = timezone.now()
    retention_seconds = getattr(settings, 'GOALS_RETENTION_SECONDS', 60 * 60 * 24 * 7)
    if retention_seconds is None:
        return 0
    try:
        with transaction.atomic():
            ids_to_delete_qs = Goal.objects.filter(
                state=GoalState.ACHIEVED,
                created_at__lt=now - datetime.timedelta(seconds=retention_seconds),
            ).select_for_update(
                skip_locked=True,
            ).values_list('id', flat=True)
            ids_to_delete = list(ids_to_delete_qs[:100])
            if not ids_to_delete:
                return 0
            GoalDependency.objects.filter(precondition_goal_id__in=ids_to_delete).delete()
            GoalDependency.objects.filter(dependent_goal_id__in=ids_to_delete).delete()
            Goal.objects.filter(id__in=ids_to_delete).delete()
            logger.info('Deleted %s old, achieved goals', len(ids_to_delete))
            return len(ids_to_delete)
    except models.ProtectedError as e:
        logger.warning('When cleaning old goals: %s', e)
        return 0


class RetryMeLater:
    """
    Like a process yielding in operating system.
    """
    def __init__(
        self,
        precondition_date: datetime.datetime | None = None,
        precondition_goals: Iterable[Goal] | None = (),
        message: str = '',
    ):
        self.precondition_date = precondition_date
        self.precondition_goals = precondition_goals
        self.message = message


class RetryMeLaterException(RetryMeLater, Exception):
    pass


class AllDone:
    """
    The goal is achieved.
    """
    def __init__(self, message: str = '') -> None:
        self.message = message


class Failed:
    """
    The attempt failed, like after an exception, but what the method wrote is saved.
    """
    def __init__(self, message: str = '') -> None:
        self.message = message


type Outcome = AllDone | RetryMeLater | Failed


class Handler(ABC):
    """
    A handler with something slow to do. An instance lives for a single attempt to achieve a goal,
    so methods can pass anything between them in attributes. `progress` describes this attempt.

    Handlers without slow parts can be functions, which are like finish(), but get the arguments.
    """
    # For work(), instead of GOALS_WORK_TIME_LIMIT_SECONDS. Can be also set by prepare().
    work_time_limit: datetime.timedelta | None = None

    def __init__(self, progress: GoalProgress) -> None:
        self.progress = progress

    @property
    def goal(self) -> Goal:
        return self.progress.goal

    def prepare(self, *args: Any, **kwargs: Any) -> Outcome | None:
        """
        Runs in a read-only transaction, with arguments given to schedule(). Read what the work needs.
        Return an outcome if there is nothing to work on.
        """

    @abstractmethod
    def work(self) -> None:
        """
        Runs outside of transactions, in another thread, without access to the database.
        """

    @abstractmethod
    def finish(self) -> Outcome:
        """
        Runs in a transaction, which also moves the goal to its next state. Save results of the work.
        """


type AnyHandler = type[Handler] | Callable[..., Outcome]


type JsonSerializable = str | int | float | bool | None | Iterable['JsonSerializable'] | dict[str, 'JsonSerializable']


def schedule(
    func: AnyHandler | str,
    args: Iterable[JsonSerializable] | None = None,
    kwargs: dict[str, JsonSerializable] | None = None,
    precondition_date: datetime.datetime | None = None,
    precondition_goals: Iterable[Goal] | None = None,
    blocked: bool = False,
    deadline: datetime.datetime | None = None,
    listen: bool = False,
    preconditions_mode: PreconditionsMode = PreconditionsMode.ALL,
    precondition_failure_behavior: PreconditionFailureBehavior = PreconditionFailureBehavior.BLOCK,
) -> Goal:
    """
    Schedule a goal to be pursued.

    ``func`` may be a function or a Handler class, in which case its fully-qualified name is
    derived automatically, or a string which is treated directly as the
    handler's fully-qualified name (``module.func_name``).
    """
    state = GoalState.WAITING_FOR_DATE

    instructions_dict: dict[str, JsonSerializable] = {}
    if args is not None:
        instructions_dict['args'] = args
    if kwargs is not None:
        instructions_dict['kwargs'] = kwargs

    if instructions_dict:
        instructions = instructions_dict
    else:
        instructions = None

    if precondition_date is None:
        precondition_date = timezone.now()
        state = GoalState.WAITING_FOR_PRECONDITIONS
    if precondition_goals is None:
        precondition_goals = []
    if (
        not precondition_goals and
        state == GoalState.WAITING_FOR_PRECONDITIONS
    ):
        state = GoalState.WAITING_FOR_WORKER
    if blocked:
        state = GoalState.BLOCKED

    if isinstance(func, str):
        func_name = func
    else:
        module = inspect.getmodule(func)
        if module is None:
            raise ValueError('Cannot determine module of the function')
        func_name = module.__name__ + '.' + func.__name__

    parent_goal = current_goal.get()
    if deadline is None and parent_goal is not None:
        deadline = parent_goal.deadline
    elif deadline is None:
        default_deadline_delta = datetime.timedelta(
            seconds=getattr(settings, 'GOALS_DEFAULT_DEADLINE_SECONDS', 7 * 24 * 60 * 60),
        )
        deadline = timezone.now() + default_deadline_delta

    goal = Goal(
        state=state,
        handler=func_name,
        instructions=instructions,
        precondition_date=precondition_date,
        deadline=deadline,
        preconditions_mode=preconditions_mode,
        precondition_failure_behavior=precondition_failure_behavior,
    )

    with middleware('GOALS_SCHEDULE_MIDDLEWARE', goal):
        if listen:
            listen_goal_progress(goal.id)
        with transaction.atomic():
            goal.save()
            add_precondition_goals(goal, precondition_goals)
    return goal


def get_waiting_for_count(goal: Goal, not_achieved_count: int, failed_count: int) -> int:
    """
    waiting_for_count of a goal that starts waiting now.
    """
    count = not_achieved_count
    if goal.precondition_failure_behavior == PreconditionFailureBehavior.PROCEED:
        # in PROCEED precond mode, failed preconditions are treated like achieved
        count -= failed_count
    if goal.preconditions_mode == PreconditionsMode.ANY:
        # in ANY mode we wait for any one of them
        count = min(count, 1)
    return count


def add_precondition_goals(goal: Goal, precondition_goals: Iterable[Goal] | None, woken_up: bool = False) -> None:
    """
    Make the goal wait for precondition_goals.
    woken_up means that one of preconditions it already has was achieved after the handler was called.
    """
    if precondition_goals is None:
        # retry immediately
        goal.waiting_for_count = 0
        goal.save(update_fields=[
            'waiting_for_count',
        ])
        return

    # Lock and retrieve new precondition goals that aren't already dependencies
    # This locking is critical to prevent a race condition where:
    # 1. We check a precondition goal's state (not achieved)
    # 2. Before we create the dependency, that precondition becomes achieved
    # 3. The achievement event can't decrease our waiting_for_count because the dependency doesn't exist yet
    # 4. We set waiting_for_count=1 based on step 1's observation
    # 5. Result: waiting_for_count stays at 1 forever, never reaching zero
    new_precondition_goals = list(Goal.objects.filter(
        id__in=[g.id for g in precondition_goals],
    ).exclude(
        dependent_goals=goal,
    ).select_for_update(no_key=True))

    # add to our preconditions
    goal.precondition_goals.add(*new_precondition_goals)
    # Preconditions will get our deadline, if it's sooner. See handle_deadline_propagation.
    # We don't update them here, because that would lock their preconditions, all the way down.
    _late_dependencies().filter(
        dependent_goal=goal,
        precondition_goal__in=new_precondition_goals,
    ).update(deadline_propagated=False)

    # update waiting-for counters
    for precondition_goal in new_precondition_goals:
        if precondition_goal.state != GoalState.ACHIEVED:
            goal.waiting_for_not_achieved_count += 1
        if precondition_goal.state in NOT_GOING_TO_HAPPEN_SOON_STATES:
            goal.waiting_for_failed_count += 1

    goal.waiting_for_count = get_waiting_for_count(
        goal, goal.waiting_for_not_achieved_count, goal.waiting_for_failed_count,
    )

    if goal.preconditions_mode == PreconditionsMode.ANY:
        if woken_up:
            goal.waiting_for_count = 0
        # Detect the case where some precondition completed in the span between
        # handler checked the preconditions and we locked them.
        # We assume that precondition_goals contain the version checked by the handler.
        # This is releavnt only for ANY precond mode - because we are interested in act of
        # precond becoming achieved, not the final state like in ALL mode.
        orig_preconds_by_id = {g.id: g for g in precondition_goals}
        for precondition_goal in new_precondition_goals:
            orig_goal = orig_preconds_by_id[precondition_goal.id]
            if (
                orig_goal.state != GoalState.ACHIEVED and
                precondition_goal.state == GoalState.ACHIEVED
            ) or (
                goal.precondition_failure_behavior == PreconditionFailureBehavior.PROCEED and
                orig_goal.state not in NOT_GOING_TO_HAPPEN_SOON_STATES and
                precondition_goal.state in NOT_GOING_TO_HAPPEN_SOON_STATES
            ):
                goal.waiting_for_count = 0

    goal.save(update_fields=[
        'waiting_for_count',
        'waiting_for_not_achieved_count',
        'waiting_for_failed_count',
    ])
