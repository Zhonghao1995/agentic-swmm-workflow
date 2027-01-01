"""The gateway health probe carries the route's key (F-179, 2027-01-01).

A gateway whose config names api-keys answers 401 to a keyless request and
serves every keyed one. The keyless probe called that "refusing", so
`aiswmm gateway status` contradicted doctor and a start would have restarted
a working gateway.
"""
from __future__ import annotations

from unittest import mock

from agentic_swmm.commands import gateway


def _response(status: int = 200):
    response = mock.MagicMock()
    response.status = status
    response.__enter__ = lambda self_: response
    response.__exit__ = lambda *a: False
    return response


def test_the_probe_sends_the_codex_key_when_one_is_configured() -> None:
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["auth"] = request.get_header("Authorization")
        seen["url"] = request.full_url
        return _response(200)

    with mock.patch("agentic_swmm.agent.provider_preflight.provider_key_value", return_value="k-123"), \
         mock.patch.object(gateway, "urlopen", side_effect=fake_urlopen):
        assert gateway.is_healthy() is True
    assert seen["auth"] == "Bearer k-123" and seen["url"].endswith(":8317/v1/models")


def test_the_probe_goes_keyless_when_no_key_is_configured() -> None:
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["auth"] = request.get_header("Authorization")
        return _response(200)

    with mock.patch("agentic_swmm.agent.provider_preflight.provider_key_value", return_value=None), \
         mock.patch.object(gateway, "urlopen", side_effect=fake_urlopen):
        assert gateway.is_healthy() is True
    assert seen["auth"] is None


def test_a_refusal_with_the_key_is_still_unhealthy() -> None:
    with mock.patch("agentic_swmm.agent.provider_preflight.provider_key_value", return_value="k"), \
         mock.patch.object(gateway, "urlopen", side_effect=OSError("401")):
        assert gateway.is_healthy() is False


def test_a_key_lookup_that_raises_does_not_break_the_probe() -> None:
    with mock.patch("agentic_swmm.agent.provider_preflight.provider_key_value", side_effect=RuntimeError("boom")), \
         mock.patch.object(gateway, "urlopen", return_value=_response(200)):
        assert gateway.is_healthy() is True
