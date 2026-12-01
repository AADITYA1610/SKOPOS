from __future__ import annotations

import math
import statistics
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any

from src.integration_models import (
    IntegrationConfig,
    NormalizedEvent,
    PreprocessingConfig,
)


QUALITY_WEIGHTS = {
    "completeness": 0.35,
    "validity": 0.25,
    "uniqueness": 0.15,
    "schema_consistency": 0.15,
    "timestamp_validity": 0.10,
}


class PreprocessingState:
    def __init__(self):
        self.numeric_history = defaultdict(deque)
        self.last_valid = {}
        self.schema = None


def numeric_history_key(source_id, field):
    return source_id, field


def _is_missing(value):
    return value is None or (isinstance(value, float) and math.isnan(value))


def _kind(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "numeric"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _schema_for(event):
    def flatten(value, path=""):
        fields = {}
        pending = [(value, path)]
        while pending:
            current, current_path = pending.pop()
            if isinstance(current, dict) and current:
                if current_path:
                    fields[current_path] = "object"
                for key, child in current.items():
                    child_path = (
                        f"{current_path}.{key}" if current_path else str(key)
                    )
                    pending.append((child, child_path))
            elif current_path:
                fields[current_path] = _kind(current)
        return fields

    return {
        "measurements": {
            key: _kind(value) for key, value in event.measurements.items()
        },
        "attributes": {
            key: _kind(value) for key, value in event.attributes.items()
        },
        "source": flatten(event.raw_event),
    }


def detect_schema_changes(event: NormalizedEvent, state: PreprocessingState):
    current = _schema_for(event)
    if state.schema is None:
        state.schema = current
        return []

    changes = []
    for section in ("measurements", "attributes", "source"):
        previous_fields = state.schema.get(section, {})
        current_fields = current[section]
        for field in sorted(current_fields.keys() - previous_fields.keys()):
            changes.append(
                {"type": "new_field", "section": section, "field": field}
            )
        for field in sorted(previous_fields.keys() - current_fields.keys()):
            changes.append(
                {"type": "missing_field", "section": section, "field": field}
            )
        for field in sorted(current_fields.keys() & previous_fields.keys()):
            before, after = previous_fields[field], current_fields[field]
            if before != after and after != "null":
                changes.append(
                    {
                        "type": "type_change",
                        "section": section,
                        "field": field,
                        "from": before,
                        "to": after,
                    }
                )
            elif before != "null" and after == "null":
                changes.append(
                    {"type": "unexpected_null", "section": section, "field": field}
                )
    state.schema = current
    return changes


def _outlier(value, history, rule, window_size):
    method = rule.outlier_method
    if method == "none":
        return False, None
    if method == "range":
        flagged = (
            (rule.minimum is not None and value < rule.minimum)
            or (rule.maximum is not None and value > rule.maximum)
        )
        return flagged, "outside configured range" if flagged else None

    values = list(history)[-window_size:]
    if method == "zscore":
        if len(values) < 3:
            return False, "insufficient history"
        mean = statistics.fmean(values)
        deviation = statistics.pstdev(values)
        if deviation == 0:
            flagged = value != mean
        else:
            flagged = abs(value - mean) / deviation > rule.zscore_threshold
        return flagged, "outside rolling Z-score threshold" if flagged else None

    if len(values) < 4:
        return False, "insufficient history"
    ordered = sorted(values)
    midpoint = len(ordered) // 2
    lower_half = ordered[:midpoint]
    upper_half = ordered[(len(ordered) + 1) // 2 :]
    q1 = statistics.median(lower_half)
    q3 = statistics.median(upper_half)
    spread = q3 - q1
    flagged = value < q1 - 1.5 * spread or value > q3 + 1.5 * spread
    return flagged, "outside rolling IQR bounds" if flagged else None


def _value_is_valid(value, rule):
    if _is_missing(value):
        return True
    value_type = rule.value_type if rule else "auto"
    if value_type == "numeric":
        return (
            not isinstance(value, bool)
            and isinstance(value, (int, float))
            and math.isfinite(value)
        )
    if value_type == "categorical":
        return (
            isinstance(value, (str, bool, int, float))
            and not (isinstance(value, float) and not math.isfinite(value))
        )
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, (str, bool, int, float))


def _quality(values, field_names, rules, *, unique, schema_consistent, valid_timestamp):
    count = len(values)
    if not count:
        return {"score": None, "weights": QUALITY_WEIGHTS, "components": {}}
    complete = sum(not _is_missing(value) for value in values) / count
    validity = sum(
        _value_is_valid(value, rules.get(name))
        for name, value in zip(field_names, values)
    ) / count
    components = {
        "completeness": round(complete * 100, 2),
        "validity": round(validity * 100, 2),
        "uniqueness": 100.0 if unique else 0.0,
        "schema_consistency": 100.0 if schema_consistent else 0.0,
        "timestamp_validity": 100.0 if valid_timestamp else 0.0,
    }
    score = sum(
        components[name] * weight for name, weight in QUALITY_WEIGHTS.items()
    )
    return {
        "score": round(score, 2),
        "weights": QUALITY_WEIGHTS,
        "components": components,
    }


def process_event(
    event: NormalizedEvent,
    config: IntegrationConfig,
    state: PreprocessingState,
    *,
    duplicate=False,
):
    preprocessing: PreprocessingConfig = config.preprocessing
    measurements = dict(event.measurements)
    attributes = dict(event.attributes)
    processed_measurements = dict(measurements)
    processed_attributes = dict(attributes)
    transformations = []
    issues = []
    quarantined = False
    schema_changes = detect_schema_changes(event, state)

    raw_quality_measurements = dict(measurements)
    raw_quality_attributes = dict(attributes)
    outlier_count = 0
    for field, rule in preprocessing.fields.items():
        if field in processed_measurements:
            target = processed_measurements
            section = "measurements"
        elif field in processed_attributes:
            target = processed_attributes
            section = "attributes"
        elif rule.value_type == "numeric":
            target = processed_measurements
            section = "measurements"
            target[field] = None
        else:
            target = processed_attributes
            section = "attributes"
            target[field] = None

        value = target.get(field)
        if _is_missing(value):
            issues.append({"type": "missing_value", "field": field, "section": section})
            if preprocessing.enabled and rule.missing_strategy not in ("flag", "leave"):
                replacement = None
                history_key = numeric_history_key(event.source_id, field)
                history = state.numeric_history[history_key]
                if rule.missing_strategy == "forward_fill":
                    replacement = state.last_valid.get(history_key)
                elif rule.missing_strategy == "rolling_mean" and history:
                    replacement = statistics.fmean(history)
                elif rule.missing_strategy == "rolling_median" and history:
                    replacement = statistics.median(history)
                elif rule.missing_strategy == "constant":
                    replacement = rule.constant
                if replacement is not None:
                    target[field] = replacement
                    value = replacement
                    transformations.append(
                        {
                            "field": field,
                            "section": section,
                            "operation": rule.missing_strategy,
                            "from": None,
                            "to": replacement,
                            "reason": "configured missing-value strategy",
                        }
                    )
                elif rule.missing_strategy in ("forward_fill", "rolling_mean", "rolling_median"):
                    issues.append(
                        {
                            "type": "cold_start",
                            "field": field,
                            "strategy": rule.missing_strategy,
                        }
                    )
            continue

        if rule.value_type == "numeric":
            try:
                converted = float(value)
                if not math.isfinite(converted):
                    raise ValueError("not finite")
            except (TypeError, ValueError, OverflowError):
                issues.append({"type": "invalid_numeric", "field": field, "value": value})
                if preprocessing.enabled and rule.invalid_action == "quarantine":
                    quarantined = True
                elif preprocessing.enabled and rule.invalid_action == "flag":
                    transformations.append(
                        {
                            "field": field,
                            "section": section,
                            "operation": "flag_invalid_value",
                            "from": value,
                            "to": value,
                            "reason": "value is not a finite number",
                        }
                    )
                continue
            if preprocessing.enabled and converted != value:
                target[field] = converted
                transformations.append(
                    {
                        "field": field,
                        "section": section,
                        "operation": "numeric_conversion",
                        "from": value,
                        "to": converted,
                        "reason": "configured numeric field type",
                    }
                )
            value = converted
            history_key = numeric_history_key(event.source_id, field)
            history = state.numeric_history[history_key]
            outlier, reason = _outlier(
                value, history, rule, preprocessing.rolling_window_size
            )
            if reason == "insufficient history":
                issues.append(
                    {
                        "type": "outlier_cold_start",
                        "field": field,
                        "method": rule.outlier_method,
                    }
                )
            if outlier:
                outlier_count += 1
                issues.append(
                    {"type": "outlier", "field": field, "value": value, "reason": reason}
                )
                if preprocessing.enabled and rule.outlier_action == "quarantine":
                    quarantined = True
                if preprocessing.enabled and rule.outlier_action == "flag":
                    transformations.append(
                        {
                            "field": field,
                            "section": section,
                            "operation": "flag_outlier",
                            "from": value,
                            "to": value,
                            "reason": reason,
                        }
                    )
            if rule.minimum is not None and value < rule.minimum:
                issues.append({"type": "below_minimum", "field": field, "value": value})
            if rule.maximum is not None and value > rule.maximum:
                issues.append({"type": "above_maximum", "field": field, "value": value})
            if not outlier and not duplicate:
                history.append(value)
                while len(history) > preprocessing.rolling_window_size:
                    history.popleft()
                state.last_valid[history_key] = value
        elif rule.value_type == "categorical":
            is_scalar = _value_is_valid(value, rule)
            if not is_scalar:
                issues.append({"type": "invalid_categorical", "field": field})
                if preprocessing.enabled and rule.invalid_action == "quarantine":
                    quarantined = True
                elif preprocessing.enabled and rule.invalid_action == "flag":
                    transformations.append(
                        {
                            "field": field,
                            "section": section,
                            "operation": "flag_invalid_value",
                            "from": value,
                            "to": value,
                            "reason": "categorical values must be finite JSON scalars",
                        }
                    )

    for field, rule in preprocessing.fields.items():
        if field not in raw_quality_measurements and field not in raw_quality_attributes:
            if rule.value_type == "numeric":
                raw_quality_measurements[field] = None
            else:
                raw_quality_attributes[field] = None
    field_names = list(raw_quality_measurements) + list(raw_quality_attributes)
    raw_values = list(raw_quality_measurements.values()) + list(raw_quality_attributes.values())
    processed_values = list(processed_measurements.values()) + list(
        processed_attributes.values()
    )
    raw_valid = all(
        _value_is_valid(value, preprocessing.fields.get(field))
        for field, value in zip(field_names, raw_values)
    )
    processed_valid = all(
        _value_is_valid(value, preprocessing.fields.get(field))
        for field, value in zip(field_names, processed_values)
    )
    schema_consistent = not schema_changes
    raw_quality = _quality(
        raw_values,
        field_names,
        preprocessing.fields,
        unique=not duplicate,
        schema_consistent=schema_consistent,
        valid_timestamp=event.timestamp.tzinfo is not None,
    )
    processed_quality = _quality(
        processed_values,
        field_names,
        preprocessing.fields,
        unique=not duplicate,
        schema_consistent=schema_consistent,
        valid_timestamp=event.timestamp.tzinfo is not None,
    )
    event_quality = {
        "raw": raw_quality,
        "processed": processed_quality,
        "issues": issues,
        "schema_changes": schema_changes,
        "raw_valid": raw_valid,
        "processed_valid": processed_valid,
        "valid": processed_valid,
    }
    return event.model_copy(
        update={
            "processed_measurements": processed_measurements,
            "processed_attributes": processed_attributes,
            "transformations": transformations,
            "quality": event_quality,
            "quarantined": quarantined,
        }
    ), {
        "missing_values": sum(issue["type"] == "missing_value" for issue in issues),
        "invalid_values": sum(issue["type"].startswith("invalid_") for issue in issues),
        "outliers": outlier_count,
        "quarantined": int(quarantined),
        "schema_changes": schema_changes,
        "schema": state.schema,
        "raw_quality": raw_quality,
        "processed_quality": processed_quality,
        "processed_records": 1,
        "processing_latency_ms": max(
            0.0,
            (datetime.now(timezone.utc) - event.ingested_at).total_seconds() * 1000,
        ),
    }
