# Design

> There are two ways of constructing a software design: One way is to make it so simple that there are obviously no deficiencies, and the other way is to make it so complicated that there are no obvious deficiencies.
>
> C.A.R. Hoare

## Problem

A goal used to be pursued in one transaction, and its lock meant "somebody works on it".
So every working handler held a database connection, even when all it did was wait for a remote API.
Managed databases allow few connections, so they ran out long before anything else did.

## The mechanism

    transaction:      reserve the goal
    transaction:      still ours?   prepare()   next state      reads
    no transaction:                 work()                      doesn't use the database
    transaction:      still ours?   finish()    next state      writes

- Transactions run in the main thread of a worker, on its only connection.
- `work()` runs in an executor, without access to the database.
- If the database becomes unavailable during work, results wait for it.

So a worker process needs one connection however many goals it pursues,
because there is no other place where a connection could be used.

`prepare()` and `finish()` are called by the same code. A step that gives an outcome or raises ends the attempt.
Otherwise the goal just stays reserved, and the attempt goes on.
A function is a handler with only the last step.

An exception is saved as `Failed()`, in a new transaction, because the one of the step was rolled back.

## Reservations

A `GoalProgress` is created when an attempt starts, and finished when it ends.
**An unfinished progress is the reservation.** It tells whose the goal is and since when.
The database allows only one for a goal.
It expires at a time set in advance, not renewed by the worker, so a hung handler can't keep a goal forever.

A worker that lost its goal (too slow, or somebody blocked it) can't finish it,
because its progress is already finished or deleted.
A goal which wasn't finished in time counts a failed attempt, whatever the reason.

That protects the goal, but not the worker: a thread can't be killed, so hung work would occupy it forever.
Only ending the process frees it. So the worker stops itself the same way as when it's told to,
which gives other goals a chance to finish.

Reserving in the transaction of `prepare()` would save one transaction.
But then a goal that crashes the process would leave no trace.
It would be picked again at once, crash another worker, and stop the whole queue.

## Why `prepare()` is read-only

What it wrote would stay committed when the handler fails later, and nobody would clean it up.
Its row locks would end before the work starts, protecting nothing.
So what a handler writes is atomic with the state of the goal, unless it opens its own connection.

It can still give an outcome, because that's a decision based on what it read, and saving it is up to us.
That's also why it's only a read-only savepoint: we write in the same transaction.

## Why a class

Code in methods called by a framework doesn't claim to know where the transaction starts and ends.
These transactions are larger than what the developer writes: they contain bookkeeping before and after it.
Other notations we tried say something else:

- **`with work():`** Its body can't be moved to another thread, so every handler would need a thread and a connection.
- **`yield work`** in a generator. Hides a commit in the middle of a function.
- **`with goal.transaction():`** Says that the transaction is exactly the block, which isn't true.
- **`async def`.** Hides commits like `yield`. Django refuses to use the synchronous ORM in an event loop, and has no asynchronous transactions.
- **Passing results between methods as arguments.** There can be many of them, and attributes need no packing.

A handler that needs more steps should be a few goals, or save its progress and return `RetryMeLater()`.

## Limitations

- When `prepare()` finds out that something must be written instead of working, like scheduling other goals,
  the handler has to get through `work()` to do it in `finish()`.
- Work can be repeated, if a worker dies or loses its connection before `finish()` commits.
  That was so with one transaction too, since a rollback doesn't undo a call to an API.
- A dead worker is noticed only when its reservation expires.
- Data read in `prepare()` can be stale in `finish()`.
- A slow transaction, or one waiting for a lock, stops the whole process. Other processes go on.

## Preconditions in ANY mode

A precondition can be achieved after the handler checked it, because the goal isn't locked during the work.
So `waiting_for_count` is compared with the one from the reservation, and the goal is pursued again if it went down.
