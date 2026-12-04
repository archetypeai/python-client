from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Literal

# How a timestamp is read: milliseconds since the Unix epoch, or a plain step count.
TimestampType = Literal["epoch_ms", "plain"]


def _as_cell(value: float | None) -> float | str | None:
    """A channel value as the columnar format writes it: NaN and None as null, infinities as "inf"/"-inf"."""
    if value is None:
        return None
    value = float(value)
    if math.isnan(value):
        return None
    if math.isinf(value):
        return "inf" if value > 0 else "-inf"
    return value


def columnar_records(
    timestamps: Sequence[int],
    channels: Mapping[str, Sequence[float | None]],
    timestamp_type: TimestampType = "epoch_ms",
    timestamp_name: str = "timestamp",
) -> dict:
    """Builds a time-series window in the `columnar` records format.

    timestamps holds one integer per row: epoch milliseconds, or plain steps with
    timestamp_type="plain". channels maps each channel name to its values, one per row;
    a missing value is None or NaN.
    Raises a ValueError when there are no channels or a channel's length differs from
    the timestamps'.
    """
    if not channels:
        raise ValueError("A window needs at least one channel")
    for name, values in channels.items():
        if len(values) != len(timestamps):
            raise ValueError(f"Channel {name!r} has {len(values)} values for {len(timestamps)} timestamps")
    return {
        "format": "columnar",
        "schema": {
            "timestamp": {"name": timestamp_name, "ty": timestamp_type},
            "variates": [{"name": name, "dtype": "f32"} for name in channels],
        },
        "timestamps": [int(timestamp) for timestamp in timestamps],
        "data": {name: [_as_cell(value) for value in values] for name, values in channels.items()},
    }


def _as_state_definition(definition: str | dict) -> dict:
    """Converts a plain definition into a state definition, passing dicts through untouched."""
    if isinstance(definition, str):
        return {"definition": definition}
    return definition


def detection_request(
    predicted_state: str,
    window: dict,
    state_definitions: Mapping[str, str | dict],
    *,
    confidence: float | None = None,
    evidence_timestamps: Sequence[int] | None = None,
    contributing_channels: Sequence[str] | None = None,
    references: Mapping[str, dict] | None = None,
    background_state: str | None = None,
    sensor_metadata: Mapping[str, dict] | None = None,
    id: str | None = None,
    origin: dict | None = None,
) -> dict:
    """Builds the detection document the interpretation agent reads.

    window and each reference are records, e.g. from columnar_records. state_definitions
    maps each state the detection agent tells apart to its definition: a str, or a dict
    with `definition` and an optional `label`. predicted_state, every reference and
    background_state must be defined states, and the background state needs a reference.
    confidence is within [0, 1]. contributing_channels and sensor_metadata name channels
    of the window; sensor_metadata maps each to `measures` and `units`, and optionally
    `placement` and `description`. id and origin come back with the interpretation.
    Unset fields are left out.
    """
    detection: dict = {"predicted_state": predicted_state}
    if confidence is not None:
        detection["confidence"] = confidence
    detection["window"] = window
    if evidence_timestamps:
        detection["evidence_timestamps"] = list(evidence_timestamps)
    if contributing_channels:
        detection["contributing_channels"] = list(contributing_channels)

    context: dict = {}
    if sensor_metadata:
        context["sensor_metadata"] = dict(sensor_metadata)
    context["state_definitions"] = {
        state: _as_state_definition(definition) for state, definition in state_definitions.items()
    }
    if references:
        context["references"] = dict(references)
    if background_state is not None:
        context["background_state"] = background_state

    document: dict = {}
    if id is not None:
        document["id"] = id
    if origin is not None:
        document["origin"] = origin
    document["detection"] = detection
    document["context"] = context
    return document
