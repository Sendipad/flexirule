# Copyright (c) 2026, FlexiRule and contributors
# For license information, please see license.txt

from contextlib import contextmanager
from typing import Any
from unittest.mock import Mock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import CallbackManager
from rq.job import JobStatus

from flexirule.ruleflow.core.action_handlers.process import ProcessHandler
from flexirule.ruleflow.core.coordinator import RuleCoordinator
from flexirule.ruleflow.core.exceptions import MethodExecutionError
from flexirule.ruleflow.core.process_contract_v2 import (
	ExecutionContext,
	OperationInvocation,
	_normalize_capabilities,
)
from flexirule.ruleflow.core.process_runtime_v2 import (
	OperationAdapterRegistry,
	ProcessOperationExecutor,
)


class _Action:
	def __init__(self, is_async=0):
		self.is_async = is_async


class TestProcessRuntimeV2(FrappeTestCase):
	def _invocation(self, *, event_name="Before Save", writes_to="Context", config=None):
		return OperationInvocation(
			operation_key="Validation.value_in_range",
			adapter_key="validate",
			process_name="Validation",
			operation_name="value_in_range",
			config=config if config is not None else {"field": "amount"},
			process_operation={},
			config_schema={
				"type": "object",
				"additionalProperties": False,
				"properties": {"field": {"type": "string"}},
				"required": ["field"],
			},
			result_schema={
				"type": "object",
				"additionalProperties": False,
				"properties": {"ok": {"type": "boolean"}},
				"required": ["ok"],
			},
			capabilities={
				"requires_doc": True,
				"writes_to": writes_to,
				"allows_async": False,
				"transactional": False,
				"can_stop_save": False,
				"has_side_effect": False,
				"_dry_run_capabilities_complete": True,
			},
			policy={"allowed_mutations": ["Set Context Variable"]},
			context=ExecutionContext(
				doc={"name": "X"},
				vars={},
				event_name=event_name,
				is_async=False,
				raw_context={"doc": {"name": "X"}, "vars": {}, "event_name": event_name},
			),
		)

	def test_unknown_adapter_is_rejected(self):
		with self.assertRaises(MethodExecutionError):
			OperationAdapterRegistry.execute("unknown_adapter", self._invocation(), object())

	def test_validate_invocation_blocks_after_event_doc_writes(self):
		executor = ProcessOperationExecutor()
		invocation = self._invocation(event_name="After Save", writes_to="Document")
		with self.assertRaises(MethodExecutionError):
			executor.validate_invocation(invocation, _Action(is_async=0))

	def test_validate_invocation_rejects_invalid_config_schema(self):
		executor = ProcessOperationExecutor()
		invocation = self._invocation(config={"bad": "value"})
		with self.assertRaises(MethodExecutionError):
			executor.validate_invocation(invocation, _Action(is_async=0))

	def test_validate_result_enforces_result_schema(self):
		executor = ProcessOperationExecutor()
		invocation = self._invocation()
		result = executor.normalize_result({"status": "success", "data": {"bad": True}})
		with self.assertRaises(MethodExecutionError):
			executor.validate_result(invocation, result)

	def test_dry_run_skips_process_without_explicit_safe_policy(self):
		executor = ProcessOperationExecutor()
		invocation = self._invocation()
		invocation.context.dry_run = True

		with (
			patch.object(executor, "build_invocation", return_value=(invocation, object())),
			patch.object(executor, "validate_invocation"),
			patch.object(OperationAdapterRegistry, "execute") as adapter_execute,
		):
			result = executor.execute(_Action(is_async=0), {}, {"field": "amount"})

		adapter_execute.assert_not_called()
		self.assertEqual(result["status"], "skipped")
		self.assertTrue(result["simulated"])
		self.assertTrue(result["side_effects_suppressed"])
		self.assertTrue(result["metrics"]["dry_run"])

	def test_dry_run_executes_only_explicitly_approved_pure_process(self):
		executor = ProcessOperationExecutor()
		invocation = self._invocation()
		invocation.context.dry_run = True
		invocation.capabilities["dry_run_behavior"] = "execute"

		with (
			patch.object(executor, "build_invocation", return_value=(invocation, object())),
			patch.object(executor, "validate_invocation"),
			patch.object(OperationAdapterRegistry, "execute", return_value={"ok": True}) as adapter_execute,
		):
			result = executor.execute(_Action(is_async=0), {}, {"field": "amount"})

		adapter_execute.assert_called_once()
		self.assertEqual(result["data"], {"ok": True})
		self.assertTrue(result["dry_run"])
		self.assertTrue(result["simulated"])

	def test_dry_run_blocks_process_even_when_marked_safe_if_it_declares_side_effects(self):
		executor = ProcessOperationExecutor()
		invocation = self._invocation()
		invocation.context.dry_run = True
		invocation.capabilities["dry_run_behavior"] = "execute"
		invocation.capabilities["has_side_effect"] = True

		with (
			patch.object(executor, "build_invocation", return_value=(invocation, object())),
			patch.object(executor, "validate_invocation"),
			patch.object(OperationAdapterRegistry, "execute") as adapter_execute,
		):
			result = executor.execute(_Action(is_async=0), {}, {"field": "amount"})

		adapter_execute.assert_not_called()
		self.assertTrue(result["simulated"])
		self.assertTrue(result["side_effects_suppressed"])

	def test_execute_returns_standardized_result(self):
		executor = ProcessOperationExecutor()
		invocation = self._invocation()

		with (
			patch.object(executor, "build_invocation", return_value=(invocation, object())),
			patch.object(
				OperationAdapterRegistry,
				"execute",
				return_value={
					"status": "success",
					"data": {"ok": True},
					"mutations": [
						{
							"mutation_mode": "Set Context Variable",
							"target": "result_var",
							"value": {"ok": True},
						}
					],
					"errors": [],
					"warnings": [],
				},
			),
		):
			result = executor.execute(_Action(is_async=0), {"doc": {"name": "X"}, "vars": {}}, {"field": "x"})
		self.assertEqual(result["status"], "success")
		self.assertEqual(result["data"], {"ok": True})
		self.assertEqual(result["mutations"][0]["target"], "result_var")

	def test_process_dry_run_opt_in_requires_explicit_safety_capabilities(self):
		capabilities = _normalize_capabilities(
			{"writes_to": "None", "has_side_effect": 0, "transactional": 0},
			{"dry_run_behavior": "execute"},
		)
		self.assertFalse(capabilities["_dry_run_capabilities_complete"])

		executor = ProcessOperationExecutor()
		invocation = self._invocation()
		invocation.context.dry_run = True
		invocation.capabilities.update(capabilities)
		invocation.capabilities["dry_run_behavior"] = "execute"

		with (
			patch.object(executor, "build_invocation", return_value=(invocation, object())),
			patch.object(executor, "validate_invocation"),
			patch.object(OperationAdapterRegistry, "execute") as adapter_execute,
		):
			result = executor.execute(_Action(is_async=0), {}, {"field": "amount"})

		adapter_execute.assert_not_called()
		self.assertEqual(result["status"], "skipped")
		self.assertTrue(result["simulated"])
		self.assertTrue(result["side_effects_suppressed"])

	def setUp(self):
		super().setUp()
		setattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, None)
		setattr(frappe.local, RuleCoordinator.LOCAL_ASYNC_DISPATCH_SCOPES_KEY, None)
		setattr(frappe.local, RuleCoordinator.LOCAL_SUPPRESS_ASYNC_DISPATCH_DEPTH_KEY, 0)

	def test_process_dry_run_leaves_shared_result_postprocessing_to_rule_engine(self):
		"""Dry-run result mutations must target the engine's original context, not its copy."""
		handler = ProcessHandler()
		executor = handler.executor
		invocation = self._invocation()
		invocation.context.dry_run = True
		action = frappe._dict(
			process_name="Validation",
			operation="value_in_range",
			config="{}",
			action_id="process-dry-run",
			next_step_if_true="next",
		)
		context: dict[str, Any] = {"doc": None, "vars": {}}
		engine = Mock()
		engine._get_action_config.return_value = {"field": "amount"}

		with (
			patch.object(executor, "build_invocation", return_value=(invocation, object())),
			patch.object(executor, "validate_invocation"),
			patch.object(OperationAdapterRegistry, "execute") as adapter_execute,
		):
			result, next_id = handler.execute_dry_run(action, context, engine)

		self.assertEqual(next_id, "next")
		self.assertEqual(result["status"], "skipped")
		adapter_execute.assert_not_called()
		engine._post_process_action_result.assert_not_called()
		self.assertNotIn("_process_post_processed_action_ids", context)

	def test_process_handler_active_v2_path_wraps_execution_and_postprocessing(self):
		"""The real ProcessHandler delegates transactional work to the v2 savepoint boundary."""
		executor = ProcessHandler.executor
		invocation = self._invocation()
		invocation.capabilities["transactional"] = True
		action = frappe._dict(
			process_name="Validation",
			operation="value_in_range",
			config="{}",
			action_id="process-action-integration",
			next_step_if_true="next",
		)
		context: dict[str, Any] = {"doc": None, "vars": {}}
		engine = Mock()
		engine._get_action_config.return_value = {"field": "amount"}

		def post_process(_action, _result, _context):
			RuleCoordinator._enqueue_after_commit_once(
				"child-job-one", "flexirule.test.async_job", queue="default"
			)
			RuleCoordinator._enqueue_after_commit_once(
				"child-job-two", "flexirule.test.async_job", queue="short"
			)

		engine._post_process_action_result.side_effect = post_process
		with (
			patch.object(executor, "build_invocation", return_value=(invocation, object())),
			patch.object(OperationAdapterRegistry, "execute", return_value={"ok": True}),
			patch("flexirule.ruleflow.core.coordinator.frappe.enqueue") as enqueue,
		):
			result, next_id = ProcessHandler().execute(action, context, engine)

		self.assertEqual(next_id, "next")
		self.assertEqual(result["data"], {"ok": True})
		engine._post_process_action_result.assert_called_once()
		self.assertIn("process-action-integration", context["_process_post_processed_action_ids"])
		enqueue.assert_called_once()
		self.assertEqual(
			enqueue.call_args.args[0],
			"flexirule.ruleflow.core.coordinator.RuleCoordinator.dispatch_deferred_async_jobs",
		)
		self.assertTrue(enqueue.call_args.kwargs["enqueue_after_commit"])
		self.assertEqual(len(enqueue.call_args.kwargs["jobs"]), 2)

	def test_frappe_native_defer_scope_nests_and_discards_escaping_exception(self):
		"""Frappe 16's native helper merges successful nested scopes and discards failed ones."""
		try:
			from frappe.utils.background_jobs import defer_enqueue_after_commit
		except ImportError:
			self.skipTest("Frappe 15 uses the enqueue_after_commit fallback.")

		after_commit = CallbackManager()
		outer_callback = Mock()
		inner_callback = Mock()
		with patch.object(frappe.db, "after_commit", after_commit):
			with defer_enqueue_after_commit():
				outer_scope = frappe.local.deferred_enqueue_after_commit
				outer_scope.add(outer_callback)
				with defer_enqueue_after_commit():
					inner_scope = frappe.local.deferred_enqueue_after_commit
					inner_scope.add(inner_callback)

				self.assertEqual(len(outer_scope._functions), 2)
				self.assertEqual(len(after_commit._functions), 0)

			self.assertEqual(len(after_commit._functions), 2)
			after_commit.run()

		outer_callback.assert_called_once()
		inner_callback.assert_called_once()

		rollback_callbacks = CallbackManager()
		cancelled_callback = Mock()
		with patch.object(frappe.db, "after_commit", rollback_callbacks):
			with self.assertRaisesRegex(RuntimeError, "abort nested workflow"):
				with defer_enqueue_after_commit():
					frappe.local.deferred_enqueue_after_commit.add(cancelled_callback)
					raise RuntimeError("abort nested workflow")

		self.assertEqual(rollback_callbacks._functions, [])
		cancelled_callback.assert_not_called()

	def test_transactional_process_uses_native_frappe_defer_scope_through_savepoint_release(self):
		"""Frappe 16's native deferral scope must remain active until RELEASE succeeds."""
		executor = ProcessOperationExecutor()
		invocation = self._invocation()
		invocation.capabilities["transactional"] = True
		action = _Action(is_async=0)
		context = {"doc": frappe._dict({"doctype": "ToDo", "name": "NATIVE-SCOPE"}), "vars": {}}
		events = []

		@contextmanager
		def native_scope():
			events.append("native-enter")
			try:
				yield
			except BaseException:
				events.append("native-cancel")
				raise
			else:
				events.append("native-release")

		def execute_and_schedule(*_args):
			RuleCoordinator._enqueue_after_commit_once(
				"native-scope-job", "flexirule.test.async_job", queue="default"
			)
			return {"ok": True}

		try:
			with (
				patch.object(executor, "build_invocation", return_value=(invocation, object())),
				patch.object(OperationAdapterRegistry, "execute", side_effect=execute_and_schedule),
				patch(
					"frappe.utils.background_jobs.defer_enqueue_after_commit",
					native_scope,
					create=True,
				),
				patch(
					"flexirule.ruleflow.core.coordinator.frappe.enqueue",
					side_effect=lambda *_args, **_kwargs: events.append("enqueue"),
				),
				patch.object(
					frappe.db, "savepoint", side_effect=lambda *_args, **_kwargs: events.append("savepoint")
				),
				patch.object(
					frappe.db,
					"release_savepoint",
					side_effect=lambda *_args, **_kwargs: events.append("release"),
				),
			):
				executor.execute(action, context, {"field": "amount"})
		finally:
			setattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, None)
			setattr(frappe.local, RuleCoordinator.LOCAL_ASYNC_DISPATCH_SCOPES_KEY, None)

		self.assertEqual(
			events,
			["native-enter", "savepoint", "enqueue", "release", "native-release"],
		)

	def test_native_frappe_defer_scope_discards_batch_when_savepoint_release_fails(self):
		"""A failed savepoint release must not release the v16 held enqueue callback."""
		executor = ProcessOperationExecutor()
		invocation = self._invocation()
		invocation.capabilities["transactional"] = True
		action = _Action(is_async=0)
		context = {"doc": frappe._dict({"doctype": "ToDo", "name": "NATIVE-ROLLBACK"}), "vars": {}}
		events = []

		@contextmanager
		def native_scope():
			events.append("native-enter")
			try:
				yield
			except BaseException:
				events.append("native-cancel")
				raise
			else:
				events.append("native-release")

		def execute_and_schedule(*_args):
			RuleCoordinator._enqueue_after_commit_once(
				"native-rollback-job", "flexirule.test.async_job", queue="default"
			)
			return {"ok": True}

		def fail_release(*_args, **_kwargs):
			events.append("release-failed")
			raise RuntimeError("release failed")

		try:
			with (
				patch.object(executor, "build_invocation", return_value=(invocation, object())),
				patch.object(OperationAdapterRegistry, "execute", side_effect=execute_and_schedule),
				patch(
					"frappe.utils.background_jobs.defer_enqueue_after_commit",
					native_scope,
					create=True,
				),
				patch(
					"flexirule.ruleflow.core.coordinator.frappe.enqueue",
					side_effect=lambda *_args, **_kwargs: events.append("enqueue"),
				),
				patch.object(
					frappe.db, "savepoint", side_effect=lambda *_args, **_kwargs: events.append("savepoint")
				),
				patch.object(frappe.db, "release_savepoint", side_effect=fail_release),
				patch.object(
					frappe.db, "rollback", side_effect=lambda *_args, **_kwargs: events.append("rollback")
				),
			):
				with self.assertRaisesRegex(RuntimeError, "release failed"):
					executor.execute(action, context, {"field": "amount"})
		finally:
			setattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, None)
			setattr(frappe.local, RuleCoordinator.LOCAL_ASYNC_DISPATCH_SCOPES_KEY, None)

		self.assertEqual(
			events,
			[
				"native-enter",
				"savepoint",
				"enqueue",
				"release-failed",
				"rollback",
				"native-cancel",
			],
		)

	def test_transactional_process_failure_restores_context_vars_and_document_memory(self):
		"""SQL rollback must also restore caller-owned Python context and Document state."""
		executor = ProcessHandler.executor
		invocation = self._invocation()
		invocation.capabilities["transactional"] = True
		doc = frappe.get_doc({"doctype": "ToDo", "description": "before Process"})
		doc.insert(ignore_permissions=True)
		variables = {"existing": {"state": "before Process"}}
		context = {"doc": doc, "vars": variables}
		invocation.context.doc = doc
		invocation.context.vars = variables
		invocation.context.raw_context = context
		action = frappe._dict(
			process_name="Validation",
			operation="value_in_range",
			config="{}",
			action_id="process-memory-rollback",
		)
		engine = Mock()
		engine._get_action_config.return_value = {"field": "amount"}

		def mutate_then_fail(_action, _result, post_context):
			post_context["vars"]["existing"]["state"] = "failed post-processing"
			post_context["vars"]["leaked"] = True
			post_context["doc"].set("description", "failed post-processing")
			raise RuntimeError("post-processing failed")

		engine._post_process_action_result.side_effect = mutate_then_fail

		def mutate_operation(*_args):
			invocation.context.vars["operation_leak"] = True
			invocation.context.doc.set("description", "failed operation")
			frappe.db.set_value("ToDo", doc.name, "description", "database write")
			return {"ok": True}

		with (
			patch.object(executor, "build_invocation", return_value=(invocation, object())),
			patch.object(OperationAdapterRegistry, "execute", side_effect=mutate_operation),
		):
			with self.assertRaisesRegex(RuntimeError, "post-processing failed"):
				ProcessHandler().execute(action, context, engine)

		self.assertIs(context["vars"], variables)
		self.assertEqual(context["vars"], {"existing": {"state": "before Process"}})
		self.assertIs(context["doc"], doc)
		self.assertEqual(doc.description, "before Process")
		self.assertEqual(frappe.db.get_value("ToDo", doc.name, "description"), "before Process")
		self.assertNotIn("_process_post_processed_action_ids", context)

	def test_process_dispatch_registration_failure_rolls_back_v2_savepoint(self):
		"""A failed batch registration rolls back Process DB writes before RuleEngine retries."""
		executor = ProcessHandler.executor
		invocation = self._invocation()
		invocation.capabilities["transactional"] = True
		doc = frappe.get_doc({"doctype": "ToDo", "description": "before"})
		doc.insert(ignore_permissions=True)
		action = frappe._dict(
			process_name="Validation",
			operation="value_in_range",
			config="{}",
			action_id="process-action-failure",
		)
		context = {"doc": doc, "vars": {}}
		async_rule = frappe._dict(
			name="Test Async Rule",
			version=1,
			modified="2026-12-12 10:00:00",
			execution_mode="Asynchronous",
			trigger_event="On Change",
		)
		event_doc = frappe._dict(
			doctype="ToDo",
			name=doc.name,
			description="inside process",
		)

		def execute_and_schedule(*_args):
			frappe.db.set_value("ToDo", doc.name, "description", "inside process")
			RuleCoordinator.execute_single_rule(event_doc, async_rule, event_name="On Change")
			RuleCoordinator._enqueue_after_commit_once(
				"event-failure-two", "flexirule.test.async_job", queue="default"
			)
			return {"ok": True}

		with (
			patch.object(executor, "build_invocation", return_value=(invocation, object())),
			patch.object(OperationAdapterRegistry, "execute", side_effect=execute_and_schedule),
			patch(
				"flexirule.ruleflow.core.coordinator.frappe.enqueue",
				side_effect=RuntimeError("redis unavailable"),
			) as enqueue,
			patch.object(frappe.db, "release_savepoint", wraps=frappe.db.release_savepoint) as release,
		):
			with self.assertRaisesRegex(RuntimeError, "redis unavailable"):
				executor.execute(action, context, {"field": "amount"})

		enqueue.assert_called_once()  # One batch registration, never partial child callbacks.
		release.assert_not_called()
		self.assertEqual(frappe.db.get_value("ToDo", doc.name, "description"), "before")
		self.assertEqual(
			getattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, set()) or set(),
			set(),
		)

	def test_dispatch_batch_skips_children_already_finished(self):
		"""Retrying a batch after partial fan-out does not requeue a finished child."""
		finished = Mock()
		finished.get_status.return_value = JobStatus.FINISHED
		jobs = [
			{
				"job_id": "finished-child",
				"method": "flexirule.test.first",
				"kwargs": {"queue": "default", "timeout": 30, "value": 1},
			},
			{
				"job_id": "missing-child",
				"method": "flexirule.test.second",
				"kwargs": {"queue": "short", "timeout": 60, "value": 2},
			},
		]
		with (
			patch("frappe.utils.background_jobs.get_job", side_effect=[finished, None]),
			patch("flexirule.ruleflow.core.coordinator.frappe.enqueue") as enqueue,
		):
			RuleCoordinator.dispatch_deferred_async_jobs(jobs)

		enqueue.assert_called_once()
		self.assertEqual(enqueue.call_args.args[0], "flexirule.test.second")
		self.assertEqual(enqueue.call_args.kwargs["job_id"], "missing-child")
		self.assertFalse(enqueue.call_args.kwargs["enqueue_after_commit"])
		self.assertTrue(enqueue.call_args.kwargs["deduplicate"])
