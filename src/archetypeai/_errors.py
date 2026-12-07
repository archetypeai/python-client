import requests

from archetypeai._retry import parse_retry_after

# How much of a body that is not JSON an error keeps.
MAX_ERROR_TEXT_CHARS = 500


class ApiError(ValueError):
    """An error the platform answered with, or a request that could not get an answer.

    status_code is the HTTP status, or None when there was no response. code and
    error_uid come from the first entry of the platform's `errors` list. When
    may_have_succeeded is True, the request may have been applied even though it
    failed: check (e.g. list what it would have created) before sending it again.
    ApiError is a ValueError, so code that catches ValueError still catches it.
    """

    def __init__(
        self,
        api_error,
        status_code: int | None = None,
        retry_after_sec: float | None = None,
        may_have_succeeded: bool = False,
    ):
        super().__init__(api_error)
        # The HTTP status code, when known.
        self.status_code = status_code
        # The wait the server asked for in its Retry-After header, in seconds.
        self.retry_after_sec = retry_after_sec
        self.may_have_succeeded = may_have_succeeded
        if isinstance(api_error, dict) and "errors" in api_error:
            self.errors = api_error["errors"]
        else:
            self.errors = None

    @classmethod
    def from_response(cls, response: requests.Response, may_have_succeeded: bool = False) -> "ApiError":
        """Builds the error for a response that is not a success, keeping its status, body and Retry-After."""
        try:
            body = response.json()
        except ValueError:
            text = response.text or ""
            body = {"error": text[:MAX_ERROR_TEXT_CHARS]} if text else {}
        return cls(
            body,
            status_code=response.status_code,
            retry_after_sec=parse_retry_after(response.headers),
            may_have_succeeded=may_have_succeeded,
        )

    def __str__(self) -> str:
        message = super().__str__()
        if self.status_code is not None:
            message = f"HTTP {self.status_code}: {message}"
        if self.may_have_succeeded:
            message += " The request may have been applied; check before sending it again."
        return message

    def _first_error(self) -> dict:
        if self.errors and isinstance(self.errors[0], dict):
            return self.errors[0]
        return {}

    @property
    def code(self) -> str | None:
        """The platform's error code, e.g. `not_found`, when it sent one."""
        return self._first_error().get("code")

    @property
    def error_uid(self) -> str | None:
        """The platform's ID for this error, to quote when reporting it."""
        return self._first_error().get("error_uid")

    def validate_error_code_exists(self, error_code: str) -> bool:
        """Validates that at least one instance of the error code exists."""
        if self.errors is None:
            return False
        for error in self.errors:
            code = error.get("code", None)
            if code == error_code:
                return True
        return False

    def validate_error_count(self, error_count: int) -> bool:
        """Validates the number of expected error messages match the count."""
        if self.errors is None:
            return False
        return len(self.errors) == error_count


class ApiConnectionError(ApiError):
    """A request that got no response: the connection failed or timed out.

    status_code is None. The underlying requests exception is the __cause__.
    """
