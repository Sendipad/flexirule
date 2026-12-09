# Dry-run execution policy

Dry-run is a runtime execution policy, not merely a database savepoint followed by rollback.
Rollback is defense in depth; it cannot retract an email, realtime event, provider callback,
or queued job that has already escaped the current transaction.

## Action handlers

The central Rule Engine dispatches dry-run calls through
`ActionHandler.execute_dry_run()`. The default behavior is **simulate and do not call
`execute()`**. A built-in or third-party handler may set
`dry_run_behavior = "execute"` only after its implementation has been reviewed as
side-effect-free. This is intentionally opt-in: newly registered handlers are safe by
default. The built-in pure control-flow and in-memory assignment handlers opt in.
Notification, Document Action, Wait, Query Records (which includes arbitrary Query Report
execution), and unknown plug-in handlers remain simulated.

Assignment value resolution follows an independent policy boundary. Built-in FlexValue
resolvers are explicitly allowlisted as side-effect-free. Third-party registered resolvers
are blocked during dry-run unless their registration is explicitly marked as reviewed and
safe; the default for extensions is unsafe. Legacy Jinja `resolve("custom", ...)` callbacks
are rejected during dry-run because they can invoke arbitrary application methods. An
unreviewed resolver raises a controlled evaluation error instead of silently supplying a
possibly misleading value.

The simulated result is included in the action trace with `simulated: true` and
`side_effects_suppressed: true`. A simulated action follows its configured true/next
edge so the remaining graph can be inspected.

## Process operations

Process operations default to `contract_v2.capabilities.dry_run_behavior = "simulate"`.
Only set it to `"execute"` for reviewed operations that are synchronous and explicitly
declare all three safety capabilities inside `action_overrides.contract_v2.capabilities`:
`has_side_effect = false`, `writes_to` as `"None"` or `"Context"`, and
`transactional = false`. Missing declarations are not inferred from Process Operation
DocField defaults and cause the operation to be simulated. The runtime re-checks all of those requirements and
still refuses async execution in dry-run. The built-in Validation Process opts in because
its operations only inspect input documents/read-only data and produce validation results
or context variables.

This declaration is a trust boundary for application developers, not a Python sandbox.
Never opt an operation into dry-run execution if it calls external services, queues jobs,
writes to the database, or invokes unreviewed callbacks.

## Nested execution and testing

Sub-rules inherit the parent execution context, including `dry_run`; each nested engine
uses the same central handler dispatch and Process contract checks. A dry-run also works
on an isolated copy of the supplied execution context/document so in-memory assignments
do not mutate caller-owned objects.

`test_rule(save_log=True)` is a narrow, explicit exception that allows the Rule Execution
Log to be queued for persistence. It does **not** turn off dry-run or permit action-side
effects. Other background jobs and external effects remain suppressed. Multi-document
debug progress realtime events are not published in dry-run.

## Extending the policy

For a new action handler, keep the default simulation unless the handler is demonstrably
pure. Add focused tests proving its dry-run behavior. For new Process operations, keep the
default `simulate`; add `dry_run_behavior: "execute"` only with tests proving the
operation has no external, queued, database, or transactional side effects.
