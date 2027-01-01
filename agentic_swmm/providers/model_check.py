"""Check the model a route pins against what the route actually serves.

Live test 2026-09-03 (S38): the codex route pinned ``gpt-5.6-sol``; the local
gateway stopped offering it while still offering two menu siblings, every
session failed with a raw HTTP 404 ``model_not_found``, and ``aiswmm doctor``
kept reporting the route "ready" because it only checked the key.

Live probe 2027-01-01 (F-177): the ChatGPT login stopped serving GPT-5.6 Sol
and Terra. The gateway's listing still carried both, so doctor said "offered
by the gateway". The first call was refused with ``HTTP 400 The 'gpt-5.6-sol'
model is not supported when using Codex with a ChatGPT account``, which the
404 check did not recognise. The gateway then suspended the model for twelve
hours, dropped it from the listing and answered every later call with ``HTTP
503 auth_unavailable``, a third shape. And the first fallback on the menu was
the other retired model.

So: on a route whose listing is not proof (``RouteSpec.call_decides``) a
one-token call decides (:func:`model_answers`); a refusal is recognised by
what it says, whatever the status (:func:`model_refused`,
:func:`model_suspended`); and the replacement is the first model on the
route's menu that itself answers (:func:`reconcile_model`). Every place that
builds a provider from the configured model asks :func:`served_model`.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import replace
from typing import Any, Callable

from agentic_swmm.providers.routes import ROUTES, WIRE_OPENAI_CHAT, RouteSpec

Probe = Callable[[str, dict[str, str], float], Any | None]
PostProbe = Callable[[str, dict[str, str], dict[str, Any], float], "tuple[int, str] | None"]

#: What a route says when it does not serve the requested model. The phrases
#: are the gateway's own list (the ones it suspends a model for), plus the
#: error codes of the vendors on the route table. An unrelated 400 such as
#: "'max_tokens' is not supported with this model" matches none of them.
_REFUSAL_PHRASES = (
    "model_not_found",
    "model_not_supported",
    "model_decommissioned",
    "model not exist",
    "requested model is not supported",
    "requested model is unsupported",
    "requested model is unavailable",
    "model is not supported",
    "model not supported",
    "unsupported model",
    "model unavailable",
    "not available for your plan",
    "not available for your account",
    "has been decommissioned",
)
_REFUSAL_STATUSES = (400, 403, 404)

#: The gateway's answer for a model no login of its own can serve right now.
_SUSPENDED_MARKER = "auth_unavailable"

#: Per-call timeout of the check made before a session's first turn.
SESSION_PROBE_TIMEOUT_S = 8.0

#: What each (route, model) resolved to in this process. The shell resolves
#: per turn; the call that decides is made once. Only a settled answer is
#: kept: a model that answered, or a replacement that did.
_SERVED: dict[tuple[str, str], tuple[str | None, str | None]] = {}

#: When an undecided check (a timeout, a gateway error, nothing on the menu
#: answered) was last made. It is asked again, but not on every turn: an
#: upstream outage must not add a stall to each one.
_UNDECIDED_AT: dict[tuple[str, str], float] = {}
RETRY_UNDECIDED_AFTER_S = 60.0


def _probe_json(url: str, headers: dict[str, str], timeout: float) -> Any | None:
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _post_probe(
    url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float
) -> tuple[int, str] | None:
    """POST ``payload`` and return ``(status, body)``; ``None`` when nothing answered."""
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, headers={**headers, "Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - the body is optional evidence
            detail = ""
        return int(exc.code), detail
    except (urllib.error.URLError, OSError, ValueError):
        return None


def model_refused(status: int, detail: str) -> bool:
    """True when an HTTP error says the route does not serve the requested model.

    Known shapes: OpenAI's ``404 model_not_found``; the ChatGPT login's
    ``400 The '<id>' model is not supported when using Codex with a ChatGPT
    account``; a vendor's ``model_decommissioned``. Any other error (a bad
    parameter, a missing route, a server fault) is not a refusal.
    """
    if status not in _REFUSAL_STATUSES:
        return False
    low = (detail or "").lower()
    return any(phrase in low for phrase in _REFUSAL_PHRASES)


def model_suspended(status: int, detail: str) -> bool:
    """True for the gateway's ``auth_unavailable``: no login of its own can serve the model now.

    The gateway answers this for twelve hours after the upstream refused a
    model, and drops the model from its listing for as long. It answers the
    same for a minute after an upstream fault, with the listing unchanged,
    and for half an hour after a rejected login. So it is a refusal only
    when the listing has dropped the model, and it is acted on only when
    another model answers (:func:`reconcile_model`).
    """
    return not 200 <= status < 300 and _SUSPENDED_MARKER in (detail or "").lower()


def model_answers(
    spec: RouteSpec,
    model: str | None,
    *,
    key: str | None = None,
    probe: PostProbe | None = None,
    timeout: float = 10.0,
    offered: tuple[str, ...] | None = None,
) -> bool | None:
    """Ask the route's own endpoint for one token from ``model``.

    Live finding F-129 (2026-09-03): the codex gateway's ``/models`` listing
    fluctuates (gpt-5.6-sol absent at 20:12, callable at 20:14, listed again
    at 20:22), and on 2027-01-01 it still listed two models the login had
    stopped serving. A call decides: ``True`` when the model answered;
    ``False`` when the route refused the model (:func:`model_refused`), or
    suspended it and dropped it from the listing the caller passes as
    ``offered`` (:func:`model_suspended`); ``None`` when nothing can be told
    (no base_url, another wire format, a timeout or any other error).
    """
    if not model or not spec.base_url or spec.wire != WIRE_OPENAI_CHAT:
        return None
    headers: dict[str, str] = {}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    url = f"{spec.base_url.rstrip('/')}/chat/completions"
    payload = {"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1}
    result = (probe or _post_probe)(url, headers, payload, timeout)
    if result is None:
        return None
    status, detail = result
    if 200 <= status < 300:
        return True
    if model_refused(status, detail):
        return False
    if model_suspended(status, detail) and offered is not None and model not in offered:
        return False
    return None


def models_from_listing(payload: Any) -> list[str]:
    """Return the model ids of an OpenAI-style ``/models`` listing."""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    out: list[str] = []
    for item in data:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            out.append(item["id"])
    return out


def offered_models(
    spec: RouteSpec,
    *,
    key: str | None = None,
    probe: Probe | None = None,
    timeout: float = 3.0,
) -> tuple[str, ...] | None:
    """What the route's gateway lists, or ``None`` when it cannot be asked.

    Only routes with a ``detect_url`` are probed. The route's key goes in
    the bearer header: a keyless probe of the codex gateway returns an
    error object, not the listing (that read as "0 models" in the live
    test until the key was sent). On a ``call_decides`` route the listing
    says what the gateway knows of, not what the login behind it serves.
    """
    if not spec.detect_url:
        return None
    headers: dict[str, str] = {}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    payload = (probe or _probe_json)(spec.detect_url, headers, timeout)
    if payload is None:
        return None
    if isinstance(payload, dict) and payload.get("error") and not payload.get("data"):
        return None
    return tuple(models_from_listing(payload))


def at_base_url(spec: RouteSpec, base_url: str | None) -> RouteSpec:
    """``spec`` pointed at the base URL the route is configured with.

    A gateway on another port is set as ``[<route>] base_url``; the check
    has to ask the gateway the calls go to, not the table's default port.
    The listing URL moves with it when it sits under the table's base URL.
    """
    default = spec.base_url.rstrip("/")
    base = (base_url or "").rstrip("/")
    if not base or base == default:
        return spec
    detect = spec.detect_url
    if default and detect.startswith(default):
        detect = base + detect[len(default):]
    return replace(spec, base_url=base, detect_url=detect)


def first_answering_sibling(
    spec: RouteSpec, configured: str | None, candidate_answers: Callable[[str], bool | None]
) -> str | None:
    """The first model on the route's menu, other than ``configured``, that answers a call."""
    for candidate in spec.model_menu:
        if candidate != configured and candidate_answers(candidate) is True:
            return candidate
    return None


def reconcile_model(
    spec: RouteSpec,
    configured: str | None,
    offered: tuple[str, ...] | None,
    answers: bool | None = None,
    *,
    candidate_answers: Callable[[str], bool | None] | None = None,
) -> tuple[str | None, str | None]:
    """Return ``(model_to_use, note)``.

    * the route does not serve the configured model (``answers`` False),
      listed or not: use the first menu sibling that itself answers a call
      (``candidate_answers``), with a one-line note naming the swap and the
      command that pins it; without a prober, the first menu sibling the
      listing carries; when nothing qualifies, keep the model and say so;
    * the model answered but the listing lacks it (F-129: the listing
      fluctuates): keep it, one note;
    * anything else (no listing, listed, or nothing can be told): keep the
      configured model, no note; the first real call carries its own remedy.
    """
    if not configured:
        return configured, None
    shown = ""
    if offered:
        shown = ", ".join(offered[:6]) + (", ..." if len(offered) > 6 else "")
    if answers is False:
        if candidate_answers is not None:
            replacement = first_answering_sibling(spec, configured, candidate_answers)
        else:
            replacement = next((m for m in spec.model_menu if m != configured and m in (offered or ())), None)
        if replacement is None:
            return configured, (
                f"{configured} does not answer on the {spec.name} route, and no other model on the "
                f"route's menu does. Check the login behind the route, or pick a model your plan "
                f"serves with `aiswmm model --provider {spec.name} --model <id>`"
                + (f" (listed: {shown})." if shown else ".")
            )
        return replacement, (
            f"{configured} is not offered by the {spec.name} gateway (retired, or not on this plan); "
            f"using {replacement} for this session. "
            f"Pin it with `aiswmm model --provider {spec.name} --model {replacement}`."
        )
    if not offered or configured in offered:
        return configured, None
    if answers is True:
        return configured, (
            f"{configured} is missing from the {spec.name} gateway's model listing but "
            f"answers; keeping it (the listing fluctuates)."
        )
    return configured, None


def served_model(
    route: str, model: str | None, *, key: str | None = None, base_url: str | None = None
) -> tuple[str | None, str | None]:
    """The model to call on ``route`` in place of the configured ``model``, and a note when there is one.

    For every place that builds a provider from the configured model (the
    session, the proposal drafter, the gap fill): a model the route stopped
    serving is replaced there by the first menu sibling that answers, so a
    config that still pins a retired model keeps working. A model passed on
    the command line is the user's call and never comes here.

    Routes without a ``detect_url`` are returned as configured, with no
    call. On the others the listing is read first. A ``call_decides`` route
    is always called. Any other route is called only for a model its
    listing lacks, and never when the listing reads empty: a local
    runtime's listing is what is installed, a call there can load a model
    into memory, and Ollama's own listing format reads as empty here. A
    settled answer is kept for the process; an undecided one (a timeout, a
    gateway error, nothing on the menu answered) is asked again after
    :data:`RETRY_UNDECIDED_AFTER_S`, not on every turn.
    """
    spec = ROUTES.get(route)
    if spec is None or not spec.detect_url or not model:
        return model, None
    spec = at_base_url(spec, base_url)
    cache_key = (route, model)
    cached = _SERVED.get(cache_key)
    if cached is not None:
        return cached
    asked = _UNDECIDED_AT.get(cache_key)
    if asked is not None and time.monotonic() - asked < RETRY_UNDECIDED_AFTER_S:
        return model, None
    offered = offered_models(spec, key=key)
    if offered is None:
        return model, None
    if not spec.call_decides and (not offered or model in offered):
        _SERVED[cache_key] = (model, None)
        return model, None
    answers = model_answers(spec, model, key=key, offered=offered, timeout=SESSION_PROBE_TIMEOUT_S)
    if answers is None:
        _UNDECIDED_AT[cache_key] = time.monotonic()
        return model, None
    chosen, note = reconcile_model(
        spec,
        model,
        offered,
        answers=answers,
        candidate_answers=lambda candidate: model_answers(
            spec, candidate, key=key, timeout=SESSION_PROBE_TIMEOUT_S
        ),
    )
    if answers is True or chosen != model:
        _SERVED[cache_key] = (chosen, note)
    else:
        _UNDECIDED_AT[cache_key] = time.monotonic()
    return chosen, note


def model_not_found_hint(status: int, detail: str) -> str:
    """The remedy to append to an HTTP error that says the route does not serve the model."""
    if model_refused(status, detail):
        return " The configured model is not offered by this route; run `aiswmm setup` to pick an offered model."
    if model_suspended(status, detail):
        return (
            " The gateway has no login serving this model right now: `aiswmm doctor` tells "
            "whether the model is still served and names one that answers when it is not; "
            "if the login expired, `aiswmm gateway login` signs in again."
        )
    return ""


def route_spec(name: str) -> RouteSpec | None:
    return ROUTES.get(name)


__all__ = [
    "RETRY_UNDECIDED_AFTER_S",
    "SESSION_PROBE_TIMEOUT_S",
    "at_base_url",
    "first_answering_sibling",
    "model_answers",
    "model_not_found_hint",
    "model_refused",
    "model_suspended",
    "models_from_listing",
    "offered_models",
    "reconcile_model",
    "route_spec",
    "served_model",
]
