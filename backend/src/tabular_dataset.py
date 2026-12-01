from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd


_METADATA_FIELDS = {
    "event_id",
    "source_id",
    "timestamp",
    "ingested_at",
    "timestamp_origin",
    "raw_payload",
    "quarantined",
    "transformations",
}


def _row_from_observation(observation: dict[str, Any], view: str):
    event = observation["normalized_event"]
    values = event.get("measurements", {})
    attributes = event.get("attributes", {})
    if view == "processed":
        processed = observation["processed_event"]
        values = processed.get("measurements", {})
        attributes = processed.get("attributes", {})

    row = {
        "event_id": observation["event_id"],
        "source_id": observation["source_id"],
        "timestamp": observation["timestamp"],
        "ingested_at": observation["ingested_at"],
    }
    for section, fields in (("measurement", values), ("attribute", attributes)):
        for field, value in fields.items():
            column = field
            if column in row or column in _METADATA_FIELDS:
                column = f"{section}.{field}"
            row[column] = value
    row["raw_payload"] = json.dumps(
        observation["raw_event"], separators=(",", ":"), ensure_ascii=False
    )
    row["quality"] = json.dumps(
        observation["quality"], separators=(",", ":"), ensure_ascii=False
    )
    if view == "processed":
        row["quarantined"] = bool(event.get("quarantined"))
        row["transformations"] = json.dumps(
            observation["transformations"],
            separators=(",", ":"),
            ensure_ascii=False,
        )
    return row


def _time_series_summary(records, frequency_seconds: int | None):
    if not frequency_seconds or len(records) < 2:
        return {"frequency_seconds": frequency_seconds, "missing_intervals": []}

    timestamps_by_source: dict[str, list[datetime]] = {}
    for row in records:
        timestamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
        timestamp = timestamp.astimezone(timezone.utc)
        timestamps_by_source.setdefault(str(row["source_id"]), []).append(timestamp)

    gaps = []
    for source_id, timestamps in timestamps_by_source.items():
        ordered = sorted(set(timestamps))
        for previous, current in zip(ordered, ordered[1:]):
            delta_seconds = (current - previous).total_seconds()
            missing = max(0, math.floor(delta_seconds / frequency_seconds) - 1)
            if missing:
                first_missing = previous + timedelta(seconds=frequency_seconds)
                gaps.append(
                    {
                        "source_id": source_id,
                        "after": previous.isoformat(),
                        "before": current.isoformat(),
                        "missing_intervals": missing,
                        "first_missing_at": first_missing.isoformat(),
                    }
                )
    return {
        "frequency_seconds": frequency_seconds,
        "missing_interval_count": sum(
            gap["missing_intervals"] for gap in gaps
        ),
        "missing_intervals": gaps[:200],
        "truncated": len(gaps) > 200,
    }


def _distribution_changes(observations, window_size):
    grouped: dict[str, list[dict[str, Any]]] = {}
    for observation in observations:
        grouped.setdefault(observation["source_id"], []).append(observation)
    changes = []
    for source_id, rows in grouped.items():
        rows.sort(key=lambda row: row["timestamp"])
        fields = set()
        for row in rows:
            fields.update(
                row["processed_event"].get("measurements", {}).keys()
            )
        for field in sorted(fields):
            values = []
            for row in rows:
                value = row["processed_event"].get("measurements", {}).get(field)
                if (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                ):
                    values.append((row["timestamp"], float(value)))
            if len(values) < 2 * window_size:
                continue
            baseline = [value for _, value in values[-2 * window_size : -window_size]]
            recent = [value for _, value in values[-window_size:]]
            baseline_mean = sum(baseline) / len(baseline)
            recent_mean = sum(recent) / len(recent)
            baseline_std = (
                sum((value - baseline_mean) ** 2 for value in baseline)
                / len(baseline)
            ) ** 0.5
            scale = baseline_std or max(abs(baseline_mean) * 0.01, 1e-9)
            z_score = abs(recent_mean - baseline_mean) / scale
            if z_score > 3:
                changes.append(
                    {
                        "source_id": source_id,
                        "field": field,
                        "baseline_mean": round(baseline_mean, 6),
                        "recent_mean": round(recent_mean, 6),
                        "standardized_shift": round(z_score, 3),
                        "baseline_start": values[-2 * window_size][0],
                        "recent_start": values[-window_size][0],
                    }
                )
    return changes


def _resample(records, config, numeric_fields):
    frequency_seconds = config.frequency_seconds
    if not frequency_seconds or not records:
        return []

    frame = pd.DataFrame(records)
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
    output = []
    excluded = _METADATA_FIELDS
    for source_id, group in frame.groupby("source_id", dropna=False, sort=False):
        group = group.sort_values("timestamp").set_index("timestamp")
        value_columns = [column for column in group.columns if column not in excluded]
        for column in value_columns:
            if column in numeric_fields:
                group[column] = pd.to_numeric(group[column], errors="coerce")
        aggregations = {
            column: config.aggregation
            if pd.api.types.is_numeric_dtype(group[column])
            else "last"
            for column in value_columns
        }
        if not aggregations:
            continue
        resampled = group[aggregations.keys()].resample(
            f"{frequency_seconds}s",
            origin="epoch",
            label="left",
            closed="left",
        ).agg(aggregations)
        full_index = pd.date_range(
            start=resampled.index.min(),
            end=resampled.index.max(),
            freq=f"{frequency_seconds}s",
        )
        resampled = resampled.reindex(full_index)
        original_missing = resampled.isna()
        if config.interpolation == "forward_fill":
            resampled = resampled.ffill(limit=config.interpolation_limit)
        for timestamp, values in resampled.iterrows():
            imputed = [
                column
                for column in resampled.columns
                if original_missing.at[timestamp, column]
                and not _is_missing(values[column])
            ]
            row = {
                "timestamp": timestamp.isoformat(),
                "source_id": str(source_id),
                "_imputed_fields": imputed,
            }
            row.update(
                {
                    column: None if _is_missing(value) else value.item()
                    if hasattr(value, "item")
                    else value
                    for column, value in values.items()
                }
            )
            output.append(row)
    return output


def _is_missing(value):
    return pd.api.types.is_scalar(value) and bool(pd.isna(value))


def build_dataset(
    observations,
    time_series_config,
    *,
    limit=200,
    window_size=20,
    numeric_fields=(),
):
    raw_records = [_row_from_observation(row, "raw") for row in observations]
    processed_records = [
        _row_from_observation(row, "processed") for row in observations
    ]
    schema_changes = []
    for observation in observations:
        changes = (
            observation["normalized_event"]
            .get("quality", {})
            .get("schema_changes", [])
        )
        schema_changes.extend(
            {
                "event_id": observation["event_id"],
                "timestamp": observation["timestamp"],
                **change,
            }
            for change in changes
        )
    return {
        "record_count": len(observations),
        "raw_records": raw_records[-limit:],
        "processed_records": processed_records[-limit:],
        "time_series": _time_series_summary(
            processed_records, time_series_config.frequency_seconds
        ),
        "distribution_changes": _distribution_changes(
            observations, window_size
        ),
        "schema_changes": schema_changes[-200:],
        "resampled_records": _resample(
            processed_records, time_series_config, set(numeric_fields)
        )[-limit:],
    }
