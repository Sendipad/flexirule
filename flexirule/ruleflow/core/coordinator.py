# Copyright (c) 2025, FlexiRule and contributors
# For license information, please see license.txt

"""
RuleCoordinator - Main entry point for rule execution
Finds applicable rules and dispatches them to appropriate executors
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import uuid
from contextlib import contextmanager, nullcontext
from typing import Any, ClassVar, cast

import frappe
from frappe import _
from frappe.utils import cint
from frappe.utils.data import cast as frappe_cast
from frappe.utils.data import flt


def _clone_dry_run_context(context: dict) -> dict:
	"""Copy all mutable execution inputs so dry-run cannot mutate caller-owned state."""
	try:
		return copy.deepcopy(context)
	except Exception as exc:
		raise frappe.ValidationError(
			_("Dry-run could not safely isolate the supplied execution context: {0}").format(str(exc))
		) from exc


class RuleCoordinator:
	"""Coordinates rule loading, filtering, and execution"""

	# Compiled runtime registry (Redis)
	CACHE_KEY = "flexirule_runtime_registry_v2"
	CACHE_VERSION = 2

	# Request-local memoization keys
	LOCAL_REGISTRY_KEY = "flexirule_runtime_registry"
	LOCAL_RUNTIME_KEY = "flexirule_runtime_doctype_runtime"
	LOCAL_REENTRY_STACK_KEY = "flexirule_runtime_reentry_stack"
	LOCAL_CHANGED_FIELDS_KEY = "flexirule_runtime_changed_fields"
	LOCAL_PENDING_ASYNC_JOBS_KEY = "flexirule_pending_async_job_ids"
	LOCAL_ASYNC_DISPATCH_SCOPES_KEY = "flexirule_async_dispatch_scopes"
	LOCAL_SUPPRESS_ASYNC_DISPATCH_DEPTH_KEY = "flexirule_suppress_async_dispatch_depth"
	ASYNC_EVENT_PAYLOAD_VERSION = 2

	# Registry-relevant fields on Rule
	RUNTIME_SIGNATURE_FIELDS: ClassVar[set[str]] = {
		"is_active",
		"exposed_as_subrule",
		"trigger_type",
		"document_type",
		"trigger_event",
		"priority",
		"compiled_expression",
		"trigger_condition",
		"execution_mode",
		"debug_mode",
	}

	BLOCKING_EVENTS: ClassVar[set[str]] = {
		"Before Naming",
		"Before Insert",
		"Before Save",
		"Validate",
		"Before Submit",
		"On Submit",
		"Before Cancel",
		"On Cancel",
		"On Trash",
		"On Update After Submit",
		"Before Rename",
		"After Rename",
		"Before Print",
	}

	FIELD_FILTER_EVENTS: ClassVar[set[str]] = {
		"Before Save",
		"Validate",
		"After Save",
		"On Update After Submit",
		"On Change",
	}

	COMPILED_FIELD_PATTERNS: ClassVar[tuple[re.Pattern[str], ...]] = (
		re.compile(r"\b(?:doc|old_doc)\.([A-Za-z_][A-Za-z0-9_]*)"),
		re.compile(r"\b(?:doc|old_doc)\.get\(\s*['\"]([^'\"]+)['\"]"),
		re.compile(r"\bresolve\(\s*(?:doc|old_doc)\s*,\s*['\"]([^'\"]+)['\"]"),
	)

	IGNORED_DOC_ATTRS: ClassVar[set[str]] = {
		"doctype",
		"name",
		"owner",
		"creation",
		"modified",
		"modified_by",
		"docstatus",
		"idx",
		"flags",
	}

	@staticmethod
	def execute_rule(rule: Any, context: dict | None = None, dry_run: bool = False) -> dict:
		"""
		Pure execution API for a single rule.
		Can be used for replay, dry-runs, and deterministic testing.

		Args:
		    rule: Rule name or Rule document
		    context: Execution context (doc, vars, etc.)
		    dry_run: If True, suppresses side effects, isolates inputs, and rolls back database writes.

		Returns:
		    Final execution context
		"""
		if isinstance(rule, str):
			rule = frappe.get_doc("Rule", rule)

		context = context or {}
		dry_run = bool(dry_run or context.get("dry_run"))
		if dry_run:
			context = _clone_dry_run_context(context)
		context["dry_run"] = dry_run
		doc = context.get("doc")

		if not doc:
			frappe.throw(_("Document is required for rule execution"))

		# Convert to Document object if it's a dict/string (for API calls)
		if isinstance(doc, dict) and doc.get("doctype") and doc.get("name"):
			doc = frappe.get_doc(doc.get("doctype"), doc.get("name"))
			context["doc"] = doc
		elif isinstance(doc, str):
			# If doc is just name, try to use rule's document_type
			if rule.document_type:
				doc = frappe.get_doc(rule.document_type, doc)
				context["doc"] = doc
			else:
				frappe.throw(_("Cannot resolve document from name without document type"))

		from flexirule.ruleflow.core.engine import RuleEngine

		def _run():
			engine = RuleEngine(rule, execution_context=context)
			# Ensure engine knows about dry_run (it can use it for logging/behavior)
			engine.context["dry_run"] = dry_run
			return engine.execute(doc, event_name=rule.trigger_event)

		if dry_run:
			savepoint_name = "flexirule_dry_run"
			with RuleCoordinator._suppress_async_dispatch():
				try:
					frappe.db.savepoint(savepoint_name)
					result = _run()
					return result
				finally:
					frappe.db.rollback(save_point=savepoint_name)
		else:
			return _run()

	@staticmethod
	def _get_local_dict(attr: str) -> dict:
		store = getattr(frappe.local, attr, None)
		if not isinstance(store, dict):
			store = {}
			setattr(frappe.local, attr, store)
		return store

	@staticmethod
	def _get_local_set(attr: str) -> set:
		store = getattr(frappe.local, attr, None)
		if not isinstance(store, set):
			store = set()
			setattr(frappe.local, attr, store)
		return store

	@staticmethod
	def _normalized_priority(value: Any) -> int:
		try:
			return int(value)
		except Exception:
			return 0

	@staticmethod
	def _is_active_value(value: Any) -> bool:
		return cint(value) == 1

	@staticmethod
	def _snapshot_document(doc: Any) -> dict | None:
		"""Return an isolated, JSON-safe document snapshot for durable background execution."""
		if doc is None:
			return None

		if hasattr(doc, "as_dict") and callable(doc.as_dict):
			data = doc.as_dict(no_private_properties=True, convert_dates_to_str=True)
		elif isinstance(doc, dict):
			data = dict(doc)
		else:
			raise frappe.ValidationError(
				_("Async document-event execution requires a serializable document snapshot.")
			)

		try:
			# JSON is the queue boundary; DocField metadata restores native values in the worker.
			return json.loads(json.dumps(data, sort_keys=True, default=str))
		except (TypeError, ValueError) as exc:
			raise frappe.ValidationError(
				_("Could not serialize async document-event context: {0}").format(str(exc))
			) from exc

	@staticmethod
	def _restore_snapshot_field_types(snapshot: dict, doctype: str | None = None) -> dict:
		"""Restore Frappe-native DocField values recursively before Document construction."""
		if not isinstance(snapshot, dict):
			raise frappe.ValidationError(_("Async document-event snapshot must be an object."))

		restored = copy.deepcopy(snapshot)
		resolved_doctype = doctype or restored.get("doctype")
		if not resolved_doctype:
			raise frappe.ValidationError(_("Async document-event snapshot is missing its DocType."))

		meta = frappe.get_meta(resolved_doctype)
		for df in meta.fields:
			fieldname = df.fieldname
			if not fieldname or fieldname not in restored:
				continue

			value = restored[fieldname]
			if value is None or value == "":
				continue

			if df.fieldtype in ("Table", "Table MultiSelect"):
				if not isinstance(value, list):
					raise frappe.ValidationError(
						_("Invalid child table snapshot for {0}.{1}.").format(resolved_doctype, fieldname)
					)
				if any(not isinstance(row, dict) for row in value):
					raise frappe.ValidationError(
						_("Invalid child row in async snapshot for {0}.{1}.").format(
							resolved_doctype, fieldname
						)
					)
				restored[fieldname] = [
					RuleCoordinator._restore_snapshot_field_types(row, df.options) for row in value
				]
			elif df.fieldtype == "Duration":
				# Frappe's native cast mapping does not include Duration.
				restored[fieldname] = flt(value)
			elif df.fieldtype in {
				"Currency",
				"Float",
				"Percent",
				"Int",
				"Check",
				"Date",
				"Datetime",
				"Time",
			}:
				restored[fieldname] = frappe_cast(df.fieldtype, value)

		# These standard fields are not included in Meta.fields but are native Datetime values.
		for fieldname in ("creation", "modified"):
			value = restored.get(fieldname)
			if value not in (None, ""):
				restored[fieldname] = frappe_cast("Datetime", value)

		return restored

	@staticmethod
	@contextmanager
	def _suppress_async_dispatch():
		"""Suppress async side effects while a FlexiRule dry-run savepoint is active."""
		depth = int(getattr(frappe.local, RuleCoordinator.LOCAL_SUPPRESS_ASYNC_DISPATCH_DEPTH_KEY, 0) or 0)
		setattr(frappe.local, RuleCoordinator.LOCAL_SUPPRESS_ASYNC_DISPATCH_DEPTH_KEY, depth + 1)
		try:
			yield
		finally:
			setattr(frappe.local, RuleCoordinator.LOCAL_SUPPRESS_ASYNC_DISPATCH_DEPTH_KEY, depth)

	@staticmethod
	def _defer_frappe_enqueue_after_commit():
		"""Return Frappe's native v16 enqueue scope, or the v15 no-op fallback.

		Frappe 15 still uses enqueue_after_commit=True against db.after_commit. The
		FlexiRule dispatch scope registers one batch callback for that version.
		Frappe 16 additionally scopes those callbacks natively across nested Process
		operations and discards them when an exception escapes the scope.
		"""
		try:
			from frappe.utils.background_jobs import defer_enqueue_after_commit
		except ImportError:
			return nullcontext()
		return defer_enqueue_after_commit()

	@staticmethod
	@contextmanager
	def _defer_async_dispatch():
		"""Buffer FlexiRule jobs across a Process savepoint scope.

		This scope owns FlexiRule-specific batching, request-local deduplication and
		nested Process savepoint semantics; it does not replace Frappe's callback manager.
		The active Process executor composes it with Frappe's native v16 enqueue scope
		when available. The v15 fallback registers one native after-commit batch callback.
		The batch dispatcher remains intentional: it aggregates multiple event jobs into
		one callback and owns FlexiRule's per-child fan-out retry/idempotency policy, which
		Frappe's deferral helper does not provide. The caller must keep its SQL savepoint
		open until this context manager exits.
		"""
		scopes = getattr(frappe.local, RuleCoordinator.LOCAL_ASYNC_DISPATCH_SCOPES_KEY, None)
		if not isinstance(scopes, list):
			scopes = []
			setattr(frappe.local, RuleCoordinator.LOCAL_ASYNC_DISPATCH_SCOPES_KEY, scopes)

		scope: dict[Any, dict[str, Any]] = {}
		scopes.append(scope)
		try:
			yield
		except BaseException:
			if scopes and scopes[-1] is scope:
				scopes.pop()
			pending = getattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, None)
			if isinstance(pending, set):
				pending.difference_update(
					job.get("pending_key") for job in scope.values() if job.get("pending_key")
				)
			raise
		else:
			if scopes and scopes[-1] is scope:
				scopes.pop()
			if scopes:
				# Keep jobs pending until every enclosing FlexiRule savepoint succeeds.
				scopes[-1].update(scope)
			elif scope:
				pending = getattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, None)
				try:
					# Exactly one callback is registered while the SQL savepoint is still
					# rollback-capable. The dispatcher fans out children after commit.
					frappe.enqueue(
						"flexirule.ruleflow.core.coordinator.RuleCoordinator.dispatch_deferred_async_jobs",
						jobs=list(scope.values()),
						queue="default",
						timeout=300,
						job_id=f"flexirule_dispatch_{uuid.uuid4().hex}",
						enqueue_after_commit=True,
					)
				except Exception:
					if isinstance(pending, set):
						pending.difference_update(
							job.get("pending_key") for job in scope.values() if job.get("pending_key")
						)
					raise
		finally:
			if not scopes:
				setattr(frappe.local, RuleCoordinator.LOCAL_ASYNC_DISPATCH_SCOPES_KEY, None)

	@staticmethod
	def _build_async_event_payload(doc: Any, rule_doc: Any, old_doc: Any, event_name: str) -> dict:
		"""Build a versioned immutable event envelope and deterministic execution identity."""
		doc_doctype = getattr(doc, "doctype", None) or (doc.get("doctype") if isinstance(doc, dict) else None)
		doc_name = getattr(doc, "name", None) or (doc.get("name") if isinstance(doc, dict) else None)
		resolved_event_name = event_name or getattr(rule_doc, "trigger_event", None)

		if not doc_doctype or not doc_name or not resolved_event_name:
			raise frappe.ValidationError(
				_("Async document-event execution requires a saved document and a named event.")
			)

		payload = {
			"schema_version": RuleCoordinator.ASYNC_EVENT_PAYLOAD_VERSION,
			"event_name": str(resolved_event_name),
			"rule": {
				"name": str(getattr(rule_doc, "name", "")),
				"version": int(getattr(rule_doc, "version", None) or 1),
				"modified": str(getattr(rule_doc, "modified", None) or ""),
			},
			"document": {
				"doctype": str(doc_doctype),
				"name": str(doc_name),
				"current": RuleCoordinator._snapshot_document(doc),
				"previous": RuleCoordinator._snapshot_document(old_doc),
			},
			"executed_by": str(frappe.session.user or ""),
		}

		# Repeated dispatches of this same snapshot within one request share a fingerprint.
		# Independent occurrences still get unique IDs so legitimate repeated events survive.
		fingerprint_json = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
		payload["event_fingerprint"] = hashlib.sha256(fingerprint_json.encode("utf-8")).hexdigest()
		payload["occurrence_id"] = uuid.uuid4().hex
		canonical_payload = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
		payload["event_id"] = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()
		return payload

	@staticmethod
	def _async_event_job_id(event_payload: dict) -> str:
		return f"flexirule_doc_event_{event_payload['event_id']}"

	@staticmethod
	def _get_pending_async_job_ids() -> set:
		pending = getattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, None)
		if not isinstance(pending, set):
			pending = set()
			setattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, pending)

			def clear_pending():
				setattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, None)

			frappe.db.after_commit.add(clear_pending)
			frappe.db.after_rollback.add(clear_pending)

		return pending

	@staticmethod
	def _enqueue_async_job_after_commit(job: dict) -> None:
		"""Use Frappe's native queue and transaction callback; no custom queue is created."""
		enqueue_options = {"enqueue_after_commit": True}
		if job.get("job_id"):
			enqueue_options.update(job_id=job["job_id"], deduplicate=True)

		try:
			frappe.enqueue(job["method"], **enqueue_options, **job["kwargs"])
		except Exception:
			pending_key = job.get("pending_key") or job.get("job_id")
			if pending_key:
				RuleCoordinator._get_pending_async_job_ids().discard(pending_key)
			raise

	@staticmethod
	def dispatch_deferred_async_jobs(jobs: list[dict[str, Any]]) -> None:
		"""Fan out a committed job batch using Frappe's native RQ queues.

		Already queued, running, or finished children are not submitted again if this
		batch job is retried. Failed/missing children are re-submitted. RQ's retained job
		metadata makes this best-effort idempotency, not an exactly-once guarantee.
		"""
		if not isinstance(jobs, list):
			raise frappe.ValidationError(_("Deferred async job batch must be a list."))

		from frappe.utils.background_jobs import get_job
		from rq.job import JobStatus

		failures = []
		for index, job in enumerate(jobs):
			if (
				not isinstance(job, dict)
				or not job.get("method")
				or not isinstance(job.get("kwargs"), dict)
				or not job.get("job_id")
			):
				failures.append(f"Invalid deferred job at index {index}")
				continue

			try:
				existing_job = get_job(job["job_id"])
				if existing_job and existing_job.get_status() in {
					JobStatus.QUEUED,
					JobStatus.STARTED,
					JobStatus.FINISHED,
				}:
					continue

				frappe.enqueue(
					job["method"],
					**job["kwargs"],
					job_id=job["job_id"],
					deduplicate=True,
					enqueue_after_commit=False,
				)
			except Exception as exc:
				failures.append(f"{job['method']}: {exc!s}")

		if failures:
			message = "\n".join(failures)
			frappe.log_error(message, _("Deferred async job batch dispatch failed"))
			raise frappe.ValidationError(
				_("Failed to dispatch {0} deferred async job(s). See Error Log for details.").format(
					len(failures)
				)
			)

	@staticmethod
	def _enqueue_after_commit(method: str, **kwargs) -> bool:
		"""Defer a non-deduplicated async action to the commit or enclosing Process scope."""
		if getattr(frappe.local, RuleCoordinator.LOCAL_SUPPRESS_ASYNC_DISPATCH_DEPTH_KEY, 0):
			return False

		job = {
			"job_id": f"flexirule_job_{uuid.uuid4().hex}",
			"method": method,
			"kwargs": kwargs,
		}
		scopes = getattr(frappe.local, RuleCoordinator.LOCAL_ASYNC_DISPATCH_SCOPES_KEY, None)
		if isinstance(scopes, list) and scopes:
			scopes[-1][object()] = job
		else:
			RuleCoordinator._enqueue_async_job_after_commit(job)
		return True

	@staticmethod
	def _enqueue_after_commit_once(
		job_id: str, method: str, *, dedupe_key: str | None = None, **kwargs
	) -> bool:
		"""Schedule a deterministic job once per request, using Frappe's native queue.

		The request-local guard prevents duplicate callbacks in one request. Frappe's
		deduplicate option is best-effort across concurrent requests when enqueue_after_commit
		is enabled; it is not an atomic cross-request reservation.
		"""
		if getattr(frappe.local, RuleCoordinator.LOCAL_SUPPRESS_ASYNC_DISPATCH_DEPTH_KEY, 0):
			return False

		pending = RuleCoordinator._get_pending_async_job_ids()
		pending_key = dedupe_key or job_id
		if pending_key in pending:
			return False

		pending.add(pending_key)
		job = {
			"job_id": job_id,
			"pending_key": pending_key,
			"method": method,
			"kwargs": kwargs,
		}

		scopes = getattr(frappe.local, RuleCoordinator.LOCAL_ASYNC_DISPATCH_SCOPES_KEY, None)
		if isinstance(scopes, list) and scopes:
			# Request-local fingerprint dedupe; every occurrence keeps a distinct RQ job ID.
			scopes[-1][pending_key] = job
		else:
			RuleCoordinator._enqueue_async_job_after_commit(job)

		return True

	@staticmethod
	def _extract_watched_fields(compiled_expression: str | None) -> list[str]:
		"""Extract direct doc field dependencies for fast change filtering."""
		if not compiled_expression:
			return []

		fields: set[str] = set()
		for pattern in RuleCoordinator.COMPILED_FIELD_PATTERNS:
			for match in pattern.findall(compiled_expression):
				if not match:
					continue
				field = str(match).strip()
				if not field or field in RuleCoordinator.IGNORED_DOC_ATTRS:
					continue
				fields.add(field)

		return sorted(fields)

	@staticmethod
	def _build_runtime_registry() -> dict:
		"""Build immutable compiled registry from DB (only invoked on cache miss/rebuild)."""
		rules_index: dict[str, dict[str, Any]] = {}
		event_map: dict[str, dict[str, list[str]]] = {}
		registry: dict[str, Any] = {
			"cache_version": RuleCoordinator.CACHE_VERSION,
			"rules": rules_index,
			"doctype_event_map": event_map,
		}

		runtime_fields = [
			"name",
			"document_type",
			"trigger_event",
			"priority",
			"compiled_expression",
			"trigger_condition",
			"execution_mode",
			"debug_mode",
		]
		try:
			if frappe.get_meta("Rule").has_field("watched_fields") and frappe.db.has_column(
				"Rule", "watched_fields"
			):
				runtime_fields.append("watched_fields")
		except Exception:
			pass

		active_rules = frappe.get_all(
			"Rule",
			filters={"is_active": 1, "trigger_type": "DocType Event"},
			fields=runtime_fields,
			order_by="priority desc, modified desc",
		)

		for row in active_rules:
			doctype = row.get("document_type")
			event = row.get("trigger_event")
			rule_name = row.get("name")
			if not doctype or not event or not rule_name:
				continue

			explicit_watched = row.get("watched_fields")
			if isinstance(explicit_watched, str):
				explicit_watched = [f.strip() for f in explicit_watched.split(",") if f.strip()]
			elif isinstance(explicit_watched, list | tuple | set):
				explicit_watched = [str(f).strip() for f in explicit_watched if str(f).strip()]
			else:
				explicit_watched = []

			spec = {
				"name": rule_name,
				"doctype": doctype,
				"event": event,
				"priority": RuleCoordinator._normalized_priority(row.get("priority")),
				"execution_mode": row.get("execution_mode") or "Synchronous",
				"debug_mode": bool(row.get("debug_mode")),
				"compiled_expression": row.get("compiled_expression") or "",
				"has_trigger_condition": bool(row.get("trigger_condition")),
				# Only use explicitly configured watched fields for dispatch-time pruning.
				# Trigger-condition dependencies are evaluated in eligibility and are not safe skip keys.
				"watched_fields": sorted(set(explicit_watched)),
				"compiled_dependencies": RuleCoordinator._extract_watched_fields(
					row.get("compiled_expression")
				),
			}

			rules_index[rule_name] = spec
			event_map.setdefault(doctype, {}).setdefault(event, []).append(rule_name)

		# Fetch all active rules logical name mapping
		active_logical_rules = frappe.get_all(
			"Rule",
			filters={"is_active": 1, "trigger_type": "Callable Event", "exposed_as_subrule": 1},
			fields=["name", "base_rule_name", "version"],
			order_by="version desc, modified desc",
		)
		active_sub_rules: dict[str, str] = {}
		for r in active_logical_rules:
			base_name = r.get("base_rule_name")
			if base_name and base_name not in active_sub_rules:
				active_sub_rules[base_name] = r.get("name")

		registry["active_sub_rules"] = active_sub_rules

		return registry

	@staticmethod
	def _is_registry_valid(registry: Any) -> bool:
		return isinstance(registry, dict) and registry.get("cache_version") == RuleCoordinator.CACHE_VERSION

	@staticmethod
	def get_runtime_registry() -> dict:
		"""
		Layered cache for compiled runtime registry:
		1) frappe.local
		2) Redis (frappe.cache)
		3) DB rebuild
		"""
		local_registry = getattr(frappe.local, RuleCoordinator.LOCAL_REGISTRY_KEY, None)
		if RuleCoordinator._is_registry_valid(local_registry):
			return cast(dict[str, Any], local_registry)

		registry: dict[str, Any] | None = None
		try:
			cached_registry = frappe.cache.get_value(RuleCoordinator.CACHE_KEY)
			if RuleCoordinator._is_registry_valid(cached_registry):
				registry = cast(dict[str, Any], cached_registry)
		except Exception:
			frappe.log_error("FlexiRule: runtime registry cache read failed, rebuilding from DB.")

		if registry is None:
			registry = RuleCoordinator._build_runtime_registry()
			try:
				frappe.cache.set_value(RuleCoordinator.CACHE_KEY, registry)
			except Exception:
				frappe.log_error("FlexiRule: runtime registry cache write failed.")

		setattr(frappe.local, RuleCoordinator.LOCAL_REGISTRY_KEY, registry)
		return registry

	@staticmethod
	def get_rule_map() -> dict:
		"""Backward-compatible map accessor: {doctype: {event: [rule_names]}}."""
		registry = RuleCoordinator.get_runtime_registry()
		return registry.get("doctype_event_map", {})

	@staticmethod
	def _get_event_runtime(doctype: str, event_name: str) -> list[dict]:
		"""
		Resolve compiled rule specs for doctype/event with doctype-level request memoization.
		First load for a doctype hydrates all events; subsequent event lookups are local dict reads.
		"""
		cache = RuleCoordinator._get_local_dict(RuleCoordinator.LOCAL_RUNTIME_KEY)
		doctype_cache = cache.get(doctype)
		if not isinstance(doctype_cache, dict):
			registry = RuleCoordinator.get_runtime_registry()
			event_map = registry.get("doctype_event_map", {}).get(doctype, {}) or {}
			rules_index = registry.get("rules", {})
			doctype_cache = {}
			for event, rule_names in event_map.items():
				rule_specs = [rules_index.get(name) for name in (rule_names or [])]
				doctype_cache[event] = [spec for spec in rule_specs if spec]
			cache[doctype] = doctype_cache

		return doctype_cache.get(event_name, [])

	@staticmethod
	def has_active_rules(doctype: str, event_name: str) -> bool:
		"""Check if there are any active rules for this doctype/event."""
		return bool(RuleCoordinator._get_event_runtime(doctype, event_name))

	@staticmethod
	def _get_doc_execution_key(doc: Any, event_name: str) -> str:
		docname = getattr(doc, "name", None)
		if docname:
			key_doc = str(docname)
		else:
			# Unsaved docs share no stable name; include object identity to avoid cross-doc collisions.
			key_doc = f"__new__:{id(doc)}"
		return f"{getattr(doc, 'doctype', '')}:{key_doc}:{event_name}"

	@staticmethod
	@contextmanager
	def _event_reentry_guard(doc: Any, event_name: str):
		"""Protect against recursive lifecycle explosions for same doc/event within a request."""
		stack = RuleCoordinator._get_local_set(RuleCoordinator.LOCAL_REENTRY_STACK_KEY)
		execution_key = RuleCoordinator._get_doc_execution_key(doc, event_name)
		if execution_key in stack:
			yield False
			return

		stack.add(execution_key)
		try:
			yield True
		finally:
			stack.discard(execution_key)

	@staticmethod
	def _get_changed_fields(doc: Any) -> set[str] | None:
		"""
		Compute changed field set once per request/docname.
		Returns None when diff cannot be computed (new doc, missing old_doc, or errors).
		"""
		cache = RuleCoordinator._get_local_dict(RuleCoordinator.LOCAL_CHANGED_FIELDS_KEY)
		cache_key = RuleCoordinator._get_doc_execution_key(doc, "__changes__")
		if cache_key in cache:
			return cache[cache_key]

		if not hasattr(doc, "get_doc_before_save"):
			cache[cache_key] = None
			return None

		try:
			old_doc = doc.get_doc_before_save()
		except Exception:
			old_doc = None

		if not old_doc:
			cache[cache_key] = None
			return None

		changed_fields: set[str] = set()
		try:
			meta = frappe.get_meta(doc.doctype)
			for field in meta.fields:
				fieldname = field.fieldname
				if not fieldname:
					continue
				if doc.get(fieldname) != old_doc.get(fieldname):
					changed_fields.add(fieldname)
		except Exception:
			cache[cache_key] = None
			return None

		cache[cache_key] = changed_fields
		return changed_fields

	@staticmethod
	def _passes_watched_field_filter(rule_spec: dict, doc: Any, event_name: str) -> bool:
		watched_fields = rule_spec.get("watched_fields") or []
		if not watched_fields or event_name not in RuleCoordinator.FIELD_FILTER_EVENTS:
			return True

		changed_fields = RuleCoordinator._get_changed_fields(doc)
		if changed_fields is None:
			# Cannot compute diff safely; do not skip rule.
			return True

		return bool(changed_fields.intersection(set(watched_fields)))

	@staticmethod
	def execute_rules_from_event(doc: Any, event_name: str):
		"""
		Find and execute rules triggered by a specific document event.
		Logic decoupled from Frappe hook flags.

		Args:
		    doc: Frappe document
		    event_name: Event name (Before Save, Validate, etc.)
		"""
		runtime_specs = RuleCoordinator._get_event_runtime(doc.doctype, event_name)
		if not runtime_specs:
			return

		with RuleCoordinator._event_reentry_guard(doc, event_name) as should_execute:
			if not should_execute:
				return

			# Fetch old_doc once for all rules
			old_doc = None
			if hasattr(doc, "get_doc_before_save"):
				try:
					old_doc = doc.get_doc_before_save()
				except Exception:
					old_doc = None

			valid_rules: list[Any] = []
			for rule_spec in runtime_specs:
				if not RuleCoordinator._passes_watched_field_filter(rule_spec, doc, event_name):
					continue

				try:
					rule_doc = frappe.get_cached_doc("Rule", rule_spec["name"])
				except frappe.DoesNotExistError:
					# Stale registry entry: clear caches and skip this cycle.
					RuleCoordinator.clear_cache()
					return

				is_eligible, reason = RuleCoordinator.check_eligibility(
					rule_doc,
					doc,
					event_name,
					old_doc=old_doc,
				)
				if is_eligible:
					valid_rules.append(rule_doc)
				elif bool(rule_spec.get("debug_mode")):
					frappe.log_error(
						title=_("Rule Skipped: {0}").format(rule_doc.name),
						message=_(reason),
					)

			for rule_doc in valid_rules:
				try:
					RuleCoordinator.execute_single_rule(
						doc,
						rule_doc,
						old_doc=old_doc,
						event_name=event_name,
					)
				except Exception as e:
					if getattr(rule_doc, "debug_mode", False):
						frappe.log_error(
							title=_("Rule Execution Failed: {0}").format(rule_doc.name),
							message=_("DocType: {0} Doc: {1} Error: {2}").format(
								doc.doctype,
								getattr(doc, "name", None),
								str(e),
							),
						)

					if event_name in RuleCoordinator.BLOCKING_EVENTS or isinstance(e, frappe.ValidationError):
						raise

	@staticmethod
	def execute_rules(doc, event_name: str):
		"""
		Main entry point called from doc_events hooks

		Args:
		        doc: Frappe document
		        event_name: Event that triggered execution (before_save, validate, etc.)
		"""
		# Skip during import/migration
		if frappe.flags.in_import or frappe.flags.in_migrate:
			return

		return RuleCoordinator.execute_rules_from_event(doc, event_name)

	@staticmethod
	def check_eligibility(
		rule_doc,
		doc,
		event_name,
		execution_mode="Synchronous",
		skip_event_check=False,
		allow_inactive=False,
		old_doc=None,
		context=None,
	) -> tuple[bool, str]:
		"""
		Strict V1 Contract Eligibility Check
		Returns: (is_eligible: bool, reason: str)
		"""
		# 1. Active Check
		if not allow_inactive and not RuleCoordinator._is_active_value(rule_doc.get("is_active")):
			return False, _("Rule is not active")

		# 2. Event Check
		if not skip_event_check and rule_doc.trigger_event != event_name:
			# This might happen if cache returns mixed results or during manual triggers
			return False, _("Event mismatch: Rule expects {0}, got {1}").format(
				rule_doc.trigger_event, event_name
			)

		# 3. Mode Check (Strict)
		# For V1, we enforce that Sync rules run in Sync context.
		# Async is handled by the executor, but we should flag mismatch if needed.
		# Currently, we don't have explicit 'mode' passed from hooks, so we assume Sync.
		# If Rule is Async, it will be queued by execute_single_rule.

		# 4. Condition Check. Canonical nodes use the direct typed evaluator; only
		# explicitly legacy payloads may use the old compiled-expression adapter.
		raw_condition = rule_doc.get("trigger_condition")
		if raw_condition:
			from flexirule.ruleflow.core.condition_errors import ConditionError

			try:
				from flexirule.ruleflow.core.condition_evaluator import evaluate_condition
				from flexirule.ruleflow.core.condition_payload import detect_canonical_condition_payload

				is_canonical, canonical_node = detect_canonical_condition_payload(raw_condition)
				rule_meta = {
					"name": rule_doc.name,
					"trigger_type": rule_doc.trigger_type,
					"trigger_event": rule_doc.trigger_event,
					"document_type": rule_doc.document_type,
				}
				doctype_name = rule_doc.document_type or getattr(doc, "doctype", None)

				# Fetch the previous document once for both evaluation adapters.
				if not old_doc and hasattr(doc, "get_doc_before_save"):
					old_doc = doc.get_doc_before_save()

				if is_canonical:
					evaluation_context = {
						"doc": doc,
						"old_doc": old_doc,
						"vars": dict((context or {}).get("vars", {}) or {}),
						"item": (context or {}).get("item"),
						"loop": (context or {}).get("loop"),
						"caller": {},
						"rule": rule_meta,
						"doctype": doctype_name,
					}
					if not evaluate_condition(canonical_node, evaluation_context, doctype=doctype_name):
						return False, _("Trigger Conditions failed")
				elif rule_doc.get("compiled_expression"):
					# Preserve the legacy runtime only for legacy payloads while the
					# inventory and deterministic migration are in progress.
					from flexirule.ruleflow.core.engine import SafeFrappeAPI
					from flexirule.ruleflow.core.evaluator import check_link_match
					from flexirule.ruleflow.utils.field_resolver import FieldResolver

					sim_user = (context or {}).get("sim_user")
					sim_role = (context or {}).get("sim_role")
					if sim_user or sim_role:
						safe_frappe = SafeFrappeAPI(user=sim_user, roles=[sim_role] if sim_role else None)
					else:
						safe_frappe = SafeFrappeAPI()

					def _get_meta(doctype):
						if not doctype:
							return None
						try:
							return frappe.get_meta(doctype)
						except Exception:
							return None

					def _is_submittable(doctype):
						meta = _get_meta(doctype)
						return bool(getattr(meta, "is_submittable", 0)) if meta else False

					def _has_field(doctype, fieldname):
						meta = _get_meta(doctype)
						return bool(meta and fieldname and meta.has_field(fieldname))

					eval_locals = {
						"doc": doc,
						"old_doc": old_doc,
						"vars": {},
						"frappe": safe_frappe,
						"caller": frappe._dict({}),
						"rule": frappe._dict(rule_meta),
						"doctype": doctype_name,
						"is_submittable": _is_submittable,
						"has_field": _has_field,
						"get_meta": _get_meta,
						"resolve": FieldResolver.resolve,
						"check_link_match": check_link_match,
						"any": any,
						"all": all,
						"True": True,
						"False": False,
						"None": None,
					}
					eval_globals: dict = {"__builtins__": {}}
					eval_globals.update(eval_locals)
					if not frappe.safe_eval(rule_doc.get("compiled_expression"), eval_globals, eval_locals):
						return False, _("Trigger Conditions failed")
				else:
					return False, _("Rule has a trigger condition but no valid compiled legacy expression.")
			except ConditionError as exc:
				frappe.log_error(
					title=f"FlexiRule trigger condition: {exc.code}",
					message=f"Rule {getattr(rule_doc, 'name', '')}; path={exc.path}; code={exc.code}; {exc.message}",
				)
				return False, _("Trigger Evaluation Error [{0} at {1}]").format(exc.code, exc.path)
			except Exception as exc:
				frappe.log_error(
					title="FlexiRule trigger condition evaluation failed",
					message=f"Rule {getattr(rule_doc, 'name', '')}; {type(exc).__name__}",
				)
				return False, _("Trigger Evaluation Error")
		return True, "Eligible"

	@staticmethod
	def get_applicable_rules(doctype: str, event_name: str, doc=None, _allow_retry: bool = True) -> list:
		"""
		Get active rules for a doctype and event.
		Uses compiled runtime registry for fast lookup, then cached docs.
		"""
		runtime_specs = RuleCoordinator._get_event_runtime(doctype, event_name)
		if not runtime_specs:
			return []

		rules = []
		stale_registry_detected = False
		for spec in runtime_specs:
			try:
				rule_doc = frappe.get_cached_doc("Rule", spec["name"])
			except frappe.DoesNotExistError:
				# Rule was deleted but cache not cleared - rebuild
				RuleCoordinator.clear_cache()
				return RuleCoordinator.get_applicable_rules(
					doctype,
					event_name,
					doc,
					_allow_retry=False,
				)

			if (
				not RuleCoordinator._is_active_value(rule_doc.get("is_active"))
				or rule_doc.trigger_type != "DocType Event"
				or rule_doc.document_type != doctype
				or rule_doc.trigger_event != event_name
			):
				stale_registry_detected = True
				continue

			rules.append(rule_doc)

		if stale_registry_detected and _allow_retry:
			RuleCoordinator.clear_cache(doctype=doctype)
			return RuleCoordinator.get_applicable_rules(doctype, event_name, doc, _allow_retry=False)

		return rules

	@staticmethod
	def execute_single_rule(doc, rule_doc, old_doc=None, event_name=None):
		"""
		Execute a single rule against a document

		Args:
		        doc: Frappe document
		        rule_doc: Rule document
		        old_doc: Document state before save (optional)
		        event_name: Trigger event name (optional)
		"""
		# Mark as sync hook execution to prevent unsafe operations (like retries with sleep)
		in_sync_hook = event_name in RuleCoordinator.BLOCKING_EVENTS

		# Check if rule should run asynchronously
		if rule_doc.execution_mode == "Asynchronous":
			# Capture the lifecycle state before commit or a later update can overtake it.
			if not doc.get("__islocal"):
				event_payload = RuleCoordinator._build_async_event_payload(
					doc, rule_doc, old_doc, event_name or rule_doc.trigger_event
				)
				RuleCoordinator._enqueue_after_commit_once(
					RuleCoordinator._async_event_job_id(event_payload),
					"flexirule.ruleflow.core.coordinator.RuleCoordinator.run_rule_background",
					dedupe_key=event_payload["event_fingerprint"],
					rule_name=rule_doc.name,
					doc_doctype=doc.doctype,
					doc_name=doc.name,
					event_payload=event_payload,
					queue="default",
					timeout=rule_doc.max_execution_time or 300,
				)
				return

		from flexirule.ruleflow.core.engine import RuleEngine

		# Execute using new Engine
		# Pass old_doc in context
		execution_context = {"old_doc": old_doc, "_in_sync_hook": in_sync_hook}
		if frappe.flags.in_test:
			execution_context["test_mode"] = True

		engine = RuleEngine(rule_doc, execution_context=execution_context)
		engine.execute(doc, event_name=event_name)

	@staticmethod
	def run_rule_background(rule_name=None, doc_doctype=None, doc_name=None, event_payload=None):
		"""Execute an async rule using the immutable event state captured by the caller.

		The optional legacy arguments are retained for jobs already present in RQ when
		this version is deployed. Those jobs cannot recover their historical old_doc;
		new jobs must always provide the versioned event_payload.
		"""
		try:
			from flexirule.ruleflow.core.engine import RuleEngine

			if event_payload is None:
				# Backward compatibility for jobs queued by earlier FlexiRule releases.
				rule_doc = frappe.get_doc("Rule", rule_name)
				doc = frappe.get_doc(doc_doctype, doc_name)
				event_name = rule_doc.trigger_event
				execution_context = {}
			else:
				if not isinstance(event_payload, dict):
					raise frappe.ValidationError(_("Invalid async document-event payload."))

				schema_version = event_payload.get("schema_version")
				if schema_version not in {1, RuleCoordinator.ASYNC_EVENT_PAYLOAD_VERSION}:
					raise frappe.ValidationError(_("Unsupported async document-event payload version."))

				event_id = event_payload.get("event_id")
				unsigned_payload = {key: value for key, value in event_payload.items() if key != "event_id"}
				canonical_payload = json.dumps(
					unsigned_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
				)
				expected_event_id = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()
				if not event_id or event_id != expected_event_id:
					raise frappe.ValidationError(_("Async document-event payload integrity check failed."))

				if schema_version >= 2:
					fingerprint_payload = {
						key: value
						for key, value in unsigned_payload.items()
						if key not in {"event_fingerprint", "occurrence_id"}
					}
					fingerprint_json = json.dumps(
						fingerprint_payload,
						sort_keys=True,
						separators=(",", ":"),
						ensure_ascii=True,
					)
					expected_fingerprint = hashlib.sha256(fingerprint_json.encode("utf-8")).hexdigest()
					if (
						not event_payload.get("occurrence_id")
						or event_payload.get("event_fingerprint") != expected_fingerprint
					):
						raise frappe.ValidationError(
							_("Async document-event occurrence identity check failed.")
						)

				rule_identity = event_payload.get("rule")
				document_identity = event_payload.get("document")
				if not isinstance(rule_identity, dict) or not isinstance(document_identity, dict):
					raise frappe.ValidationError(_("Async document-event payload is missing its identity."))

				payload_rule_name = rule_identity.get("name")
				if not payload_rule_name or (rule_name and str(rule_name) != str(payload_rule_name)):
					raise frappe.ValidationError(_("Async document-event rule identity mismatch."))

				rule_doc = frappe.get_doc("Rule", payload_rule_name)
				if int(rule_doc.version or 1) != int(rule_identity.get("version") or 1):
					raise frappe.ValidationError(
						_("Rule {0} changed version after this event was queued.").format(payload_rule_name)
					)
				if rule_identity.get("modified") and str(rule_doc.modified or "") != str(
					rule_identity.get("modified")
				):
					raise frappe.ValidationError(
						_("Rule {0} changed after this event was queued; refusing stale execution.").format(
							payload_rule_name
						)
					)

				current_snapshot = document_identity.get("current")
				payload_doctype = document_identity.get("doctype")
				payload_docname = document_identity.get("name")
				if (
					not isinstance(current_snapshot, dict)
					or current_snapshot.get("doctype") != payload_doctype
					or current_snapshot.get("name") != payload_docname
				):
					raise frappe.ValidationError(_("Async document-event snapshot identity mismatch."))

				if doc_doctype and str(doc_doctype) != str(payload_doctype):
					raise frappe.ValidationError(_("Async document-event DocType mismatch."))
				if doc_name and str(doc_name) != str(payload_docname):
					raise frappe.ValidationError(_("Async document-event document name mismatch."))

				doc = frappe.get_doc(RuleCoordinator._restore_snapshot_field_types(current_snapshot))
				previous_snapshot = document_identity.get("previous")
				if previous_snapshot is not None and (
					not isinstance(previous_snapshot, dict)
					or previous_snapshot.get("doctype") != payload_doctype
					or not previous_snapshot.get("name")
				):
					# Rename events legitimately have different old/current names.
					raise frappe.ValidationError(_("Async previous-document snapshot identity mismatch."))

				old_doc = (
					RuleCoordinator._restore_snapshot_field_types(previous_snapshot)
					if previous_snapshot is not None
					else None
				)
				if old_doc is not None:
					old_doc = frappe.get_doc(old_doc)
				event_name = event_payload.get("event_name")
				if not event_name:
					raise frappe.ValidationError(_("Async document-event payload is missing its event name."))

				executed_by = event_payload.get("executed_by") or frappe.session.user
				execution_context = {
					"old_doc": old_doc,
					"event_name": event_name,
					"execution_id": event_id,
					"meta": {
						"user": executed_by,
						"event_name": event_name,
						"execution_id": event_id,
					},
				}

			engine = RuleEngine(rule_doc, execution_context=execution_context)
			engine.execute(doc, event_name=event_name)

		except Exception as e:
			frappe.log_error(_("Async Rule Execution Failed: {0}").format(rule_name or "unknown"), str(e))
			raise

	@staticmethod
	def should_rebuild_registry_for_rule_change(rule_doc: Any, method: str | None = None) -> bool:
		"""
		Decide whether compiled runtime registry must be rebuilt.
		Rebuild for any active-state, naming, or lifecycle transitions.
		"""
		method = method or ""

		if method in ("on_trash", "after_insert", "after_delete"):
			return True

		# Updates: compare previous state and current state.
		try:
			old_doc = rule_doc.get_doc_before_save()
		except Exception:
			old_doc = None

		if not old_doc:
			return True

		# Rebuild if active state, status, name, base name, or runtime signature changed.
		if (
			old_doc.get("is_active") != rule_doc.get("is_active")
			or old_doc.get("status") != rule_doc.get("status")
			or old_doc.get("rule_name") != rule_doc.get("rule_name")
			or old_doc.get("base_rule_name") != rule_doc.get("base_rule_name")
		):
			return True

		for fieldname in RuleCoordinator.RUNTIME_SIGNATURE_FIELDS:
			if old_doc.get(fieldname) != rule_doc.get(fieldname):
				return True

		return False

	@staticmethod
	def clear_cache(doctype: str | None = None):
		"""
		Clear compiled runtime registry caches.
		"""
		from flexirule.ruleflow.core.action_plan_cache import clear_rule_action_plan_cache

		# Clear Redis cache
		frappe.cache.delete_value(RuleCoordinator.CACHE_KEY)

		# Clear request-level cache
		for attr in (
			RuleCoordinator.LOCAL_REGISTRY_KEY,
			RuleCoordinator.LOCAL_RUNTIME_KEY,
			RuleCoordinator.LOCAL_CHANGED_FIELDS_KEY,
			RuleCoordinator.LOCAL_REENTRY_STACK_KEY,
		):
			if hasattr(frappe.local, attr):
				delattr(frappe.local, attr)

		# Clear request-local compiled action plans too.
		clear_rule_action_plan_cache()

		# Notify distributed workers (v16 pattern)
		frappe.publish_realtime(  # nosemgrep: frappe-realtime-pick-room
			"flexirule_cache_clear",
			{"doctype": doctype},
			after_commit=True,
		)


def execute_rules(doc, event_name):
	"""
	Wrapper for RuleCoordinator.execute_rules to be used in hooks
	"""
	return RuleCoordinator.execute_rules(doc, event_name)
