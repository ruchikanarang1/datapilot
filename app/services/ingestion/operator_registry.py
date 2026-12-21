from __future__ import annotations

from dataclasses import dataclass, field
import inspect
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from app.schemas.cleaning_plan import BatchEvidenceProfile, CleaningPlan, SemanticRole
from app.services.ingestion.operators.provenance import ValidationStatus


# ---------------------------------------------------------------------------
# Typed Parameter & Output Contracts (extra="forbid" prevents hallucinated args)
# ---------------------------------------------------------------------------
class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EmptyParams(_StrictModel):
    pass


class IdentifierParams(_StrictModel):
    preferred_separator: Literal["", "-", "_"] | None = None


class CategoricalParams(_StrictModel):
    domain: Literal["country", "city", "channel", "status", "category", "market", "segment", "generic"] = "generic"
    aliases: dict[str, str] | None = None


class CurrencyParams(_StrictModel):
    context_country: str | None = None


class RatioParams(_StrictModel):
    whole_number_is_percent: bool = False


class MeasurementParams(_StrictModel):
    separate_unit_column: str | None = None
    canonical_unit: str = "kg"


class TemporalParams(_StrictModel):
    preserve_granularity: bool = True


class NumericFinancialParams(_StrictModel):
    allow_negative: bool = True
    decimal_separator: Literal[".", ","] = "."


class ScalarOperatorOutput(_StrictModel):
    value: Any
    status: ValidationStatus
    rule: str


class MeasurementOperatorOutput(_StrictModel):
    value: float | None
    unit: str | None
    status: ValidationStatus
    rule: str


class TemporalOperatorOutput(_StrictModel):
    value: Any
    granularity: str
    status: ValidationStatus
    rule: str


def _noop_retain_raw(value: Any) -> tuple[Any, ValidationStatus, str]:
    """Executable handler for noop_retain_raw."""
    return value, ValidationStatus.VALID, "retained_raw"


def _coerce_numeric_or_financial(
    value: Any,
    *,
    allow_negative: bool = True,
    decimal_separator: str = ".",
) -> tuple[float | None, ValidationStatus, str]:
    """Executable handler for coerce_numeric_or_financial with accounting negatives."""
    if value is None:
        return None, ValidationStatus.VALID, "null"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = float(value)
        if not allow_negative and num < 0:
            return num, ValidationStatus.INVALID, "negative_not_allowed"
        return num, ValidationStatus.VALID, "native_numeric"

    s = str(value).strip()
    if not s:
        return None, ValidationStatus.VALID, "empty"

    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s = s[1:-1].strip()

    for sym in ("$", "€", "£", "¥", "₹"):
        s = s.replace(sym, "")
    s = s.replace(" ", "")

    if decimal_separator == ",":
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", "")

    try:
        num = float(s)
    except ValueError:
        return None, ValidationStatus.INVALID, "unparseable_numeric"

    if negative:
        num = -abs(num)
    if not allow_negative and num < 0:
        return num, ValidationStatus.INVALID, "negative_not_allowed"
    return num, ValidationStatus.AUTO_NORMALIZED, "financial_numeric_parsed"


@dataclass(frozen=True)
class OperatorSpec:
    """Declarative capability, typed parameter/output contracts, and executable handler."""

    name: str
    description: str
    required_inputs: tuple[str, ...]
    parameter_schema: type[BaseModel]
    output_schema: type[BaseModel]
    supported_semantic_roles: tuple[SemanticRole, ...]
    safety_constraints: tuple[str, ...]
    validation_requirements: tuple[str, ...]
    handler: Callable[..., Any] = field(repr=False)


class OperatorRegistry:
    """Central registry of reusable deterministic operators for AI-driven CleaningPlans."""

    def __init__(self) -> None:
        self._operators: dict[str, OperatorSpec] = {}
        self._sig_params: dict[str, frozenset[str]] = {}

    def register(self, spec: OperatorSpec) -> None:
        if not callable(spec.handler):
            raise ValueError(f"Operator '{spec.name}' must provide a callable handler.")
        self._operators[spec.name] = spec
        self._sig_params[spec.name] = frozenset(inspect.signature(spec.handler).parameters)

    def get(self, name: str) -> OperatorSpec | None:
        return self._operators.get(name)

    def list_specs(self) -> list[OperatorSpec]:
        return list(self._operators.values())

    def describe_for_planner(self) -> list[dict[str, Any]]:
        """Return JSON-serializable operator catalog with parameter schemas for the AI Planner."""
        return [
            {
                "name": op.name,
                "description": op.description,
                "required_inputs": list(op.required_inputs),
                "parameter_schema": op.parameter_schema.model_json_schema(),
                "supported_semantic_roles": [r.value for r in op.supported_semantic_roles],
                "safety_constraints": list(op.safety_constraints),
                "validation_requirements": list(op.validation_requirements),
            }
            for op in self._operators.values()
        ]

    def validate_plan(
        self,
        plan: CleaningPlan,
        evidence: BatchEvidenceProfile,
        *,
        require_complete_coverage: bool = True,
    ) -> list[str]:
        """Validate complete CleaningPlan invocations against schemas, roles, handlers, and conflicts."""
        errors: list[str] = []
        if plan.profile_version != evidence.profile_version:
            errors.append(
                f"Plan profile_version '{plan.profile_version}' does not match evidence profile_version "
                f"'{evidence.profile_version}'."
            )

        sheet_cols = {
            s.sheet_id: {c.column_name for c in s.columns}
            for s in evidence.sheets
        }
        seen_col_decisions: set[tuple[str, str]] = set()

        for dec in plan.column_decisions:
            if dec.sheet_id not in sheet_cols:
                errors.append(f"Unknown sheet_id '{dec.sheet_id}' in column_decision.")
                continue
            if dec.column_name not in sheet_cols[dec.sheet_id]:
                errors.append(f"Unknown column '{dec.column_name}' on sheet '{dec.sheet_id}'.")
                continue

            key = (dec.sheet_id, dec.column_name)
            if key in seen_col_decisions:
                errors.append(f"Conflicting duplicate decision for '{dec.sheet_id}.{dec.column_name}'.")
            seen_col_decisions.add(key)

            if dec.confidence < 0.70 and not dec.abstain_or_review:
                errors.append(
                    f"Decision on '{dec.sheet_id}.{dec.column_name}' has low confidence ({dec.confidence}) "
                    "and must set abstain_or_review=True."
                )

            # Explicit abstention / unknown without a fabricated operator is valid
            if dec.selected_operator is None:
                if not dec.abstain_or_review and dec.semantic_role not in (
                    SemanticRole.UNKNOWN,
                    SemanticRole.FREE_TEXT,
                    SemanticRole.PII,
                ):
                    errors.append(
                        f"Decision on '{dec.sheet_id}.{dec.column_name}' omitted selected_operator "
                        "without setting abstain_or_review=True."
                    )
                continue

            op = self.get(dec.selected_operator)
            if op is None:
                errors.append(
                    f"Unknown operator '{dec.selected_operator}' for '{dec.sheet_id}.{dec.column_name}'."
                )
                continue

            if dec.semantic_role not in op.supported_semantic_roles:
                errors.append(
                    f"Operator '{op.name}' does not support semantic role '{dec.semantic_role.value}'."
                )

            try:
                op.parameter_schema.model_validate(dec.parameters)
            except ValidationError as exc:
                errors.append(
                    f"Invalid parameters for operator '{op.name}' on '{dec.sheet_id}.{dec.column_name}': {exc}"
                )

            # Verify separate_unit_column exists if referenced
            sep_col = dec.parameters.get("separate_unit_column")
            if sep_col and sep_col not in sheet_cols[dec.sheet_id]:
                errors.append(
                    f"Parameter separate_unit_column='{sep_col}' does not exist on sheet '{dec.sheet_id}'."
                )

        # Validate table-level grain & business key decisions
        seen_tables: set[str] = set()
        for tdec in plan.table_decisions:
            if tdec.sheet_id not in sheet_cols:
                errors.append(f"Unknown sheet_id '{tdec.sheet_id}' in table_decision.")
                continue
            if tdec.sheet_id in seen_tables:
                errors.append(f"Duplicate table_decision for sheet '{tdec.sheet_id}'.")
            seen_tables.add(tdec.sheet_id)
            for bk_col in tdec.business_key_columns:
                if bk_col not in sheet_cols[tdec.sheet_id]:
                    errors.append(
                        f"Business key column '{bk_col}' does not exist on sheet '{tdec.sheet_id}'."
                    )

        # Validate cross-table rules
        for rule in plan.cross_table_rules:
            if rule.source_sheet not in sheet_cols:
                errors.append(f"Unknown source_sheet '{rule.source_sheet}' in cross_table_rule.")
            else:
                for col in rule.source_columns:
                    if col not in sheet_cols[rule.source_sheet]:
                        errors.append(
                            f"Unknown source_column '{col}' on sheet '{rule.source_sheet}' in cross_table_rule."
                        )
            if rule.target_sheet is not None:
                if rule.target_sheet not in sheet_cols:
                    errors.append(f"Unknown target_sheet '{rule.target_sheet}' in cross_table_rule.")
                else:
                    for col in rule.target_columns:
                        if col not in sheet_cols[rule.target_sheet]:
                            errors.append(
                                f"Unknown target_column '{col}' on sheet '{rule.target_sheet}' in cross_table_rule."
                            )

        # Validate investigation requests
        for req in plan.investigation_requests:
            if req.sheet_id not in sheet_cols:
                errors.append(f"Unknown sheet_id '{req.sheet_id}' in investigation_request.")
                continue
            for col in req.columns:
                if col not in sheet_cols[req.sheet_id]:
                    errors.append(
                        f"Unknown column '{col}' on sheet '{req.sheet_id}' in investigation_request."
                    )

        # Enforce complete column & table coverage when finalizing a plan
        if require_complete_coverage and not plan.investigation_requests:
            expected_cols = {
                (sid, cname) for sid, cols in sheet_cols.items() for cname in cols
            }
            for sid, cname in sorted(expected_cols - seen_col_decisions):
                errors.append(f"Missing column_decision for '{sid}.{cname}'.")
            for sid in sorted(set(sheet_cols.keys()) - seen_tables):
                errors.append(f"Missing table_decision for sheet '{sid}'.")

        return errors

    def execute_operator(
        self,
        operator_name: str,
        inputs: dict[str, Any],
        parameters: dict[str, Any] | None = None,
    ) -> BaseModel:
        """Validate inputs + parameters, execute handler, and validate output_schema."""
        op = self.get(operator_name)
        if op is None:
            raise ValueError(f"Unknown operator '{operator_name}'.")
        missing = [r for r in op.required_inputs if r not in inputs]
        if missing:
            raise ValueError(f"Operator '{operator_name}' missing required input(s): {missing}")

        sig_params = self._sig_params[operator_name]
        param_dict = op.parameter_schema.model_validate(parameters or {}).model_dump()
        call_kwargs = {k: v for k, v in {**param_dict, **inputs}.items() if k in sig_params}

        raw_result = op.handler(**call_kwargs)
        fields = tuple(op.output_schema.model_fields.keys())
        if not isinstance(raw_result, tuple) or len(raw_result) != len(fields):
            raise TypeError(
                f"Operator '{operator_name}' returned {type(raw_result).__name__} incompatible with {op.output_schema.__name__}."
            )
        return op.output_schema.model_validate(dict(zip(fields, raw_result)))

    def execute_column(
        self,
        operator_name: str,
        raw_values: list[Any],
        parameters: dict[str, Any] | None = None,
        *,
        extra_inputs: dict[str, list[Any]] | None = None,
    ) -> tuple[list[Any], list[str | None], list[tuple[int, Any, Any, ValidationStatus, str]], int]:
        """Validate parameters once per column, then execute handler across all rows with zero per-cell Pydantic overhead."""
        op = self.get(operator_name)
        if op is None:
            raise ValueError(f"Unknown operator '{operator_name}'.")

        primary_key = op.required_inputs[0]
        extra = extra_inputs or {}
        missing = [r for r in op.required_inputs[1:] if r not in extra]
        if missing:
            raise ValueError(f"Operator '{operator_name}' missing required input(s): {missing}")

        sig_params = self._sig_params[operator_name]
        param_dict = op.parameter_schema.model_validate(parameters or {}).model_dump()
        static_kwargs = {k: v for k, v in param_dict.items() if k in sig_params}
        extra_keys = [k for k in extra if k in sig_params]

        fields = tuple(op.output_schema.model_fields.keys())
        is_measurement = op.output_schema is MeasurementOperatorOutput

        cleaned: list[Any] = []
        units: list[str | None] = []
        events: list[tuple[int, Any, Any, ValidationStatus, str]] = []
        review_flags = 0
        schema_checked = False

        for r_idx, rv in enumerate(raw_values):
            call_kwargs = {**static_kwargs, primary_key: rv}
            for ek in extra_keys:
                call_kwargs[ek] = extra[ek][r_idx]
            res = op.handler(**call_kwargs)
            if not schema_checked:
                if not isinstance(res, tuple) or len(res) != len(fields):
                    raise TypeError(f"Operator '{operator_name}' output incompatible with {op.output_schema.__name__}.")
                op.output_schema.model_validate(dict(zip(fields, res)))
                schema_checked = True

            new_val = res[0]
            status: ValidationStatus = res[-2]
            rule: str = res[-1]
            cleaned.append(new_val)
            if is_measurement:
                units.append(res[1])
            if status in (ValidationStatus.REQUIRES_REVIEW, ValidationStatus.INVALID):
                review_flags += 1
            if rv is not None and (str(rv) != str(new_val) or status != ValidationStatus.VALID):
                events.append((r_idx, rv, new_val, status, rule))

        return cleaned, units, events, review_flags


def build_default_operator_registry() -> OperatorRegistry:
    """Register DataPilot's reusable deterministic operators, all with executable handlers."""
    from app.services.ingestion.operators import (
        normalize_boolean,
        normalize_categorical,
        normalize_currency_code,
        normalize_identifier,
        parse_discount,
        parse_period_or_date,
        parse_weight_measurement,
    )

    reg = OperatorRegistry()

    reg.register(
        OperatorSpec(
            name="noop_retain_raw",
            description="Retain cleaned whitespace/null-normalized values unchanged.",
            required_inputs=("value",),
            parameter_schema=EmptyParams,
            output_schema=ScalarOperatorOutput,
            supported_semantic_roles=(SemanticRole.FREE_TEXT, SemanticRole.PII, SemanticRole.UNKNOWN, SemanticRole.CATEGORICAL),
            safety_constraints=("Never alters or drops non-null values.",),
            validation_requirements=("non_destructive",),
            handler=_noop_retain_raw,
        )
    )
    reg.register(
        OperatorSpec(
            name="normalize_identifier",
            description="Trim, normalize case, and standardize prefix-digit separator while preserving leading zeros.",
            required_inputs=("value",),
            parameter_schema=IdentifierParams,
            output_schema=ScalarOperatorOutput,
            supported_semantic_roles=(SemanticRole.IDENTIFIER,),
            safety_constraints=("Must preserve leading zeros; never strips all punctuation blindly.",),
            validation_requirements=("no_new_nulls", "collision_check"),
            handler=normalize_identifier,
        )
    )
    reg.register(
        OperatorSpec(
            name="normalize_categorical",
            description="Trim, normalize casing, and apply explicit alias dictionary; preserves unknown values.",
            required_inputs=("value",),
            parameter_schema=CategoricalParams,
            output_schema=ScalarOperatorOutput,
            supported_semantic_roles=(SemanticRole.CATEGORICAL,),
            safety_constraints=("Never fuzzy-merges unknown categories.",),
            validation_requirements=("preserve_unknown_categories",),
            handler=normalize_categorical,
        )
    )
    reg.register(
        OperatorSpec(
            name="normalize_currency_code",
            description="Standardize ISO currency codes to uppercase and flag ambiguous aliases.",
            required_inputs=("value",),
            parameter_schema=CurrencyParams,
            output_schema=ScalarOperatorOutput,
            supported_semantic_roles=(SemanticRole.CURRENCY_CODE,),
            safety_constraints=("Never infers currency from numeric magnitude.",),
            validation_requirements=("iso_4217_or_flagged",),
            handler=normalize_currency_code,
        )
    )
    reg.register(
        OperatorSpec(
            name="parse_ratio_or_percentage",
            description="Convert percentage strings ('15%') and decimal ratios ('0.15') to [0,1]; flags bare integers.",
            required_inputs=("value",),
            parameter_schema=RatioParams,
            output_schema=ScalarOperatorOutput,
            supported_semantic_roles=(SemanticRole.RATIO_OR_PERCENTAGE,),
            safety_constraints=("Flags bare numbers > 1 unless schema confirms 0-100 scale.",),
            validation_requirements=("range_0_to_1",),
            handler=parse_discount,
        )
    )
    reg.register(
        OperatorSpec(
            name="parse_measurement_with_unit",
            description="Extract numeric value and embedded unit, reconcile with unit column, convert to canonical unit.",
            required_inputs=("raw_value",),
            parameter_schema=MeasurementParams,
            output_schema=MeasurementOperatorOutput,
            supported_semantic_roles=(SemanticRole.MEASUREMENT_WITH_UNIT,),
            safety_constraints=("Flags unit conflicts; never guesses missing units.",),
            validation_requirements=("unit_consistency",),
            handler=parse_weight_measurement,
        )
    )
    reg.register(
        OperatorSpec(
            name="normalize_boolean",
            description="Map explicit true/false/active/yes/no tokens to BOOLEAN; unknown values become NULL + flagged.",
            required_inputs=("value",),
            parameter_schema=EmptyParams,
            output_schema=ScalarOperatorOutput,
            supported_semantic_roles=(SemanticRole.BOOLEAN,),
            safety_constraints=("Never defaults unknown tokens to False.",),
            validation_requirements=("strict_boolean_tokens",),
            handler=normalize_boolean,
        )
    )
    reg.register(
        OperatorSpec(
            name="parse_temporal_or_period",
            description="Parse dates, timestamps, Excel serials, or monthly periods while flagging ambiguous DD/MM vs MM/DD.",
            required_inputs=("value",),
            parameter_schema=TemporalParams,
            output_schema=TemporalOperatorOutput,
            supported_semantic_roles=(SemanticRole.TEMPORAL_DATE, SemanticRole.TEMPORAL_PERIOD),
            safety_constraints=("Never silently guesses between DD/MM and MM/DD.",),
            validation_requirements=("preserve_granularity",),
            handler=parse_period_or_date,
        )
    )
    reg.register(
        OperatorSpec(
            name="coerce_numeric_or_financial",
            description="Parse numeric values, grouping separators, and accounting negatives '(123.45)' -> -123.45.",
            required_inputs=("value",),
            parameter_schema=NumericFinancialParams,
            output_schema=ScalarOperatorOutput,
            supported_semantic_roles=(SemanticRole.NUMERIC_MEASURE, SemanticRole.MONETARY_AMOUNT),
            safety_constraints=("Preserves accounting negatives; flags invalid negative prices.",),
            validation_requirements=("numeric_sign_check",),
            handler=_coerce_numeric_or_financial,
        )
    )

    return reg


default_operator_registry = build_default_operator_registry()
