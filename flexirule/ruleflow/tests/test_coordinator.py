# Copyright (c) 2025, FlexiRule and contributors
# For license information, please see license.txt

"""
Tests for FlexiRule Rule Coordinator
"""

import datetime
import json
import unittest
from unittest import mock

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import CallbackManager

from flexirule.ruleflow.core.coordinator import RuleCoordinator
from flexirule.ruleflow.core.engine import RuleEngine


class TestRuleCoordinator(FrappeTestCase):
	"""Test cases for RuleCoordinator"""

	def setUp(self):
		super().setUp()
		import uuid

		self._test_prefix = f"FRX_COORD_{uuid.uuid4().hex[:8]}"
		setattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, None)
		setattr(frappe.local, RuleCoordinator.LOCAL_ASYNC_DISPATCH_SCOPES_KEY, None)
		setattr(frappe.local, RuleCoordinator.LOCAL_SUPPRESS_ASYNC_DISPATCH_DEPTH_KEY, 0)
		RuleCoordinator.clear_cache()

	def tearDown(self):
		if hasattr(self, "_test_prefix"):
			rules = frappe.get_all(
				"Rule", filters={"rule_name": ["like", f"{self._test_prefix}%"]}, fields=["name", "is_active"]
			)
			for r in rules:
				if r.is_active:
					frappe.db.set_value("Rule", r.name, "is_active", 0, update_modified=False)
			for r in rules:
				frappe.delete_doc("Rule", r.name, force=True, ignore_permissions=True)
			logs = frappe.get_all(
				"Rule Execution Log", filters={"rule": ["like", f"{self._test_prefix}%"]}, pluck="name"
			)
			for l in logs:
				frappe.delete_doc("Rule Execution Log", l, force=True, ignore_permissions=True)
		setattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, None)
		setattr(frappe.local, RuleCoordinator.LOCAL_ASYNC_DISPATCH_SCOPES_KEY, None)
		setattr(frappe.local, RuleCoordinator.LOCAL_SUPPRESS_ASYNC_DISPATCH_DEPTH_KEY, 0)
		RuleCoordinator.clear_cache()
		super().tearDown()

	def create_test_rule(
		self,
		name,
		doctype="ToDo",
		event="Validate",
		is_active=1,
		trigger_condition=None,
		actions=None,
	):
		if not name.startswith(self._test_prefix):
			name = f"{self._test_prefix}_{name}"
		"""Helper to create test rules"""
		meta = frappe.get_meta(doctype)
		target_field = "description"
		for candidate in ("description", "subject", "title", "method", "error"):
			if meta.get_field(candidate):
				target_field = candidate
				break

		rule_doc = frappe.get_doc(
			{
				"doctype": "Rule",
				"rule_name": name,
				"document_type": doctype,
				"trigger_type": "DocType Event",
				"trigger_event": event,
				"is_active": is_active,
				"priority": 10,
				"trigger_condition": (json.dumps(trigger_condition) if trigger_condition else None),
				"actions": actions
				or [
					{
						"action_id": "ACT-TEST",
						"action_type": "Assignment",
						"action_label": "Set Description",
						"is_enabled": 1,
						"config": json.dumps(
							[
								{
									"target": f"doc.{target_field}",
									"operator": "set",
									"value": "Set by Coordinator",
								}
							]
						),
						"next_step_if_true": "ACT-STOP",
					},
					{
						"action_id": "ACT-STOP",
						"action_type": "Stop",
						"action_label": "Stop",
						"is_enabled": 1,
						"operation": "Success",
					},
				],
			}
		)
		rule_doc.insert(ignore_permissions=True)

		if trigger_condition:
			rule_doc.compile_conditions()
			frappe.db.set_value("Rule", rule_doc.name, "compiled_expression", rule_doc.compiled_expression)

		return rule_doc

	def test_has_active_rules_positive(self):
		"""Test that has_active_rules returns True for active rules"""
		self.create_test_rule("Test Active Rule", event="Validate")

		has_rules = RuleCoordinator.has_active_rules("ToDo", "Validate")
		self.assertTrue(has_rules)

	def test_has_active_rules_negative(self):
		"""Test that has_active_rules returns False for inactive rules"""
		self.create_test_rule("Test Inactive Rule", is_active=0)

		has_rules = RuleCoordinator.has_active_rules("ToDo", "Validate")
		self.assertFalse(has_rules)

	def test_has_active_rules_different_event(self):
		"""Test that has_active_rules returns False for different event"""
		self.create_test_rule("Test Different Event", event="Before Save")

		has_rules = RuleCoordinator.has_active_rules("ToDo", "Validate")
		self.assertFalse(has_rules)

	def test_doctype_runtime_cache_hydrates_all_events_on_first_lookup(self):
		"""Runtime memoization should cache all events per doctype in one load."""
		self.create_test_rule("Test Cache Validate", event="Validate")
		self.create_test_rule("Test Cache Before Save", event="Before Save")

		validate_rules = RuleCoordinator._get_event_runtime("ToDo", "Validate")
		self.assertTrue(validate_rules)

		local_cache = getattr(frappe.local, RuleCoordinator.LOCAL_RUNTIME_KEY, {})
		self.assertIn("ToDo", local_cache)
		self.assertIn("Validate", local_cache["ToDo"])
		self.assertIn("Before Save", local_cache["ToDo"])

	def test_get_applicable_rules(self):
		"""Test getting applicable rules"""
		rule = self.create_test_rule("Test Get Rules", event="Validate")

		rules = RuleCoordinator.get_applicable_rules("ToDo", "Validate")
		self.assertEqual(len(rules), 1)
		self.assertEqual(rules[0].name, rule.name)

	def test_get_applicable_rules_multiple(self):
		"""Test getting multiple applicable rules"""
		rule1 = self.create_test_rule("Test Get Rules 1", event="Validate")
		rule2 = self.create_test_rule("Test Get Rules 2", event="Validate")

		rules = RuleCoordinator.get_applicable_rules("ToDo", "Validate")
		self.assertEqual(len(rules), 2)
		rule_names = [r.name for r in rules]
		self.assertIn(rule1.name, rule_names)
		self.assertIn(rule2.name, rule_names)

	def test_get_applicable_rules_inactive(self):
		"""Test that inactive rules are not returned"""
		self.create_test_rule("Test Inactive Rules", event="Validate", is_active=0)

		rules = RuleCoordinator.get_applicable_rules("ToDo", "Validate")
		self.assertEqual(len(rules), 0)

	def test_check_eligibility_active_rule(self):
		"""Test eligibility check for active rule"""
		rule = self.create_test_rule("Test Eligibility Active")

		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})
		is_eligible, _reason = RuleCoordinator.check_eligibility(rule, doc, "Validate")
		self.assertTrue(is_eligible)

	def test_check_eligibility_inactive_rule(self):
		"""Test eligibility check for inactive rule"""
		rule = self.create_test_rule("Test Eligibility Inactive", is_active=0)

		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})
		is_eligible, reason = RuleCoordinator.check_eligibility(rule, doc, "Validate")
		self.assertFalse(is_eligible)
		self.assertIn("not active", reason.lower())

	def test_check_eligibility_wrong_event(self):
		"""Test eligibility check for wrong event"""
		rule = self.create_test_rule("Test Wrong Event", event="Before Save")

		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})
		is_eligible, reason = RuleCoordinator.check_eligibility(rule, doc, "Validate")
		self.assertFalse(is_eligible)
		self.assertIn("event mismatch", reason.lower())

	def test_check_eligibility_skip_event_check(self):
		"""Test eligibility check with skip_event_check"""
		rule = self.create_test_rule("Test Skip Event", event="Before Save")

		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})
		is_eligible, _reason = RuleCoordinator.check_eligibility(rule, doc, "Validate", skip_event_check=True)
		self.assertTrue(is_eligible)

	def test_check_eligibility_trigger_condition_true(self):
		"""Test eligibility check with trigger condition that evaluates to True"""
		trigger_condition = [{"left": {"ref": "doc.description"}, "op": "!=", "right": {"value": ""}}]
		rule = self.create_test_rule("Test Cond True", trigger_condition=trigger_condition)

		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})
		is_eligible, _reason = RuleCoordinator.check_eligibility(rule, doc, "Validate")
		self.assertTrue(is_eligible)

	def test_check_eligibility_trigger_condition_false(self):
		"""Test eligibility check with trigger condition that evaluates to False"""
		trigger_condition = [
			{
				"left": {"ref": "doc.description"},
				"op": "==",
				"right": {"value": "Wrong"},
			}
		]
		rule = self.create_test_rule("Test Cond False", trigger_condition=trigger_condition)

		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})
		is_eligible, _reason = RuleCoordinator.check_eligibility(rule, doc, "Validate")
		# The condition should fail, so it should be False
		self.assertFalse(is_eligible)
		# The reason might vary, so we'll just check that it's not eligible

	def test_check_eligibility_trigger_condition_context_helpers(self):
		"""Test eligibility check with context helper operators."""
		trigger_condition = [
			{"left": {"ref": "doctype"}, "op": "==", "right": {"value": "ToDo"}},
			{
				"left": {"ref": "rule.document_type"},
				"op": "has_field",
				"right": {"value": "description"},
			},
		]
		rule = self.create_test_rule("Test Cond Context Helpers", trigger_condition=trigger_condition)

		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})
		is_eligible, _reason = RuleCoordinator.check_eligibility(rule, doc, "Validate")
		self.assertTrue(is_eligible)

	def test_execute_rules_no_applicable(self):
		"""Test execute_rules when no rules are applicable"""
		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})
		RuleCoordinator.execute_rules(doc, "Validate")  # Should not raise an exception

	def test_execute_rules_with_eligible_rule(self):
		"""Test execute_rules with eligible rule"""
		self.create_test_rule("Test Execute Eligible")

		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})
		RuleCoordinator.execute_rules(doc, "Validate")  # Should execute without error

	def test_execute_rules_failure_logs_once(self):
		"""A failed rule execution should create only one execution log row."""
		rule = self.create_test_rule(
			"Test Execute Fail Once",
			actions=[
				{
					"action_id": "ACT-ERROR",
					"action_type": "Stop",
					"operation": "Error",
					"action_label": "Fail Explicitly",
					"is_enabled": 1,
					"value_template": "Coordinator failure for {{ doc.doctype }}",
				}
			],
		)

		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})
		with self.assertRaises(frappe.ValidationError):
			RuleCoordinator.execute_rules(doc, "Validate")

		logs = frappe.get_all(
			"Rule Execution Log",
			filters={"rule": rule.name},
			fields=["name", "status"],
		)
		self.assertEqual(len(logs), 1)
		self.assertEqual(logs[0].status, "Failed")

	def test_execute_rules_re_raises_non_validation_errors_for_blocking_events(self):
		rule = self.create_test_rule("Test Blocking Event Error")
		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})

		with mock.patch.object(
			RuleCoordinator,
			"execute_single_rule",
			side_effect=RuntimeError("boom"),
		):
			with self.assertRaises(RuntimeError):
				RuleCoordinator.execute_rules_from_event(doc, rule.trigger_event)

	def test_execute_rules_with_ineligible_rule(self):
		"""Test execute_rules with ineligible rule"""
		trigger_condition = [
			{
				"left": {"ref": "doc.description"},
				"op": "==",
				"right": {"value": "Wrong"},
			}
		]
		self.create_test_rule("Test Execute Ineligible", trigger_condition=trigger_condition)

		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})
		RuleCoordinator.execute_rules(doc, "Validate")  # Should not execute the rule

	def test_execute_single_rule_sync(self):
		"""Test execute_single_rule in synchronous mode"""
		rule = self.create_test_rule("Test Execute Sync")
		rule.execution_mode = "Synchronous"
		rule.flags.ignore_validate = True
		rule.save(ignore_permissions=True)

		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})
		RuleCoordinator.execute_single_rule(doc, rule)  # Should execute without error

	def test_execute_single_rule_async(self):
		"""Test execute_single_rule in asynchronous mode"""
		rule = self.create_test_rule("Test Execute Async")
		rule.execution_mode = "Asynchronous"
		rule.flags.ignore_validate = True
		rule.save(ignore_permissions=True)

		# Create a saved document for async execution
		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})
		doc.insert(ignore_permissions=True)

		# This should enqueue the rule for background execution
		RuleCoordinator.execute_single_rule(doc, rule)

	def test_clear_cache(self):
		"""Test clearing rule cache"""
		# Create a rule to test cache clearing
		self.create_test_rule("Test Clear Cache")

		# Access the cache to populate it
		RuleCoordinator.has_active_rules("ToDo", "Validate")

		# Clear cache for specific doctype
		RuleCoordinator.clear_cache("ToDo")

		# The function should not raise an exception
		has_rules = RuleCoordinator.has_active_rules("ToDo", "Validate")
		self.assertTrue(has_rules)

	def test_clear_cache_all(self):
		"""Test clearing all rule cache"""
		# Create a rule to test cache clearing
		self.create_test_rule("Test Clear Cache All")

		# Access the cache to populate it
		RuleCoordinator.has_active_rules("ToDo", "Validate")

		# Clear all cache
		RuleCoordinator.clear_cache()

		# The function should not raise an exception
		has_rules = RuleCoordinator.has_active_rules("ToDo", "Validate")
		self.assertTrue(has_rules)

	def test_execute_rules_import_flag(self):
		"""Test execute_rules respects import flag"""
		self.create_test_rule("Test Import Flag")

		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})

		# Set import flag
		frappe.flags.in_import = True
		try:
			# This should not execute rules
			RuleCoordinator.execute_rules(doc, "Validate")
		finally:
			frappe.flags.in_import = False

	def test_execute_rules_migrate_flag(self):
		"""Test execute_rules respects migrate flag"""
		self.create_test_rule("Test Migrate Flag")

		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})

		# Set migrate flag
		frappe.flags.in_migrate = True
		try:
			# This should not execute rules
			RuleCoordinator.execute_rules(doc, "Validate")
		finally:
			frappe.flags.in_migrate = False

	def test_execute_rules_excluded_doctype(self):
		"""Test execute_rules skips excluded doctypes"""
		self.create_test_rule("Test Excluded", doctype="Error Log")

		doc = frappe.get_doc({"doctype": "Error Log", "message": "Test"})
		# This should not execute rules as Error Log is in excluded list
		RuleCoordinator.execute_rules(doc, "Validate")

	def test_execute_rules_debug_mode(self):
		"""Test execute_rules with debug mode"""
		rule = self.create_test_rule("Test Debug Mode")
		rule.debug_mode = 1
		rule.flags.ignore_validate = True
		rule.save(ignore_permissions=True)

		doc = frappe.get_doc({"doctype": "ToDo", "description": "Test"})
		# This should execute rules in debug mode
		RuleCoordinator.execute_rules(doc, "Validate")

	def create_async_test_rule(self, name, event):
		"""Create an async-test rule without actions that mutate a saved document."""
		return self.create_test_rule(
			name,
			event=event,
			actions=[
				{
					"action_id": "ACT-STOP",
					"action_type": "Stop",
					"action_label": "Stop",
					"is_enabled": 1,
					"operation": "Success",
				}
			],
		)

	def test_async_event_dispatch_is_commit_aware_and_deduplicated_for_lifecycle_events(self):
		"""Before/after lifecycle jobs carry snapshots and are scheduled once after commit."""
		for event_name in ("Before Save", "After Save"):
			rule = self.create_async_test_rule(f"Async Event {event_name}", event_name)
			rule.execution_mode = "Asynchronous"
			rule.flags.ignore_validate = True
			rule.save(ignore_permissions=True)

			doc = frappe._dict(
				{
					"doctype": "ToDo",
					"name": f"{self._test_prefix}-{event_name.replace(' ', '-')}",
					"description": "Current event state",
					"__islocal": 0,
				}
			)
			old_doc = frappe._dict(
				{
					"doctype": "ToDo",
					"name": doc.name,
					"description": "Previous event state",
				}
			)

			with mock.patch("flexirule.ruleflow.core.coordinator.frappe.enqueue") as enqueue:
				RuleCoordinator.execute_single_rule(doc, rule, old_doc=old_doc, event_name=event_name)
				RuleCoordinator.execute_single_rule(doc, rule, old_doc=old_doc, event_name=event_name)

			self.assertEqual(enqueue.call_count, 1)
			kwargs = enqueue.call_args.kwargs
			self.assertTrue(kwargs["enqueue_after_commit"])
			self.assertTrue(kwargs["deduplicate"])
			self.assertEqual(kwargs["job_id"], RuleCoordinator._async_event_job_id(kwargs["event_payload"]))
			self.assertEqual(kwargs["event_payload"]["event_name"], event_name)
			self.assertEqual(
				kwargs["event_payload"]["document"]["current"]["description"],
				"Current event state",
			)
			self.assertEqual(
				kwargs["event_payload"]["document"]["previous"]["description"],
				"Previous event state",
			)

	def test_async_worker_uses_captured_snapshot_after_a_later_document_update(self):
		"""The worker must not reload a newer DB state or lose the original old_doc."""
		rule = self.create_async_test_rule("Async Snapshot Race", "On Change")
		rule.execution_mode = "Asynchronous"
		rule.flags.ignore_validate = True
		rule.save(ignore_permissions=True)

		doc = frappe.get_doc({"doctype": "ToDo", "description": "Captured event state"})
		doc.insert(ignore_permissions=True)
		old_doc = frappe._dict(
			{
				"doctype": doc.doctype,
				"name": doc.name,
				"description": "Previous event state",
			}
		)
		event_payload = RuleCoordinator._build_async_event_payload(doc, rule, old_doc, "On Change")

		# Simulate a subsequent transaction updating the record before RQ starts this job.
		frappe.db.set_value("ToDo", doc.name, "description", "Later database state")
		self.assertEqual(
			frappe.db.get_value("ToDo", doc.name, "description"),
			"Later database state",
		)

		with mock.patch("flexirule.ruleflow.core.engine.RuleEngine") as engine_class:
			engine = engine_class.return_value
			RuleCoordinator.run_rule_background(
				rule_name=rule.name,
				doc_doctype=doc.doctype,
				doc_name=doc.name,
				event_payload=event_payload,
			)

		engine_class.assert_called_once()
		execution_context = engine_class.call_args.kwargs["execution_context"]
		self.assertEqual(execution_context["event_name"], "On Change")
		self.assertEqual(execution_context["old_doc"].description, "Previous event state")
		self.assertEqual(engine.execute.call_args.args[0].description, "Captured event state")
		self.assertEqual(engine.execute.call_args.kwargs["event_name"], "On Change")

	def test_async_pending_job_guard_is_reset_on_rollback(self):
		"""A rolled-back transaction must release its local dedupe key for a later retry."""
		job_id = f"flexirule_test_{self._test_prefix}"
		after_commit = mock.Mock()
		after_rollback = mock.Mock()

		with (
			mock.patch.object(frappe.db, "after_commit", after_commit),
			mock.patch.object(frappe.db, "after_rollback", after_rollback),
			mock.patch("flexirule.ruleflow.core.coordinator.frappe.enqueue") as enqueue,
		):
			self.assertTrue(
				RuleCoordinator._enqueue_after_commit_once(
					job_id, "flexirule.test.async_job", queue="default"
				)
			)
			self.assertFalse(
				RuleCoordinator._enqueue_after_commit_once(
					job_id, "flexirule.test.async_job", queue="default"
				)
			)
			after_rollback.add.assert_called_once()
			after_commit.add.assert_called_once()

			# Frappe invokes this registered cleanup when the database transaction rolls back.
			after_rollback.add.call_args.args[0]()
			self.assertTrue(
				RuleCoordinator._enqueue_after_commit_once(
					job_id, "flexirule.test.async_job", queue="default"
				)
			)
			self.assertEqual(after_rollback.add.call_count, 2)

		self.assertEqual(enqueue.call_count, 2)
		self.assertTrue(enqueue.call_args.kwargs["enqueue_after_commit"])
		self.assertTrue(enqueue.call_args.kwargs["deduplicate"])
		after_rollback.add.call_args.args[0]()

	def test_native_after_commit_enqueue_is_cancelled_on_full_rollback(self):
		"""Frappe's real CallbackManager does not execute deferred enqueue callbacks on rollback."""

		class FakeQueue:
			count = 0

			def __init__(self):
				self.enqueued = []

			def enqueue_call(self, *args, **kwargs):
				self.enqueued.append((args, kwargs))

		queue = FakeQueue()
		commit_callbacks = CallbackManager()
		rollback_callbacks = CallbackManager()
		job_id = f"flexirule_native_after_commit_{self._test_prefix}"

		with (
			mock.patch.object(frappe.db, "after_commit", commit_callbacks),
			mock.patch.object(frappe.db, "after_rollback", rollback_callbacks),
			mock.patch("frappe.utils.background_jobs.get_queue", return_value=queue),
			mock.patch("frappe.utils.background_jobs.get_job", return_value=None),
		):
			self.assertTrue(
				RuleCoordinator._enqueue_after_commit_once(
					job_id, "flexirule.test.async_job", queue="default"
				)
			)
			# frappe.enqueue has resolved the queue and registered the native callback,
			# but it has not submitted the job yet.
			self.assertEqual(queue.enqueued, [])
			self.assertGreater(len(commit_callbacks._functions), 0)

			# This is the callback-manager behavior used by Database.rollback():
			# it resets after_commit before invoking after_rollback callbacks.
			commit_callbacks.reset()
			rollback_callbacks.run()
			self.assertEqual(queue.enqueued, [])
			self.assertNotIn(
				job_id,
				getattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, set()) or set(),
			)

		# A committed transaction runs the same registered callback and submits once.
		queue = FakeQueue()
		commit_callbacks = CallbackManager()
		rollback_callbacks = CallbackManager()
		with (
			mock.patch.object(frappe.db, "after_commit", commit_callbacks),
			mock.patch.object(frappe.db, "after_rollback", rollback_callbacks),
			mock.patch("frappe.utils.background_jobs.get_queue", return_value=queue),
			mock.patch("frappe.utils.background_jobs.get_job", return_value=None),
		):
			RuleCoordinator._enqueue_after_commit_once(
				f"{job_id}_commit", "flexirule.test.async_job", queue="default"
			)
			commit_callbacks.run()

		self.assertEqual(len(queue.enqueued), 1)
		setattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, None)

	def test_identical_snapshots_have_distinct_event_occurrence_ids(self):
		"""Two legitimate identical lifecycle events must not collapse into one RQ job."""
		rule = frappe._dict(
			name="Rule-Occurrence",
			version=1,
			modified="2026-12-12 10:00:00",
		)
		doc = frappe._dict(
			doctype="ToDo",
			name=f"{self._test_prefix}-OCCURRENCE",
			description="unchanged",
		)
		first = RuleCoordinator._build_async_event_payload(doc, rule, None, "Before Print")
		second = RuleCoordinator._build_async_event_payload(doc, rule, None, "Before Print")

		self.assertEqual(first["event_fingerprint"], second["event_fingerprint"])
		self.assertNotEqual(first["occurrence_id"], second["occurrence_id"])
		self.assertNotEqual(first["event_id"], second["event_id"])
		self.assertNotEqual(
			RuleCoordinator._async_event_job_id(first),
			RuleCoordinator._async_event_job_id(second),
		)

	def test_identical_events_in_separate_transactions_are_queued_separately(self):
		"""The same snapshot in a later transaction is a new occurrence, not a duplicate."""
		rule = frappe._dict(
			name="Rule-Separate-Transactions",
			version=1,
			modified="2026-12-12 10:00:00",
		)
		doc = frappe._dict(
			doctype="ToDo",
			name=f"{self._test_prefix}-SEPARATE-TRANSACTIONS",
			description="unchanged",
		)
		first = RuleCoordinator._build_async_event_payload(doc, rule, None, "Before Print")
		second = RuleCoordinator._build_async_event_payload(doc, rule, None, "Before Print")

		with mock.patch("flexirule.ruleflow.core.coordinator.frappe.enqueue") as enqueue:
			self.assertTrue(
				RuleCoordinator._enqueue_after_commit_once(
					RuleCoordinator._async_event_job_id(first),
					"flexirule.test.async_job",
					dedupe_key=first["event_fingerprint"],
					event_payload=first,
				)
			)
			# Simulate after-commit cleanup and request-local state reset before dispatching
			# the same document/event again in a separate transaction.
			setattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, None)
			self.assertTrue(
				RuleCoordinator._enqueue_after_commit_once(
					RuleCoordinator._async_event_job_id(second),
					"flexirule.test.async_job",
					dedupe_key=second["event_fingerprint"],
					event_payload=second,
				)
			)

		self.assertEqual(enqueue.call_count, 2)
		self.assertNotEqual(
			enqueue.call_args_list[0].kwargs["job_id"],
			enqueue.call_args_list[1].kwargs["job_id"],
		)

	def test_same_event_fingerprint_is_deduplicated_within_one_request(self):
		"""The content fingerprint prevents duplicate scheduling within the current request."""
		rule = frappe._dict(
			name="Rule-Request-Dedupe",
			version=1,
			modified="2026-12-12 10:00:00",
		)
		doc = frappe._dict(
			doctype="ToDo",
			name=f"{self._test_prefix}-REQUEST-DEDUPE",
			description="unchanged",
		)
		first = RuleCoordinator._build_async_event_payload(doc, rule, None, "Before Print")
		second = RuleCoordinator._build_async_event_payload(doc, rule, None, "Before Print")
		with mock.patch("flexirule.ruleflow.core.coordinator.frappe.enqueue") as enqueue:
			self.assertTrue(
				RuleCoordinator._enqueue_after_commit_once(
					RuleCoordinator._async_event_job_id(first),
					"flexirule.test.async_job",
					dedupe_key=first["event_fingerprint"],
					event_payload=first,
				)
			)
			self.assertFalse(
				RuleCoordinator._enqueue_after_commit_once(
					RuleCoordinator._async_event_job_id(second),
					"flexirule.test.async_job",
					dedupe_key=second["event_fingerprint"],
					event_payload=second,
				)
			)
		enqueue.assert_called_once()
		setattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, None)

	def test_async_worker_rejects_rule_changed_after_event_dispatch(self):
		"""An event must not execute against a different rule definition."""
		rule = self.create_async_test_rule("Async Stale Rule", "On Change")
		rule.execution_mode = "Asynchronous"
		rule.flags.ignore_validate = True
		rule.save(ignore_permissions=True)

		doc = frappe._dict(
			{
				"doctype": "ToDo",
				"name": f"{self._test_prefix}-STALE",
				"description": "Captured event state",
			}
		)
		event_payload = RuleCoordinator._build_async_event_payload(doc, rule, None, "On Change")

		rule.description = "Updated after queueing"
		rule.save(ignore_permissions=True)

		with mock.patch("flexirule.ruleflow.core.engine.RuleEngine") as engine_class:
			with self.assertRaises(frappe.ValidationError):
				RuleCoordinator.run_rule_background(
					rule_name=rule.name,
					doc_doctype=doc.doctype,
					doc_name=doc.name,
					event_payload=event_payload,
				)

		engine_class.assert_not_called()

	def test_async_worker_preserves_pre_rename_document_identity(self):
		"""Rename events may legitimately carry different current and previous names."""
		rule = self.create_async_test_rule("Async Rename Snapshot", "After Rename")
		rule.execution_mode = "Asynchronous"
		rule.flags.ignore_validate = True
		rule.save(ignore_permissions=True)

		doc = frappe._dict(
			{
				"doctype": "ToDo",
				"name": f"{self._test_prefix}-RENAMED",
				"description": "Current name",
			}
		)
		old_doc = frappe._dict(
			{
				"doctype": "ToDo",
				"name": f"{self._test_prefix}-ORIGINAL",
				"description": "Original name",
			}
		)
		event_payload = RuleCoordinator._build_async_event_payload(doc, rule, old_doc, "After Rename")

		with mock.patch("flexirule.ruleflow.core.engine.RuleEngine") as engine_class:
			engine = engine_class.return_value
			RuleCoordinator.run_rule_background(
				rule_name=rule.name,
				doc_doctype=doc.doctype,
				doc_name=doc.name,
				event_payload=event_payload,
			)

		execution_context = engine_class.call_args.kwargs["execution_context"]
		self.assertEqual(execution_context["old_doc"].name, old_doc.name)
		self.assertEqual(engine.execute.call_args.args[0].name, doc.name)

	def test_async_dispatch_scope_discards_jobs_after_transactional_process_rollback(self):
		"""A failed transactional Process must not enqueue jobs from its rolled-back savepoint."""
		rule = self.create_async_test_rule("Async Process Savepoint", "On Change")
		engine = RuleEngine(rule)
		doc = frappe.get_doc({"doctype": "ToDo", "description": "Before Process"})
		doc.insert(ignore_permissions=True)
		job_id = f"flexirule_process_rollback_{self._test_prefix}"

		process_doc = frappe._dict(name="Test Process")

		def get_operation(_operation):
			return frappe._dict(
				requires_doc=0,
				writes_to="None",
				has_side_effect=0,
				transactional=1,
				output_schema=None,
			)

		def fail_after_scheduling(_context, func=None, config=None):
			frappe.db.set_value("ToDo", doc.name, "description", "Must be rolled back")
			RuleCoordinator._enqueue_after_commit_once(job_id, "flexirule.test.async_job", queue="default")
			raise RuntimeError("intentional Process failure")

		process_doc.get_operation = get_operation
		process_doc.execute = fail_after_scheduling

		with mock.patch("flexirule.ruleflow.core.coordinator.frappe.enqueue") as enqueue:
			with self.assertRaises(Exception):
				engine._call_process_with_retry(
					process_doc, "Test Operation", {}, {"doc": doc}, retry_count=0, timeout=30
				)

			enqueue.assert_not_called()

		self.assertEqual(frappe.db.get_value("ToDo", doc.name, "description"), "Before Process")
		self.assertNotIn(
			job_id,
			getattr(frappe.local, RuleCoordinator.LOCAL_PENDING_ASYNC_JOBS_KEY, set()) or set(),
		)

	def test_async_dispatch_scope_flushes_jobs_only_after_process_success(self):
		"""A successful transactional Process releases its buffered events to Frappe's queue."""
		rule = self.create_async_test_rule("Async Process Success", "On Change")
		engine = RuleEngine(rule)
		job_id = f"flexirule_process_success_{self._test_prefix}"

		process_doc = frappe._dict(name="Test Process")

		def get_operation(_operation):
			return frappe._dict(
				requires_doc=0,
				writes_to="None",
				has_side_effect=0,
				transactional=1,
				output_schema=None,
			)

		def succeed_after_scheduling(_context, func=None, config=None):
			RuleCoordinator._enqueue_after_commit_once(job_id, "flexirule.test.async_job", queue="default")
			return {"success": True}

		process_doc.get_operation = get_operation
		process_doc.execute = succeed_after_scheduling

		with (
			mock.patch("flexirule.ruleflow.core.coordinator.frappe.enqueue") as enqueue,
			mock.patch.object(frappe.db, "savepoint", wraps=frappe.db.savepoint) as savepoint,
		):
			result = engine._call_process_with_retry(
				process_doc, "Test Operation", {}, {"doc": None}, retry_count=0, timeout=30
			)

		self.assertEqual(result, {"success": True})
		enqueue.assert_called_once()
		self.assertTrue(enqueue.call_args.kwargs["enqueue_after_commit"])
		savepoint.assert_called_once()
		self.assertRegex(savepoint.call_args.args[0], r"^fr_process_[0-9a-f]{32}$")

	def test_dry_run_suppresses_async_dispatch(self):
		"""Async jobs raised by document hooks during a dry-run must be suppressed."""
		job_id = f"flexirule_dry_run_{self._test_prefix}"
		with mock.patch("flexirule.ruleflow.core.coordinator.frappe.enqueue") as enqueue:
			with RuleCoordinator._suppress_async_dispatch():
				self.assertFalse(
					RuleCoordinator._enqueue_after_commit_once(
						job_id, "flexirule.test.async_job", queue="default"
					)
				)
			enqueue.assert_not_called()

	def test_async_snapshot_restores_frappe_field_types_recursively(self):
		"""Date/time/numeric fields retain their DocField types, including child rows."""

		def field(fieldname, fieldtype, options=None):
			return frappe._dict(fieldname=fieldname, fieldtype=fieldtype, options=options)

		metadata = {
			"Parent": frappe._dict(
				fields=[
					field("planned_date", "Date"),
					field("starts_at", "Datetime"),
					field("reminder_time", "Time"),
					field("duration_seconds", "Duration"),
					field("amount", "Currency"),
					field("items", "Table", "Child Row"),
				]
			),
			"Child Row": frappe._dict(
				fields=[
					field("service_date", "Date"),
					field("elapsed_seconds", "Duration"),
				]
			),
		}

		snapshot = {
			"doctype": "Parent",
			"name": "PARENT-1",
			"planned_date": "2026-12-11",
			"starts_at": "2026-12-11 10:30:00",
			"reminder_time": "01:15:00",
			"duration_seconds": "1.75",
			"amount": "12.50",
			"items": [
				{
					"doctype": "Child Row",
					"name": "CHILD-1",
					"service_date": "2026-12-10",
					"elapsed_seconds": "75.125",
				}
			],
		}

		with mock.patch(
			"flexirule.ruleflow.core.coordinator.frappe.get_meta",
			side_effect=lambda doctype: metadata[doctype],
		):
			restored = RuleCoordinator._restore_snapshot_field_types(snapshot)

		self.assertIsInstance(restored["planned_date"], datetime.date)
		self.assertIsInstance(restored["starts_at"], datetime.datetime)
		self.assertIsInstance(restored["reminder_time"], datetime.timedelta)
		self.assertAlmostEqual(restored["duration_seconds"], 1.75)
		self.assertIsInstance(restored["amount"], float)
		self.assertIsInstance(restored["items"][0]["service_date"], datetime.date)
		self.assertAlmostEqual(restored["items"][0]["elapsed_seconds"], 75.125)

	def test_snapshot_rehydration_uses_supported_frappe_cast(self):
		"""Snapshot restoration uses frappe.utils.data.cast rather than deprecated cast_fieldtype."""
		from frappe.utils.data import cast as native_cast

		metadata = {
			"Parent": frappe._dict(
				fields=[
					frappe._dict(fieldname="enabled", fieldtype="Check"),
					frappe._dict(fieldname="quantity", fieldtype="Int"),
				]
			)
		}
		snapshot = {"doctype": "Parent", "enabled": "1", "quantity": "7"}

		with (
			mock.patch(
				"flexirule.ruleflow.core.coordinator.frappe.get_meta",
				side_effect=lambda doctype: metadata[doctype],
			),
			mock.patch(
				"flexirule.ruleflow.core.coordinator.frappe_cast",
				wraps=native_cast,
			) as cast_value,
		):
			restored = RuleCoordinator._restore_snapshot_field_types(snapshot)

		self.assertEqual(restored["enabled"], 1)
		self.assertEqual(restored["quantity"], 7)
		cast_value.assert_any_call("Check", "1")
		cast_value.assert_any_call("Int", "7")
