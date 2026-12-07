import json
from unittest import mock

import pytest
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from archetypeai import ArchetypeAI, columnar_records, detection_request
from archetypeai._errors import ApiError


def test_client_init():
    client = ArchetypeAI("fake_api_key")
    assert client


def test_agents_api_init():
    client = ArchetypeAI("fake_api_key")
    assert client.projects
    assert client.agents.blueprints
    assert client.agents.packages
    assert client.agents.deployments
    assert client.agents.sessions
    assert callable(client.agents.blueprints.copy)
    assert callable(client.agents.deployments.create)
    assert callable(client.agents.sessions.create)
    assert not hasattr(client.agents, "bundles")
    assert not hasattr(client.agents, "instances")


def test_client_default_endpoint():
    assert ArchetypeAI.get_default_endpoint() == "https://platform.u1.archetypeai.app/api"


@pytest.mark.parametrize(
    "api, subpath, expected",
    [
        ("files", "files/info", "https://platform.example.com/api/files/info"),
        ("agents", "agents/blueprints", "https://platform.example.com/api/agents/blueprints"),
        ("projects", "projects", "https://platform.example.com/api/projects"),
        ("lens", "lens/sessions/create", "https://platform.example.com/api/lens/sessions/create"),
    ],
)
def test_client_endpoints_under_api_root(api, subpath, expected):
    client = ArchetypeAI("fake_api_key", api_endpoint="https://platform.example.com/api")
    module = client._lens if api == "lens" else getattr(client, api)
    assert module._get_endpoint(module.api_endpoint, subpath) == expected


def test_get_file_type_parquet():
    files = ArchetypeAI("fake_api_key").files.local
    assert files.get_file_type("data.parquet") == "application/vnd.apache.parquet"
    assert files.get_file_type("DATA.PARQUET") == "application/vnd.apache.parquet"
    with pytest.raises(ValueError, match="Unsupported file type: .bin"):
        files.get_file_type("x.bin")


def test_get_file_type_documents_and_graphics():
    files = ArchetypeAI("fake_api_key").files.local
    assert files.get_file_type("report.md") == "text/markdown"
    assert files.get_file_type("README.markdown") == "text/markdown"
    assert files.get_file_type("page.html") == "text/html"
    assert files.get_file_type("PAGE.HTM") == "text/html"
    assert files.get_file_type("chart.svg") == "image/svg+xml"
    assert files.get_file_type("anim.gif") == "image/gif"
    assert files.get_file_type("doc.pdf") == "application/pdf"


def test_get_file_type_tsv():
    files = ArchetypeAI("fake_api_key").files.local
    assert files.get_file_type("data.tsv") == "text/tab-separated-values"
    assert files.get_file_type("DATA.TSV") == "text/tab-separated-values"


def test_get_file_type_ndjson():
    files = ArchetypeAI("fake_api_key").files.local
    assert files.get_file_type("events.ndjson") == "application/x-ndjson"
    assert files.get_file_type("EVENTS.NDJSON") == "application/x-ndjson"


# Every extension the platform accepts for upload.
PLATFORM_EXTENSIONS = [
    "jpg",
    "jpeg",
    "png",
    "csv",
    "tsv",
    "jsonl",
    "ndjson",
    "json",
    "mp4",
    "txt",
    "parquet",
    "md",
    "markdown",
    "html",
    "htm",
    "svg",
    "gif",
    "pdf",
]


@pytest.mark.parametrize("ext", PLATFORM_EXTENSIONS)
def test_get_file_type_accepts_all_platform_types(ext):
    files = ArchetypeAI("fake_api_key").files.local
    assert files.get_file_type(f"file.{ext}")


def test_client_lens_deprecated():
    client = ArchetypeAI("fake_api_key")
    with pytest.warns(FutureWarning, match="lens API is deprecated"):
        assert client.lens.sessions


def test_client_removed_apis():
    client = ArchetypeAI("fake_api_key")
    for name in ("capabilities", "messaging", "sensors", "kafka"):
        assert not hasattr(client, name)
    assert not hasattr(client.files, "s3")


def _agents_client() -> ArchetypeAI:
    return ArchetypeAI("fake_api_key", api_endpoint="https://platform.example.com/api")


def _ok_response() -> mock.MagicMock:
    response = mock.MagicMock(status_code=200)
    response.json.return_value = {}
    return response


def _client_headers_sent(client: ArchetypeAI) -> list[str | None]:
    with (
        mock.patch("archetypeai._base.requests.get", return_value=_ok_response()) as get,
        mock.patch("archetypeai._agents.requests.post", return_value=_ok_response()) as post,
    ):
        client.files.local.get_info()
        client.projects.list()
        client.agents.blueprints.list()
        client.agents.sessions.query("ses_1", {"text": "hi"})
    calls = [*get.call_args_list, *post.call_args_list]
    return [call.kwargs["headers"].get("X-Atai-Client") for call in calls]


def test_client_sends_sdk_header_by_default():
    assert _client_headers_sent(_agents_client()) == ["sdk", "sdk", "sdk", "sdk"]


def test_client_header_override():
    client = ArchetypeAI("fake_api_key", api_endpoint="https://platform.example.com/api", client="agent_skills")
    assert _client_headers_sent(client) == ["agent_skills"] * 4


def test_lens_socket_sends_client_header():
    sessions = ArchetypeAI("fake_api_key", client="agent_skills")._lens.sessions
    with mock.patch("archetypeai._lens.LensSessionSocket") as socket:
        assert sessions.connect("ses_1", "wss://platform.example.com/lens")
    header = socket.call_args.args[1]
    assert header["X-Atai-Client"] == "agent_skills"
    assert header["Authorization"] == "Bearer fake_api_key"


def test_lens_sse_consumer_sends_client_header():
    sessions = ArchetypeAI("fake_api_key", client="agent_skills")._lens.sessions
    with mock.patch("archetypeai._lens.ServerSideEventsReader") as reader:
        sessions.create_sse_consumer("ses_1")
    assert reader.call_args.args[1]["X-Atai-Client"] == "agent_skills"


def test_packages_create_payload():
    packages = _agents_client().agents.packages
    with mock.patch.object(packages, "post_json", return_value={"id": "pkg_1"}) as post:
        packages.create("blp_1", description="demo")
    post.assert_called_once_with(
        "https://platform.example.com/api/agents/packages",
        {"blueprint_ids": ["blp_1"], "target": {"kind": "platform"}, "description": "demo"},
    )


def test_packages_create_sends_name():
    packages = _agents_client().agents.packages
    with mock.patch.object(packages, "post_json", return_value={"id": "pkg_1"}) as post:
        packages.create("blp_1", name="Pump line 3")
    post.assert_called_once_with(
        "https://platform.example.com/api/agents/packages",
        {"blueprint_ids": ["blp_1"], "target": {"kind": "platform"}, "description": "", "name": "Pump line 3"},
    )


def test_packages_list_drops_unset_params():
    packages = _agents_client().agents.packages
    with mock.patch.object(packages, "requests_get", return_value={"data": []}) as get:
        packages.list(limit=10, project_id="none")
    get.assert_called_once_with(
        "https://platform.example.com/api/agents/packages", params={"limit": 10, "project_id": "none"}
    )


def test_packages_list_sends_query():
    packages = _agents_client().agents.packages
    with mock.patch.object(packages, "requests_get", return_value={"data": []}) as get:
        packages.list(query="pump")
    get.assert_called_once_with("https://platform.example.com/api/agents/packages", params={"query": "pump"})


def test_deployments_list_filters_by_package():
    deployments = _agents_client().agents.deployments
    with mock.patch.object(deployments, "requests_get", return_value={"data": []}) as get:
        deployments.list(package_id="pkg_1")
    get.assert_called_once_with("https://platform.example.com/api/agents/deployments", params={"package_id": "pkg_1"})


def test_packages_wait_until_ready_returns_on_failed():
    packages = _agents_client().agents.packages
    statuses = iter([{"status": "building"}, {"status": "failed"}])
    with mock.patch.object(packages, "get", side_effect=lambda _id: next(statuses)):
        assert packages.wait_until_ready("pkg_1", poll_interval_sec=0)["status"] == "failed"


def test_blueprints_copy_payload():
    blueprints = _agents_client().agents.blueprints
    with mock.patch.object(blueprints, "post_json", return_value={"id": "blp_2"}) as post:
        blueprints.copy("osm", project_id="prj_1", blueprint_key="osm-copy")
    post.assert_called_once_with(
        "https://platform.example.com/api/agents/blueprints/osm/copy",
        {"project_id": "prj_1", "blueprint_key": "osm-copy"},
    )


def test_blueprints_copy_payload_with_overrides():
    blueprints = _agents_client().agents.blueprints
    with mock.patch.object(blueprints, "post_json", return_value={"id": "blp_2"}) as post:
        blueprints.copy("od", project_id="prj_1", blueprint_key="od-copy", overrides={"values": {"window_size": 360}})
    post.assert_called_once_with(
        "https://platform.example.com/api/agents/blueprints/od/copy",
        {"project_id": "prj_1", "blueprint_key": "od-copy", "overrides": {"values": {"window_size": 360}}},
    )


def test_blueprints_create_payload():
    blueprints = _agents_client().agents.blueprints
    with mock.patch.object(blueprints, "post_json", return_value={"id": "blp_2"}) as post:
        blueprints.create("osm-mine", document={"name": "osm"}, project_id="prj_1")
    post.assert_called_once_with(
        "https://platform.example.com/api/agents/blueprints",
        {"blueprint_key": "osm-mine", "document": {"name": "osm"}, "project_id": "prj_1"},
    )


def test_blueprints_get_resolves_key_in_project():
    blueprints = _agents_client().agents.blueprints
    with mock.patch.object(blueprints, "requests_get", return_value={"id": "blp_2"}) as get:
        blueprints.get("osm-copy", project_id="prj_1")
    get.assert_called_once_with(
        "https://platform.example.com/api/agents/blueprints/osm-copy", params={"project_id": "prj_1"}
    )


def test_projects_create_and_update_payloads():
    projects = _agents_client().projects
    with mock.patch.object(projects, "post_json", return_value={"id": "prj_1"}) as post:
        projects.create("Pump line 3")
    post.assert_called_once_with(
        "https://platform.example.com/api/projects", {"name": "Pump line 3", "description": ""}
    )
    with mock.patch.object(projects, "patch_json", return_value={"id": "prj_1"}) as patch:
        projects.update("prj_1", description="Vibration")
    patch.assert_called_once_with("https://platform.example.com/api/projects/prj_1", {"description": "Vibration"})


def test_projects_update_sends_patch():
    projects = _agents_client().projects
    with mock.patch("archetypeai._agents.requests.patch", return_value=_response(200, {"id": "prj_1"})) as patch:
        assert projects.update("prj_1", name="Renamed") == {"id": "prj_1"}
    assert patch.call_args.args[0] == "https://platform.example.com/api/projects/prj_1"
    assert patch.call_args.kwargs["data"] == '{"name": "Renamed"}'


def test_deployments_create_payload():
    deployments = _agents_client().agents.deployments
    with mock.patch.object(deployments, "post_json", return_value={"id": "dpl_1"}) as post:
        deployments.create("pkg_1", kind="serving")
    post.assert_called_once_with(
        "https://platform.example.com/api/agents/deployments", {"package_id": "pkg_1", "kind": "serving"}
    )


def test_deployments_wait_until_ready_stops_on_ready_and_ended():
    deployments = _agents_client().agents.deployments
    for final in ("ready", "stopped", "failed"):
        statuses = iter([{"status": "deploying"}, {"status": final}])
        with mock.patch.object(deployments, "get", side_effect=lambda _id, s=statuses: next(s)):
            assert deployments.wait_until_ready("dpl_1", poll_interval_sec=0)["status"] == final


def test_sessions_create_batch_payload():
    sessions = _agents_client().agents.sessions
    with mock.patch.object(sessions, "post_json", return_value={"id": "ses_1"}) as post:
        sessions.create("dpl_1", source=["file_1"], sink="out.csv")
    post.assert_called_once_with(
        "https://platform.example.com/api/agents/sessions",
        {
            "deployment_id": "dpl_1",
            "connectors": {"source": [{"type": "file", "id": "file_1"}], "sink": {"type": "file", "id": "out.csv"}},
        },
    )


def test_sessions_create_serving_sends_no_connectors():
    sessions = _agents_client().agents.sessions
    with mock.patch.object(sessions, "post_json", return_value={"id": "ses_1"}) as post:
        sessions.create("dpl_1")
    post.assert_called_once_with("https://platform.example.com/api/agents/sessions", {"deployment_id": "dpl_1"})


def test_sessions_create_sends_transport_only_when_given():
    sessions = _agents_client().agents.sessions
    with mock.patch.object(sessions, "post_json", return_value={"id": "ses_1"}) as post:
        sessions.create("dpl_1", transport="stream")
        sessions.create("dpl_1")
    assert [call.args[1] for call in post.call_args_list] == [
        {"deployment_id": "dpl_1", "transport": "stream"},
        {"deployment_id": "dpl_1"},
    ]


def test_sessions_wait_until_running_stops_on_running_and_failed():
    sessions = _agents_client().agents.sessions
    for final in ("running", "failed"):
        statuses = iter([{"status": "pending"}, {"status": final}])
        with mock.patch.object(sessions, "get", side_effect=lambda _id, s=statuses: next(s)):
            assert sessions.wait_until_running("ses_1", poll_interval_sec=0)["status"] == final


def test_sessions_wait_until_done_refuses_serving_session():
    sessions = _agents_client().agents.sessions
    with (
        mock.patch.object(sessions, "get", return_value={"kind": "serving", "status": "running"}),
        pytest.raises(ValueError, match="wait_until_running"),
    ):
        sessions.wait_until_done("ses_1", poll_interval_sec=0)


def test_sessions_wait_until_done_polls_batch_session():
    sessions = _agents_client().agents.sessions
    statuses = iter([{"kind": "batch", "status": "running"}, {"kind": "batch", "status": "completed"}])
    with mock.patch.object(sessions, "get", side_effect=lambda _id: next(statuses)):
        assert sessions.wait_until_done("ses_1", poll_interval_sec=0)["status"] == "completed"


def _response(status: int, body: dict, headers: dict | None = None) -> mock.MagicMock:
    response = mock.MagicMock(status_code=status, headers=headers or {})
    response.json.return_value = body
    return response


def test_sessions_query_returns_answer():
    sessions = _agents_client().agents.sessions
    with mock.patch("archetypeai._agents.requests.post", return_value=_response(200, {"status": "completed"})) as post:
        assert sessions.query("ses_1", {"query": "hi"}) == {"status": "completed"}
    assert post.call_args.args[0] == "https://platform.example.com/api/agents/sessions/ses_1/query"
    assert post.call_args.kwargs["data"] == '{"query": "hi"}'


def test_sessions_query_retries_busy_agent_after_retry_after(no_wait):
    sessions = _agents_client().agents.sessions
    responses = [_response(429, {}, {"Retry-After": "3"}), _response(503, {}), _response(200, {"status": "completed"})]
    with mock.patch("archetypeai._agents.requests.post", side_effect=responses) as post:
        assert sessions.query("ses_1", {})["status"] == "completed"
    assert post.call_count == 3
    assert _sleeps(no_wait) == [3.0, 2.0]


def test_sessions_query_gives_up_after_max_retries():
    sessions = _agents_client().agents.sessions
    unavailable = _response(503, {"errors": [{"code": "unavailable"}]})
    with (
        mock.patch("archetypeai._agents.requests.post", return_value=unavailable) as post,
        mock.patch("archetypeai._base.time.sleep"),
        pytest.raises(ApiError) as error,
    ):
        sessions.query("ses_1", {}, max_retries=2)
    assert post.call_count == 3
    assert error.value.validate_error_code_exists("unavailable")


def test_sessions_query_does_not_retry_timeout():
    sessions = _agents_client().agents.sessions
    timeout = _response(504, {"errors": [{"code": "query_timeout"}]})
    with mock.patch("archetypeai._agents.requests.post", return_value=timeout) as post, pytest.raises(ApiError):
        sessions.query("ses_1", {})
    assert post.call_count == 1


def _window() -> dict:
    return {
        "format": "columnar",
        "schema": {
            "timestamp": {"name": "timestamp", "ty": "epoch_ms"},
            "variates": [{"name": "airflow", "dtype": "f32"}],
        },
        "timestamps": [0, 1000],
        "data": {"airflow": [2.0, 1.0]},
    }


def _captured_detection() -> dict:
    """A detection document as a capture agent writes it."""
    return {
        "id": "data-7@0",
        "origin": {"input": "direct_query", "request_id": "data-7", "start": 0, "end": 1000},
        "detection": {"predicted_state": "filter_restriction", "confidence": 0.82, "window": _window()},
        "context": {
            "state_definitions": {
                "normal": {"definition": "the fan delivers its air"},
                "filter_restriction": {"definition": "the air path is restricted"},
            },
            "references": {"normal": _window()},
            "background_state": "normal",
        },
    }


def _interpret_body(**settings) -> dict:
    sessions = _agents_client().agents.sessions
    with mock.patch("archetypeai._agents.requests.post", return_value=_response(200, {"status": "completed"})) as post:
        assert sessions.interpret("ses_1", _captured_detection(), **settings) == {"status": "completed"}
    assert post.call_args.args[0] == "https://platform.example.com/api/agents/sessions/ses_1/query"
    return json.loads(post.call_args.kwargs["data"])


def test_sessions_interpret_wraps_the_request_document():
    assert _interpret_body() == {"request": _captured_detection()}


def test_sessions_interpret_sends_only_given_settings():
    body = _interpret_body(max_new_tokens=256, temperature=0.0)
    assert body == {"request": _captured_detection(), "max_new_tokens": 256, "temperature": 0.0}
    body = _interpret_body(max_wait_time_sec=20.0)
    assert body == {"request": _captured_detection(), "max_wait_time_sec": 20.0}


def test_sessions_interpret_forwards_a_captured_detection_unchanged():
    document = _captured_detection()
    assert _interpret_body()["request"] == document
    assert document == _captured_detection()


def test_sessions_interpret_retries_a_busy_agent():
    sessions = _agents_client().agents.sessions
    responses = [_response(429, {}), _response(200, {"status": "completed"})]
    with (
        mock.patch("archetypeai._agents.requests.post", side_effect=responses) as post,
        mock.patch("archetypeai._base.time.sleep"),
    ):
        assert sessions.interpret("ses_1", _captured_detection())["status"] == "completed"
    assert post.call_count == 2
    with (
        mock.patch("archetypeai._agents.requests.post", return_value=_response(400, {"errors": [{"code": "x"}]})),
        pytest.raises(ApiError),
    ):
        sessions.interpret("ses_1", _captured_detection())


def test_columnar_records_builds_the_columnar_format():
    records = columnar_records([0, 1000, 2000], {"speed": [1.0, 1.0, 1.0], "airflow": [2, 1, 0.5]})
    assert records == {
        "format": "columnar",
        "schema": {
            "timestamp": {"name": "timestamp", "ty": "epoch_ms"},
            "variates": [{"name": "speed", "dtype": "f32"}, {"name": "airflow", "dtype": "f32"}],
        },
        "timestamps": [0, 1000, 2000],
        "data": {"speed": [1.0, 1.0, 1.0], "airflow": [2.0, 1.0, 0.5]},
    }
    plain = columnar_records([0, 1], {"x": [0.0, 1.0]}, timestamp_type="plain", timestamp_name="step")
    assert plain["schema"]["timestamp"] == {"name": "step", "ty": "plain"}


def test_columnar_records_encodes_non_finite_values():
    records = columnar_records(
        [0, 1, 2, 3], {"x": [float("nan"), float("inf"), float("-inf"), None]}, timestamp_type="plain"
    )
    assert records["data"] == {"x": [None, "inf", "-inf", None]}
    # The body interpret posts stays valid JSON.
    json.dumps(records, allow_nan=False)


def test_columnar_records_refuses_ragged_channels():
    with pytest.raises(ValueError, match="airflow"):
        columnar_records([0, 1000], {"speed": [1.0, 1.0], "airflow": [2.0]})
    with pytest.raises(ValueError):
        columnar_records([0, 1000], {})


def test_detection_request_builds_a_minimal_document():
    document = detection_request(
        "filter_restriction",
        _window(),
        {"normal": "the fan delivers its air", "filter_restriction": "the air path is restricted"},
    )
    assert document == {
        "detection": {"predicted_state": "filter_restriction", "window": _window()},
        "context": {
            "state_definitions": {
                "normal": {"definition": "the fan delivers its air"},
                "filter_restriction": {"definition": "the air path is restricted"},
            }
        },
    }


def test_detection_request_includes_optional_fields():
    document = detection_request(
        "filter_restriction",
        _window(),
        {
            "normal": {"definition": "the fan delivers its air"},
            "filter_restriction": {"definition": "the air path is restricted", "label": "Filter restriction"},
        },
        confidence=0.82,
        evidence_timestamps=[1000],
        contributing_channels=["airflow"],
        references={"normal": _window()},
        background_state="normal",
        sensor_metadata={"airflow": {"measures": "discharge airflow", "units": "CFM"}},
        id="data-7@0",
        origin={"input": "direct_query"},
    )
    assert document == {
        "id": "data-7@0",
        "origin": {"input": "direct_query"},
        "detection": {
            "predicted_state": "filter_restriction",
            "confidence": 0.82,
            "window": _window(),
            "evidence_timestamps": [1000],
            "contributing_channels": ["airflow"],
        },
        "context": {
            "sensor_metadata": {"airflow": {"measures": "discharge airflow", "units": "CFM"}},
            "state_definitions": {
                "normal": {"definition": "the fan delivers its air"},
                "filter_restriction": {"definition": "the air path is restricted", "label": "Filter restriction"},
            },
            "references": {"normal": _window()},
            "background_state": "normal",
        },
    }


# Request errors, retries and timeouts.


def _non_json_response(status: int, text: str) -> mock.MagicMock:
    response = mock.MagicMock(status_code=status, headers={}, text=text)
    response.json.side_effect = ValueError("not JSON")
    return response


def _never_sent_error() -> requests.ConnectionError:
    refused = NewConnectionError(None, "Failed to establish a new connection: [Errno 61] Connection refused")
    return requests.ConnectionError(MaxRetryError(None, "/api/projects", refused))


def _sleeps(sleep: mock.MagicMock) -> list[float]:
    return [c.args[0] for c in sleep.call_args_list]


@pytest.fixture
def no_wait():
    """Patches out the waits between attempts and their jitter, and yields the sleep mock."""
    with mock.patch("time.sleep") as sleep, mock.patch("random.uniform", return_value=0.0):
        yield sleep


def test_error_404_carries_status_and_code():
    body = {"errors": [{"code": "not_found", "message": "Session not found", "error_uid": "err-1"}]}
    with (
        mock.patch("archetypeai._base.requests.get", return_value=_response(404, body)) as get,
        pytest.raises(ApiError) as error,
    ):
        _agents_client().agents.sessions.get("ses_1")
    assert error.value.status_code == 404
    assert error.value.code == "not_found"
    assert error.value.error_uid == "err-1"
    assert get.call_count == 1


def test_error_422_raises_api_error_without_retry(no_wait):
    invalid = _response(422, {"errors": [{"code": "invalid_request"}]})
    with (
        mock.patch("archetypeai._base.requests.get", return_value=invalid) as get,
        pytest.raises(ApiError) as error,
    ):
        _agents_client().agents.sessions.get("ses_1")
    assert error.value.status_code == 422
    assert get.call_count == 1


def test_error_409_not_retried(no_wait):
    conflict = _response(409, {"errors": [{"code": "already_ended"}]})
    with (
        mock.patch("archetypeai._base.requests.post", return_value=conflict) as post,
        pytest.raises(ApiError) as error,
    ):
        _agents_client().agents.sessions.cancel("ses_1")
    assert error.value.status_code == 409
    assert post.call_count == 1


def test_error_non_json_body_kept(no_wait):
    client = ArchetypeAI("fake_api_key", api_endpoint="https://platform.example.com/api", num_retries=1)
    bad_gateway = _non_json_response(502, "upstream connect error or disconnect/reset before headers")
    with mock.patch("archetypeai._base.requests.get", return_value=bad_gateway), pytest.raises(ApiError) as error:
        client.agents.sessions.get("ses_1")
    assert error.value.status_code == 502
    assert "upstream connect error" in str(error.value)


def test_error_after_exhausted_retries_is_api_error_and_value_error(no_wait):
    unavailable = _response(503, {"errors": [{"code": "unavailable"}]})
    with (
        mock.patch("archetypeai._base.requests.get", return_value=unavailable) as get,
        pytest.raises(ApiError) as error,
    ):
        _agents_client().agents.sessions.get("ses_1")
    assert get.call_count == 3
    assert error.value.status_code == 503
    assert isinstance(error.value, ValueError)


def test_patch_error_carries_status(no_wait):
    conflict = _response(409, {"errors": [{"code": "name_taken"}]})
    with (
        mock.patch("archetypeai._agents.requests.patch", return_value=conflict) as patch,
        pytest.raises(ApiError) as error,
    ):
        _agents_client().projects.update("prj_1", name="Taken")
    assert error.value.status_code == 409
    assert patch.call_count == 1


def test_query_error_carries_status(no_wait):
    timeout = _response(504, {"errors": [{"code": "query_timeout"}]})
    with mock.patch("archetypeai._agents.requests.post", return_value=timeout), pytest.raises(ApiError) as error:
        _agents_client().agents.sessions.query("ses_1", {})
    assert error.value.status_code == 504
    assert error.value.may_have_succeeded is True


def test_download_404_raises_api_error(tmp_path):
    not_found = _response(404, {"errors": [{"code": "not_found"}]})
    files = _agents_client().files.local
    with mock.patch("archetypeai._base.requests.get", return_value=not_found), pytest.raises(ApiError) as error:
        files.download("missing.csv", str(tmp_path / "missing.csv"))
    assert error.value.status_code == 404
    assert not (tmp_path / "missing.csv").exists()


def test_post_not_retried_on_500_and_may_have_succeeded(no_wait):
    internal = _response(500, {"errors": [{"code": "internal"}]})
    with (
        mock.patch("archetypeai._base.requests.post", return_value=internal) as post,
        pytest.raises(ApiError) as error,
    ):
        _agents_client().projects.create("vibration")
    assert post.call_count == 1
    assert error.value.status_code == 500
    assert error.value.may_have_succeeded is True
    assert "may have been applied" in str(error.value)


def test_post_not_retried_on_429_without_retry_after(no_wait):
    quota = _response(429, {"errors": [{"code": "session_limit_reached"}]})
    with (
        mock.patch("archetypeai._base.requests.post", return_value=quota) as post,
        pytest.raises(ApiError) as error,
    ):
        _agents_client().agents.sessions.create("dpl_1")
    assert post.call_count == 1
    assert error.value.status_code == 429
    assert error.value.may_have_succeeded is False


def test_post_retried_on_503_with_retry_after(no_wait):
    responses = [
        _response(503, {"errors": [{"code": "draining"}]}, {"Retry-After": "2"}),
        _response(201, {"id": "prj_1"}),
    ]
    with mock.patch("archetypeai._base.requests.post", side_effect=responses) as post:
        assert _agents_client().projects.create("vibration") == {"id": "prj_1"}
    assert post.call_count == 2
    assert _sleeps(no_wait) == [2.0]


def test_post_refused_with_retry_after_until_last_attempt_did_not_succeed(no_wait):
    draining = _response(503, {"errors": [{"code": "draining"}]}, {"Retry-After": "1"})
    with (
        mock.patch("archetypeai._base.requests.post", return_value=draining) as post,
        pytest.raises(ApiError) as error,
    ):
        _agents_client().projects.create("vibration")
    assert post.call_count == 3
    assert error.value.may_have_succeeded is False


def test_get_retried_on_502_with_backoff(no_wait):
    responses = [_response(502, {}), _response(502, {}), _response(200, {"id": "ses_1"})]
    with mock.patch("archetypeai._base.requests.get", side_effect=responses) as get:
        assert _agents_client().agents.sessions.get("ses_1") == {"id": "ses_1"}
    assert get.call_count == 3
    assert _sleeps(no_wait) == [1.0, 2.0]


def test_delete_retried_on_503(no_wait):
    responses = [_response(503, {}), _response(204, {})]
    with mock.patch("archetypeai._base.requests.delete", side_effect=responses) as delete:
        _agents_client().agents.sessions.delete("ses_1")
    assert delete.call_count == 2


def test_idempotent_post_retried_on_500(no_wait):
    from archetypeai._direct_upload import _generate_upload_urls

    responses = [_response(500, {}), _response(200, {"parts": [{"part_number": 1, "url": "https://s3/1"}]})]
    with mock.patch("archetypeai._base.requests.post", side_effect=responses) as post:
        assert _generate_upload_urls(_agents_client().files.local, "upl_1", [1])["parts"][0]["part_number"] == 1
    assert post.call_count == 2


def test_retry_after_capped_at_30s(no_wait):
    responses = [_response(429, {}, {"Retry-After": "120"}), _response(200, {"id": "ses_1"})]
    with mock.patch("archetypeai._base.requests.get", side_effect=responses):
        _agents_client().agents.sessions.get("ses_1")
    assert _sleeps(no_wait) == [30.0]


def test_client_forwards_options_to_sub_apis():
    client = ArchetypeAI("fake_api_key", num_retries=7, request_timeout_sec=5)
    apis = [
        client,
        client.files,
        client.files.local,
        client.projects,
        client.agents,
        client.agents.sessions,
        client.agents.blueprints,
    ]
    assert [(api.num_retries, api.request_timeout_sec) for api in apis] == [(7, 5)] * len(apis)


def test_get_and_delete_use_default_timeout():
    sessions = _agents_client().agents.sessions
    with (
        mock.patch("archetypeai._base.requests.get", return_value=_ok_response()) as get,
        mock.patch("archetypeai._base.requests.delete", return_value=_ok_response()) as delete,
    ):
        sessions.get("ses_1")
        sessions.delete("ses_1")
    assert get.call_args.kwargs.get("timeout") == (10, 130)
    assert delete.call_args.kwargs.get("timeout") == (10, 130)


def test_request_timeout_none_disables_timeout():
    client = ArchetypeAI("fake_api_key", api_endpoint="https://platform.example.com/api", request_timeout_sec=None)
    with mock.patch("archetypeai._base.requests.get", return_value=_ok_response()) as get:
        client.agents.sessions.get("ses_1")
    assert "timeout" in get.call_args.kwargs
    assert get.call_args.kwargs["timeout"] is None


def test_get_retries_read_timeout(no_wait):
    effects = [requests.ReadTimeout("read timed out"), _response(200, {"id": "ses_1"})]
    with mock.patch("archetypeai._base.requests.get", side_effect=effects) as get:
        assert _agents_client().agents.sessions.get("ses_1") == {"id": "ses_1"}
    assert get.call_count == 2


@pytest.mark.parametrize("error", [_never_sent_error(), requests.ConnectTimeout("connect timed out")])
def test_post_retries_connect_error_never_sent(no_wait, error):
    with mock.patch("archetypeai._base.requests.post", side_effect=[error, _response(201, {"id": "prj_1"})]) as post:
        assert _agents_client().projects.create("vibration") == {"id": "prj_1"}
    assert post.call_count == 2


def test_post_does_not_retry_read_timeout(no_wait):
    with (
        mock.patch("archetypeai._base.requests.post", side_effect=requests.ReadTimeout("read timed out")) as post,
        pytest.raises(ApiError) as error,
    ):
        _agents_client().projects.create("vibration")
    assert post.call_count == 1
    assert type(error.value).__name__ == "ApiConnectionError"
    assert isinstance(error.value.__cause__, requests.ReadTimeout)
    assert error.value.may_have_succeeded is True


def test_network_retries_exhausted_raises_api_connection_error(no_wait):
    reset = requests.ConnectionError("Connection aborted.")
    with mock.patch("archetypeai._base.requests.get", side_effect=reset) as get, pytest.raises(ApiError) as error:
        _agents_client().agents.sessions.get("ses_1")
    assert get.call_count == 3
    assert type(error.value).__name__ == "ApiConnectionError"
    assert error.value.status_code is None


def test_ssl_error_not_retried(no_wait):
    ssl_error = requests.exceptions.SSLError("certificate verify failed")
    with mock.patch("archetypeai._base.requests.get", side_effect=ssl_error) as get, pytest.raises(ApiError):
        _agents_client().agents.sessions.get("ses_1")
    assert get.call_count == 1


def _sparse_file(tmp_path, size_bytes: int) -> str:
    path = tmp_path / "sensor.csv"
    with open(path, "wb") as file_handle:
        file_handle.truncate(size_bytes)
    return str(path)


def _patched_uploads(local):
    return (
        mock.patch.object(local, "_upload_file", return_value={"file_id": "sensor.csv"}),
        mock.patch.object(local, "_upload_file_direct", return_value={"file_id": "sensor.csv"}),
    )


def test_upload_large_file_uses_direct_upload(tmp_path):
    local = ArchetypeAI("fake_api_key").files.local
    filename = _sparse_file(tmp_path, 513 * 1024**2)
    standard_patch, direct_patch = _patched_uploads(local)
    with standard_patch as standard, direct_patch as direct:
        assert local.upload(filename) == {"file_id": "sensor.csv"}
    standard.assert_not_called()
    direct.assert_called_once()


def test_upload_small_file_uses_standard_upload(tmp_path):
    local = ArchetypeAI("fake_api_key").files.local
    filename = _sparse_file(tmp_path, 1024)
    standard_patch, direct_patch = _patched_uploads(local)
    with standard_patch as standard, direct_patch as direct:
        local.upload(filename)
    standard.assert_called_once_with(filename)
    direct.assert_not_called()


def test_upload_large_file_forced_proxy_raises_hint(tmp_path):
    local = ArchetypeAI("fake_api_key").files.local
    filename = _sparse_file(tmp_path, 513 * 1024**2)
    with (
        mock.patch.object(local, "_upload_file", return_value={"file_id": "sensor.csv"}) as standard,
        pytest.raises(ValueError, match="use_proxy=False"),
    ):
        local.upload(filename, use_proxy=True)
    standard.assert_not_called()


def test_upload_small_file_forced_direct_uses_direct_upload(tmp_path):
    local = ArchetypeAI("fake_api_key").files.local
    filename = _sparse_file(tmp_path, 1024)
    standard_patch, direct_patch = _patched_uploads(local)
    with standard_patch as standard, direct_patch as direct:
        local.upload(filename, use_proxy=False)
    standard.assert_not_called()
    direct.assert_called_once()
