from __future__ import annotations

import json
from collections.abc import Iterator

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import ClientConnection, connect

from archetypeai._errors import ApiError

# Close code for a connection that dropped without a close frame.
ABNORMAL_CLOSURE = 1006


def open_session_stream(url: str, header: dict, timeout_sec: float | None = None) -> SessionStream:
    """Opens a session's WebSocket, raising an ApiError when the server refuses the upgrade.

    timeout_sec bounds the handshake only; the open stream waits as long as each recv asks.
    """
    try:
        # The server pings, so the client does not; frames are as large as the session makes them.
        connection = connect(
            url, additional_headers=header, open_timeout=timeout_sec, ping_interval=None, max_size=None
        )
    except InvalidStatus as error:
        response = error.response
        try:
            body = json.loads(response.body) if response.body else {}
        except ValueError:
            body = {}
        raise ApiError(body or str(error), status_code=response.status_code) from error
    return SessionStream(connection)


class SessionStream:
    """An open WebSocket to a running stream session.

    Frames sent go to the session's source as written; frames the session's sink
    produces come back as produced. Delivery is not guaranteed: past 256 frames the
    agent has not taken, or 256 answers this client has not read, the oldest are
    dropped, so pace sending to the answers when every input matters. The server's
    pings are answered in the background, so a producer that only sends stays
    connected. After the stream closes, close_code
    and close_reason say why: 1000 with reason `session_not_running` means the session
    ended, so open a new one; 1013 with `stream_interrupted` means the session may still
    run, so connect again; 1001 means the server is shutting down or heard nothing back;
    1008 means the API key is no longer valid or can no longer see the session, or with
    `org_trial_expired` that the org expired; 1009 means a frame was over 2 MiB. Losing
    the stream leaves the session running, and connect may be called again.
    """

    def __init__(self, connection: ClientConnection) -> None:
        self._connection = connection
        self.close_code: int | None = None
        self.close_reason: str | None = None

    @property
    def closed(self) -> bool:
        """Whether the stream has closed, from either side."""
        return self.close_code is not None

    def send(self, frame: str | bytes | dict) -> None:
        """Sends one frame: a str as text, bytes as binary, a dict as JSON text.

        Hands the frame to the connection without waiting for the session to take it;
        see the class docstring on delivery. Raises a websockets ConnectionClosed once
        the stream has closed; close_code says why.
        """
        try:
            self._connection.send(json.dumps(frame) if isinstance(frame, dict) else frame)
        except ConnectionClosed as error:
            self._closed_by(error)
            raise

    def recv(self, timeout_sec: float | None = None) -> str | bytes | None:
        """Returns the next frame the session produced: text as str, binary as bytes.

        Returns None once the stream has closed. Raises a TimeoutError if no frame
        arrives within timeout_sec seconds (None, the default, waits forever).
        """
        if self.closed:
            return None
        try:
            return self._connection.recv(timeout=timeout_sec)
        except TimeoutError as error:
            raise TimeoutError(f"No frame within {timeout_sec} seconds") from error
        except ConnectionClosed as error:
            self._closed_by(error)
            return None

    def __iter__(self) -> Iterator[str | bytes]:
        """Yields frames as they arrive until the stream closes."""
        while (frame := self.recv()) is not None:
            yield frame

    def close(self) -> None:
        """Closes the stream. The session keeps running."""
        if not self.closed:
            self._connection.close()
            self.close_code = 1000
            self.close_reason = ""

    def _closed_by(self, error: ConnectionClosed) -> None:
        received = error.rcvd
        self.close_code = received.code if received else ABNORMAL_CLOSURE
        self.close_reason = received.reason if received else ""

    def __enter__(self) -> SessionStream:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()
