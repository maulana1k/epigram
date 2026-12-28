"""epigram error types."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from epigram.diagnostics import Diagnostic


class EpigramError(Exception):
    """Base class for all epigram errors."""


class ConfigError(EpigramError):
    """Bad epigram.toml or env override; CLI exit code 2.

    ``diagnostic`` carries the coded problem when one applies; with several problems in
    one file it is the first one. The message lists every problem.
    """

    def __init__(self, message: str, *, diagnostic: Diagnostic | None = None):
        super().__init__(message)
        self.diagnostic = diagnostic


class StartupError(EpigramError):
    """Convention or DI failure at startup; message names file and parameter. ``diagnostic`` as on ConfigError."""

    def __init__(self, message: str, *, diagnostic: Diagnostic | None = None):
        super().__init__(message)
        self.diagnostic = diagnostic


class HTTPError(EpigramError):
    def __init__(self, status: int, code: str, message: str, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers or {}


class GuardBlocked(HTTPError):
    """A guard blocked the input or the output: 422 ``guard_blocked``. The message never names
    what matched."""

    def __init__(self, message: str):
        super().__init__(422, "guard_blocked", message)


class GuardUnavailable(HTTPError):
    """The safety model behind a blocking guard failed or was too slow: 503 ``guard_unavailable``, unless
    ``[guard.classifier] on_error = "allow"``."""

    def __init__(self, message: str = "a guard could not check this request; try again later"):
        super().__init__(503, "guard_unavailable", message)


class SchemaFailed(HTTPError):
    """The output did not match the route's schema after ``on_fail``: 422 ``schema_failed``."""

    def __init__(self, message: str = "the answer did not match the required schema"):
        super().__init__(422, "schema_failed", message)


class UpstreamError(EpigramError):
    """Provider or engine failure."""

    def __init__(self, message: str, *, retryable: bool, before_first_token: bool = True):
        super().__init__(message)
        self.retryable = retryable
        self.before_first_token = before_first_token


class CoreError(EpigramError):
    """Raised by bindings; .code is the C++ Code name, e.g. "Invalid"."""

    code: str
