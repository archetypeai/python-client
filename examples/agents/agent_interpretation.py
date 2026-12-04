# An example that chains two agents on a metro train's air compressor: Label-Free Anomaly
# Discovery (`od`) finds the hours that are unlike the rest, and the Interpretation Agent
# explains the most unusual one in words, measured against a typical hour.
#
# 1. Discover: copy `od` with one-hour windows, run it as batch over the file, and download
#    its score per hour.
# 2. Review, on your computer: pick the top-scoring hour and a typical hour (a low score,
#    with the compressor running and loading about as often as usual). For each channel,
#    measure how far the hour's level (mean) and spread (std) sit from the usual hour, as a
#    robust z. The 3 that stand out most become the detection's contributing channels and
#    its definition. No label is read.
# 3. Interpret: serve `interpretation-agent`, send it the hour, the typical hour as
#    `normal`, what stands out and what each channel measures, and print its explanation.
#
# Default input is example_data/od_metropt/metropt_compressor_2020-07.csv.gz (MetroPT-3:
# three weeks of the compressor, one row every 10 seconds, 7 channels). Pass --filename for
# another stretch of MetroPT-3 with the same columns.
# usage:
#   python -m examples.agents.agent_interpretation --api_key=<YOUR_API_KEY>
import csv
import gzip
import logging
import os
import statistics
import tempfile
import uuid
from bisect import bisect_left, bisect_right

from archetypeai import ArchetypeAI, ArgParser, columnar_records, detection_request, pformat

from examples.agents.common import (
    build_package,
    delete_deployment,
    deploy,
    get_or_copy_blueprint,
    get_or_create_project,
    get_or_upload_file,
    require,
    tear_down,
)

OD_BLUEPRINT_KEY = "od"
INTERPRETATION_BLUEPRINT_KEY = "interpretation-agent"
# One hour at one row every 10 seconds; od's windows do not overlap.
WINDOW_ROWS = 360
CHANNELS = ["TP2", "TP3", "H1", "DV_pressure", "Reservoirs", "Oil_temperature", "Motor_current"]
# Motor_current above 1 A: the compressor runs. Above 5.5 A: it runs under load (about 7 A),
# not offloaded (about 4 A).
MOTOR_ON_A = 1.0
MOTOR_LOAD_A = 5.5
# Features named in the detection.
NUM_STANDING_OUT = 3
# What each channel measures, from the dataset's description. Motor_current is the
# compressor's load signal and DV_pressure its response: it reads zero whenever the
# compressor is loaded.
SENSOR_METADATA = {
    "TP2": {"measures": "pressure at the compressor", "units": "bar", "placement": "compressor outlet"},
    "TP3": {"measures": "pressure at the pneumatic panel", "units": "bar", "placement": "pneumatic panel"},
    "H1": {
        "measures": "pressure drop",
        "units": "bar",
        "placement": "cyclonic separator filter",
        "description": "pressure drop when the cyclonic separator filter discharges",
    },
    "DV_pressure": {
        "measures": "air dryer discharge pressure",
        "units": "bar",
        "placement": "air dryer towers",
        "description": "should read zero whenever the compressor is loaded (Motor_current about 7 A); "
        "rises only when the dryer towers discharge",
    },
    "Reservoirs": {
        "measures": "pressure downstream of the reservoirs",
        "units": "bar",
        "placement": "reservoirs, close to the pneumatic panel",
    },
    "Oil_temperature": {"measures": "compressor oil temperature", "units": "degC", "placement": "compressor"},
    "Motor_current": {
        "measures": "compressor motor current",
        "units": "A",
        "placement": "compressor motor, one phase",
        "description": "the compressor load signal: about 0 A off, 4 A running offloaded, 7 A loaded "
        "(making air), 9 A starting; DV_pressure should follow it",
    },
}
# How a feature reads in a sentence: its noun, then the words for above and below usual.
FEATURE_WORDS = {"level": ("level", "higher", "lower"), "spread": ("swings", "larger", "smaller")}


def read_log(path: str) -> tuple[list[int], dict[str, list[float]]]:
    """Reads a plain or gzipped MetroPT CSV: its epoch-second timestamps, and each channel's values."""
    with gzip.open(path, "rt") if path.endswith(".gz") else open(path) as f:
        rows = list(csv.DictReader(f))
    timestamps = [int(float(row["timestamp"])) for row in rows]
    return timestamps, {channel: [float(row[channel]) for row in rows] for channel in CHANNELS}


def read_scores(path: str) -> list[dict]:
    """Reads od's output: one window per row, with its span in epoch seconds, score and validity."""
    with open(path) as f:
        return [
            {
                "start_timestamp": int(float(row["start_timestamp"])),
                "finish_timestamp": int(float(row["finish_timestamp"])),
                "anomaly_score": float(row["anomaly_score"]),
                "invalid": row["invalid"].strip().lower() == "true",
            }
            for row in csv.DictReader(f)
        ]


def hour_rows(timestamps: list[int], window: dict) -> tuple[int, int]:
    """The rows [first, end) of a window, found by its timestamps so that gaps in the file do not shift it."""
    first = bisect_left(timestamps, window["start_timestamp"])
    return first, bisect_right(timestamps, window["finish_timestamp"], lo=first)


def hour_features(channels: dict[str, list[float]], first: int, end: int) -> dict[str, float]:
    """Each channel's level (mean) and spread (std) over rows [first, end), and how much the compressor runs."""
    features: dict[str, float] = {}
    for channel in CHANNELS:
        values = channels[channel][first:end]
        features[f"{channel} level"] = statistics.fmean(values)
        features[f"{channel} spread"] = statistics.stdev(values) if len(values) > 1 else 0.0
    motor = channels["Motor_current"][first:end]
    features["motor on"] = sum(value > MOTOR_ON_A for value in motor) / len(motor)
    features["under load"] = sum(value > MOTOR_LOAD_A for value in motor) / len(motor)
    return features


def baseline(windows: list[dict], features: list[dict[str, float]]) -> tuple[dict[str, float], dict[str, float]]:
    """The usual hour: each feature's median and interquartile range over the valid hours.

    Raises a ValueError when fewer than 2 hours are valid: the file is too short, or od found no hour it could score.
    """
    valid_features = [features[i] for i, window in enumerate(windows) if not window["invalid"]]
    if len(valid_features) < 2:
        raise ValueError(f"od scored {len(valid_features)} hours of the file; the review needs at least 2 valid hours")
    median, iqr = {}, {}
    for name in valid_features[0]:
        values = [features[name] for features in valid_features]
        median[name] = statistics.median(values)
        q1, _, q3 = statistics.quantiles(values, n=4, method="inclusive")
        iqr[name] = q3 - q1
    return median, iqr


def detection_hour(windows: list[dict]) -> int:
    """The index of the valid window with the highest anomaly score."""
    valid = [i for i, window in enumerate(windows) if not window["invalid"]]
    return max(valid, key=lambda i: windows[i]["anomaly_score"])


def reference_hour(windows: list[dict], features: list[dict[str, float]], median: dict[str, float]) -> int:
    """A typical hour: a valid one scoring at most the median, running and loading closest to the median hour."""
    valid = [i for i, window in enumerate(windows) if not window["invalid"]]
    median_score = statistics.median(windows[i]["anomaly_score"] for i in valid)
    low = [i for i in valid if windows[i]["anomaly_score"] <= median_score]
    return min(
        low,
        key=lambda i: (
            abs(features[i]["motor on"] - median["motor on"]) + abs(features[i]["under load"] - median["under load"])
        ),
    )


def what_stands_out(
    hour: dict[str, float], median: dict[str, float], iqr: dict[str, float]
) -> tuple[list[str], list[str]]:
    """The hour's channel features furthest from the usual hour, as sentences, and the channels they name."""
    z = {
        name: (hour[name] - median[name]) / iqr[name]
        for name in hour
        if name not in ("motor on", "under load") and iqr[name] > 0
    }
    phrases, channels = [], []
    for name in sorted(z, key=lambda name: -abs(z[name]))[:NUM_STANDING_OUT]:
        channel, kind = name.rsplit(" ", 1)
        noun, above, below = FEATURE_WORDS[kind]
        value = z[name]
        size = "far" if abs(value) >= 20 else "much" if abs(value) >= 5 else "somewhat"
        verb = "are" if kind == "spread" else "is"
        phrases.append(
            f"{channel}'s {noun} {verb} {size} {above if value > 0 else below} than usual (robust z {value:+.0f})"
        )
        channels.append(channel)
    return phrases, list(dict.fromkeys(channels))


def build_request(
    request_id: str,
    window: dict,
    reference: dict,
    phrases: list[str],
    channels: list[str],
    hour: dict[str, float],
    median: dict[str, float],
) -> dict:
    """The detection the Interpretation Agent explains: the hour, what stands out, and a typical hour as `normal`."""
    anomaly = (
        "An hour the anomaly detector found unlike most hours of this file. Against the usual hour: "
        f"{'; '.join(phrases)}. The compressor runs {hour['motor on']:.0%} of this hour and is loaded "
        f"{hour['under load']:.0%} of it (usually {median['motor on']:.0%} and {median['under load']:.0%})."
    )
    normal = (
        f"The compressor's usual hour in this file: it runs about {median['motor on']:.0%} of the hour and is "
        f"loaded about {median['under load']:.0%} of it, and DV_pressure stays at zero whenever Motor_current "
        "shows it loaded."
    )
    return detection_request(
        "anomaly",
        window,
        {"anomaly": {"label": "anomaly", "definition": anomaly}, "normal": {"label": "normal", "definition": normal}},
        contributing_channels=channels,
        references={"normal": reference},
        background_state="normal",
        sensor_metadata=SENSOR_METADATA,
        id=request_id,
    )


def hour_records(timestamps: list[int], channels: dict[str, list[float]], first: int, end: int) -> dict:
    """Rows [first, end) as a window in the columnar format, with timestamps in epoch milliseconds."""
    return columnar_records(
        [timestamp * 1000 for timestamp in timestamps[first:end]],
        {channel: channels[channel][first:end] for channel in CHANNELS},
        timestamp_name="time",
    )


def discover(client: ArchetypeAI, project_id: str, args, scores_path: str) -> None:
    """Runs od as batch over the file and downloads its score per hour to scores_path."""
    file_id = get_or_upload_file(client, args.filename)
    blueprint_id = get_or_copy_blueprint(
        client,
        project_id,
        OD_BLUEPRINT_KEY,
        f"{OD_BLUEPRINT_KEY}-w{WINDOW_ROWS}-example",
        overrides={"values": {"window_size": WINDOW_ROWS, "step_size": WINDOW_ROWS}},
    )
    package_id = build_package(client, blueprint_id, f"od_interpretation_{uuid.uuid4().hex[:8]}")
    deployment_id = None
    try:
        deployment_id = deploy(client, package_id, kind="batch")
        session_id = require(client.agents.sessions.create(deployment_id, source=[file_id]), "id")
        session = client.agents.sessions.wait_until_done(session_id, timeout_sec=args.max_run_time_sec)
        if session.get("status") != "completed":
            events = client.agents.sessions.get_events(session_id)
            raise RuntimeError(f"od session {session_id} did not complete: {pformat(events)}")
        results = client.agents.sessions.get_results(session_id).get("data", [])
        if not results:
            raise RuntimeError(f"od session {session_id} completed without a result file")
        filename = require(require(results[0], "data"), "filename")
        assert client.files.local.download(filename, scores_path), f"Could not download od's result {filename}"
        logging.info(f"od scored the file: {filename}")
    finally:
        if deployment_id:
            delete_deployment(client, deployment_id)
        tear_down(client, package_id=package_id)


def interpret(client: ArchetypeAI, project_id: str, request: dict, args) -> dict:
    """Serves the Interpretation Agent, sends it the detection, and returns its answer."""
    blueprint_id = get_or_copy_blueprint(
        client, project_id, INTERPRETATION_BLUEPRINT_KEY, f"{INTERPRETATION_BLUEPRINT_KEY}-example"
    )
    package_id = build_package(client, blueprint_id, f"interpretation_{uuid.uuid4().hex[:8]}")
    deployment_id = None
    try:
        deployment_id = deploy(client, package_id, kind="serving")
        session_id = require(client.agents.sessions.create(deployment_id), "id")
        session = client.agents.sessions.wait_until_running(session_id, timeout_sec=args.max_wait_time_sec)
        if session.get("status") != "running":
            raise RuntimeError(f"Interpretation session is not running: {pformat(session)}")
        return client.agents.sessions.interpret(session_id, request)
    finally:
        if deployment_id:
            delete_deployment(client, deployment_id)
        tear_down(client, package_id=package_id)


def main(args):
    # Create a new client using your unique API key.
    client = ArchetypeAI(args.api_key, api_endpoint=args.api_endpoint)
    project_id = get_or_create_project(client)
    timestamps, channels = read_log(args.filename)

    # 1. Discover: od's score for every hour of the file.
    with tempfile.TemporaryDirectory() as scratch_dir:
        scores_path = os.path.join(scratch_dir, "od_scores.csv")
        discover(client, project_id, args, scores_path)
        windows = read_scores(scores_path)

    # 2. Review: the top hour, a typical hour, and what stands out in the top hour.
    spans = [hour_rows(timestamps, window) for window in windows]
    features = [hour_features(channels, first, end) for first, end in spans]
    median, iqr = baseline(windows, features)
    top = detection_hour(windows)
    typical = reference_hour(windows, features, median)
    phrases, contributing = what_stands_out(features[top], median, iqr)
    logging.info(
        f"{sum(not w['invalid'] for w in windows)} hours scored, "
        f"{sum(w['anomaly_score'] > 1.5 for w in windows if not w['invalid'])} over 1.5. "
        f"Top hour starts at {windows[top]['start_timestamp']} (score {windows[top]['anomaly_score']:.2f}); "
        f"typical hour at {windows[typical]['start_timestamp']}."
    )
    for phrase in phrases:
        logging.info(f"  {phrase}")
    request = build_request(
        f"metropt_hour_{windows[top]['start_timestamp']}",
        hour_records(timestamps, channels, *spans[top]),
        hour_records(timestamps, channels, *spans[typical]),
        phrases,
        contributing,
        features[top],
        median,
    )

    # 3. Interpret: the Interpretation Agent explains the top hour against the typical one.
    answer = interpret(client, project_id, request, args)
    data = (answer.get("response") or {}).get("data", {})
    logging.info(f"Interpretation of {data.get('id')} ({answer.get('query_response_time_ms')} ms):")
    logging.info(data.get("text"))
    if args.verbose:
        logging.info(f"Response: {pformat(answer.get('response'))}")


if __name__ == "__main__":
    parser = ArgParser()
    parser.add_argument("--filename", default="example_data/od_metropt/metropt_compressor_2020-07.csv.gz", type=str)
    parser.add_argument("--max_run_time_sec", default=-1.0, type=float, help="Wait for od's batch run")
    parser.add_argument("--max_wait_time_sec", default=300.0, type=float, help="Wait for the serving session to run")
    parser.add_argument("--verbose", action="store_true", help="Print the full answer, usage included")
    args = parser.parse_args(configure_logging=True)

    main(args)
