# TODO

## Bugs

Reproduced against 0.7.7. Goals are locked only in `prepare()` and `finish()` now, not during `work()`, so it's less likely.

- Adding preconditions locks them, so it waits for those being finished,
  and deadlocks when it holds a goal whose counters are being updated:
  `RetryMeLater(precondition_goals=[a, b])` when `a` depends on `b` and is newer
  (preconditions are locked newest first),
  or an ANY-mode goal scheduling something after its precondition still being finished.
  Postgres aborts one side after `deadlock_timeout`, which is a failed attempt, so its work is repeated.
  Ways to fix it are under Decide.

## Investigate

- Picking used to get several times slower when the goal table wasn't vacuumed.
  Probably every pick walked through index entries of goals already pursued,
  which are at the head of the queue, and can't be skipped while any older transaction is open.
  Workers have only short transactions now, so check if it still happens:
  `EXPLAIN (ANALYZE, BUFFERS)` of the pick on a bloated table, also with a long transaction open elsewhere.

## Decide

- Returning from a handler saves what it wrote, and raising rolls it back,
  except `RetryMeLaterException`, which saves. Removing it would leave a rule without exceptions,
  but it's a public API.
- Retrying a `GIVEN_UP` goal allows a single attempt, because old failures still count.
- In ANY mode, a precondition achieved before `schedule()` doesn't make the goal ready,
  so it waits for another one, or is not going to happen soon if the others failed.
  README says that any achieved precondition is enough, and the handler hasn't seen this one yet.
  Setting `woken_up` when scheduling would fix it.
- Adding preconditions without waiting for locks.
  Like deadline propagation: skip locked preconditions,
  add their dependencies as not counted yet,
  and count them in the background once their preconditions can be locked.
  Transitions would update counters only through counted dependencies.
  Locking `FOR KEY SHARE` when adding and `FOR UPDATE` before updating dependents works too,
  but takes raw SQL, a statement per goal,
  and makes workers wait for transactions adding preconditions.

- A hang in `prepare()`, `finish()` or a function stops the whole worker,
  because the main thread is the one looking for overdue work.
  Other workers take over its goals, except the hung one, locked by the open transaction.
  Another thread could watch it and end the process.

## Chores

- `worker()` is long, and keeps its state in local variables.
  A class with a method for each step of the loop would be easier to read.
- `NOTIFY` with a goal id in its text rules out prepared statements,
  though Postgres spends more time planning our statements than executing them.
  It also adds a `pg_stat_statements` entry per goal.
  `SELECT pg_notify(%s, %s)` would solve both.
