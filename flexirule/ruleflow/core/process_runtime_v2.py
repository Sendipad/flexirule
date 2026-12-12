# Copyright (c) 2026, FlexiRule and contributors
# For license information, please see license.txt

from __future__ import annotations

import copy
import uuid
from contextlib import AbstractContextManager, nullcontext
from typing import Any, ClassVar, Literal, cast

import frappe
from frappe import _
from jsonschema import ValidationError as JsonSchemaValidationError
from jsonschema import validate as jsonschema_validate

from flexirule.ruleflow.core.exceptions import MethodExecutionError
from flexirule.ruleflow.core.process_contract_v2 import (
	SUPPORTED_PROCESS_ADAPTER_KEYS,
	ExecutionContext,
	MutationIntent,
	OperationInvocation,
	OperationResult,
	resolve_process_operation_contract_v2,
)

AFTER_EVENT_MUTATION_BLOCKLIST = {
	"After Insert",
	"After Save",
	"On Submit",
	"Before Cancel",
	"On Cancel",
	"On Trash",
	"On Update After Submit",
	"On Change",
}


class OperationAdapterRegistry:
	"""Built-in declarative adapter registry for Process operation execution."""

	_registry: ClassVar[dict[str, Any]] = {}
	_initialized: ClassVar[bool] = False

	@classmethod
	def register(cls, adapter_key: str, executor) -> None:
		cls._registry[adapter_key] = executor

	@classmethod
	def _ensure_initialized(cls) -> None:
		if cls._initialized:
			return
		for adapter_key in SUPPORTED_PROCESS_ADAPTER_KEYS:
			cls.register(adapter_key, _execute_python_process_operation)
		cls._initialized = True

	@classmethod
	def execute(cls, adapter_key: str, invocation: OperationInvocation, process_doc):
		cls._ensure_initialized()
		executor = cls._registry.get(adapter_key)
		if not executor:
			raise MethodExecutionError(_("Undefined Process adapter_key: {0}").format(adapter_key))
		return executor(invocation, process_doc)


def _execute_python_process_operation(invocation: OperationInvocation, process_doc):
	"""Execute one declarative operation via process module function lookup."""
	from flexirule.ruleflow.doctype.process.process import get_process_module_dotted_path

	module_path = get_process_module_dotted_path(process_doc.module, process_doc.name)
	method_path = f"{module_path}.{invocation.operation_name}"
	try:
		method = frappe.get_attr(method_path)
	except Exception as exc:
		raise MethodExecutionError(
			_(
				"Operation method '{0}' not found. Declarative runtime v2 requires a "
				"module function per operation."
			).format(method_path)
		) from exc
	return method(invocation.context.raw_context, invocation.config)


class ProcessOperationExecutor:
	"""Centralized executor for Process operations under declarative contract v2."""

	def build_invocation(
		self, action, context: dict[str, Any], config: dict[str, Any]
	) -> tuple[OperationInvocation, Any]:
		process_name = getattr(action, "process_name", None)
		operation_name = getattr(action, "operation", None)
		if not process_name or not operation_name:
			raise MethodExecutionError(_("Process action requires process_name and operation"))

		if not frappe.db.exists("Process", process_name):
			raise MethodExecutionError(_("Process {0} not found").format(process_name))

		process_doc = frappe.get_cached_doc("Process", process_name)
		process_operation = process_doc.get_operation(operation_name)
		process_operation_dict = (
			process_operation.as_dict() if hasattr(process_operation, "as_dict") else dict(process_operation)
		)
		contract_v2 = resolve_process_operation_contract_v2(
			process_name,
			operation_name,
			process_operation_dict,
			strict=True,
		)

		invocation = OperationInvocation(
			operation_key=contract_v2["operation_key"],
			adapter_key=contract_v2["adapter_key"],
			process_name=process_name,
			operation_name=operation_name,
			config=config or {},
			process_operation=process_operation_dict,
			config_schema=contract_v2["config_schema"],
			result_schema=contract_v2["result_schema"],
			capabilities=contract_v2["capabilities"],
			policy=contract_v2["policy"],
			return_type=getattr(action, "return_type", None),
			return_variable=getattr(action, "return_variable", None),
			action_id=getattr(action, "action_id", None) or getattr(action, "name", None),
			context=ExecutionContext.from_runtime_context(context),
		)
		return invocation, process_doc

	def validate_invocation(self, invocation: OperationInvocation, action) -> None:
		capabilities = invocation.capabilities or {}
		if capabilities.get("requires_doc") and not invocation.context.doc:
			raise MethodExecutionError(
				_("Process operation {0} requires context doc").format(invocation.operation_key)
			)

		action_is_async = bool(getattr(action, "is_async", 0))
		if action_is_async and not capabilities.get("allows_async"):
			raise MethodExecutionError(
				_("Operation {0} does not allow async execution").format(invocation.operation_key)
			)

		event_name = invocation.context.event_name
		writes_to = str(capabilities.get("writes_to") or "None")
		if (
			not action_is_async
			and event_name in AFTER_EVENT_MUTATION_BLOCKLIST
			and writes_to in {"Document", "Database"}
		):
			raise MethodExecutionError(
				_(
					"Operation {0} writes to {1} and cannot run in event '{2}' under declarative runtime v2"
				).format(invocation.operation_key, writes_to, event_name)
			)

		def _strip_frappe_metadata(payload):
			if isinstance(payload, dict):
				return {
					k: _strip_frappe_metadata(v)
					for k, v in payload.items()
					if k
					not in (
						"name",
						"parent",
						"parenttype",
						"parentfield",
						"idx",
						"__islocal",
						"__table_fieldname",
					)
				}
			if isinstance(payload, list):
				return [_strip_frappe_metadata(item) for item in payload]
			return payload

		cleaned_config = _strip_frappe_metadata(invocation.config or {})

		try:
			validator = self._get_frappe_validator()
			validator(invocation.config_schema or {}).validate(cleaned_config)
		except JsonSchemaValidationError as exc:
			raise MethodExecutionError(
				_("Config schema validation failed for {0}: {1}").format(
					invocation.operation_key, exc.message
				)
			) from exc

	def normalize_result(self, raw_result: Any) -> OperationResult:
		if isinstance(raw_result, OperationResult):
			return raw_result

		if isinstance(raw_result, dict) and {"status", "data", "mutations"} & set(raw_result.keys()):
			status_value = raw_result.get("status") or "success"
			status: Literal["success", "failed", "skipped"]
			if status_value in {"success", "failed", "skipped"}:
				status = cast(Literal["success", "failed", "skipped"], status_value)
			else:
				status = "success"
			mutations: list[MutationIntent] = []
			for row in raw_result.get("mutations") or []:
				if not isinstance(row, dict):
					continue
				mode = row.get("mutation_mode")
				target = row.get("target")
				if not mode or not target:
					continue
				mutations.append(
					MutationIntent(
						mutation_mode=mode,
						target=target,
						value=row.get("value"),
					)
				)
			return OperationResult(
				status=status,
				data=raw_result.get("data"),
				mutations=mutations,
				errors=list(raw_result.get("errors") or []),
				warnings=list(raw_result.get("warnings") or []),
				metrics=dict(raw_result.get("metrics") or {}),
			)

		return OperationResult(status="success", data=raw_result)

	def _get_frappe_validator(self):
		from jsonschema import Draft7Validator, validators

		def is_frappe_bool(checker, instance):
			return isinstance(instance, bool) or (
				isinstance(instance, int) and instance in (0, 1) and not isinstance(instance, bool)
			)

		type_checker = Draft7Validator.TYPE_CHECKER.redefine("boolean", is_frappe_bool)
		return validators.extend(Draft7Validator, type_checker=type_checker)

	def validate_result(self, invocation: OperationInvocation, result: OperationResult) -> None:
		try:
			validator = self._get_frappe_validator()
			validator(invocation.result_schema or {}).validate(result.data)
		except JsonSchemaValidationError as exc:
			raise MethodExecutionError(
				_("Result schema validation failed for {0}: {1}").format(
					invocation.operation_key, exc.message
				)
			) from exc

	@staticmethod
	def _snapshot_mutable_runtime_state(context: dict[str, Any]) -> dict[str, Any]:
		"""Capture mutable caller-owned state that SQL savepoint rollback cannot restore."""
		state: dict[str, Any] = {
			"has_vars": "vars" in context,
			"vars_ref": context.get("vars"),
			"has_doc": "doc" in context,
			"doc_ref": context.get("doc"),
		}
		try:
			state["vars_value"] = copy.deepcopy(state["vars_ref"])
			doc = state["doc_ref"]
			if isinstance(doc, dict):
				state["doc_kind"] = "dict"
				state["doc_value"] = copy.deepcopy(doc)
			elif (
				doc is not None
				and callable(getattr(doc, "as_dict", None))
				and callable(getattr(doc, "set", None))
			):
				state["doc_kind"] = "document"
				state["doc_value"] = copy.deepcopy(doc.as_dict(no_private_properties=True))
				state["doc_flags"] = copy.deepcopy(getattr(doc, "flags", None))
				state["doc_fieldnames"] = tuple(
					field.fieldname
					for field in getattr(getattr(doc, "meta", None), "fields", [])
					if getattr(field, "fieldname", None)
				)
			elif doc is None or isinstance(doc, str | int | float | bool | tuple | frozenset):
				state["doc_kind"] = "immutable"
			else:
				raise TypeError(f"unsupported mutable document type {type(doc).__name__}")
		except Exception as exc:
			raise MethodExecutionError(
				_("Transactional Process could not snapshot its in-memory context: {0}").format(str(exc))
			) from exc
		return state

	@staticmethod
	def _restore_mutable_runtime_state(context: dict[str, Any], state: dict[str, Any]) -> None:
		"""Restore the same context/document objects after a transactional Process fails."""
		if state["has_vars"]:
			original_vars = state["vars_ref"]
			vars_value = state["vars_value"]
			if isinstance(original_vars, dict) and isinstance(vars_value, dict):
				original_vars.clear()
				original_vars.update(vars_value)
				context["vars"] = original_vars
			else:
				context["vars"] = vars_value
		else:
			context.pop("vars", None)

		if not state["has_doc"]:
			context.pop("doc", None)
			return

		doc = state["doc_ref"]
		doc_kind = state["doc_kind"]
		if doc_kind == "dict":
			doc.clear()
			doc.update(state["doc_value"])
		elif doc_kind == "document":
			doc_value = state["doc_value"]
			for fieldname in state["doc_fieldnames"]:
				if fieldname not in doc_value and fieldname not in {"doctype", "name"}:
					doc.delete_key(fieldname)
			for fieldname, value in doc_value.items():
				if fieldname == "doctype":
					doc.doctype = value
				elif fieldname == "name":
					doc.name = value
				else:
					doc.set(fieldname, value)
			if state["doc_flags"] is not None:
				doc.flags = state["doc_flags"]
		context["doc"] = doc

	def execute(
		self,
		action,
		context: dict[str, Any],
		config: dict[str, Any],
		after_execute=None,
	) -> dict[str, Any]:
		invocation, process_doc = self.build_invocation(action, context, config)
		self.validate_invocation(invocation, action)

		if invocation.context.dry_run and not self._can_execute_during_dry_run(invocation, action):
			payload = self._build_dry_run_result(invocation)
			if callable(after_execute):
				after_execute(payload)
			return payload

		use_savepoint = bool((invocation.capabilities or {}).get("transactional"))
		savepoint_name = f"fr_process_{uuid.uuid4().hex}"
		savepoint_created = False
		dispatch_scope: AbstractContextManager[None] = nullcontext()
		native_enqueue_scope: AbstractContextManager[None] = nullcontext()
		memory_state = None
		if use_savepoint:
			from flexirule.ruleflow.core.coordinator import RuleCoordinator

			dispatch_scope = RuleCoordinator._defer_async_dispatch()
			native_enqueue_scope = RuleCoordinator._defer_frappe_enqueue_after_commit()
			memory_state = self._snapshot_mutable_runtime_state(context)

		try:
			# The native v16 scope must outlive savepoint release. The inner FlexiRule
			# scope registers its single batch callback before RELEASE; v16 then releases
			# it to the parent/database callback manager only after RELEASE succeeds.
			with native_enqueue_scope:
				with dispatch_scope:
					if use_savepoint:
						frappe.db.savepoint(savepoint_name)
						savepoint_created = True

					raw_result = OperationAdapterRegistry.execute(
						invocation.adapter_key, invocation, process_doc
					)
					result = self.normalize_result(raw_result)
					self.validate_result(invocation, result)
					payload = result.as_dict()

					if invocation.context.dry_run:
						payload.update(
							{
								"dry_run": True,
								"simulated": True,
								"side_effects_suppressed": True,
							}
						)
						payload.setdefault("metrics", {}).update(
							{"dry_run": True, "dry_run_executed": True, "simulated": True}
						)

					if callable(after_execute):
						after_execute(payload)

				if savepoint_created:
					try:
						frappe.db.release_savepoint(savepoint_name)
						savepoint_created = False
					except Exception:
						# A native v16 enqueue scope discards the held callback on this
						# exception. On v15, full rollback clears db.after_commit.
						frappe.db.rollback()
						savepoint_created = False
						raise

			return payload
		except BaseException:
			if savepoint_created:
				try:
					frappe.db.rollback(save_point=savepoint_name)
				except Exception as rollback_error:
					frappe.log_error(
						_("Process savepoint rollback failed; aborting the outer transaction"),
						str(rollback_error),
					)
					frappe.db.rollback()
					savepoint_created = False
			if memory_state is not None:
				self._restore_mutable_runtime_state(context, memory_state)
			raise

	def _can_execute_during_dry_run(self, invocation: OperationInvocation, action) -> bool:
		"""Allow only explicitly approved, pure, synchronous Process operations."""
		capabilities = invocation.capabilities or {}
		return bool(
			capabilities.get("_dry_run_capabilities_complete")
			and capabilities.get("dry_run_behavior") == "execute"
			and not capabilities.get("has_side_effect")
			and str(capabilities.get("writes_to") or "None") in {"None", "Context"}
			and not capabilities.get("transactional")
			and not invocation.context.is_async
			and not bool(getattr(action, "is_async", 0))
		)

	def _build_dry_run_result(self, invocation: OperationInvocation) -> dict[str, Any]:
		"""Return a traceable simulated result without invoking Process Python code."""
		reason = _(
			"Process operation was not executed: it is not explicitly approved as a pure, "
			"synchronous dry-run operation."
		)
		return {
			"status": "skipped",
			"dry_run": True,
			"simulated": True,
			"side_effects_suppressed": True,
			"data": {"simulated": True, "operation_key": invocation.operation_key},
			"mutations": [],
			"errors": [],
			"warnings": [reason],
			"metrics": {
				"dry_run": True,
				"simulated": True,
				"side_effects_suppressed": True,
			},
		}
