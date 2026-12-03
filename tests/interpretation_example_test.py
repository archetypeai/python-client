from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

# The examples are a package beside the tests, not part of the installed client.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
example = importlib.import_module("examples.agents.agent_interpretation")

CHANNELS = ["TP2", "TP3", "H1", "DV_pressure", "Reservoirs", "Oil_temperature", "Motor_current"]


def _window(start: float, finish: float, score: float, invalid: bool = False) -> dict:
    return {"start_timestamp": start, "finish_timestamp": finish, "anomaly_score": score, "invalid": invalid}


def _features(level: float = 1.0, spread: float = 0.1, motor_on: float = 0.3, under_load: float = 0.1) -> dict:
    features = {f"{channel} level": level for channel in CHANNELS}
    features.update({f"{channel} spread": spread for channel in CHANNELS})
    features.update({"motor on": motor_on, "under load": under_load})
    return features


def test_od_scores_are_read_with_invalid_windows_marked(tmp_path: Path):
    scores = tmp_path / "od.csv"
    scores.write_text(
        "finish_timestamp,start_timestamp,predicted_label,invalid,anomaly_score\n"
        "1593565190.0,1593561600.0,normal,false,0.97868645\n"
        "1593743010.0,1593734400.0,INVALID_STATE,true,NaN\n"
    )
    windows = example.read_scores(str(scores))
    assert windows[0] == _window(1593561600, 1593565190, pytest.approx(0.97868645))
    assert windows[1]["invalid"] is True


def test_hour_rows_are_selected_by_timestamps():
    # A gap between 20 and 100 must not shift the second window onto the first one's rows.
    timestamps = [0, 10, 20, 100, 110, 120]
    assert example.hour_rows(timestamps, _window(0, 20, 1.0)) == (0, 3)
    assert example.hour_rows(timestamps, _window(100, 120, 1.0)) == (3, 6)
    assert example.hour_rows(timestamps, _window(10, 110, 1.0)) == (1, 5)


def test_hour_features_measure_level_spread_and_duty():
    channels = {channel: [1.0, 3.0] for channel in CHANNELS}
    channels["Motor_current"] = [0.0, 7.0]
    features = example.hour_features(channels, 0, 2)
    assert features["TP2 level"] == 2.0
    assert features["TP2 spread"] == pytest.approx(2**0.5)
    assert features["motor on"] == 0.5
    assert features["under load"] == 0.5


def test_detection_hour_is_the_top_valid_score():
    windows = [
        _window(0, 10, 1.0),
        _window(20, 30, 9.0, invalid=True),
        _window(40, 50, float("nan"), invalid=True),
        _window(60, 70, 2.5),
        _window(80, 90, 1.2),
    ]
    assert example.detection_hour(windows) == 3


def test_reference_hour_is_a_typical_low_score_hour():
    # Hours 0 and 1 have the median duty exactly, but hour 0 scores high and hour 1 is invalid:
    # either one wins if its filter is dropped. Hour 2 is the closest low-scoring valid hour.
    windows = [_window(0, 9, 3.0), _window(10, 19, 0.8, invalid=True), _window(20, 29, 1.0), _window(30, 39, 0.9)]
    features = [
        _features(motor_on=0.3, under_load=0.1),
        _features(motor_on=0.3, under_load=0.1),
        _features(motor_on=0.35, under_load=0.1),
        _features(motor_on=0.9, under_load=0.8),
    ]
    median = {"motor on": 0.3, "under load": 0.1}
    assert example.reference_hour(windows, features, median) == 2


def test_baseline_ignores_invalid_hours():
    features = [_features(level=level) for level in (1.0, 2.0, 3.0, 100.0, 200.0)]
    windows = [_window(i * 10, i * 10 + 9, 1.0, invalid=i >= 3) for i in range(len(features))]
    median, iqr = example.baseline(windows, features)
    assert median["TP2 level"] == 2.0
    assert iqr["TP2 level"] == 1.0


def test_baseline_needs_two_valid_hours():
    windows = [_window(0, 9, 1.0), _window(10, 19, float("nan"), invalid=True)]
    with pytest.raises(ValueError, match="2 valid hours"):
        example.baseline(windows, [_features(), _features()])


def test_what_stands_out_ranks_robust_z():
    features = [_features(level=level) for level in (1.0, 2.0, 3.0, 4.0, 5.0)]
    windows = [_window(i * 10, i * 10 + 9, 1.0) for i in range(len(features))]
    median, iqr = example.baseline(windows, features)
    hour = _features(level=3.0)
    hour["DV_pressure level"] = 13.0  # z = (13 - 3) / 2 = +5
    hour["H1 level"] = -3.0  # z = -3
    hour["TP2 level"] = 5.0  # z = +1
    phrases, channels = example.what_stands_out(hour, median, iqr)
    assert channels == ["DV_pressure", "H1", "TP2"]
    assert phrases[0] == "DV_pressure's level is much higher than usual (robust z +5)"
    assert phrases[1] == "H1's level is somewhat lower than usual (robust z -3)"


def test_request_carries_metadata_definitions_and_reference():
    window = {"format": "columnar", "rows": "the hour"}
    reference = {"format": "columnar", "rows": "a typical hour"}
    request = example.build_request(
        "metropt_2020-07_hour",
        window,
        reference,
        ["DV_pressure's level is far higher than usual (robust z +101)"],
        ["DV_pressure"],
        _features(motor_on=1.0, under_load=0.83),
        _features(motor_on=0.32, under_load=0.07),
    )
    assert request["id"] == "metropt_2020-07_hour"
    assert request["detection"] == {
        "predicted_state": "anomaly",
        "window": window,
        "contributing_channels": ["DV_pressure"],
    }
    context = request["context"]
    assert set(context["sensor_metadata"]) == set(CHANNELS)
    assert context["references"] == {"normal": reference}
    assert context["background_state"] == "normal"
    anomaly = context["state_definitions"]["anomaly"]["definition"]
    assert "DV_pressure's level is far higher than usual (robust z +101)" in anomaly
    assert "runs 100% of this hour and is loaded 83% of it (usually 32% and 7%)" in anomaly
    assert "runs about 32% of the hour" in context["state_definitions"]["normal"]["definition"]
