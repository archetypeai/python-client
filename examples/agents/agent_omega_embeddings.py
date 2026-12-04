# An example that runs the Omega encoder on sensor data using the canonical
# `omega-embeddings` blueprint: it slides a window over the file and turns each
# window of each data column into a 768-value Omega embedding.
#
# Lifecycle: blueprints -> packages -> deployments -> sessions
#   copy the blueprint into your project with your window and step, build a package,
#   deploy it as batch, run a session over your file, then download and read the embeddings.
#
# Default input is example_data/osm_quick_start_volve_f14_log.csv (a drilling log with
# nine numeric channels). Pass --filename for your own data: a timestamp column first,
# then the numeric channels. The result is one JSONL file with one row per window:
# `start_timestamp` and `finish_timestamp` span the window, and each data column holds
# its embedding. Only full windows are emitted, so a file shorter than --window_size
# rows has no embeddings.
# usage:
#   python -m examples.agents.agent_omega_embeddings --api_key=<YOUR_API_KEY>
import json
import logging
import os
import tempfile
import uuid

from archetypeai import ArchetypeAI, ArgParser

from examples.agents.common import (
    build_package,
    deploy,
    get_or_copy_blueprint,
    get_or_create_project,
    get_or_upload_file,
    require,
    run_batch_session,
    tear_down,
)

# Canonical Omega encoder blueprint.
OMEGA_EMBEDDINGS_BLUEPRINT_KEY = "omega-embeddings"


def read_embeddings(client: ArchetypeAI, session_id: str) -> list[dict]:
    """Downloads a completed session's JSONL result and returns its rows, one per window."""
    windows = []
    with tempfile.TemporaryDirectory() as scratch_dir:
        for result in client.agents.sessions.get_results(session_id).get("data", []):
            filename = require(require(result, "data"), "filename")
            local = os.path.join(scratch_dir, os.path.basename(filename))
            assert client.files.local.download(filename, local), f"Could not download result {filename}"
            with open(local) as f:
                windows.extend(json.loads(line) for line in f if line.strip())
    return windows


def log_embeddings(windows: list[dict], verbose: bool) -> None:
    """Logs each window's span and the length of each column's embedding, or the full rows with verbose."""
    logging.info(f"Read {len(windows)} windows")
    for window in windows:
        if verbose:
            logging.info(json.dumps(window))
            continue
        sizes = {key: len(value) for key, value in window.items() if isinstance(value, list)}
        span = f"{window.get('start_timestamp')} - {window.get('finish_timestamp')}"
        logging.info(f"  {span}: {sizes}")


def main(args):
    # Create a new client using your unique API key.
    client = ArchetypeAI(args.api_key, api_endpoint=args.api_endpoint)

    # Use the sensor log if it is already on the platform, otherwise upload it.
    file_id = get_or_upload_file(client, args.filename)

    # Copy the blueprint into the examples project once, with windows of --window_size
    # rows that advance by --step_size rows. The copy's key names both, so other values
    # make another copy. It is then packaged and deployed as batch.
    reference = args.blueprint_id or OMEGA_EMBEDDINGS_BLUEPRINT_KEY
    logging.info(f"Using blueprint: {reference}")
    project_id = get_or_create_project(client)
    blueprint_id = get_or_copy_blueprint(
        client,
        project_id,
        reference,
        f"{reference}-w{args.window_size}-s{args.step_size}-example",
        overrides={"values": {"window_size": args.window_size, "step_size": args.step_size}},
    )
    package_id = build_package(client, blueprint_id, args.name or f"omega_embeddings_example_{uuid.uuid4().hex[:8]}")

    # Run one session over the file and read its embeddings before deleting the run.
    deployment_id = None
    session_ids = []
    try:
        deployment_id = deploy(client, package_id, kind="batch")
        session_id = run_batch_session(client, deployment_id, [file_id], args.max_run_time_sec)
        session_ids.append(session_id)
        if client.agents.sessions.get(session_id).get("status") == "completed":
            log_embeddings(read_embeddings(client, session_id), args.verbose)
    finally:
        tear_down(client, session_ids, deployment_id, package_id)


if __name__ == "__main__":
    parser = ArgParser()
    parser.add_argument(
        "--blueprint_id", default="", type=str, help=f"Overrides the {OMEGA_EMBEDDINGS_BLUEPRINT_KEY} blueprint"
    )
    parser.add_argument("--name", default="", type=str, help="Friendly name for the built package")
    parser.add_argument("--filename", default="example_data/osm_quick_start_volve_f14_log.csv", type=str)
    parser.add_argument("--window_size", default=1024, type=int, help="Rows per embedding: Omega's native 1024")
    parser.add_argument("--step_size", default=1024, type=int, help="Rows between windows: less than window overlaps")
    parser.add_argument("--max_run_time_sec", default=-1.0, type=float)
    parser.add_argument("--verbose", action="store_true", help="Print each full window, embeddings included")
    args = parser.parse_args(configure_logging=True)

    main(args)
