# Frappe v16 Transaction and Background-Job Capabilities

**Status:** Architecture research and migration guidance  
**Target:** FlexiRule next major version, compatible with Frappe v15 and v16  
**Research baseline:** Frappe `version-16` branch and current FlexiRule `develop` source, reviewed on 2026-12-12  
**Scope:** Database transaction boundaries, savepoints, transaction callbacks, deferred background jobs, and related job lifecycle APIs.

> This report is an implementation guide, not a claim that every API described here is stable across all future Frappe releases. Validate behavior against the exact Frappe commit used by the compatibility CI matrix.

---

## 1. Executive summary

Frappe already provides most of the primitives FlexiRule needs for transaction-aware asynchronous work. The important distinction is that these primitives operate at different scopes:

1. **A database transaction** is the full unit committed or rolled back by the request, background job, patch, or explicit transaction control.
2. **A savepoint** is a partial database rollback boundary inside that transaction. Rolling back to it does not run the normal transaction rollback callbacks and does not automatically undo non-database side effects or callbacks registered after the savepoint.
3. **Deferred enqueue** controls when a background job is placed on the queue. It does not make the job part of the database transaction, and it does not make savepoint rollback-aware by itself.
4. **Frappe v16 adds/contains a higher-level enqueue deferral context**, `frappe.utils.background_jobs.defer_enqueue_after_commit()`, which can hold enqueue callbacks across intermediate commits and discard them when its scope fails.

### Main recommendation for FlexiRule

Use Frappe's native transaction and job APIs as the default mechanism:

- Use `frappe.enqueue(..., enqueue_after_commit=True)` for work that must not be queued before the enclosing transaction commits.
- Use `defer_enqueue_after_commit()` for a larger workflow that may commit intermediate transactions but must release its deferred jobs only when the overall workflow scope succeeds.
- Keep explicit savepoint-scope handling for work that can be rolled back to a savepoint. The v16 deferral context is useful here when scoped correctly, but it is **not a database savepoint callback manager** and does not automatically observe `frappe.db.rollback(save_point=...)`.
- Do not add a custom queue, outbox, or general-purpose transaction framework merely to reproduce these native capabilities.
- Treat external side effects other than enqueueing (filesystem writes, realtime messages, webhooks, emails sent immediately, etc.) as separate rollback-sensitive work.

---

## 2. The Frappe transaction model

Frappe manages transaction boundaries according to the execution context. Application code should normally allow the framework to own the outer transaction rather than committing from individual business hooks.

| Execution context | Normal successful completion | Uncaught exception |
|---|---|---|
| Web request using POST/PUT | Frappe commits writes at the end of the request | Frappe rolls back the transaction |
| GET request | No implicit commit | No implicit commit |
| Background/scheduled job | Job runner commits after successful job execution | Job runner rolls back |
| Patch | Successful patch execution is committed | Failure prevents successful completion and rolls back |
| Unit tests | Test runner controls commits at test-module/test-runner boundaries | Test failure prevents normal successful completion |

The exact behavior is documented in the [Frappe Database API](https://docs.frappe.io/framework/user/en/api/database). If application code catches an exception, Frappe cannot infer that the operation failed; the code that catches it is responsible for deciding whether and how to roll back.

### 2.1 Full transaction callbacks

Frappe exposes four callback managers on `frappe.db`:

| API | Runs when | Typical purpose |
|---|---|---|
| `frappe.db.before_commit.add(fn)` | Immediately before a full transaction commit | Validate or flush work that must happen before commit |
| `frappe.db.after_commit.add(fn)` | After a full transaction commit | Perform post-commit side effects |
| `frappe.db.before_rollback.add(fn)` | Immediately before a full transaction rollback | Prepare rollback compensation |
| `frappe.db.after_rollback.add(fn)` | After a full transaction rollback | Undo non-database work or clean temporary resources |

These callbacks are transaction-scoped, not savepoint-scoped.

A simplified full commit sequence in the v16 database implementation is:

1. Clear rollback callback queues that no longer apply.
2. Run `before_commit`.
3. Commit the database transaction (or commit-and-chain).
4. Start the next transaction when applicable.
5. Clear the database value cache.
6. Run `after_commit`.

A simplified full rollback sequence is:

1. Clear `before_commit` and `after_commit` callbacks.
2. Run `before_rollback`.
3. Roll back the database transaction (or rollback-and-chain).
4. Start the next transaction when applicable.
5. Clear the database value cache.
6. Run `after_rollback`.

The v16 implementation also catches and logs exceptions raised by after-transaction callbacks. The database transaction has already settled at that point; an after-commit callback failure cannot undo the committed transaction.

**Design implication:** an `after_commit` callback is a notification that the database has committed, not a participant in the atomic database commit. It must be safe to fail independently and should have appropriate logging/monitoring.

### 2.2 Correct use for background jobs

For a job that reads or acts on data written by the current request, prefer:

```python
frappe.enqueue(
    "my_app.tasks.process_document",
    queue="short",
    enqueue_after_commit=True,
    doctype=doc.doctype,
    docname=doc.name,
)
```

This registers the queue insertion as an after-commit callback. The job is not inserted into Redis/RQ before the transaction commits. If the full transaction rolls back, Frappe clears the pending after-commit callbacks and the job is not queued.

Important distinctions:

- `enqueue_after_commit=True` delays **queue insertion**, not job execution until a particular point in the request's Python call stack.
- It does not make the background job part of the caller's database transaction. The worker uses its own execution context and transaction.
- It does not guarantee exactly-once processing. Queue insertion, worker execution, retries, and application-level idempotency remain separate concerns.
- It does not make arbitrary external side effects transactional.

---

## 3. Savepoints are not nested full transactions

Frappe exposes:

```python
frappe.db.savepoint("safe_identifier")
frappe.db.rollback(save_point="safe_identifier")
frappe.db.release_savepoint("safe_identifier")
```

A savepoint lets code undo database changes made after that point while retaining earlier changes in the surrounding transaction.

### 3.1 What savepoint rollback actually does

The v16 `Database.rollback(save_point=...)` implementation executes SQL equivalent to:

```sql
ROLLBACK TO SAVEPOINT safe_identifier
```

and clears the database value cache.

It does **not** run the full-transaction callback lifecycle:

- It does not clear `frappe.db.after_commit`.
- It does not run `before_rollback` or `after_rollback`.
- It does not restore callback-manager state to the moment the savepoint was created.
- It does not undo filesystem changes or other external side effects.

Frappe's own source documentation explicitly warns that rollback watchers cannot work with savepoints and that only database changes are undone. Avoid filesystem writes inside savepoint scopes unless the application implements explicit compensation.

### 3.2 The common async-dispatch bug

Consider this sequence:

1. An operation creates a savepoint.
2. A document hook calls `frappe.enqueue(..., enqueue_after_commit=True)`.
3. The operation fails.
4. The application rolls back to the savepoint and catches the exception.
5. The outer request later commits successfully.

The database writes made after the savepoint are rolled back, but the after-commit enqueue callback may still be pending. The outer commit can therefore queue a job for an operation whose database changes were rolled back.

This is not fixed by `enqueue_after_commit=True` alone. That option protects the **full transaction boundary**, not the savepoint boundary.

### 3.3 Savepoint identifiers

Frappe interpolates the savepoint identifier into SQL. Do not build it from user-controlled Process names, operation labels, or other strings that may contain spaces or SQL punctuation.

Use an internally generated identifier, for example:

```python
savepoint_name = f"fr_process_{uuid.uuid4().hex}"
frappe.db.savepoint(savepoint_name)
```

Use the same generated identifier for rollback/release. This also avoids collisions between nested or repeated operation attempts.

---

## 4. Frappe v16: deferred enqueue scopes

The v16 `frappe.utils.background_jobs` module provides:

```python
from frappe.utils.background_jobs import defer_enqueue_after_commit

with defer_enqueue_after_commit():
    frappe.enqueue(
        "my_app.tasks.process_document",
        enqueue_after_commit=True,
        docname=doc.name,
    )
    # More work, potentially including an intermediate commit.
```

The helper returns a context manager that temporarily holds callbacks created by `frappe.enqueue(..., enqueue_after_commit=True)`.

### 4.1 Semantics confirmed in the v16 source

The v16 implementation has the following behavior:

- On entry, it installs a request-local deferred callback manager.
- Enqueue calls using `enqueue_after_commit=True` add their queue-insertion callback to that manager instead of directly to `frappe.db.after_commit`.
- On a clean context exit, held callbacks are moved to the parent deferral scope, if one exists; otherwise they are moved to `frappe.db.after_commit`.
- If an exception escapes the context, held callbacks are discarded.
- Nested deferral scopes are supported. A successful child scope releases callbacks into its parent, not directly to the database callback manager.
- If application code handles an error **inside** the context and does not let it escape, it must call `deferred.cancel()` to discard the held jobs.

Example for an internally handled error:

```python
with defer_enqueue_after_commit() as deferred:
    try:
        perform_work()
    except ExpectedOperationError:
        deferred.cancel()
        recover_or_record_failure()
```

The helper's purpose is to keep enqueue callbacks pending across intermediate commits in a larger workflow. It is not a replacement for the database transaction itself.

### 4.2 How this differs from a savepoint

| Capability | `enqueue_after_commit=True` | `defer_enqueue_after_commit()` | Savepoint rollback |
|---|---|---|---|
| Wait for full transaction commit | Yes | Yes, after successful scope release | Not applicable |
| Survive an intermediate full commit without releasing the job | No, callback belongs to that commit | Yes, held callbacks remain deferred | Not applicable |
| Discard callbacks when an exception escapes its scope | Full transaction rollback clears normal after-commit callbacks | Yes, helper discards its held callbacks | No automatic callback cleanup |
| Automatically detect `rollback(save_point=...)` | No | No | It is the database rollback operation |
| Undo filesystem or other external side effects | No | No | No |

**Critical point:** `defer_enqueue_after_commit()` is an enqueue-deferral scope, not a savepoint-aware transaction manager. It can be composed with savepoints, but the application must align the Python context-manager scope with the savepoint attempt and correctly handle swallowed exceptions.

### 4.3 Composing it with a savepoint

For a unit of work whose failure is allowed to escape the Python scope:

```python
from uuid import uuid4
from frappe.utils.background_jobs import defer_enqueue_after_commit

savepoint_name = f"fr_process_{uuid4().hex}"
frappe.db.savepoint(savepoint_name)

try:
    with defer_enqueue_after_commit():
        run_process_operation()
except Exception:
    frappe.db.rollback(save_point=savepoint_name)
    raise
else:
    frappe.db.release_savepoint(savepoint_name)
```

This pattern ensures enqueue callbacks registered inside the scope are discarded if the exception escapes the context. It does not clean up other callback managers or non-enqueue side effects, and it does not handle a failure that is caught and suppressed inside the context unless `cancel()` is called.

For retry loops or handled operation failures, prefer a clearly defined per-attempt scope and explicit cancellation. Add tests for both escaping and swallowed exceptions.

---

## 5. Other v16 background-job capabilities worth using

The v16 `frappe.enqueue` API supports several useful features. Confirm the exact signature against the pinned Frappe version before relying on optional arguments.

| Feature | Purpose | FlexiRule guidance |
|---|---|---|
| `queue="short" / "default" / "long"` | Select worker queue based on expected work duration | Keep short event dispatch lightweight; use appropriate queues for heavier tasks |
| `timeout` | Set a job execution timeout | Set explicit limits for potentially long FlexiRule jobs |
| `enqueue_after_commit=True` | Queue only after the transaction commits | Default for jobs depending on current transaction writes |
| `job_id` | Give a job a known identifier | Use deterministic IDs only where the semantic operation is well-defined |
| `deduplicate=True` | Avoid re-queueing an already queued/started job with the same ID | Use as queue-level best-effort deduplication, not as a distributed exactly-once guarantee |
| `on_success` / `on_failure` | Register RQ job callbacks | Useful for status/monitoring; callbacks must remain lightweight and failure-safe |
| `now=True` | Execute through `frappe.call` instead of background queue | Do not use for work that must be asynchronous |
| `is_async=False` | Legacy synchronous execution mode | Avoid for production application flow; v16 source marks this mode as deprecated for non-test use |

### 5.1 Deduplication is not exactly-once execution

Frappe's `deduplicate=True` requires a `job_id` and checks the current queue/job state. It is useful for avoiding duplicate queued or running jobs, but it is not an atomic business-level idempotency protocol across concurrent requests, queue failures, worker crashes, or a job that has already completed.

For important FlexiRule actions:

- Keep a stable business event/execution identifier in the payload.
- Make worker operations idempotent where possible.
- Treat queue deduplication as an optimization, not the only integrity safeguard.
- Do not use a random job ID if the goal is to deduplicate the same logical event.

### 5.2 Worker transaction lifecycle

Frappe's job runner owns a separate transaction for a background job. Successful execution is committed; uncaught failures are rolled back and logged. The v16 job runner also has handling for selected database contention/retry conditions.

A worker should therefore reload authoritative documents by identity when appropriate and should not assume it can share the caller's in-memory Document object or database transaction.

### 5.3 Job lifecycle hooks

Frappe supports application-level `before_job` and `after_job` hooks, and the job context exposes an `after_job` callback manager. These are useful for cross-cutting job instrumentation, cleanup, and monitoring.

They should not replace FlexiRule's own execution lifecycle records: the framework hooks describe the job lifecycle, while FlexiRule needs to describe the rule, event, execution graph, and individual action outcomes.

---

## 6. Frappe v16 transaction-control restriction in document hooks

The v16 migration guide states that `frappe.db.commit()` is no longer supported from document hooks configured through `hooks.py`. The stated motivation is preventing data-integrity and atomicity problems.

**FlexiRule implication:**

- Do not commit from DocType event handlers, document lifecycle hooks, or code invoked as part of a document save.
- Do not use an explicit commit to force an async job to become visible.
- Use `enqueue_after_commit=True` and let the request/job runner own the outer transaction.
- Review any Process Operation or Action Handler that calls `frappe.db.commit()` or `frappe.db.rollback()` directly.
- Keep explicit savepoint rollback only where partial rollback is a deliberate part of the operation contract and is permitted by the surrounding execution context.

This restriction reinforces the architecture FlexiRule should prefer: document hooks participate in the caller's transaction; they should not independently finalize it.

---

## 7. Recommended FlexiRule architecture for v16

The following division of responsibility keeps the implementation close to Frappe's native model.

### 7.1 Standard event dispatch

For ordinary document-event dispatch:

1. Resolve and validate the event synchronously.
2. Build a serializable event snapshot.
3. Call `frappe.enqueue(..., enqueue_after_commit=True)`.
4. Let Frappe's transaction callback enqueue the job after a successful full commit.
5. Let the worker reload or reconstruct the required state and run in its own transaction.

Avoid direct Redis/RQ access and avoid manually registering a second after-commit queue for ordinary dispatch.

### 7.2 Process/operation savepoint scopes

For a Process operation that intentionally uses a savepoint:

1. Generate a safe internal savepoint identifier (UUID-based; never use the Process/operation label).
2. Start the savepoint.
3. Enter a matching `defer_enqueue_after_commit()` scope for enqueue calls produced by that attempt.
4. On success, release the savepoint and allow the deferral scope to merge into its parent.
5. On failure, ensure the deferral scope exits exceptionally (or call `cancel()` if the failure is handled inside it), roll back to the savepoint, then apply the Process retry/error policy.
6. Explicitly manage non-enqueue side effects separately.

A successful nested Process scope should merge deferred jobs into the parent workflow scope. Only the outer successful scope should release them to the real transaction's `after_commit` callbacks.

### 7.3 What should remain FlexiRule-owned

Frappe does not provide a general public savepoint callback API. FlexiRule still needs a small, explicit scope abstraction for concerns beyond native enqueue deferral, such as:

- Suppressing or discarding FlexiRule-owned deferred dispatches on savepoint rollback.
- Coordinating nested Process/operation attempts.
- Suppressing async dispatch during dry-run.
- Handling document-action dispatch through the same policy.
- Managing other FlexiRule-owned side effects that are not covered by `defer_enqueue_after_commit()`.

Keep this layer narrow. It should coordinate FlexiRule-specific scope semantics, not reimplement Frappe's full transaction manager or background queue.

### 7.4 Dry-run

Dry-run must not leak work beyond the simulation. In particular:

- No background job should be queued as a result of a dry-run.
- No notification, webhook, email, or external mutation should escape the dry-run boundary.
- Database rollback alone is not enough to guarantee this.
- Add explicit tests for deferred enqueue, nested scopes, handled exceptions, and side effects.

### 7.5 Snapshot and worker contract

Transaction-aware enqueue does not solve serialization or snapshot correctness. Keep the worker payload versioned and explicit:

- Include stable identifiers and the event/execution ID.
- Serialize only the required document fields.
- Preserve field types or restore them using DocField metadata, including child tables.
- Do not assume the document still has the same values when the worker runs; document whether the worker uses event-time snapshot semantics or reloads current state.
- Avoid putting secrets or unnecessary personal data in queue payloads.

---

## 8. Migration plan and implementation checklist

### Phase A — API and call-site inventory

- [ ] Search all uses of `frappe.enqueue`, `enqueue_doc`, and direct RQ/Redis APIs.
- [ ] Identify enqueue calls that depend on writes made in the current transaction.
- [ ] Search for `frappe.db.commit()` and `frappe.db.rollback()` in DocType hooks, Action Handlers, Process Operations, and reusable Process code.
- [ ] Inventory savepoint creation/rollback/release sites.
- [ ] Identify callbacks and side effects registered during savepoint scopes.
- [ ] Identify any code relying on synchronous `is_async=False` behavior.

### Phase B — Native API adoption

- [ ] Use `enqueue_after_commit=True` for normal transaction-dependent background jobs.
- [ ] Evaluate `defer_enqueue_after_commit()` for outer workflows that intentionally cross intermediate commits.
- [ ] Compose native enqueue deferral with Process savepoint scopes; do not assume it observes SQL savepoint rollback automatically.
- [ ] Use `job_id` and `deduplicate=True` only with a documented idempotency policy.
- [ ] Use RQ `on_success`/`on_failure` only for lightweight job lifecycle handling.
- [ ] Remove unnecessary custom queue/after-commit plumbing where native APIs fully cover the use case.

### Phase C — v16 compatibility and regression tests

- [ ] Run backend tests against both the supported Frappe v15 baseline and the pinned v16 branch/commit.
- [ ] Test full transaction commit: job is enqueued after commit.
- [ ] Test full transaction rollback: job is not enqueued.
- [ ] Test savepoint rollback after an enqueue request: rolled-back attempt does not leak a job.
- [ ] Test successful savepoint release: deferred job remains pending until the outer transaction commits.
- [ ] Test nested Process scopes: child success merges into parent; child failure discards only child work.
- [ ] Test handled exceptions: explicit `cancel()` prevents held jobs from being released.
- [ ] Test intermediate commit inside `defer_enqueue_after_commit()`: jobs remain held until successful scope exit and the final transaction commit.
- [ ] Test dry-run: no jobs or external side effects escape.
- [ ] Test worker payload restoration for Date, Datetime, Time, Duration, numeric fields, and child-table fields.
- [ ] Test worker idempotency and duplicate event delivery.
- [ ] Add a static or targeted test ensuring document hooks do not call full `commit()`.

### Phase D — release readiness

- [ ] Document the event-time snapshot vs current-document worker semantics.
- [ ] Document queue failure, retry, and monitoring behavior.
- [ ] Ensure callback failures are observable; remember an after-commit callback cannot roll back an already committed request.
- [ ] Keep Frappe v15 compatibility through feature detection or a small compatibility adapter if v15 does not expose the v16 deferral helper.
- [ ] Pin and test exact framework versions rather than assuming the moving `version-16` branch is identical to every v16 release.

---

## 9. Suggested compatibility adapter

If FlexiRule must run on both v15 and v16, isolate the optional helper behind a small adapter. Do not scatter version checks throughout the runtime.

```python
from contextlib import contextmanager, nullcontext

@contextmanager
def defer_flexirule_enqueue_after_commit():
    try:
        from frappe.utils.background_jobs import defer_enqueue_after_commit
    except ImportError:
        # v15 fallback: the FlexiRule-owned scope manager must retain
        # savepoint/outer-scope semantics and release to frappe.db.after_commit.
        with legacy_flexirule_enqueue_scope():
            yield
    else:
        with defer_enqueue_after_commit() as scope:
            yield scope
```

This is an architectural sketch, not drop-in production code. The fallback must preserve the current FlexiRule v15 behavior and must not silently become a no-op. In particular, a compatibility adapter must define what happens when an exception is caught inside the scope and how nested scopes merge or cancel.

If the next major release drops v15 support, prefer the native v16 helper directly and remove the fallback rather than retaining unnecessary compatibility complexity.

---

## 10. Important limitations and non-goals

1. **No exactly-once guarantee:** after-commit enqueue plus RQ deduplication does not provide atomic, exactly-once business processing.
2. **No savepoint callback API:** Frappe's normal transaction callback managers are not automatically rewound by savepoint rollback.
3. **No external-side-effect rollback:** queue insertion, filesystem writes, external HTTP calls, and messages are not part of the database transaction unless explicitly coordinated.
4. **No worker snapshot guarantee:** the worker runs later and may observe changed data unless a deliberate snapshot is passed.
5. **No need for a custom outbox by default:** introduce a durable outbox only if product requirements demand stronger delivery guarantees than Frappe's native queue callbacks can provide, and only after documenting the operational cost.
6. **No direct transaction control in document hooks:** v16 explicitly disallows `frappe.db.commit()` from document hooks configured in `hooks.py`.

---

## 11. Upstream references

### Frappe documentation

- [Database API — transaction model, savepoints, and transaction hooks](https://docs.frappe.io/framework/user/en/api/database)
- [Migrating to version 16](https://github.com/frappe/frappe/wiki/Migrating-to-version-16)

### Frappe v16 source of truth

- [frappe/database/database.py — commit, rollback, savepoint, release_savepoint, read_only](https://github.com/frappe/frappe/blob/version-16/frappe/database/database.py)
- [frappe/utils/background_jobs.py — defer_enqueue_after_commit, enqueue, worker lifecycle](https://github.com/frappe/frappe/blob/version-16/frappe/utils/background_jobs.py)
- [frappe/desk/form/linked_with.py — example of explicitly capturing and discarding side effects around savepoint rollback](https://github.com/frappe/frappe/blob/version-16/frappe/desk/form/linked_with.py)

### FlexiRule reference

- [FlexiRule repository](https://github.com/Sendipad/flexirule)
- [FlexiRule reports directory](https://github.com/Sendipad/flexirule/tree/develop/reports)

---

## 12. Final recommendation

For the next FlexiRule version, build on Frappe rather than around it:

- **Full transaction boundary:** Frappe owns commit/rollback and `frappe.db.after_commit`.
- **Asynchronous queue insertion:** `frappe.enqueue(..., enqueue_after_commit=True)`.
- **Longer workflow spanning intermediate commits:** v16 `defer_enqueue_after_commit()`.
- **Partial rollback:** explicit FlexiRule savepoint scope, optionally composed with native enqueue deferral.
- **Worker execution:** Frappe's normal job runner, with idempotent handlers and explicit snapshot semantics.

The key architectural rule is simple: **a successful savepoint is not a committed transaction, and a savepoint rollback is not a full transaction rollback.** Keeping those boundaries explicit will make FlexiRule more predictable, easier to test, and better aligned with Frappe v16.
