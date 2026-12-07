from typing import Union
from collections.abc import Callable

import logging
from pathlib import Path
import secrets
import time

import requests

from archetypeai._common import DEFAULT_CLIENT, DEFAULT_ENDPOINT, safely_extract_response_data
from archetypeai._errors import ApiConnectionError, ApiError
from archetypeai._retry import (
    RETRY_AFTER_STATUSES,
    RETRYABLE_STATUSES,
    is_retryable_network_error,
    parse_retry_after,
    retry_delay_sec,
    was_never_sent,
)

# A request timeout: one number for both phases, a (connect, read) pair, or None for no timeout.
Timeout = Union[float, tuple[float, float], None]
# 10s to connect; 130s between reads, above the platform gateway's 120s request limit,
# so the client never gives up on a request the platform is still allowed to answer.
DEFAULT_TIMEOUT: tuple[float, float] = (10, 130)


def connect_timeout_sec(timeout: Timeout) -> float | None:
    """The connect part of a timeout."""
    return timeout[0] if isinstance(timeout, tuple) else timeout


class ApiBase:
    """Base API functionality shared across all API modules."""

    def __init__(
        self,
        api_key: str,
        api_endpoint: str = DEFAULT_ENDPOINT,
        num_retries: int = 3,
        client_id: str = "",
        request_timeout_sec: Timeout = DEFAULT_TIMEOUT,
        client: str = DEFAULT_CLIENT,
    ) -> None:
        self.api_key = api_key
        self.api_endpoint = api_endpoint
        # X-Atai-Client tags this traffic by caller in the platform's audit logs and analytics.
        self.auth_headers = {"Authorization": f"Bearer {self.api_key}", "X-Atai-Client": client}
        # The most attempts one request gets, the first one included.
        self.num_retries = num_retries
        self.valid_response_codes = (200, 201)
        self.client_id = client_id if client_id else secrets.token_hex(8)  # Generate a uid for this client.
        self.request_timeout_sec = request_timeout_sec

    def requests_get(self, api_endpoint: str, params: dict = {}, additional_headers: dict = {}) -> dict:
        request_args = {"api_endpoint": api_endpoint, "params": params, "additional_headers": additional_headers}
        return self._execute_request(request_func=self._requests_get, request_args=request_args, idempotent=True)

    def _requests_get(self, api_endpoint: str, params: dict = {}, additional_headers: dict = {}) -> requests.Response:
        return requests.get(
            api_endpoint,
            params=params,
            headers={**self.auth_headers, **additional_headers},
            timeout=self.request_timeout_sec,
        )

    def requests_post(
        self, api_endpoint: str, data_payload: bytes, additional_headers: dict = {}, idempotent: bool = False
    ) -> dict:
        """POSTs a payload. Pass idempotent=True only when sending it twice has the same effect as once."""
        request_args = {
            "api_endpoint": api_endpoint,
            "data_payload": data_payload,
            "additional_headers": additional_headers,
        }
        return self._execute_request(request_func=self._requests_post, request_args=request_args, idempotent=idempotent)

    def _requests_post(
        self, api_endpoint: str, data_payload: bytes, additional_headers: dict = {}
    ) -> requests.Response:
        return requests.post(
            api_endpoint,
            data=data_payload,
            headers={**self.auth_headers, **additional_headers},
            timeout=self.request_timeout_sec,
        )

    def requests_delete(self, api_endpoint: str, params: dict = {}, additional_headers: dict = {}) -> dict:
        request_args = {"api_endpoint": api_endpoint, "params": params, "additional_headers": additional_headers}
        return self._execute_request(request_func=self._requests_delete, request_args=request_args, idempotent=True)

    def _requests_delete(
        self, api_endpoint: str, params: dict = {}, additional_headers: dict = {}
    ) -> requests.Response:
        return requests.delete(
            api_endpoint,
            params=params,
            headers={**self.auth_headers, **additional_headers},
            timeout=self.request_timeout_sec,
        )

    def requests_download(
        self, api_endpoint: str, params: dict = {}, additional_headers: dict = {}
    ) -> requests.Response:
        request_args = {"api_endpoint": api_endpoint, "params": params, "additional_headers": additional_headers}
        return self._send(lambda: self._requests_download(**request_args), idempotent=True)

    def _requests_download(
        self, api_endpoint: str, params: dict = {}, additional_headers: dict = {}
    ) -> requests.Response:
        response = requests.get(
            api_endpoint,
            params=params,
            headers={**self.auth_headers, **additional_headers},
            timeout=self.request_timeout_sec,
        )
        if response.status_code != 200:
            logging.warning(f"Failed to download file: {api_endpoint}. Error: {response}")
        return response

    def _execute_request(self, request_func, request_args: dict, idempotent: bool = False):
        response = self._send(lambda: request_func(**request_args), idempotent=idempotent)
        return safely_extract_response_data(response)

    def _send(
        self,
        send: Callable[[], requests.Response],
        idempotent: bool,
        max_attempts: int | None = None,
        retry_statuses: frozenset | None = None,
    ) -> requests.Response:
        """Sends a request, retrying what is safe to retry, and returns the successful response.

        An idempotent request is sent again after a retryable status or a network
        error. Any other request is sent again only when the server refused it with a
        Retry-After (429 or 503), when it never reached the server, or for a status in
        retry_statuses. Each retry waits as long as Retry-After asks, or 1s, 2s, 4s, ...
        Every other failure raises an ApiError, or an ApiConnectionError without a response.
        """
        max_attempts = self.num_retries if max_attempts is None else max_attempts
        if retry_statuses is None:
            retry_statuses = RETRYABLE_STATUSES if idempotent else frozenset()
        attempt = 0
        while True:
            attempt += 1
            last_attempt = attempt >= max_attempts
            try:
                response = send()
            except requests.RequestException as error:
                if last_attempt or not is_retryable_network_error(error, idempotent):
                    raise ApiConnectionError(
                        str(error), may_have_succeeded=not idempotent and not was_never_sent(error)
                    ) from error
                delay = retry_delay_sec(attempt - 1)
                logging.warning(f"Request failed with {error!r}, retrying in {delay:.1f}s...")
                time.sleep(delay)
                continue
            status = response.status_code
            if status in self.valid_response_codes:
                return response
            retry_after = parse_retry_after(response.headers)
            # A Retry-After on 429 or 503 means the server refused the request before doing any work.
            refused_before_work = status in RETRY_AFTER_STATUSES and retry_after is not None
            retryable = status in retry_statuses or refused_before_work
            if last_attempt or not retryable:
                ambiguous = not idempotent and not refused_before_work and (status >= 500 or status == 408)
                raise ApiError.from_response(response, may_have_succeeded=ambiguous)
            delay = retry_delay_sec(attempt - 1, retry_after)
            logging.warning(f"Failed to get valid response, got {status}, retrying in {delay:.1f}s...")
            time.sleep(delay)

    def _get_endpoint(self, base_endpoint: str, *args) -> str:
        subpath = None
        for arg in args:
            if subpath is None:
                subpath = arg
            else:
                subpath = Path(subpath) / Path(arg)
        protocol = ""
        potential_protocols = ("https://", "http://", "wss://", "ws://")
        for potential_protocol in potential_protocols:
            if base_endpoint.startswith(potential_protocol):
                protocol = potential_protocol
                break
        api_endpoint = protocol + str(Path(base_endpoint.replace(protocol, "")) / Path(subpath))
        api_endpoint = api_endpoint.replace("\\", "/")  # Needed for Windows style joins.
        return api_endpoint

    def get_file_type(self, filename: str) -> str:
        """Returns the file type of the input filename or raises an error."""
        file_ext = Path(filename).suffix.lower()
        file_ext_mapper = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".mp4": "video/mp4",
            ".json": "text/plain",
            ".jsonl": "text/plain",
            ".ndjson": "application/x-ndjson",
            ".csv": "text/csv",
            ".tsv": "text/tab-separated-values",
            ".txt": "text/plain",
            ".text": "text/plain",
            ".parquet": "application/vnd.apache.parquet",
            ".md": "text/markdown",
            ".markdown": "text/markdown",
            ".html": "text/html",
            ".htm": "text/html",
            ".svg": "image/svg+xml",
            ".gif": "image/gif",
            ".pdf": "application/pdf",
        }
        if file_ext in file_ext_mapper:
            return file_ext_mapper[file_ext]
        raise ValueError(f"Unsupported file type: {file_ext}")

    def get_client_id(self) -> str:
        return self.client_id
