# Copyright (c) 2026, FlexiRule and contributors
# For license information, please see license.txt

from types import SimpleNamespace
from unittest.mock import Mock, patch

from frappe.tests.utils import FrappeTestCase

from flexirule.ruleflow.core.action_handlers import ActionHandler
from flexirule.ruleflow.core.action_handlers.assignment import AssignmentHandler
from flexirule.ruleflow.core.condition_errors import ConditionEvaluationError
from flexirule.ruleflow.core.flexvalue_contract import invalidate_resolver_registry_fingerprint
from flexirule.ruleflow.core.value_resolver import CompiledResolver, ValueResolver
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

	def test_legacy_jinja_custom_method_is_blocked_during_dry_run(self):
		handler = AssignmentHandler()
		template_context = handler._build_template_context({"_dry_run": True})

		with (
			patch("frappe.get_attr") as get_attr,
			self.assertRaisesRegex(ConditionEvaluationError, "not approved for dry-run"),
		):
			template_context["resolve"]("custom", method="my_app.api.send_external")

		get_attr.assert_not_called()

	def test_third_party_registered_resolver_is_blocked_during_dry_run(self):
		resolver_key = ("test_extension", "external_call")
		resolve_call = Mock(return_value="external result")

		class _ExternalResolver(CompiledResolver):
			def resolve(self, context):
				return resolve_call()

		def _validate_config(*args):
			return None

		ValueResolver.register_resolver(
			"test_extension",
			"external_call",
			label="External Call",
			output_type="Data",
			config_schema={"type": "object"},
			permission_policy="no_data_access",
			validate_config=_validate_config,
			factory=lambda config, metadata: _ExternalResolver(),
			supported_consumers={"assignment"},
		)
		try:
			compiled = ValueResolver.compile_flex_value(
				{
					"mode": "resolver",
					"family": resolver_key[0],
					"operation": resolver_key[1],
					"config": {},
				},
				consumer="assignment",
			)
			with self.assertRaisesRegex(ConditionEvaluationError, "not approved for dry-run"):
				compiled.resolve({"_dry_run": True})
		finally:
			ValueResolver.REGISTRY.pop(resolver_key, None)
			invalidate_resolver_registry_fingerprint()

		resolve_call.assert_not_called()
