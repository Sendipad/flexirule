# Copyright (c) 2026, FlexiRule and contributors
# For license information, please see license.txt

from types import SimpleNamespace
from unittest.mock import Mock, patch

from frappe.tests.utils import FrappeTestCase

from flexirule.ruleflow.core.action_handlers import ActionHandler
from flexirule.ruleflow.core.action_handlers.document_action import DocumentActionHandler
from flexirule.ruleflow.core.action_handlers.simple_actions import NotifyHandler


class _UntrustedPlugInHandler(ActionHandler):
	action_type = "External Provider"

	def execute(self, action, context, engine):
		return {"sent": True}, getattr(action, "next_step_if_true", None)


class _ReviewedPureHandler(ActionHandler):
	action_type = "Pure Transform"
	dry_run_behavior = "execute"

	def execute(self, action, context, engine):
		return {"evaluated": True}, getattr(action, "next_step_if_true", None)


class _InheritedOptInHandler(_ReviewedPureHandler):
	def execute(self, action, context, engine):
		return {"unexpected": True}, getattr(action, "next_step_if_true", None)


class TestDryRunActionHandler(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self.action = SimpleNamespace(
			action_type="Notify",
			operation="Email",
			next_step_if_true="next",
			reference_doctype="User",
			reference_docname=None,
			is_async=1,
		)

	def test_new_plugin_handlers_are_simulated_by_default(self):
		handler = _UntrustedPlugInHandler()
		with patch.object(
			handler, "execute", side_effect=AssertionError("unsafe handler must not execute")
		) as execute:
			result, next_id = handler.execute_dry_run(self.action, {}, Mock())

		execute.assert_not_called()
		self.assertEqual(next_id, "next")
		self.assertTrue(result["dry_run"])
		self.assertTrue(result["simulated"])
		self.assertTrue(result["side_effects_suppressed"])

	def test_notification_and_document_actions_are_simulated(self):
		for handler in (NotifyHandler(), DocumentActionHandler()):
			with patch.object(
				handler, "execute", side_effect=AssertionError("side-effect handler must not execute")
			) as execute:
				result, next_id = handler.execute_dry_run(self.action, {}, Mock())

			execute.assert_not_called()
			self.assertEqual(next_id, "next")
			self.assertTrue(result["simulated"])
			self.assertTrue(result["side_effects_suppressed"])

	def test_plugin_subclass_must_redeclare_dry_run_opt_in(self):
		handler = _InheritedOptInHandler()
		with patch.object(
			handler, "execute", side_effect=AssertionError("inherited opt-in must not bypass policy")
		) as execute:
			result, next_id = handler.execute_dry_run(self.action, {}, Mock())

		execute.assert_not_called()
		self.assertEqual(next_id, "next")
		self.assertTrue(result["simulated"])
		self.assertTrue(result["side_effects_suppressed"])

	def test_reviewed_pure_handler_can_execute_in_dry_run(self):
		handler = _ReviewedPureHandler()

		result, next_id = handler.execute_dry_run(self.action, {}, Mock())

		self.assertEqual(next_id, "next")
		self.assertEqual(result, {"evaluated": True})
