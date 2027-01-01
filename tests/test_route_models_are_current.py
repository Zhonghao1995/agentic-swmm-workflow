"""Every route's shipped model ids are ones the route serves (F-177, 2027-01-01).

The codex route shipped a default the ChatGPT login had stopped serving, a
menu whose second entry was retired too, and an OpenAI menu entry that never
existed. These are the invariants and the ids that must not come back.
"""
from __future__ import annotations

import pytest

from agentic_swmm.providers.routes import ROUTES


@pytest.mark.parametrize("name", sorted(ROUTES))
def test_a_routes_default_leads_its_menu(name: str) -> None:
    spec = ROUTES[name]
    if not spec.model_menu:
        assert spec.default_model == "", name
        return
    assert spec.default_model == spec.model_menu[0], name
    assert len(set(spec.model_menu)) == len(spec.model_menu), name


@pytest.mark.parametrize(
    "route, retired",
    [
        ("codex", "gpt-5.6-sol"),  # refused by the ChatGPT login since 2026-12
        ("codex", "gpt-5.6-terra"),
        ("openai", "gpt-5.5-mini"),  # never existed on the API (404)
        ("openrouter", "anthropic/claude-sonnet-4-6"),  # OpenRouter spells it with a dot
        ("deepseek", "deepseek-chat"),  # discontinued 2026-07-24
        ("deepseek", "deepseek-reasoner"),
        ("groq", "qwen/qwen3-32b"),  # shut down 2026-07-17
        ("groq", "llama-3.3-70b-versatile"),  # shut down for free and developer tiers 2026-08-16
    ],
)
def test_a_retired_id_is_not_shipped(route: str, retired: str) -> None:
    spec = ROUTES[route]
    assert retired != spec.default_model and retired not in spec.model_menu


def test_the_codex_route_defaults_to_the_stated_successor() -> None:
    codex = ROUTES["codex"]
    assert codex.default_model == "gpt-6.2-sol"
    # the last entry is what the smaller plans are served; the swap tries the menu in order
    assert codex.model_menu[-1] == "gpt-6-luna"
