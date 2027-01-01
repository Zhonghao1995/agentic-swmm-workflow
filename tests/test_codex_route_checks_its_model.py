"""The codex route checks the model it pins against what the route serves.

Live test 2026-09-03 (S38): the pinned gpt-5.6-sol vanished from the local
gateway while two menu siblings stayed; every session failed with a raw
HTTP 404 model_not_found and doctor still said the route was ready.

Live probe 2027-01-01 (F-177): the ChatGPT login stopped serving GPT-5.6 Sol
and Terra. The gateway's listing still carried both and doctor said "offered
by the gateway"; the first call was refused with an HTTP 400 the check did
not know; the gateway then suspended the model, dropped it from the listing
and answered HTTP 503 auth_unavailable; and the first fallback on the menu
was the other retired model. A one-token call decides now, and the
replacement is the first menu sibling that answers.
"""

from __future__ import annotations

from typing import Any

import pytest

from agentic_swmm.diagnostics.doctor_report import LLMProviderStatus, render_configured_model_line
from agentic_swmm.providers import model_check
from agentic_swmm.providers.model_check import (
    at_base_url,
    first_answering_sibling,
    model_answers,
    model_not_found_hint,
    model_refused,
    model_suspended,
    models_from_listing,
    offered_models,
    reconcile_model,
    served_model,
)
from agentic_swmm.providers.routes import ROUTES

CODEX = ROUTES["codex"]
LISTING = {"data": [{"id": "gpt-6.2-sol"}, {"id": "gpt-5.6-sol"}, {"id": "gpt-6-luna"}, {"id": "gpt-image-2"}]}
#: The three answers of the real gateway, as captured on 2027-01-01.
OK_200 = (200, '{"choices": [{"message": {"content": "pong"}}]}')
REFUSED_400 = (400, "The 'gpt-5.6-sol' model is not supported when using Codex with a ChatGPT account.")
SUSPENDED_503 = (
    503,
    '{"error":{"message":"auth_unavailable: no auth available (providers=codex, model=gpt-5.6-sol)",'
    '"type":"server_error","code":"internal_server_error"}}',
)
UNKNOWN_400 = (
    400,
    '{"error":{"message":"unknown provider for model no-such-model","type":"invalid_request_error",'
    '"code":"model_not_found","param":"model"}}',
)


def _probe_returning(payload: Any):
    seen: dict[str, Any] = {}

    def probe(url: str, headers: dict[str, str], timeout: float) -> Any:
        seen["url"] = url
        seen["headers"] = dict(headers)
        return payload

    probe.seen = seen  # type: ignore[attr-defined]
    return probe


def _post_probe_returning(result):
    class _Probe:
        seen: dict[str, Any] = {}

        def __call__(self, url, headers, payload, timeout):
            self.seen.update({"url": url, "headers": headers, "payload": payload})
            return result

    return _Probe()


# --- the listing ---------------------------------------------------------------


def test_listing_ids_are_extracted() -> None:
    assert models_from_listing(LISTING) == ["gpt-6.2-sol", "gpt-5.6-sol", "gpt-6-luna", "gpt-image-2"]
    assert models_from_listing({"error": "Missing API key"}) == []
    assert models_from_listing(None) == []


def test_offered_models_sends_the_key_and_reads_the_listing() -> None:
    probe = _probe_returning(LISTING)
    offered = offered_models(CODEX, key="secret", probe=probe)
    assert offered == ("gpt-6.2-sol", "gpt-5.6-sol", "gpt-6-luna", "gpt-image-2")
    assert probe.seen["url"] == CODEX.detect_url
    assert probe.seen["headers"]["Authorization"] == "Bearer secret"


def test_offered_models_is_none_when_the_gateway_cannot_be_asked() -> None:
    assert offered_models(CODEX, key=None, probe=_probe_returning({"error": "Missing API key"})) is None
    assert offered_models(CODEX, key="k", probe=_probe_returning(None)) is None
    assert offered_models(ROUTES["openai"], key="k", probe=_probe_returning(LISTING)) is None


def test_only_the_gateway_route_lets_a_call_decide() -> None:
    # A call on a local runtime can load a model into memory; its listing is what is installed.
    assert [name for name, spec in ROUTES.items() if spec.call_decides] == ["codex"]


def test_the_check_follows_a_gateway_on_another_port() -> None:
    moved = at_base_url(CODEX, "http://localhost:20128/v1/")
    assert moved.base_url == "http://localhost:20128/v1"
    assert moved.detect_url == "http://localhost:20128/v1/models"
    assert at_base_url(CODEX, "") is CODEX and at_base_url(CODEX, CODEX.base_url + "/") is CODEX
    # a listing URL outside the base URL stays where the table puts it
    assert at_base_url(ROUTES["ollama"], "http://box:11434/v1").detect_url == ROUTES["ollama"].detect_url


# --- what a refusal looks like -----------------------------------------------------


@pytest.mark.parametrize(
    "status, detail",
    [
        REFUSED_400,
        UNKNOWN_400,
        (404, '{"error": {"message": "The model \'gpt-5.5-mini\' does not exist", "code": "model_not_found"}}'),
        (403, '{"error": {"message": "Project does not have access to model x", "code": "model_not_found"}}'),
        (400, '{"error":{"message":"The model `x` has been decommissioned","code":"model_decommissioned"}}'),
        (400, '{"error":{"message":"Model Not Exist","type":"invalid_request_error"}}'),
        (400, "The requested model is not supported."),
        (403, "This model is not available for your plan."),
    ],
)
def test_a_route_that_does_not_serve_the_model_is_a_refusal(status: int, detail: str) -> None:
    assert model_refused(status, detail) is True


@pytest.mark.parametrize(
    "status, detail",
    [
        (400, "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead."),
        (400, "Invalid schema for function 'report_peak'"),
        (404, "no such route"),
        (502, "bad gateway"),
        (500, '{"error":{"code":"model_not_found"}}'),
        (401, REFUSED_400[1]),
        SUSPENDED_503,
    ],
)
def test_any_other_error_is_not_a_refusal(status: int, detail: str) -> None:
    assert model_refused(status, detail) is False


def test_the_gateways_suspension_answer_is_recognised() -> None:
    assert model_suspended(*SUSPENDED_503) is True
    assert model_suspended(*REFUSED_400) is False
    assert model_suspended(502, "bad gateway") is False
    assert model_suspended(200, "auth_unavailable") is False


def test_model_answers_true_on_200_false_on_a_refusal_none_otherwise() -> None:
    # F-129 (2026-09-03): the listing fluctuates while the model stays callable.
    probe = _post_probe_returning(OK_200)
    assert model_answers(CODEX, "gpt-6.2-sol", key="secret", probe=probe) is True
    assert probe.seen["url"] == "http://localhost:8317/v1/chat/completions"
    assert probe.seen["headers"]["Authorization"] == "Bearer secret"
    assert probe.seen["payload"]["model"] == "gpt-6.2-sol"
    assert probe.seen["payload"]["max_tokens"] == 1
    assert model_answers(CODEX, "gpt-5.6-sol", probe=_post_probe_returning((404, '{"error":{"code":"model_not_found"}}'))) is False
    # F-177 (2027-01-01): the retirement arrived as a 400, not a 404.
    assert model_answers(CODEX, "gpt-5.6-sol", probe=_post_probe_returning(REFUSED_400)) is False
    assert model_answers(CODEX, "gpt-6.2-sol", probe=_post_probe_returning((400, "Invalid schema"))) is None
    assert model_answers(CODEX, "gpt-6.2-sol", probe=_post_probe_returning((404, "no such route"))) is None
    assert model_answers(CODEX, "gpt-6.2-sol", probe=_post_probe_returning((502, "bad gateway"))) is None
    assert model_answers(CODEX, "gpt-6.2-sol", probe=_post_probe_returning(None)) is None
    assert model_answers(CODEX, "", probe=_post_probe_returning(OK_200)) is None
    assert model_answers(ROUTES["anthropic"], "claude", probe=_post_probe_returning(OK_200)) is None


def test_a_suspension_is_a_refusal_only_when_the_listing_dropped_the_model() -> None:
    probe = _post_probe_returning(SUSPENDED_503)
    # twelve hours after an upstream refusal: suspended and dropped from the listing
    assert model_answers(CODEX, "gpt-5.6-sol", probe=probe, offered=("gpt-6.2-sol", "gpt-6-luna")) is False
    # a minute after an upstream fault: suspended, still listed
    assert model_answers(CODEX, "gpt-5.6-sol", probe=probe, offered=("gpt-5.6-sol", "gpt-6.2-sol")) is None
    # no listing to compare with
    assert model_answers(CODEX, "gpt-5.6-sol", probe=probe) is None


def test_the_error_of_a_real_call_carries_the_remedy_for_each_shape() -> None:
    assert "aiswmm setup" in model_not_found_hint(404, '{"error":{"code":"model_not_found"}}')
    assert "aiswmm setup" in model_not_found_hint(*REFUSED_400)
    suspended = model_not_found_hint(*SUSPENDED_503)
    assert "`aiswmm doctor`" in suspended and "`aiswmm gateway login`" in suspended
    assert model_not_found_hint(404, "no such route") == ""
    assert model_not_found_hint(500, '{"error":{"code":"model_not_found"}}') == ""


def _failed_call(status: int, body: str, *, attempts: int = 1) -> str:
    """The error a real call raises for an HTTP failure, as the shell prints it."""
    import io
    import urllib.error
    from unittest import mock

    from agentic_swmm.providers import _http

    def opener(request, timeout=None):
        raise urllib.error.HTTPError("http://localhost:8317/v1/chat/completions", status, "x", {}, io.BytesIO(body.encode()))

    with pytest.raises(_http.ProviderHTTPError) as caught:
        _http.post_json_with_retry(
            mock.Mock(),
            timeout=1,
            provider_label="Local gateway",
            auth_hint=" - your AISWMM_CODEX_API_KEY is missing",
            max_attempts=attempts,
            opener=opener,
            sleep=lambda _s: None,
        )
    return str(caught.value)


def test_a_failed_call_ends_with_the_remedy_for_the_shape_it_met() -> None:
    assert "aiswmm setup" in _failed_call(*REFUSED_400)
    suspended = _failed_call(*SUSPENDED_503, attempts=3)
    assert "aiswmm doctor" in suspended and "aiswmm gateway login" in suspended
    # a 403 that names an unserved model is not a key problem
    forbidden = _failed_call(403, '{"error":{"message":"no access to model x","code":"model_not_found"}}')
    assert "aiswmm setup" in forbidden and "AISWMM_CODEX_API_KEY is missing" not in forbidden
    # any other 403 keeps the key advice
    assert "AISWMM_CODEX_API_KEY is missing" in _failed_call(403, '{"error":"invalid_api_key"}')


# --- the swap ------------------------------------------------------------------------


def test_reconcile_keeps_the_configured_model_when_listed_or_unknown() -> None:
    assert reconcile_model(CODEX, "gpt-6.2-sol", ("gpt-6.2-sol",)) == ("gpt-6.2-sol", None)
    assert reconcile_model(CODEX, "gpt-6.2-sol", None) == ("gpt-6.2-sol", None)
    assert reconcile_model(CODEX, "gpt-6.2-sol", ()) == ("gpt-6.2-sol", None)
    assert reconcile_model(CODEX, None, ("gpt-6.2-sol",), answers=False) == (None, None)


def test_a_refused_model_is_swapped_for_the_first_menu_sibling_that_answers() -> None:
    asked: list[str] = []

    def answers(candidate: str) -> bool | None:
        asked.append(candidate)
        return candidate == "gpt-6.1-terra"

    model, note = reconcile_model(CODEX, "gpt-5.6-sol", ("gpt-5.6-sol", "gpt-6.2-sol"), answers=False, candidate_answers=answers)
    assert model == "gpt-6.1-terra"
    # the menu is tried in order and stops at the first answer
    assert asked == ["gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.1-terra"]
    assert note is not None
    assert "gpt-5.6-sol is not offered" in note
    assert "using gpt-6.1-terra" in note
    assert "aiswmm model --provider codex --model gpt-6.1-terra" in note


def test_a_model_the_listing_still_carries_is_swapped_when_a_call_refuses_it() -> None:
    # F-177: listed, refused. The listing never vetoes what a call decided.
    model, note = reconcile_model(
        CODEX, "gpt-5.6-sol", ("gpt-5.6-sol", "gpt-5.6-terra"), answers=False, candidate_answers=lambda m: m == "gpt-6.2-sol"
    )
    assert model == "gpt-6.2-sol" and note is not None and "using gpt-6.2-sol" in note


def test_the_refused_model_is_kept_and_named_when_no_sibling_answers() -> None:
    model, note = reconcile_model(CODEX, "gpt-5.6-sol", ("gpt-5.6-sol",), answers=False, candidate_answers=lambda m: False)
    assert model == "gpt-5.6-sol"
    assert note is not None and "no other model on the route's menu does" in note
    assert "Check the login" in note and "aiswmm model --provider codex --model <id>" in note


def test_without_a_prober_only_a_listed_menu_sibling_replaces_a_refused_model() -> None:
    model, note = reconcile_model(CODEX, "gpt-5.6-sol", ("gpt-image-2", "gpt-6-luna"), answers=False)
    assert model == "gpt-6-luna" and note is not None and "using gpt-6-luna" in note
    # never an arbitrary listed id: an image model is not a planner
    model, note = reconcile_model(CODEX, "gpt-5.6-sol", ("gpt-image-2", "codex-auto-review"), answers=False)
    assert model == "gpt-5.6-sol" and note is not None and "no other model on the route's menu does" in note


def test_first_answering_sibling_skips_the_configured_model() -> None:
    assert first_answering_sibling(CODEX, "gpt-6.2-sol", lambda m: True) == "gpt-6.3-astra"
    assert first_answering_sibling(CODEX, "gpt-6.2-sol", lambda m: None) is None


def test_reconcile_keeps_a_model_missing_from_the_listing_that_answers() -> None:
    model, note = reconcile_model(CODEX, "gpt-6.2-sol", ("gpt-5.4", "gpt-6-luna"), answers=True)
    assert model == "gpt-6.2-sol"
    assert note is not None and "but answers" in note and "keeping it" in note


def test_reconcile_keeps_the_model_silently_when_the_call_cannot_tell() -> None:
    # The listing alone never decides; the first real call carries its remedy.
    assert reconcile_model(CODEX, "gpt-6.2-sol", ("gpt-5.4", "gpt-6-luna")) == ("gpt-6.2-sol", None)
    assert reconcile_model(CODEX, "gpt-6.2-sol", ("gpt-5.4",), answers=None) == ("gpt-6.2-sol", None)


# --- the resolver every provider construction asks ------------------------------------


class _Gateway:
    """A gateway faked at the transport: a listing and one answer per model."""

    def __init__(self, monkeypatch, listing: list[str] | None, answers: dict[str, tuple[int, str]]):
        self.listing = listing
        self.answers = answers
        self.payload: Any = None  # a raw listing body, for a runtime with its own format
        self.calls: list[str] = []
        self.listed: list[str] = []
        monkeypatch.setattr(model_check, "_probe_json", self._get)
        monkeypatch.setattr(model_check, "_post_probe", self._post)
        monkeypatch.setattr(model_check, "_SERVED", {})
        monkeypatch.setattr(model_check, "_UNDECIDED_AT", {})

    def _get(self, url, headers, timeout):
        self.listed.append(url)
        if self.payload is not None:
            return self.payload
        return None if self.listing is None else {"data": [{"id": name} for name in self.listing]}

    def _post(self, url, headers, payload, timeout):
        self.calls.append(payload["model"])
        return self.answers.get(payload["model"], (502, "bad gateway"))


def test_a_listed_but_refused_pin_is_swapped_and_decided_once(monkeypatch) -> None:
    # First call of a suspension window: the listing still carries the retired model.
    gateway = _Gateway(monkeypatch, ["gpt-5.6-sol", "gpt-6.2-sol"], {"gpt-5.6-sol": REFUSED_400, "gpt-6.2-sol": OK_200})
    for _ in range(3):  # the shell resolves per turn
        model, note = served_model("codex", "gpt-5.6-sol", key="k")
        assert model == "gpt-6.2-sol" and note is not None and "using gpt-6.2-sol" in note
    assert gateway.calls == ["gpt-5.6-sol", "gpt-6.2-sol"] and len(gateway.listed) == 1


def test_a_suspended_pin_the_listing_dropped_is_swapped(monkeypatch) -> None:
    # The rest of the window: HTTP 503 auth_unavailable, and the listing lost the model.
    gateway = _Gateway(monkeypatch, ["gpt-6.2-sol", "gpt-6-luna"], {"gpt-5.6-sol": SUSPENDED_503, "gpt-6.2-sol": OK_200})
    assert served_model("codex", "gpt-5.6-sol", key="k")[0] == "gpt-6.2-sol"
    assert gateway.calls == ["gpt-5.6-sol", "gpt-6.2-sol"]


def test_a_smaller_plan_reaches_the_model_it_is_served(monkeypatch) -> None:
    # Free and Go plans are served gpt-6-luna only: the menu is tried in order.
    refused = (400, "The 'x' model is not supported when using Codex with a ChatGPT account.")
    gateway = _Gateway(
        monkeypatch,
        ["gpt-6.2-sol", "gpt-6-luna"],
        {"gpt-6.2-sol": refused, "gpt-6.3-astra": refused, "gpt-6.1-terra": refused, "gpt-6-luna": OK_200},
    )
    model, note = served_model("codex", "gpt-6.2-sol", key="k")
    assert model == "gpt-6-luna"
    assert gateway.calls == ["gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.1-terra", "gpt-6-luna"]
    assert note is not None and "aiswmm model --provider codex --model gpt-6-luna" in note


def test_a_pin_that_answers_costs_one_call_per_process_and_says_nothing(monkeypatch) -> None:
    gateway = _Gateway(monkeypatch, ["gpt-6.2-sol"], {"gpt-6.2-sol": OK_200})
    for _ in range(3):
        assert served_model("codex", "gpt-6.2-sol", key="k") == ("gpt-6.2-sol", None)
    assert gateway.calls == ["gpt-6.2-sol"] and len(gateway.listed) == 1


def test_an_undecided_check_keeps_the_pin_and_is_asked_again_later_not_every_turn(monkeypatch) -> None:
    gateway = _Gateway(monkeypatch, ["gpt-6.2-sol"], {"gpt-6.2-sol": (502, "bad gateway")})
    for _ in range(3):  # an upstream outage must not add a stall to each turn
        assert served_model("codex", "gpt-6.2-sol", key="k") == ("gpt-6.2-sol", None)
    assert gateway.calls == ["gpt-6.2-sol"]
    monkeypatch.setattr(model_check, "RETRY_UNDECIDED_AFTER_S", 0.0)
    gateway.answers["gpt-6.2-sol"] = OK_200  # the outage is over
    assert served_model("codex", "gpt-6.2-sol", key="k") == ("gpt-6.2-sol", None)
    assert gateway.calls == ["gpt-6.2-sol", "gpt-6.2-sol"]


def test_a_suspension_that_left_the_listing_alone_is_not_acted_on(monkeypatch) -> None:
    # A one-minute block after an upstream fault: nothing is swapped.
    gateway = _Gateway(monkeypatch, ["gpt-6.2-sol", "gpt-6-luna"], {"gpt-6.2-sol": SUSPENDED_503, "gpt-6-luna": OK_200})
    assert served_model("codex", "gpt-6.2-sol", key="k") == ("gpt-6.2-sol", None)
    assert gateway.calls == ["gpt-6.2-sol"]


def test_nothing_on_the_menu_answers_keeps_the_pin_says_so_and_asks_again_later(monkeypatch) -> None:
    # An expired login: every model fails. The pin stays and the check is not repeated each turn.
    gateway = _Gateway(monkeypatch, ["gpt-6-luna"], {"gpt-5.6-sol": SUSPENDED_503})
    model, note = served_model("codex", "gpt-5.6-sol", key="k")
    assert model == "gpt-5.6-sol" and note is not None and "Check the login" in note
    assert served_model("codex", "gpt-5.6-sol", key="k") == ("gpt-5.6-sol", None)
    assert gateway.calls.count("gpt-5.6-sol") == 1
    # once the login is back, a later check swaps as usual
    monkeypatch.setattr(model_check, "RETRY_UNDECIDED_AFTER_S", 0.0)
    gateway.answers["gpt-6.2-sol"] = OK_200
    assert served_model("codex", "gpt-5.6-sol", key="k")[0] == "gpt-6.2-sol"


def test_no_gateway_means_no_call(monkeypatch) -> None:
    gateway = _Gateway(monkeypatch, None, {})
    assert served_model("codex", "gpt-6.2-sol", key="k") == ("gpt-6.2-sol", None)
    assert gateway.calls == []


def test_a_local_runtime_is_called_only_for_a_model_its_listing_lacks(monkeypatch) -> None:
    gateway = _Gateway(monkeypatch, ["qwen3-coder-30b"], {})
    assert served_model("lmstudio", "qwen3-coder-30b") == ("qwen3-coder-30b", None)
    assert gateway.calls == []  # listed: a call could load the model into memory
    assert served_model("lmstudio", "another-model") == ("another-model", None)
    assert gateway.calls == ["another-model"]


def test_ollama_is_never_called_whatever_its_listing_says(monkeypatch) -> None:
    # Ollama lists in its own format, which reads as empty here. A blind
    # call would load the model into memory at every session start.
    gateway = _Gateway(monkeypatch, None, {})
    gateway.payload = {"models": [{"name": "llama3.1:8b", "model": "llama3.1:8b"}]}
    for pin in ("llama3.1:8b", "llama3.1", "qwen3:8b"):
        assert served_model("ollama", pin) == (pin, None)
    assert gateway.calls == []


def test_routes_without_a_listing_and_an_unset_model_are_left_alone(monkeypatch) -> None:
    gateway = _Gateway(monkeypatch, ["gpt-5.5"], {})
    assert served_model("openai", "gpt-5.5", key="k") == ("gpt-5.5", None)
    assert served_model("codex", None, key="k") == (None, None)
    assert served_model("no-such-route", "x") == ("x", None)
    assert gateway.calls == [] and gateway.listed == []


def test_the_resolver_asks_the_gateway_the_route_is_configured_with(monkeypatch) -> None:
    gateway = _Gateway(monkeypatch, ["gpt-6.2-sol"], {"gpt-6.2-sol": OK_200})
    served_model("codex", "gpt-6.2-sol", key="k", base_url="http://localhost:20128/v1")
    assert gateway.listed == ["http://localhost:20128/v1/models"]


# --- the session start, the drafter and the gap fill ----------------------------------


@pytest.fixture
def session(monkeypatch, isolated_config_dir):
    from agentic_swmm.agent import runtime_loop

    said: list[str] = []
    monkeypatch.setattr(runtime_loop, "_agent_say", lambda text: said.append(text))
    monkeypatch.setattr(runtime_loop, "_SWAP_NOTES_SAID", set())
    monkeypatch.setattr("agentic_swmm.agent.provider_preflight.provider_key_value", lambda name: "k")
    return {"said": said, "reconcile": runtime_loop._reconcile_model_with_gateway}


def test_session_start_swaps_a_retired_pin_and_says_so_once(session, monkeypatch) -> None:
    gateway = _Gateway(monkeypatch, ["gpt-6.2-sol"], {"gpt-5.6-sol": SUSPENDED_503, "gpt-6.2-sol": OK_200})
    for _ in range(3):
        assert session["reconcile"]("codex", "gpt-5.6-sol") == "gpt-6.2-sol"
    assert gateway.calls == ["gpt-5.6-sol", "gpt-6.2-sol"]
    assert len(session["said"]) == 1 and "using gpt-6.2-sol" in session["said"][0]


def test_session_start_says_nothing_for_a_pin_that_answers(session, monkeypatch) -> None:
    _Gateway(monkeypatch, ["gpt-6.2-sol"], {"gpt-6.2-sol": OK_200})
    assert session["reconcile"]("codex", "gpt-6.2-sol") == "gpt-6.2-sol"
    assert session["said"] == []


def test_a_check_that_raises_never_breaks_a_session(session, monkeypatch) -> None:
    monkeypatch.setattr(model_check, "served_model", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert session["reconcile"]("codex", "gpt-6.2-sol") == "gpt-6.2-sol"
    assert session["said"] == []


def test_the_drafter_and_the_gap_fill_call_the_model_the_session_would(monkeypatch, isolated_config_dir) -> None:
    from agentic_swmm.agent.tool_handlers import gap_fill
    from agentic_swmm.memory import proposal_draft
    from agentic_swmm.providers import factory, selection

    built: list[tuple[str, str | None]] = []
    asked: list[tuple[str, str | None]] = []
    monkeypatch.setattr(selection, "resolve_selection", lambda *a, **k: selection.Selection("codex", k.get("explicit_model") or "gpt-5.6-sol"))
    monkeypatch.setattr(factory, "make_provider", lambda route, model=None: built.append((route, model)) or object())

    def fake_served(route, model):
        asked.append((route, model))
        return "gpt-6.2-sol", "note"

    monkeypatch.setattr("agentic_swmm.agent.provider_preflight.served_model", fake_served)
    proposal_draft.configured_provider()
    gap_fill._build_default_llm_provider()
    assert built == [("codex", "gpt-6.2-sol")] * 2 and asked == [("codex", "gpt-5.6-sol")] * 2
    # a model named on the command line is the user's call
    proposal_draft.configured_provider("gpt-6-luna")
    assert built[-1] == ("codex", "gpt-6-luna") and len(asked) == 2


# --- doctor --------------------------------------------------------------------------


def _status(**overrides: Any) -> LLMProviderStatus:
    base = dict(
        default_provider="codex",
        openai_key_present=True,
        anthropic_key_present=False,
        default_route_ready=True,
        default_key_env="AISWMM_CODEX_API_KEY",
        configured_model="gpt-5.6-sol",
    )
    base.update(overrides)
    return LLMProviderStatus(**base)


def test_doctor_names_the_model_that_answers_when_the_pin_is_not_served() -> None:
    # F-177: this line used to read "offered by the gateway".
    for listing in (("gpt-5.6-sol", "gpt-6.2-sol"), ("gpt-6.2-sol",)):
        line = render_configured_model_line(_status(offered_models=listing, model_answers=False, suggested_model="gpt-6.2-sol"))
        assert "NOT served by this route" in line
        assert "aiswmm model --provider codex --model gpt-6.2-sol" in line
        assert "offered by the gateway" not in line


def test_doctor_points_at_the_login_when_nothing_on_the_menu_answers() -> None:
    line = render_configured_model_line(_status(offered_models=("gpt-6-luna",), model_answers=False))
    assert "does not answer" in line and "check the login" in line and "aiswmm setup" in line


def test_doctor_line_for_a_listed_model_an_unprobed_route_and_an_empty_listing() -> None:
    listed = ("gpt-5.6-sol", "gpt-6.2-sol")
    assert "listed by the gateway and answers a call" in render_configured_model_line(_status(offered_models=listed, model_answers=True))
    # on the codex route a call was made; when it settles nothing, the line says so
    assert "a call did not confirm it" in render_configured_model_line(_status(offered_models=listed))
    # a local runtime is not called for a model it lists
    local = _status(default_provider="lmstudio", offered_models=("m",), configured_model="m")
    assert render_configured_model_line(local).endswith("- listed by the gateway")
    assert "not probed" in render_configured_model_line(_status(offered_models=None))
    assert "lists no models" in render_configured_model_line(_status(offered_models=()))


def test_doctor_line_for_a_model_missing_from_the_listing() -> None:
    kept = render_configured_model_line(_status(offered_models=("gpt-6-luna",), model_answers=True))
    assert "answers a call" in kept and "kept" in kept
    unknown = render_configured_model_line(_status(offered_models=("gpt-6-luna",)))
    assert "a call decides" in unknown and "gpt-6-luna" in unknown


def _doctor(monkeypatch, route: str, pin: str) -> LLMProviderStatus:
    from agentic_swmm.diagnostics import doctor_report
    from agentic_swmm.providers import selection

    monkeypatch.setattr(selection, "resolve_selection", lambda *a, **k: selection.Selection(route, pin))
    monkeypatch.setattr("agentic_swmm.agent.provider_preflight.provider_key_value", lambda name: "k")
    monkeypatch.setattr("agentic_swmm.agent.provider_preflight.provider_key_present", lambda name: True)
    return doctor_report.collect_llm_provider_status()


def test_doctor_calls_a_listed_pin_and_suggests_the_first_sibling_that_answers(monkeypatch, isolated_config_dir) -> None:
    gateway = _Gateway(
        monkeypatch, ["gpt-5.6-sol", "gpt-6.2-sol"], {"gpt-5.6-sol": REFUSED_400, "gpt-6.2-sol": REFUSED_400, "gpt-6.3-astra": OK_200}
    )
    status = _doctor(monkeypatch, "codex", "gpt-5.6-sol")
    assert status.model_answers is False and status.suggested_model == "gpt-6.3-astra"
    assert gateway.calls == ["gpt-5.6-sol", "gpt-6.2-sol", "gpt-6.3-astra"]
    assert "NOT served by this route" in render_configured_model_line(status)


def test_doctor_reads_a_suspended_pin_the_listing_dropped_as_not_served(monkeypatch, isolated_config_dir) -> None:
    _Gateway(monkeypatch, ["gpt-6.2-sol"], {"gpt-5.6-sol": SUSPENDED_503, "gpt-6.2-sol": OK_200})
    status = _doctor(monkeypatch, "codex", "gpt-5.6-sol")
    assert status.model_answers is False and status.suggested_model == "gpt-6.2-sol"


def test_doctor_makes_one_call_for_a_pin_that_answers(monkeypatch, isolated_config_dir) -> None:
    gateway = _Gateway(monkeypatch, ["gpt-6.2-sol"], {"gpt-6.2-sol": OK_200})
    status = _doctor(monkeypatch, "codex", "gpt-6.2-sol")
    assert status.model_answers is True and status.suggested_model == "" and gateway.calls == ["gpt-6.2-sol"]


def test_doctor_makes_no_call_without_a_gateway_or_for_a_listed_local_model(monkeypatch, isolated_config_dir) -> None:
    gateway = _Gateway(monkeypatch, None, {})
    assert _doctor(monkeypatch, "codex", "gpt-6.2-sol").model_answers is None
    gateway.listing = ["qwen3-coder-30b"]
    status = _doctor(monkeypatch, "lmstudio", "qwen3-coder-30b")
    assert status.model_answers is None and gateway.calls == []
    assert render_configured_model_line(status).endswith("- listed by the gateway")
    # Ollama lists in its own format; it is never called from doctor either
    gateway.payload = {"models": [{"name": "llama3.1:8b"}]}
    assert _doctor(monkeypatch, "ollama", "llama3.1:8b").model_answers is None and gateway.calls == []


def test_doctor_says_so_when_the_call_settled_nothing(monkeypatch, isolated_config_dir) -> None:
    # Suspended but still listed: a block the gateway lifts by itself.
    _Gateway(monkeypatch, ["gpt-6.2-sol"], {"gpt-6.2-sol": SUSPENDED_503})
    status = _doctor(monkeypatch, "codex", "gpt-6.2-sol")
    assert status.model_answers is None
    assert "a call did not confirm it" in render_configured_model_line(status)
