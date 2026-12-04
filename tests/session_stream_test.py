from __future__ import annotations

import json
import threading
import time
from unittest import mock

import pytest
from websockets.datastructures import Headers
from websockets.http11 import Response
from websockets.sync.server import ServerConnection, serve

from archetypeai import ApiError, ArchetypeAI

REFUSED_SESSION_ID = "ses_refused"
# How long the fake server stops reading on `stall`: well past a short recv timeout.
STALL_SEC = 1.0


class _FakeSessionServer:
    """A local WebSocket server standing in for a session's connect endpoint.

    It echoes every frame back, answers `close` by closing with `session_not_running`,
    answers `ping` by pinging the client and reporting whether the pong came back, and
    answers `stall` by reading nothing for a while, then discarding frames until `done`.
    """

    def __init__(self) -> None:
        self.requests: list = []
        self._server = serve(self._handle, "127.0.0.1", 0, process_request=self._process_request)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def endpoint(self) -> str:
        host, port = self._server.socket.getsockname()[:2]
        return f"http://{host}:{port}/api"

    def shutdown(self) -> None:
        self._server.shutdown()
        self._thread.join()

    def _process_request(self, connection: ServerConnection, request) -> Response | None:
        self.requests.append(request)
        if REFUSED_SESSION_ID not in request.path:
            return None
        body = json.dumps(
            {"errors": [{"code": "wrong_transport", "message": "Not a stream session", "error_uid": "err-1"}]}
        ).encode()
        headers = Headers([("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
        return Response(409, "Conflict", headers, body)

    def _handle(self, connection: ServerConnection) -> None:
        for frame in connection:
            if frame == "close":
                connection.close(1000, "session_not_running")
                return
            if frame == "ping":
                connection.send(f"pong {connection.ping().wait(2)}")
                continue
            if frame == "stall":
                time.sleep(STALL_SEC)
                for discarded in connection:
                    if discarded == "done":
                        break
                connection.send("drained")
                continue
            connection.send(frame)


@pytest.fixture
def server():
    server = _FakeSessionServer()
    yield server
    server.shutdown()


def _sessions(server: _FakeSessionServer):
    return ArchetypeAI("fake_api_key", api_endpoint=server.endpoint, request_timeout_sec=5).agents.sessions


def test_connect_sends_auth_header_to_session_path(server):
    with _sessions(server).connect("ses_1"):
        pass
    request = server.requests[0]
    assert request.path == "/api/agents/sessions/ses_1/connect"
    assert request.headers["Authorization"] == "Bearer fake_api_key"
    assert request.headers["X-Atai-Client"] == "sdk"


def test_connect_observe_sets_role(server):
    with _sessions(server).connect("ses_1", observe=True):
        pass
    assert server.requests[0].path == "/api/agents/sessions/ses_1/connect?role=observe"


@pytest.mark.parametrize(
    "endpoint, expected",
    [
        ("https://platform.example.com/api", "wss://platform.example.com/api/agents/sessions/ses_1/connect"),
        ("http://localhost:8080/api", "ws://localhost:8080/api/agents/sessions/ses_1/connect"),
    ],
)
def test_connect_derives_websocket_url(endpoint, expected):
    sessions = ArchetypeAI("fake_api_key", api_endpoint=endpoint).agents.sessions
    with mock.patch("archetypeai._session_stream.connect") as connect:
        sessions.connect("ses_1")
    assert connect.call_args.args[0] == expected


def test_stream_round_trips_frames(server):
    with _sessions(server).connect("ses_1") as stream:
        stream.send("text frame")
        assert stream.recv(timeout_sec=5) == "text frame"
        stream.send(b"\x00\x01binary")
        assert stream.recv(timeout_sec=5) == b"\x00\x01binary"
        stream.send({"event": "reading", "value": 1.5})
        assert json.loads(stream.recv(timeout_sec=5)) == {"event": "reading", "value": 1.5}


def test_stream_answers_server_pings(server):
    with _sessions(server).connect("ses_1") as stream:
        stream.send("ping")
        assert stream.recv(timeout_sec=5) == "pong True"


def test_stream_answers_pings_while_not_reading(server):
    with _sessions(server).connect("ses_1") as stream:
        stream.send("ping")
        # A producer that only sends: longer than the server waits for its pong.
        time.sleep(2.5)
        assert stream.recv(timeout_sec=5) == "pong True"


def test_stream_surfaces_server_close(server):
    with _sessions(server).connect("ses_1") as stream:
        stream.send("echoed")
        stream.send("close")
        assert list(stream) == ["echoed"]
        assert stream.recv() is None
        assert stream.close_code == 1000
        assert stream.close_reason == "session_not_running"


def test_stream_close_closes_normally(server):
    stream = _sessions(server).connect("ses_1")
    stream.close()
    assert stream.closed
    assert stream.close_code == 1000
    assert stream.recv() is None


def test_stream_recv_times_out(server):
    with _sessions(server).connect("ses_1") as stream, pytest.raises(TimeoutError):
        stream.recv(timeout_sec=0.1)


def test_stream_send_after_a_timed_out_recv_waits_for_the_reader(server):
    with _sessions(server).connect("ses_1") as stream:
        stream.send("stall")
        with pytest.raises(TimeoutError):
            stream.recv(timeout_sec=0.05)
        # Far more than the socket buffers hold, so sending waits on the stalled reader.
        for _ in range(32):
            stream.send(b"\x00" * 512 * 1024)
        stream.send("done")
        assert stream.recv(timeout_sec=5) == "drained"


def test_connect_refused_raises_api_error(server):
    with pytest.raises(ApiError) as error:
        _sessions(server).connect(REFUSED_SESSION_ID)
    assert error.value.status_code == 409
    assert error.value.validate_error_code_exists("wrong_transport")
