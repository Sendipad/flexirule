# Copyright (c) 2025, FlexiRule and contributors
# For license information, please see license.txt

"""
Process Action Handler.

Executes a Process operation with configuration, input/output mapping,
and retry logic.
"""

import frappe
from frappe import _

from flexirule.ruleflow.core.action_handlers import ActionHandler, HandlerRegistry
from flexirule.ruleflow.core.action_handlers.base_contract import ActionContract
from flexirule.ruleflow.core.exceptions import MethodExecutionError
from flexirule.ruleflow.core.process_runtime_v2 import ProcessOperationExecutor
from flexirule.ruleflow.utils.mapping import apply_input_mapping


class ProcessHandler(ActionHandler):
	"""Handler for Process action type."""

	action_type = "Process"
	dry_run_behavior = "execute"
	executor = ProcessOperationExecutor()

	@classmethod
	def get_action_contract(cls):
		return ActionContract(
			action_type="Process",
			display_label="Process",
			required_fields=["process_name", "operation"],
			has_next_true=True,
			has_next_false=False,
			terminal=False,
			css={"icon": "fa fa-cog", "color": "#8b5cf6"},
			dynamic_fields=True,
			field_labels={
				"operation": "Process Operation",
				"mutation_mode": "Result Handling",
				"return_type": "Result Type",
			},
			allowed_mutations=[
				"Set Context Variable",
				"Update Context Variable",
				"Append to Context Variable",
				"Set Doc Field",
				"Update Doc Field",
				"Batch Database Set",
			],
			allowed_return_types=[
				"Yes / No",
				"Single Record",
				"List of Values",
				"List of Records",
				"Full Document",
			],
			show_return_type=True,
			supports_return_schema=True,
			require_return_type=False,
			node_type="process",
			category="Processes",
			configurable=True,
			config_component="ProcessConfig",
		)

	def execute(self, action, context, engine):
		"""
		Execute a Process operation.

		Process actions are the primary way to execute business logic.
		They support:
		- Input mapping (context vars -> config)
		- Output mapping (result -> context vars)
		- Retry logic with exponential backoff
		- Timeout protection
		- Savepoint transactions

		Returns:
		    Tuple of (operation_result, next_action_id)
		"""
		process_name = getattr(action, "process_name", None)

		if not process_name:
			engine._log(
				"WARNING",
				_("Process action {0} has no process_name set").format(action.action_label),
			)
			return None, getattr(action, "next_step_if_true", None)

		# Parse configuration
		config = engine._get_action_config(action)

		# Apply Input Mapping (Context -> Config)
		action_config = frappe.parse_json(getattr(action, "config", "{}") or "{}")
		if action_config.get("input_mapping"):
			config = apply_input_mapping(context, action_config.get("input_mapping"), config)

		# Include RuleEngine's shared result mapping and mutation handling inside the
		# v2 executor's savepoint. The engine action loop skips the second invocation.
		action_key = getattr(action, "action_id", None) or getattr(action, "name", None) or id(action)

		def post_process(result):
			# Dry-run handlers execute against a copied context. Let RuleEngine apply
			# the simulated result to its original context after the handler returns.
			if context.get("dry_run") or context.get("_dry_run"):
				return
			engine._post_process_action_result(action, result, context)
			context.setdefault("_process_post_processed_action_ids", set()).add(action_key)

		try:
			result = self.executor.execute(action, context, config, after_execute=post_process)
		except BaseException:
			processed = context.get("_process_post_processed_action_ids")
			if isinstance(processed, set):
				processed.discard(action_key)
				if not processed:
					context.pop("_process_post_processed_action_ids", None)
			raise

		return result, getattr(action, "next_step_if_true", None)

	def validate(self, action, context):
		"""Validate process action configuration."""
		errors = []
		if not getattr(action, "process_name", None):
			errors.append(_("Process action '{0}' requires a process_name").format(action.action_label))
		return errors


# Register the handler
HandlerRegistry.register(ProcessHandler())
