# FlexiRule RC Readiness Audit

**Audit scope:** current `develop` lineage in the checked-out worktree
**Repository:** `Sendipad/flexirule`
**Audit date:** 2026-12-12
**Assessment type:** evidence-based source and test review

## 1. Executive summary and RC readiness assessment

FlexiRule has substantial implementation depth: a graph engine, backend contracts, versioned rules, canonical conditions, process operations, asynchronous lifecycle dispatch, a Rule Builder, and a large test suite. It is not, however, ready for a public Release Candidate.

The repository's own source is the strongest evidence against an RC claim:

- The wildcard `doc_events["*"]` hook executes on 18 lifecycle methods for every non-excluded DocType, making dispatch latency and re-entry behavior part of every request.
- Permission-sensitive APIs and actions are protected inconsistently. A custom `Rule Builder` role is allowed to invoke whitelisted mutation APIs, but several mutations call `save()` or `insert()` with `ignore_permissions=True`; other read APIs do not verify record/DocType permissions.
- The restricted condition API is not actually data-restricted: `SafeFrappeAPI.get_value()` and `get_all()` call Frappe permission-bypassing helpers directly.
- There are explicit transaction and release-risk areas, including arbitrary formula `safe_eval`, unconditional notification bypasses, synchronous sleeps in lifecycle rules, and scheduler batching that does not paginate.
- The test suite contains many unit and integration tests, but key action types are skipped, Frappe 16 coverage is limited to four modules, and Cypress coverage is narrowly sharded.
- The local audit environment does not provide Bench, yarn, Ruff, or installed frontend dependencies, so no live Frappe migration/test/build result can be claimed.

**Overall RC rating: NO-GO.**

The P0 and P1 findings below should block an RC until fixed and covered by negative and positive regression tests. P2 items are required for operational reliability and maintainability, while P3 items are release-hardening improvements.

## 2. Critical and high-priority blockers

### P0-1. Rule Builder APIs can bypass DocType permissions

**Severity:** Critical
**Evidence:**

- `flexirule/ruleflow/core/permissions.py:17-32` grants API access to the custom `Rule Builder` role.
- `flexirule/ruleflow/doctype/rule/rule.json:403-427` grants actual Rule CRUD permissions only to `System Manager` and `Rule Manager`; `Rule Builder` is not a Rule CRUD role.
- `flexirule/ruleflow/api.py:1436-1470` activates/deactivates/switches Rule versions and uses `rule.save(ignore_permissions=True)` and `prev_rule.save(ignore_permissions=True)`.
- `flexirule/ruleflow/api.py:1798-1810` initializes/saves rule graphs with `rule.save(ignore_permissions=True)`.
- `flexirule/ruleflow/api.py:1016-1040` and `flexirule/ruleflow/api.py:1093-1104` expose clone/amend operations; `_require_api_access()` only checks the custom role.

**Reproduction scenario:**

1. Create a user with `Rule Builder` but no `Rule Manager` or `System Manager` role.
2. Call `transition_rule`, `initialize_rule_graph`, `clone_rule`, or `amend_rule` for a Rule.
3. The API role gate passes, but the server document calls bypass normal Frappe permissions.

**Impact:** unauthorized Rule creation, activation, version switching, or graph mutation. Because active rules execute against ERP documents, unauthorized activation can become a cross-DocType data-mutation primitive.

**Recommended fix:** replace role-only mutation authorization with:

- explicit `frappe.has_permission("Rule", "read/write/create/delete", doc=rule)` checks;
- ownership or role policy checks where appropriate;
- removal or narrow justification of `ignore_permissions=True`;
- server-side lifecycle transition enforcement rather than an API-only flag bypass.

### P0-2. Condition and rule simulation reads bypass permission enforcement

**Severity:** Critical
**Evidence:**

- `flexirule/ruleflow/core/engine.py:91-159` implements `SafeFrappeAPI.get_value()`, `get_all()`, `_SafeDB.get_value()`, and `_SafeDB.get_all()` by delegating directly to Frappe.
- Frappe `get_value()` and `get_all()` are permission-bypassing read APIs.
- `flexirule/ruleflow/api.py:1512-1530` loads a caller-selected `docname` and executes a dry run without checking `frappe.has_permission(doctype, "read", doc)`.
- `flexirule/ruleflow/api.py:1617-1630` also loads a target document for execution preview without checking read permission.

**Reproduction scenario:**

1. Grant a Rule Builder user access to a Rule that calls `frappe.get_all("Sales Invoice", ...)` or `frappe.db.get_value(...)` in a condition.
2. Execute the rule or call `simulate_rule(rule_name, doctype, docname)`.
3. The condition/execution can retrieve records or fields the user cannot read.

**Impact:** cross-tenant/role data disclosure through conditions, debug simulation, or execution preview.

**Recommended fix:** expose only permission-aware reads (`frappe.get_list`, `doc.check_permission("read")`) and explicitly resolve each Doctype/record. Preserve a narrow allowlist and deny raw DB/SQL. Reject simulation of documents the current user or simulated role cannot read. Add integration tests for denied users and row/field-level permissions.

### P0-3. Process formula evaluation exposes the full Frappe API

**Severity:** Critical
**Evidence:**

- `flexirule/ruleflow/process/enrichment/enrichment.py:14-44` injects the real `frappe` module into `frappe.safe_eval()`.
- The formula is user-configurable process data and may call arbitrary attributes exposed through the module object.

**Reproduction scenario:**

1. Configure an enabled enrichment process formula that calls a writable Frappe API method.
2. Execute the process under a Rule Builder-created rule.
3. `safe_eval()` executes the method through the real `frappe` object.

**Impact:** expression can perform writes or side effects despite the use of `safe_eval`; resource exhaustion and external integration abuse are also possible.

**Recommended fix:** remove the real `frappe` object from formula context. Use a restricted allowlist of scalar helpers and the existing read-only proxy. Prohibit attributes and calls to writable methods at the AST boundary; add timeout and expression-size limits.

### P1-1. System Notification and some runtime writes ignore permission guards

**Severity:** High
**Evidence:**

- `flexirule/ruleflow/core/action_handlers/simple_actions.py:418-428` creates `Notification Log` and always calls `insert(ignore_permissions=True)`, unlike Document Action handlers that invoke `can_ignore_permissions()`.
- `flexirule/ruleflow/core/action_handlers/document_action.py:254-283` does route Document Actions through `can_ignore_permissions()`, but notification creation bypasses that guard entirely.

**Reproduction scenario:** execute a rule containing a System Notification action as a non-System Manager and direct the notification to a chosen `for_user`.

**Impact:** unauthorized creation of notification records and potentially misleading or impersonating notifications.

**Recommended fix:** enforce `can_ignore_permissions()` or create notifications through a permission-aware API; remove unconditional bypass. Ensure recipient is validated and audited.

### P1-2. Synchronous lifecycle rules can block the transaction

**Severity:** High
**Evidence:**

- `flexirule/ruleflow/core/action_handlers/simple_actions.py:146-163` sleeps for action durations with no sync-hook guard.
- `flexirule/ruleflow/core/engine.py:735-755` blocks Retry inside `_in_sync_hook`, but the Wait handler does not use the same guard.
- `flexirule/ruleflow/core/coordinator.py:792-864` executes synchronous rules directly from lifecycle events.
- `flexirule/hooks.py:25-63` registers wildcard lifecycle execution on before/validate/submit/cancel/rename/print/trash methods.

**Reproduction scenario:** configure Wait duration 30 seconds on a rule triggered by `Validate` or `Before Save`.

**Impact:** request latency, database lock duration, worker/thread exhaustion, and poor transaction behavior during high document volume.

**Recommended fix:** reject Wait and blocking retry actions in blocking/synchronous lifecycle contexts, or enqueue them only when allowed. Enforce a small maximum timeout and avoid sleep inside request transactions.

### P1-3. Scheduler processes only the first batch of documents

**Severity:** High
**Evidence:**

- `flexirule/ruleflow/doctype/rule_scheduler/rule_scheduler.py:228-285` `batch_size` is used as the `limit` passed to `_get_documents()`.
- `_get_documents()` in `rule_scheduler.py:287-300` returns at most that limit and has no offset or cursor.
- No subsequent page is requested; `_update_last_execution()` only advances scheduling metadata.

**Reproduction scenario:** create a scheduler targeting 1,000 Sales Invoices with `batch_size=100`. On each run, Frappe returns the same 100 names and the other 900 are never processed.

**Impact:** scheduled rules silently miss records, particularly after bulk imports or for stable filters.

**Recommended fix:** separate page size from the batch commit interval, paginate by stable key, or process all matching names in bounded batches. Persist a cursor/checkpoint or enqueue per-document jobs.

### P1-4. Active lifecycle mutation policy is incomplete for writable Document Action modes

**Severity:** High
**Evidence:**

- `flexirule/ruleflow/doctype/rule/rule.py:213-274` validates assignment and Process mutation alignment.
- `flexirule/ruleflow/core/action_handlers/document_action.py:367-461` can create or update documents, and `_update_existing()` calls `doc.save(ignore_permissions=...)`.
- `validate_trigger_alignment()` does not treat every Document Action mode as a document mutation consistently; only Assignment and Process operation writes are explicitly checked.

**Reproduction scenario:** attach a Document Action mode that updates or creates records to an after-save lifecycle rule. The current trigger guard may not block it at save/activation.

**Impact:** rules can mutate documents during lifecycle states where Frappe discourages or rejects writes, or can recurse through wildcard dispatch.

**Recommended fix:** centralize mutation capability metadata for all handlers and enforce it in both `validate_trigger_alignment()` and runtime. Explicitly block create/update/delete in unsupported after-events unless a documented, async, savepoint-safe policy applies.

### P1-5. Loop and Switch remain incompletely tested and difficult to trust

**Severity:** High
**Evidence:**

- `flexirule/ruleflow/tests/test_engine_comprehensive.py:335-337` skips the Loop test.
- `flexirule/ruleflow/tests/test_engine_comprehensive.py:436-438` skips the Switch test.
- `flexirule/ruleflow/core/action_handlers/loop.py:43-105` implements loop state as a mutable `vars["_loops"]` cache with graph-cycle assumptions.
- `flexirule/ruleflow/core/action_handlers/switch.py:38-82` implements an independent branch selector.

**Reproduction scenario:** run a loop or switch graph in a real Frappe test site. The repository currently has no active positive test for either path.

**Impact:** graph semantics can silently fail around back edges, branch termination, empty collections, nested loops, and branch reuse.

**Recommended fix:** add active integration tests for Loop and Switch, including nested loops, empty iterables, back edges, false/default branches, dry-run, retries, and cycle limits.

## 3. Confirmed bugs and regressions

### B-1. Scheduler status and cursor updates are not transactional with document processing

**Evidence:** `rule_scheduler.py:182-225` catches rule/document failures, commits every batch, then calls `_update_last_execution()`. A success/failure update is not tied to a savepoint or processing transaction. `_update_last_execution()` `db_set()` may commit separately in Frappe worker behavior.

**Impact:** a crash after processing but before metadata update can duplicate or lose scheduling state.

**Recommendation:** update scheduler status in an explicit worker transaction; retain last-run summary and cursor in the same commit boundary. Surface partial success accurately.

### B-2. Async execution snapshot can enqueue stale or unrelated state

**Evidence:**

- `coordinator.py:400-430` captures snapshot payload and deterministic event fingerprint.
- `coordinator.py:792-864` deems a rule eligible, but async execution occurs only after commit.
- `coordinator.py:1120-1190` has legacy fallback arguments for historical jobs.

**Potential regression:** after a document is updated rapidly before the async worker runs, snapshot restoration is designed to preserve event state, but exact behavior depends on the worker reloading the linked document. Any code that reloads `doc_name` instead of using the snapshot can execute against the latest record.

**Recommendation:** define one authoritative async payload contract and test that old_doc, vars, and doc state are restored exactly. Reject legacy jobs without the versioned payload rather than silently executing against latest state.

### B-3. Execution logging may receive sensitive full document snapshots

**Evidence:** `engine.py:1360-1404` includes `doc.as_dict()` when `debug_mode` or global debug logging is enabled.

**Impact:** passwords, private fields, and full customer/vendor documents can be persisted to `Rule Execution Log` and exposed through links/exports.

**Recommendation:** define a field allowlist/redaction policy. Never snapshot private/password fields or attached files. Require an explicit per-rule data-retention flag and document retention period.

### B-4. Batch process commits can commit external side effects and unrelated request work

**Evidence:** `batch/batch.py:56-65` commits every batch and at end. `batch.py:41-54` catches per-document errors and continues.

**Impact:** batch commits are intentional for process isolation but can also commit unrelated Frappe work present in the worker/request transaction. Per-document rollback cannot guarantee atomicity.

**Recommendation:** use a dedicated worker transaction/savepoint per document or document batch. Do not commit within nested requests/process scopes that can contain caller work.

### B-5. Jinja and template content are accepted without sufficient dry-run isolation

**Evidence:** `simple_actions.py:76-107` and `214-244` render templates with `_build_template_context()` and Jinja. `Raise Error` and `Stop` append HTML source links to exception messages.

**Impact:** template/provider behavior can disclose context variables or include user-controlled HTML in UI errors.

**Recommendation:** sanitize user-facing HTML, maintain an allowlist of variables, and add escape behavior tests for all templates.

## 4. Security and permission issues

| Severity | Issue | Evidence | Required remediation |
|---|---|---|---|
| Critical | Permission-bypassing Rule mutation APIs | `api.py:1449-1470`, `api.py:1809` | Add `check_permission()` and remove unnecessary bypasses |
| Critical | Condition reads bypass record/DocType permissions | `engine.py:91-159` | Replace `get_value/get_all` with permission-aware reads |
| Critical | Process formulas expose full Frappe API | `enrichment/enrichment.py:44` | Restricted expression globals and AST method allowlist |
| High | Notification bypass | `simple_actions.py:418-428` | Apply permission guard/audit reason |
| High | Simulation can load arbitrary named documents | `api.py:1512-1530`, `api.py:1617-1630` | Check target read permission and user/role simulation policy |
| High | Query Records “ignore permissions” is configurable | `query_records.py:386-427`, `query_records.py:1947-2014` | Keep bypass behind role/audit reason and make defaults deny |
| High | Document Action supports arbitrary create/update/delete | `document_action.py:367-461`, `744-770` | Capability and target permission checks for every mode |
| Medium | Execution logs may persist full documents | `engine.py:1360-1404` | Redaction/field allowlist and retention |
| Medium | Raw Jinja/Safe Eval surfaces can leak context | `simple_actions.py:76-107`, `enrichment/enrichment.py:44` | Narrow contexts and HTML escaping |

Additional confirmed concerns:

- `require_builder_access()` is appropriate for a builder UI but does not prove write/read permissions for the target resource.
- `can_ignore_permissions()` is a custom bypass guard; it must not be optional for each write mode. Defaults should be deny and bypass should require a role and persisted audit reason.
- `frappe.log_error()` calls inside API and runtime paths can persist exception text and `frappe.get_traceback()`; validate that secrets are not interpolated into logs.
- The frontend uses `new Function()` in `DataControl.vue:73`, even though the arithmetic regex currently limits input. Dynamic code execution should be removed to keep the no-eval contract and avoid future regex regressions.

## 5. Architecture and performance concerns

### Wildcard hooks are on every lifecycle path

`hooks.py:25-63` maps 18 lifecycle methods for `"*"`. `ruleflow/hooks.py:42-108` performs exclusion and request-depth checks before dispatch. The runtime then rebuilds/queries an immutable Redis registry and cached docs.

For a large ERPNext deployment:

- every lifecycle event pays for hook dispatch checks;
- every DocType event should have negative caching;
- cache invalidation must be exact for Rule, process, and contract changes;
- a few rules can fan out to `doc.save()`, `enqueue()`, notifications, and external side effects.

### Watched-field filtering is partial

`coordinator.py:717-759` applies only explicitly configured `watched_fields`. `compiled_dependencies` is retained in the spec but comments and method filtering indicate it is not used for trigger-condition-safe skipping.

This is conservative for correctness, but it does not provide a native, complete dependency model. Missing/wrong field metadata can still over-dispatch. Trigger conditions may depend on child tables or old_doc and remain difficult to infer statically.

### Native Frappe capabilities are partially replaced

The code customizes:

- rule discovery/cache;
- event mapping;
- graph execution;
- condition compilation;
- permission bypass governance;
- async dispatch callbacks;
- scheduler deduplication;
- process operation contracts.

Some custom implementations are justified because Frappe has no rule graph. Others overlap native Frappe APIs (scheduled jobs, report permissions, Query Builder, message logging, savepoints, `enqueue_after_commit`) and need a compatibility owner. Native APIs should remain authoritative for permissions, transactions, and job delivery.

### Long/synchronous actions

Wait, retry, notifications, sendmail, document operations, and process operations can all run inline. Blocking actions should be disabled or queued in lifecycle and scheduler contexts.

### Batch and cache behavior

- Scheduler `_get_documents()` is not paginated.
- Runtime cache keys do not appear to include Frappe site/user/permissible state; discovery data is metadata, not record data, but stale invalidation can still leave inactive or deleted rules.
- Debug logs and async payload payload sizes can grow for full docs and long path traces.

## 6. Incomplete implementations and compatibility issues

### RC-visible incomplete actions

- Loop and Switch handlers exist but active tests are skipped as release-v0.1 disabled features.
- The test suite also skips or minimizes several advanced flows; inspect `test_engine_comprehensive.py`, `test_engine_complex_flows.py`, and `test_advanced_rule_flows.py` against every active contract.

### Frappe v16 compatibility

The CI includes Frappe 16, but only four targeted modules:

- `test_process_runtime_v2`
- `test_coordinator`
- `test_audit_reproductions`
- `test_fetch_records_tree_operators`

This is insufficient to prove compatibility for wildcard hooks, lifecycle mutation, scheduling, permissions, versioning, or frontend assets.

### Frappe v15 compatibility

CI is substantial but has a full suite only for Frappe 15. It does not appear to run PostgreSQL, virtual DocTypes, Singled DocTypes, or multi-app hook interactions.

### Python 3.14 compatibility

CI tests Frappe 16 with Python 3.14, but `pyproject.toml` only declares Python >=3.10 and does not declare an upper bound. The code uses union syntax in `isinstance()` and modern typing, which should be acceptable 3.10+ but should be tested, not assumed.

### Package metadata

- `package.json` has `"license": "ISC"` while app/license metadata remains AGPL-3.0.
- Frontend dependencies include duplicate/large editor stacks; package install and asset build behavior should be measured.
- `package.json` test scripts exist, but the audit environment lacked yarn and dependencies.

### Process sync

File-backed process synchronization has migration side effects (`process_sync.py:111`, `254-265`) and deletes stale Process records. It should be verified against a populated site and developer_mode, standard Processes, custom app Processes, and partial migration failures.

## 7. Missing tests and CI weaknesses

### Missing/weak test areas

1. User with only `Rule Builder` attempting Rule CRUD, activation, amendment, and graph initialization.
2. Target DocType/record read-denied simulation and conditions.
3. Ignore-permission bypass for Document Action, Sub-Rule, Query Records, Notification, and Process operations.
4. Loop and Switch positive integration tests.
5. Scheduler with >`batch_size` documents and stable pagination.
6. Scheduler deduplication, crash recovery, partial success, and next_execution updates.
7. Transaction rollback and savepoint behavior for process/document actions.
8. Asynchronous lifecycle state across rapid updates and stale snapshot jobs.
9. Debug logging redaction and private-field exclusion.
10. Jinja escaping and formula expression write attempts.
11. Re-entry across two DocTypes and depth limit behavior.
12. Cache invalidation after Rule edits, activation, process sync, and contract changes.
13. Frappe v16 full app suite and Frappe v15/v16 PostgreSQL if supported.
14. Large-rule performance and 1000/10000 document benchmarks.

### CI weaknesses

- Frappe 16 is targeted, not full-suite.
- Cypress runs only Frappe 15 and two shards (`builder`, `fetch-records`).
- Linter workflow does not cover pushes to develop.
- CI path filtering can skip backend tests for changes in `reports/`, docs, or some root files.
- Frontend test discovery and lint are separated; no explicit browser test gate for every PR.
- Benchmark and test gates depend on custom report summarization; failures must also be reproducible with standard Frappe exit codes.
- No dependency lock/SBOM/Node audit in the main CI report.
- No database-size/performance regression gate.

## 8. Prioritized remediation checklist

### P0 — RC blocker

- [ ] Audit all whitelisted API mutations and require resource-level Frappe permissions.
- [ ] Remove or justify every `ignore_permissions=True` in API/runtime write paths.
- [ ] Replace permission-bypassing condition reads with permission-aware, documented APIs.
- [ ] Remove real `frappe` from enrichment formula context.
- [ ] Enforce target read permissions in simulate/preview APIs.
- [ ] Add negative security tests for `Rule Builder`, target docs, and bypass modes.

### P1 — blocker before RC

- [ ] Guard/unify every ignore-permission action with role and audit reason.
- [ ] Block Wait/sleep/retry operations in synchronous hooks.
- [ ] Implement real scheduler pagination and crash-safe cursor/status.
- [ ] Complete mutation policy validation for Document Action modes.
- [ ] Activate Loop/Switch tests and fix discovered graph semantics.
- [ ] Redact execution logs and restrict full document snapshots.
- [ ] Run Frappe 16 full app tests or document exact compatibility scope.

### P2 — required for stable RC

- [ ] Separate batch commit interval from scheduler result limit.
- [ ] Add savepoint tests for process/document mutations.
- [ ] Define native Frappe transaction boundaries for async and batch jobs.
- [ ] Add stale cache and invalidation regressions.
- [ ] Remove `new Function()` from frontend controls.
- [ ] Add scheduler and wildcard-hook performance benchmarks.
- [ ] Align package license metadata and dependency policy.
- [ ] Expand Cypress to permissions, lifecycle, loop, switch, rollback, and async flows.

### P3 — operational hardening

- [ ] Add benchmark baselines and thresholds for rule registry, condition evaluation, and graph traversal.
- [ ] Add log sampling/redaction configuration.
- [ ] Add job retry/timeout policy for external integrations.
- [ ] Add process operation resource limits and call depth limits.
- [ ] Improve dry-run parity for every action handler.
- [ ] Publish a supported Frappe/Python/Node compatibility matrix.

## 9. Final RC go/no-go recommendation

**NO-GO for Release Candidate.**

The implementation is extensive and includes many useful safeguards, but the unresolved P0 permission and expression-sandbox findings directly threaten confidentiality and data integrity in real ERPNext deployments. Scheduler pagination and synchronous lifecycle blocking are also release-level correctness and reliability failures.

Before a Go decision:

1. Fix P0 permission and expression boundaries and prove them with integration tests.
2. Fix P1 scheduler, lifecycle mutation, notification, and blocking action behavior.
3. Activate skipped Loop/Switch tests and resolve failures.
4. Run a full Frappe 15 suite and a materially expanded Frappe 16 suite.
5. Run frontend lint/unit/build and Cypress against a real Frappe test site.
6. Produce and inspect a reviewable security/performance diff for all findings above.

### Verification limitations

The audit did not run a live Frappe test site, Bench migration, frontend build, Cypress, or Python/JS lint in this environment because:

- `bench` is not installed;
- `yarn` is not installed;
- Ruff is not installed;
- frontend dependencies are not installed in the worktree.

Source findings are confirmed from current implementation and tests. Potential-risk labels should be converted to confirmed bugs only after a live regression test is executed.
