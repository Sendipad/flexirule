# Copyright (c) 2026, FlexiRule and contributors
# For license information, please see license.txt

import copy
import json
from functools import lru_cache
from typing import Any

import frappe
from frappe import _

from flexirule.ruleflow.core.action_handlers import ActionHandler, HandlerRegistry
from flexirule.ruleflow.core.action_handlers.base_contract import ActionContract, OperationContract
from flexirule.ruleflow.core.action_plan_cache import get_action_plan
from flexirule.ruleflow.core.context_manager import ContextManager
from flexirule.ruleflow.core.exceptions import MethodExecutionError
from flexirule.ruleflow.core.operators import AssignmentOperatorRegistry
from flexirule.ruleflow.core.process_runtime_v2 import AFTER_EVENT_MUTATION_BLOCKLIST


class AssignmentHandler(ActionHandler):
	"""Handler for Assignment action type - batch state mutation."""

	action_type = "Assignment"
	dry_run_behavior = "execute"

	@classmethod
	def get_action_contract(cls):
		return ActionContract(
			action_type="Assignment",
			display_label="Assignment",
			required_fields=["config"],
			has_next_true=True,
			has_next_false=False,
			terminal=False,
			css={"icon": "fa fa-list-ol", "color": "#14b8a6"},
			field_labels={
				"config": "Assignments",
			},
			produces_result=False,
			node_type="assignment",
			category="Data Actions",
			configurable=True,
			config_component="AssignmentConfig",
		)

	@classmethod
	def get_operation_contracts(cls) -> dict:
		return {
			"Assignment": OperationContract(
				operation="Assignment",
				action_overrides=[
					{"fieldname": "action_type", "default": "Assignment"},
					{"fieldname": "config", "reqd": 1, "description": "Array of assignments (JSON)"},
					{
						"fieldname": "description",
						"description": "Updates document fields or context variables in batch",
					},
				],
				validation={"backend": "validate_assignment"},
			)
		}

	def execute(self, action, context, engine):
		"""
		Execute Assignment action - sequential batch mutations.

		Parses config JSON array of assignment objects:
		[
		    {
		        "target": "doc.status",
		        "operator": "set",
		        "value": "Closed"
		    }
		]
		"""
		doctype = getattr(getattr(engine, "rule", None), "document_type", None)
		if not doctype and isinstance(context, dict):
			doc_obj = context.get("doc")
			doctype = getattr(doc_obj, "doctype", None) or (
				doc_obj.get("doctype") if isinstance(doc_obj, dict) else None
			)

		plan = get_action_plan(engine.rule, action)
		assignments = plan.get("rows")
		if not isinstance(assignments, list):
			try:
				config_key = self._to_config_cache_key(getattr(action, "config", None))
				assignments = list(self._get_compiled_plan(config_key, doctype=doctype))
			except Exception as exc:
				from flexirule.ruleflow.core.condition_errors import ConditionError

				if isinstance(exc, ConditionError):
					engine._log(
						"ERROR",
						_("Assignment guard is invalid [{0} at {1}]").format(exc.code, exc.path),
					)
					raise
				engine._log("ERROR", _("Assignment action config is not valid JSON"))
				raise MethodExecutionError(_("Assignment action config is not valid JSON array"))

		event_name = context.get("event_name")

		# ==========================================
		# Phase A: Preflight Invariant Validation
		# ==========================================
		# Validate every row's canonical guard against authoritative DocType metadata,
		# system paths, event restrictions, and prepare guards before ANY row mutates document state.
		prepared_rows: list[dict[str, Any]] = []
		action_key = str(getattr(action, "name", None) or getattr(action, "action_id", None) or id(action))
		prepare_guard = getattr(engine, "_get_prepared_condition_for_payload", None)

		from flexirule.ruleflow.core.condition_evaluator import (
			compile_condition,
			evaluate_condition,
			evaluate_prepared_condition,
		)

		for idx, assignment in enumerate(assignments):
			target_path = assignment.get("target")
			operator_key = assignment.get("operator", "set")
			canonical_guard = assignment.get("when_condition_canonical")

			if not target_path:
				engine._log("WARNING", _("Assignment index {0} missing target path, skipping").format(idx))
				prepared_rows.append({"skip": True})
				continue

			# 1. System path protection
			self._validate_target_path(target_path)

			# 2. Event restriction check
			self._validate_event_restrictions(target_path, event_name)

			# 3. Validate guard against DocType metadata and prepare execution plan
			prepared_guard = None
			if canonical_guard is not None:
				if callable(prepare_guard):
					prepared_guard = prepare_guard(
						("assignment_guard", action_key, idx), canonical_guard, doctype
					)
				else:
					# Compile/validate against authoritative DocType metadata upfront
					compile_condition(canonical_guard, doctype=doctype)

			# 4. Validate operator exists
			op_instance = AssignmentOperatorRegistry.get(operator_key)

			prepared_rows.append(
				{
					"skip": False,
					"idx": idx,
					"assignment": assignment,
					"target_path": target_path,
					"operator": op_instance,
					"canonical_guard": canonical_guard,
					"prepared_guard": prepared_guard,
				}
			)

		# ==========================================
		# Phase B: Staged Working-Copy Execution
		# ==========================================
		# Simulate assignments sequentially against a working copy of doc/vars,
		# preserving inter-row dependencies while ensuring that any resolver or operator
		# failure in a later row discards all staged changes before the real doc is touched.
		real_doc = context.get("doc")
		staged_doc = copy.deepcopy(real_doc) if real_doc is not None else None
		staged_vars = copy.deepcopy(context.get("vars", {}))

		staged_context = dict(context)
		if staged_doc is not None:
			staged_context["doc"] = staged_doc
		staged_context["vars"] = staged_vars

		applied_mutations: list[tuple[str, Any]] = []

		for item in prepared_rows:
			if item.get("skip"):
				continue

			assignment = item["assignment"]
			target_path = item["target_path"]
			op = item["operator"]
			canonical_guard = item["canonical_guard"]
			prepared_guard = item["prepared_guard"]
			idx = item["idx"]

			# Check row guard against staged context
			if canonical_guard is not None:
				if prepared_guard is not None:
					matches = evaluate_prepared_condition(prepared_guard, staged_context, doctype=doctype)
				else:
					matches = evaluate_condition(canonical_guard, staged_context, doctype=doctype)
				if not matches:
					continue

			# Fetch current value from staged context
			current_value = self._get_current_value(target_path, staged_context)

			# Evaluate value against staged context if required
			operand_value = None
			if op.metadata.get("requires_value"):
				context_copy = dict(staged_context)
				context_copy["value"] = current_value
				cond_reg = (
					assignment.get("condition_registry")
					or (assignment.get("text_generator_ui") or {}).get("condition_registry")
					or getattr(action, "condition_registry", None)
				)
				if cond_reg:
					context_copy["_condition_registry"] = cond_reg

				compiled_val = assignment.get("_compiled_value")
				if compiled_val is not None:
					operand_value = compiled_val.resolve(context_copy)
				else:
					from flexirule.ruleflow.core.value_resolver import get_compiled_resolver

					resolver = get_compiled_resolver(
						action, f"assign_{idx}", assignment.get("value"), consumer="assignment"
					)
					operand_value = resolver.resolve(context_copy)

			# Apply operation to staged value
			new_value = op.apply(current_value, operand_value, staged_context)

			# Commit to staged context so subsequent rows see updated values
			self._set_value(target_path, new_value, staged_context, engine)
			applied_mutations.append((target_path, new_value))

		# ==========================================
		# Phase C: Atomic Commit to Real Document
		# ==========================================
		# Only reached when every row has evaluated and resolved without error.
		for target_path, new_value in applied_mutations:
			self._set_value(target_path, new_value, context, engine)

		return None, getattr(action, "next_step_if_true", None)

	def _to_config_cache_key(self, config) -> str:
		from flexirule.ruleflow.core.condition_errors import ConditionValidationError

		max_bytes = 2_000_000
		if isinstance(config, str):
			config_key = config
		else:
			try:
				config_key = json.dumps(
					config, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
				)
			except (TypeError, ValueError, RecursionError) as exc:
				raise ConditionValidationError(
					"invalid_assignment_config",
					"$",
					"Assignment config must be a finite JSON value",
				) from exc

		if len(config_key.encode("utf-8")) > max_bytes:
			raise ConditionValidationError(
				"assignment_config_too_large",
				"$",
				"Assignment config exceeds the configured byte limit",
			)
		return config_key

	@staticmethod
	def _get_compiled_plan(config_key: str, doctype: str | None = None) -> tuple[dict[str, Any], ...]:
		"""Compile assignment rows strictly; large configs bypass the process LRU."""
		from flexirule.ruleflow.core.condition_errors import ConditionValidationError

		if not isinstance(config_key, str):
			raise ConditionValidationError(
				"invalid_assignment_config", "$", "Assignment config must be a JSON string"
			)
		if len(config_key.encode("utf-8")) > 2_000_000:
			raise ConditionValidationError(
				"assignment_config_too_large", "$", "Assignment config exceeds the configured byte limit"
			)
		if len(config_key.encode("utf-8")) <= 65_536:
			cached_plan = AssignmentHandler._get_compiled_plan_cached(config_key, doctype=doctype)
			# The cache owns its immutable-by-convention plan; callers receive copies.
			return tuple(copy.deepcopy(row) for row in cached_plan)
		return AssignmentHandler._compile_plan(config_key, doctype=doctype)

	@staticmethod
	@lru_cache(maxsize=256)
	def _get_compiled_plan_cached(config_key: str, doctype: str | None = None) -> tuple[dict[str, Any], ...]:
		return AssignmentHandler._compile_plan(config_key, doctype=doctype)

	@staticmethod
	def _compile_plan(config_key: str, doctype: str | None = None) -> tuple[dict[str, Any], ...]:
		from flexirule.ruleflow.core.condition_errors import ConditionValidationError

		try:
			rows = json.loads(config_key)
		except (TypeError, ValueError, json.JSONDecodeError, RecursionError) as exc:
			raise ConditionValidationError(
				"invalid_assignment_json", "$", "Assignment config contains malformed JSON"
			) from exc
		if not isinstance(rows, list):
			raise ConditionValidationError(
				"assignment_config_not_list", "$", "Assignment config must be a JSON array"
			)

		compiled_rows: list[dict[str, Any]] = []
		for index, row in enumerate(rows):
			if not isinstance(row, dict):
				raise ConditionValidationError(
					"invalid_assignment_row",
					f"assignments[{index}]",
					"Each assignment must be a JSON object",
				)
			compiled = dict(row)

			if "when_condition_canonical" in row:
				raise ConditionValidationError(
					"unsupported_assignment_guard",
					f"assignments[{index}]",
					"Internal field when_condition_canonical cannot be supplied in configuration",
				)

			legacy_guard_keys = ("pythonExpression", "when_expression", "when")
			if any(key in compiled for key in legacy_guard_keys):
				raise ConditionValidationError(
					"unsupported_assignment_guard",
					f"assignments[{index}]",
					"Legacy guard expression fields are not supported in Assignment actions",
				)

			if compiled.get("value") is None:
				if compiled.get("value_template_ui") is not None:
					compiled["value"] = compiled.get("value_template_ui")
				elif compiled.get("value_template_json") is not None:
					compiled["value"] = compiled.get("value_template_json")
				elif compiled.get("value_template") is not None:
					compiled["value"] = compiled.get("value_template")

			from flexirule.ruleflow.core.condition_contract import validate_condition_node
			from flexirule.ruleflow.core.condition_payload import detect_canonical_condition_payload

			raw_guard = compiled.get("when_condition")
			if raw_guard not in (None, ""):
				is_canonical, canonical_guard = detect_canonical_condition_payload(raw_guard)
				if not is_canonical or canonical_guard is None:
					raise ConditionValidationError(
						"unsupported_assignment_guard",
						f"assignments[{index}].when_condition",
						"Assignment action guards must be canonical direct nodes",
					)
				validate_condition_node(canonical_guard, doctype=doctype)
				compiled["when_condition_canonical"] = canonical_guard

			# Pre-compile FlexValue value operand only if operator requires a value
			operator_key = compiled.get("operator", "set")
			try:
				from flexirule.ruleflow.core.operators import AssignmentOperatorRegistry

				operator = AssignmentOperatorRegistry.get(operator_key)
				requires_val = operator.metadata.get("requires_value", True)
			except Exception:
				requires_val = True

			if requires_val:
				val_payload = compiled.get("value")
				if isinstance(val_payload, dict) and "mode" in val_payload:
					from flexirule.ruleflow.core.value_resolver import ValueResolver

					compiled["_compiled_value"] = ValueResolver.compile_flex_value(
						val_payload, consumer="assignment"
					)

			compiled_rows.append(compiled)

		return tuple(compiled_rows)

	@staticmethod
	def _compile_structured_value_to_jinja(val: dict) -> str:
		"""
		Backward-compatible helper for rule.py metadata compilation (save path).
		Converts a structured value object into an equivalent Jinja template string
		for legacy persistence in the AssignmentOperandSpec fields.
		"""
		if not val:
			return ""

		mode = val.get("mode")

		if mode in {"static", "link", "dynamic_link"}:
			return str(val.get("value") if val.get("value") is not None else "")

		if mode == "variable":
			path = val.get("path") or val.get("value")
			if path:
				if not (path.startswith("doc.") or path.startswith("vars.")):
					path = f"vars.{path}"
				return f"{{{{ {path} }}}}"
			return ""

		if mode == "formula":
			expr = val.get("expression") or ""
			return f"{{{{ {expr} }}}}"

		if mode == "formatter" or (mode == "resolver" and val.get("config", {}).get("kind") == "format"):
			config = val.get("config") or {}
			formatter = val.get("formatter") or config.get("fmt_op") or ""
			options = val.get("options") or config or {}
			return f'{{{{ format("{formatter}", {json.dumps(options)}) }}}}'

		if mode == "normalize" or (
			mode == "resolver" and val.get("config", {}).get("kind") == "normalization"
		):
			config = val.get("config") or {}
			steps = val.get("steps") or ([config.get("norm_op")] if config.get("norm_op") else [])
			return f"{{{{ normalize(value, {json.dumps(steps)}) }}}}"

		if mode == "resolver":
			config = val.get("config") or {}
			kind = config.get("kind")

			# Known built-in resolvers → direct Jinja helper call
			if kind:
				expr = val.get("expression") or val.get("value")
				if expr:
					if expr.startswith("{") and expr.endswith("}"):
						return f"{{{{ {expr[1:-1]} }}}}"
					return f"{{{{ {expr} }}}}"

				resolver = val.get("resolver") or val.get("value") or ""
				args = ", ".join(f"{k}={json.dumps(v)}" for k, v in config.items())
				return f'{{{{ resolve("{resolver}", {args}) }}}}'

		if mode == "condition":
			condition = val.get("condition") or {}
			return f"{{{{ condition({json.dumps(condition)}) }}}}"

		return ""

		return ""

	def _validate_target_path(self, target_path: str):
		"""Prevent mutation of system paths."""
		forbidden_prefixes = ("meta.", "frappe.", "rule.", "caller.")
		if target_path.startswith(forbidden_prefixes):
			raise MethodExecutionError(_("Cannot mutate protected system path '{0}'").format(target_path))
		if not (target_path.startswith("doc.") or target_path.startswith("vars.")):
			raise MethodExecutionError(
				_("Assignment target '{0}' must start with 'doc.' or 'vars.'").format(target_path)
			)

	def _validate_event_restrictions(self, target_path: str, event_name: str | None):
		"""Prevent doc.* mutations in after-save events."""
		if not event_name or not target_path.startswith("doc."):
			return

		if event_name in AFTER_EVENT_MUTATION_BLOCKLIST:
			raise MethodExecutionError(
				_("Cannot mutate document field '{0}' during event '{1}'").format(target_path, event_name)
			)

	def _get_current_value(self, target_path: str, context: dict):
		"""Retrieve the current value at the target path."""
		parts = target_path.split(".")
		base = parts[0]

		if base == "doc":
			current = context.get("doc")
		elif base == "vars":
			current = context.get("vars", {})
		else:
			return None

		if not current:
			return None

		for part in parts[1:]:
			if isinstance(current, dict):
				current = current.get(part)
			elif hasattr(current, "get"):
				current = current.get(part)
			else:
				return None

			if current is None:
				return None

		return current

	def _set_value(self, target_path: str, value, context: dict, engine):
		"""Set the new value at the target path."""
		parts = target_path.split(".")
		base = parts[0]

		if base == "doc":
			doc = context.get("doc")
			if doc:
				if hasattr(doc, "set") and callable(getattr(doc, "set", None)):
					# Support dot notation setting on doc if it's a child table?
					# For v1, limit to root doc fields.
					if len(parts) == 2:
						doc.set(parts[1], value)
						engine._log("INFO", _("Assignment: Set doc.{0} = {1}").format(parts[1], value))
					else:
						raise MethodExecutionError(
							_("Deep document path assignment is not yet supported in v1")
						)
				elif isinstance(doc, dict):
					if len(parts) == 2:
						doc[parts[1]] = value
						engine._log("INFO", _("Assignment: Set doc.{0} = {1}").format(parts[1], value))
					else:
						raise MethodExecutionError(
							_("Deep document path assignment is not yet supported in v1")
						)

		elif base == "vars":
			if "vars" not in context:
				context["vars"] = {}

			current = context["vars"]
			# Create intermediate dicts if they don't exist
			for part in parts[1:-1]:
				if part not in current or not isinstance(current[part], dict):
					current[part] = {}
				current = current[part]

			current[parts[-1]] = value
			engine._log("INFO", _("Assignment: Set {0} = {1}").format(target_path, value))


# Register the handler
HandlerRegistry.register(AssignmentHandler())
