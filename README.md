# Django Goals

Django Goals is a database-native workflow engine for Django. Unlike traditional task queues that need Redis or RabbitMQ, it uses PostgreSQL's transaction system to coordinate work - no additional infrastructure required. Tasks are stateful Django models that can pause, resume, and dynamically modify their dependencies while running.

You can use Django Goals as a classic DAG workflow engine, where you define task dependencies upfront and the system executes them in the correct order.

When you need more flexibility, Django Goals allows you to dynamically add dependencies - modify the DAG while it is progressing. This pattern requires you to write idempotent handlers, but naturally handles failures and complex business workflows - tasks simply check their current state and decide what to do next.

## Features
- **No extra infrastructure** - your PostgreSQL database is the queue. No Redis, no RabbitMQ, no separate result store.
- **One connection per worker process** - slow parts of handlers run in threads without access to the database, so hundreds of tasks waiting for remote APIs share a single connection.
- **Transactional results** - what a task writes at the end commits atomically with its state change, and a task scheduled inside `transaction.atomic()` becomes visible to workers only if your transaction commits. The "task ran but the data was rolled back" class of bugs disappears.
- **Workflows, not just tasks** - goals declare preconditions (dates and other goals), and a running goal can pause itself and add new preconditions mid-flight, growing the DAG dynamically.
- **Everything is a Django model** - inspect, query, and manage goals with the ORM and the admin like any other data.
- **Middleware** - context managers around attempts and scheduling, for cross-cutting concerns like Sentry tracing.
- **Built for failure** - automatic retries, failure propagation through the dependency graph, and goals taken back from workers that crashed.
- **Deadline-driven prioritization** - goals with the nearest deadlines are picked up first, and tiered workers can reserve capacity for urgent work.

## Requirements

- PostgreSQL with the `psycopg` (version 3) driver. Django Goals relies on `SELECT ... FOR UPDATE SKIP LOCKED`; other databases are not supported.
- Django 5.2+, Python 3.13+

## Installation

Install the package using pip:

```bash
pip install django-goals
```

Add django_goals to your INSTALLED_APPS in your Django settings:

```python
INSTALLED_APPS = [
    ...,
    'django_goals',
    'django_object_actions',  # django-goals dependency
]
```

Run the migrations to create the necessary database tables:

```bash
python manage.py migrate
```

## Setup and Usage

### Defining a Goal

Define a goal by scheduling it with a handler function. The handler function contains the logic for achieving the goal.

```python
# handlers.py

from django_goals.models import AllDone, Handler

class Summarize(Handler):
    def prepare(self, document_id):
        self.document = Document.objects.get(id=document_id)

    def work(self):
        self.summary = remote_api.summarize(self.document.text)

    def finish(self):
        self.document.summary = self.summary
        self.document.save(update_fields=['summary'])
        return AllDone()
```

- `prepare()` gets arguments of `schedule()`, and reads what the work needs. It runs in a read-only transaction.
- `work()` is for anything slow, like a remote API or long computations. It runs outside of transactions, in a thread where the database can't be used.
- `finish()` saves results. It runs in another transaction, which also moves the goal to its next state.

These transactions are larger than the methods: Django Goals adds its own bookkeeping to both.

An instance lives for a single attempt, so pass anything between methods in attributes. The goal is in `self.goal`, and `self.progress` is the `GoalProgress` of this attempt. Previous ones are in `self.goal.progress`.

If there is nothing to work on, `prepare()` can return an outcome, and the attempt ends there. Whatever is to be written, also by `schedule()`, belongs to `finish()`.

A handler which never has anything slow to do can be a function. It's like `finish()` alone, but gets the arguments:

```python
def publish(goal, document_id):
    Document.objects.filter(id=document_id).update(published=True)
    return AllDone()
```

A handler does one slow thing. For more of them, schedule a goal for each, waiting for the previous one:

```python
def schedule_processing(document_id):
    downloaded = schedule(Download, args=[document_id])
    summarized = schedule(Summarize, args=[document_id], precondition_goals=[downloaded])
    schedule(Notify, args=[document_id], precondition_goals=[summarized])
```

Then each is retried on its own: when the summary fails, the document isn't downloaded again.

The handler signals the outcome by its return value:

- `AllDone(message=...)` - the goal is achieved.
- `RetryMeLater(precondition_date=..., precondition_goals=..., message=...)` - call the handler again later, optionally after a date and/or after other goals are achieved. This is not a failure - think of it as a process yielding control. When returning is inconvenient, you can equivalently `raise RetryMeLaterException(...)`.
- `Failed(message=...)` - the attempt failed and will be retried, but what the method wrote is saved. Use it to keep a trace of the failure, like an error to show to users. Unlike an exception, it isn't logged as an error.
- Raising an exception, or returning anything else - the attempt failed and will be retried (see [Monitoring and Managing Goals](#monitoring-and-managing-goals)).

Returning saves what the method wrote, and raising rolls it back (except `RetryMeLaterException`, which is a way of returning). `finish()` isn't called when `work()` raises, so catch errors you want to react to:

```python
    def work(self):
        self.error = None
        try:
            self.summary = remote_api.summarize(self.document.text)
        except remote_api.Error as e:
            self.error = str(e)

    def finish(self):
        if self.error is not None:
            self.document.error = self.error
            self.document.save(update_fields=['error'])
            return Failed(self.error)
        ...
```

A handler may be called multiple times for the same goal, also after its work was done. So check the current state and decide what remains to be done, and pass idempotency keys to APIs that support them (`goal.id` is a good one, `progress.id` is not, because it's different in every attempt).

What you read in `prepare()` can change before `finish()`. Save only the fields you computed, like above, or read again with `select_for_update()`.

Give timeouts to your API clients. Work that hangs can't be interrupted without restarting the whole worker, see [Running Workers](#running-workers).

Mistakes are reported:

| Mistake | What happens |
|---|---|
| Using the database in `work()`, also by a lazy relation or queryset | the attempt fails |
| Writing to the database or locking rows in `prepare()`, also by `schedule()` | the attempt fails |
| Returning something from `work()` instead of keeping it in an attribute | the attempt fails |
| Forgetting to return the outcome | the attempt fails |
| A handler class without `work()` or `finish()` | the attempt fails before any work |
| Slow things in `prepare()`, `finish()` or a function, which stop the whole worker process | a warning |

Only the thread of `work()` is guarded. A thread started by it can use the database, on a connection of its own, which it must close. Use that when something must be written during the work, but remember that it counts against the connection limit.

If you have a function which is slow and uses the database at the same time, decorate it with `django_goals.legacy.own_connection()` until you split it. It runs in a thread, with its own connection and transaction. It may be called again after it succeeded, so it must cope with that.

See [design.md](design.md) for the reasons behind this design.

### Scheduling goals

```python
# schedule_goals.py

from django.utils import timezone
from .handlers import my_goal_handler
from django_goals.models import schedule

goal = schedule(
    my_goal_handler,
    args=[...],
    kwargs={...},
    precondition_date=timezone.now() + timezone.timedelta(days=1)
)
```

The first argument may be the handler callable (its fully-qualified name is derived automatically) or a string that is used directly as the handler's fully-qualified name (`"myapp.handlers.my_goal_handler"`). The string form is handy when the handler isn't importable at schedule time.

Other `schedule()` arguments:

- `args`, `kwargs` - arguments passed to the handler. Must be JSON-serializable.
- `precondition_goals` - goals that must be achieved before this one is pursued.
- `preconditions_mode` - how multiple precondition goals are combined (see below).
- `precondition_failure_behavior` - what happens when a precondition fails (see below).
- `deadline` - goals with sooner deadlines are picked up first. Defaults to `now() + GOALS_DEFAULT_DEADLINE_SECONDS`, or to the current goal's deadline when scheduling from inside a handler. A goal's deadline propagates recursively to its preconditions, moving theirs earlier if needed. Workers do it in the background, one level of preconditions per turn.
- `blocked=True` - create the goal in the `BLOCKED` state.

`schedule()` only writes to the database, so you can call it inside `transaction.atomic()` together with your business-data changes - the goal becomes visible to workers if and only if your transaction commits.

### Preconditions Mode

When scheduling a goal with preconditions, you can specify how these preconditions should be evaluated using `preconditions_mode`:

```python
from django_goals.models import schedule, PreconditionsMode

goal = schedule(
    my_handler,
    precondition_goals=[goal1, goal2],
    preconditions_mode=PreconditionsMode.ANY  # or PreconditionsMode.ALL (default)
)
```

There are two modes available:

- **ALL** (default) - All preconditions must be achieved before the goal can be pursued.
- **ANY** - Goal can be pursued if any of its preconditions is achieved.

#### ANY Mode Behavior

In ANY mode, there can be a situation when a goal's handler will be invoked while some of the goal's preconditions are not achieved. This has some special characteristics:

1. **Achievement without all preconditions done** - A goal can be achieved (`AllDone()`) even if some of its preconditions are not met.

2. **RetryMeLater Behavior**:
   - When handler returns `RetryMeLater()` with no precondition goals (`precondition_goals=[]`), the system will:
     - Retry immediately if all existing preconditions are achieved
     - Wait for any not-achieved precondition otherwise
   - When handler returns `RetryMeLater(precondition_goals=None)`, the goal will retry immediately, regardless of preconditions' state. ALL mode ignores the `None`, and still waits for all of them

See `example_app/partition_sort.py` for a quicksort-like workflow built on ANY mode.

### Precondition Failure Behavior

By default (`PreconditionFailureBehavior.BLOCK`), when a precondition goal fails, the dependent goal transitions to `NOT_GOING_TO_HAPPEN_SOON` and is not pursued - failure propagates down the dependency graph, and retrying the failed goal unblocks dependents again. In ANY mode, this happens only when all preconditions the goal still waits for failed. With `precondition_failure_behavior=PreconditionFailureBehavior.PROCEED`, failed preconditions are treated like achieved ones: in ALL mode, the goal is pursued once every precondition has either succeeded or failed, and in ANY mode once one of them has. The handler can inspect them and decide what to do.

### Running Workers

Run the worker to process the goals:

```bash
python manage.py goals_worker --threads 100
```

It pursues up to 100 goals at once. Its main thread runs all transactions, using a single database connection, and also moves goals through date and precondition transitions, takes goals back from dead workers and deletes old goals.

Threads are cheap when work waits. To use more CPU cores, or when transactions take most of the time, run more processes.

A transaction waiting for a lock stops the whole process. Setting `lock_timeout` in PostgreSQL limits that.

On `SIGTERM` the worker finishes goals it works on and exits. If it's killed before that, other workers take these goals over within about a minute (see `GOALS_RESERVATION_SECONDS`), and it counts as a failed attempt. When your hosting kills processes soon after `SIGTERM`, use for example `--stop-timeout-seconds 20`: goals which are still being worked on after that time are given back, so other workers start them over at once, and it's not a failure. A slow function can't be given back, because the main thread is busy with it.

Run workers under something that starts them again, like Kubernetes or systemd with `Restart=on-failure`. When `work()` exceeds its time limit, it probably hangs, and a thread can't be killed. So the worker logs an error, stops as after `SIGTERM`, without waiting for that work, and exits with an error code. This doesn't help when `prepare()`, `finish()` or a function hangs, because they run in the main thread.

#### Deadline horizons

Threads can be limited to goals with deadlines within a specific time frame:

```bash
# 2 threads only handle goals with deadlines within the next 30 minutes
# and 3 threads handle all goals
python manage.py goals_worker --threads 2:30m --threads 3
```

This is useful for ensuring that urgent goals (with near deadlines) always have dedicated threads available, even when all others are busy with long-running tasks. The horizon is a number with a unit: `s`, `m`, `h`, `d` or `w`.

#### Exiting

`--once` makes the worker exit when it runs out of work - useful in batch jobs. `--max-progress-count 100` makes it exit after pursuing 100 goals, which minimizes the impact of memory leaks.

#### Tests

`django_goals.worker.worker(once=True)` pursues goals until nothing is left to do. It works in tests wrapped in a transaction, because only the calling thread uses the database.

### Monitoring and Managing Goals

Django Goals provides an admin interface for monitoring and managing goals. You can see the state of each goal, retry failed goals, block or unblock goals, and view the progress of each goal.


Goals can be in various states:

- **BLOCKED** - Goal is explicitly marked not to be pursued.
- **WAITING_FOR_DATE** - Goal cannot be pursued yet because it is allowed only after a future date.
- **WAITING_FOR_PRECONDITIONS** - Goal cannot be pursued yet because other goals need to be achieved first.
- **WAITING_FOR_WORKER** - Goal is ready to be pursued and we are waiting for a worker to pick it up.
- **WORKING** - A worker works on the goal. It has limited time to finish, see `GOALS_WORK_TIME_LIMIT_SECONDS`.
- **ACHIEVED** - The goal has been achieved.
- **GIVEN_UP** - There have been too many failed attempts when pursuing the goal.
- **NOT_GOING_TO_HAPPEN_SOON** - The goal is waiting for a precondition that won't be achieved soon.

The state transitions are managed automatically based on the preconditions and the outcome of the handler function.

When a handler raises an exception, the goal is retried after about 10, 20, 40, ... seconds (doubling each time, plus a random part); after `GOALS_GIVE_UP_AT` failed attempts it transitions to `GIVEN_UP`. This is only the default strategy, see `GOALS_RETRY_STRATEGY`. Independently, a goal that accumulates `GOALS_MAX_PROGRESS_COUNT` progress records without being achieved is also given up.

A handler that crashes the whole worker process (segfault, OOM kill) counts as a failed attempt too, once its reservation expires. So does every other goal the process was working on.

Blocking a goal while it's `WORKING` cancels it: `work()` isn't interrupted, but `finish()` won't be called.

There are also management commands for operations work:

- `python manage.py goals_retry [--limit N]` - retry all goals in the `GIVEN_UP` state.
- `python manage.py goals_fsck` - verify and fix the denormalized precondition counters on all goals.

### Settings

`GOALS_WORK_TIME_LIMIT_SECONDS` - How long `work()` may take. After that it counts as a failed attempt, and the worker exits. Slow handlers can have a `work_time_limit` attribute (a `timedelta`), also set by `prepare()`, when it depends on the goal. Default is `600` (10 minutes).

`GOALS_RESERVATION_SECONDS` - How long goals of a worker that died wait before other workers take them over. A living worker renews them every quarter of that time, between transactions. So set it much higher than your slowest `prepare()`, `finish()` or function takes: a worker busy with one for longer loses other goals it works on, and their work is repeated. The same happens when it can't reach the database for that long. Use the same value for all workers. Default is `60`.

`GOALS_TRANSACTION_WARNING_SECONDS` - Log a warning when `prepare()`, `finish()` or a function takes longer. Default is `1`.

`GOALS_RETRY_STRATEGY` - Path to a function called with a goal that just failed, in a transaction. It returns a `timedelta` to wait before the next attempt, or `None` to give up. It's called also when a worker died, so it's the place to react to giving up: wrap the default one and save what you need when it returns `None`. Goals given up because of `GOALS_MAX_PROGRESS_COUNT` are the exception. Default is `'django_goals.retries.exponential_backoff'`.

`GOALS_GIVE_UP_AT` - Number of failed attempts after which the default retry strategy gives up. Default is `4`.

`GOALS_MAX_PROGRESS_COUNT` - Maximum number of progress entries a goal can have. Useful for limiting impact of bugs in handler functions. Instead of spinning indefinitely and filling up the database, the goal will be marked as failed. Set it to `None` to disable the limit. Default is `100`.

`GOALS_RETENTION_SECONDS` - Number of seconds to keep achieved goals in the database for. Set to `None` to keep them indefinitely. Default is `60 * 60 * 24 * 7` (1 week).

`GOALS_DEFAULT_DEADLINE_SECONDS` - If the `schedule` function is called without a `deadline` argument, it is assigned deadline of `now() + timedelta(seconds=GOALS_DEFAULT_DEADLINE_SECONDS)`. Default is `60 * 60 * 24 * 7` (1 week).

`GOALS_MIDDLEWARE` - List of context managers entered for every attempt to achieve a goal, called with a `django_goals.pursuit.Attempt`. Default is `[]`. If you use Sentry, add `'django_goals.sentry.trace'` to get a `queue.process` transaction for every attempt.

`GOALS_EXECUTOR` - Path to a function called with `max_workers`, returning a [`concurrent.futures.Executor`](https://docs.python.org/3/library/concurrent.futures.html) to run work in. Default is `ThreadPoolExecutor`. This is the place for limits and monitors specific to your operating system. For example, `example_project/executor.py` runs work in processes with limited memory. Then attributes of handlers must be picklable. Killing one of these processes breaks a `ProcessPoolExecutor`, so the worker exits, and should be started again.

`GOALS_SCHEDULE_MIDDLEWARE` - List of context managers entered when scheduling a goal, called with the goal before it's saved. Default is `[]`. Sentry users can add `'django_goals.sentry.trace_schedule'` to connect scheduling and execution with distributed tracing.

## Performance

### Connections

A worker process uses one connection, however many goals it pursues. If handlers use other databases, it's one for each of them.

A process runs its transactions one after another, so the time of a round trip to the database and of a commit limits how many goals it gets through. More processes help, because PostgreSQL flushes concurrent commits together.

Idle workers poll the database every second. It costs the same for any number of threads. Use for example `--poll-seconds 0.1` when somebody waits for the result.

Measure your own case with `goals_perftest` from the example app.

### Database Optimization

- Optimized database layout with indexes for all state transitions
- No full table scans during standard operations
- Uses PostgreSQL's SKIP LOCKED feature, so workers don't wait for each other
- Transactions are short, however long the work of handlers takes

## More design info

A single task/goal can be executed in many "pieces". For example, the handler function can dynamically decide to terminate the execution and request processing at a later date. Preconditions can be modified in each execution. In other words, a worker may pursue the goal in many tries and modify preconditions in each try.

We use Django ORM to store state. No other component is required, like a Redis queue or something. This is for simplicity of deployment.

We rely on short transactions to distribute goals across workers. A reservation expires unless its worker renews it, so nothing has to watch over workers.

The system is intended to be simple in terms of code. We try to focus on narrow and simple (yet powerful) functionality and export out-of-scope concerns to other components. For example, we are not implementing worker reincarnation strategy or error reporting.
