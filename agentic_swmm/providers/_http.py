"""Shared stdlib HTTP helper for the API-key providers.

Both providers (``openai``, ``anthropic``) POST to their respective APIs over
pure-stdlib ``urllib`` — no SDK, no new dependency. On a 15-40 step agent run
a single transient blip (a 429 rate-limit or a 5xx) would otherwise discard the
whole in-flight run by raising straight to the user. This helper retries those
transient failures with exponential backoff, honouring a ``Retry-After`` header
when the server sends one, and re-raises the provider's original error message
once attempts are exhausted (so existing error-handling stays unchanged).

Non-transient errors (4xx other than 429 — bad key, bad model, bad request)
raise immediately: retrying them is pointless and only delays the real message.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Callable

# Transient HTTP statuses worth retrying: rate-limit + the standard 5xx set.
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
# Authentication / authorization failures: the key is missing, invalid,
# expired, or lacks access. Not transient (no retry) — but unlike a generic
# 4xx we know exactly how the user fixes it, so we append a remediation hint
# to the error the CLI surfaces verbatim as ``error: ...``.
AUTH_STATUSES = frozenset({401, 403})
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BACKOFF_BASE_S = 0.5


class ProviderHTTPError(RuntimeError):
    """Provider API returned an HTTP error (after retries, when transient).

    Subclasses ``RuntimeError`` so every existing handler keeps working;
    carries ``status`` so structural consumers (the fallback chain) can
    key off the class of failure instead of parsing message text.
    """

    def __init__(self, message: str, *, status: int) -> None:
        super().__init__(message)
        self.status = status


class ProviderConnectionError(RuntimeError):
    """Connection-level failure (DNS, refused, timeout) after retries."""


class MissingCredentialsError(RuntimeError):
    """No API key resolvable for a route that requires one.

    Raised by providers at call time (not construction) so a user who
    exports a key mid-session is never locked out. Housed here so all
    wire clients and the fallback chain share one type.
    """

# provider_label (lower-cased) -> (env var name, the command that stores a key).
_AUTH_REMEDIATION = {
    "openai": ("OPENAI_API_KEY", "aiswmm login --openai"),
    "anthropic": ("ANTHROPIC_API_KEY", "aiswmm login --anthropic"),
}


# CLIProxyAPI binds its port and then refuses every proxy request while its
# config still holds the shipped placeholder api-keys. The generic 401/403
# advice ("your key is missing or expired, run aiswmm login") is exactly
# wrong here: there is no key to fix, and following it loops the user
# through a browser sign-in that succeeds and changes nothing.
_GATEWAY_SAFE_MODE_MARKER = "unsafe_example_api_key"
_GATEWAY_SAFE_MODE_HINT = (
    " — the local gateway is up but refusing requests: its config still has the"
    " example placeholder api-keys. This is not a credential problem, and signing"
    " in again will not fix it. Run `aiswmm gateway restart` to repair the config"
    " and reload it."
)


def _auth_hint(provider_label: str) -> str:
    """Return a one-line ' — how to fix your key' suffix for a 401/403."""
    env_var, login_cmd = _AUTH_REMEDIATION.get(
        provider_label.lower(), ("the provider API key", "aiswmm login")
    )
    return (
        f" — authentication failed; your {env_var} is missing, invalid, or "
        f"expired. Run `{login_cmd}` to store a working key, then retry."
    )


def _retry_delay(exc: urllib.error.HTTPError, attempt: int, backoff_base: float) -> float:
    """Seconds to wait before the next attempt.

    Honour a numeric ``Retry-After`` (seconds) header when the server sends a
    parseable one; otherwise fall back to exponential backoff.
    """
    retry_after = exc.headers.get("Retry-After") if exc.headers else None
    if retry_after:
        try:
            return max(0.0, float(retry_after))
        except (TypeError, ValueError):
            pass
    return backoff_base * (2 ** (attempt - 1))


def post_json_with_retry(
    request: urllib.request.Request,
    *,
    timeout: float,
    provider_label: str,
    auth_hint: str | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff_base: float = DEFAULT_BACKOFF_BASE_S,
    sleep: Callable[[float], None] = time.sleep,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, Any]:
    """Send ``request`` and return the parsed JSON body, retrying transients.

    Args:
        request: a prepared ``urllib.request.Request`` (POST).
        timeout: per-attempt socket timeout, in seconds.
        provider_label: human label for error messages, e.g. ``"OpenAI"``.
        auth_hint: optional route-specific remediation suffix appended on
            401/403; when ``None`` the legacy provider-label table is used.
        max_attempts: total attempts including the first (>= 1).
        backoff_base: base seconds for exponential backoff fallback.
        sleep / opener: injection seams for tests.

    Raises:
        RuntimeError: on a non-transient HTTP error, or after exhausting
            retries — carrying the provider's original status + detail/reason.
    """
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            with opener(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in RETRY_STATUSES and attempt < max_attempts:
                sleep(_retry_delay(exc, attempt, backoff_base))
                last_exc = exc
                continue
            detail = exc.read().decode("utf-8", errors="replace")
            message = (
                f"{provider_label} API request failed with HTTP {exc.code}: {detail}"
            )
            from agentic_swmm.providers.model_check import model_not_found_hint

            model_hint = model_not_found_hint(exc.code, detail)
            message += model_hint
            # A 403 that names an unserved model is not a key problem: the
            # model remedy stands alone, without the "sign in again" advice.
            if exc.code in AUTH_STATUSES and not model_hint:
                if _GATEWAY_SAFE_MODE_MARKER in message:
                    message += _GATEWAY_SAFE_MODE_HINT
                else:
                    message += auth_hint if auth_hint is not None else _auth_hint(provider_label)
            raise ProviderHTTPError(message, status=exc.code) from exc
        except urllib.error.URLError as exc:
            # Connection-level blip (DNS, refused, socket timeout) — transient.
            if attempt < max_attempts:
                sleep(backoff_base * (2 ** (attempt - 1)))
                last_exc = exc
                continue
            raise ProviderConnectionError(
                f"{provider_label} API request failed: {exc.reason}"
            ) from exc
    # Defensive: the loop always returns or raises, but keep mypy/readers happy.
    raise RuntimeError(
        f"{provider_label} API request failed after {max_attempts} attempts"
    ) from last_exc
