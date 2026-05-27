"""Tests for LLM JSON parsing and model selection."""

import os

from manualscope.config import LLMConfig
from manualscope.llm import _parse_json_response


def test_parses_three_keys():
    raw = '{"overview":"o","purpose":"p","screen_caption":"c"}'
    assert _parse_json_response(raw) == {"overview": "o", "purpose": "p", "screen_caption": "c"}


def test_strips_code_fences():
    d = _parse_json_response('```json\n{"overview":"o","purpose":"p"}\n```')
    assert d == {"overview": "o", "purpose": "p"}


def test_list_value_is_joined():
    d = _parse_json_response('{"overview":["a","b"],"purpose":"p","screen_caption":"c"}')
    assert d["overview"] == "a\nb"


def test_ignores_unknown_keys():
    d = _parse_json_response('{"overview":"o","extra":"x","purpose":"p","screen_caption":"c"}')
    assert set(d) == {"overview", "purpose", "screen_caption"}


def test_nested_text_dict_value():
    d = _parse_json_response('{"overview":{"text":"o"},"purpose":"p","screen_caption":"c"}')
    assert d["overview"] == "o"


# ---- model selection -------------------------------------------------------

def _without_env(fn):
    old = os.environ.pop("ANTHROPIC_API_KEY", None)
    try:
        fn()
    finally:
        if old is not None:
            os.environ["ANTHROPIC_API_KEY"] = old


def test_resolve_local_when_no_key():
    _without_env(lambda: (
        _assert_eq(LLMConfig(provider="ollama", model="mistral").resolve_provider_model(), ("ollama", "mistral"))
    ))


def test_resolve_frontier_with_inline_key():
    _without_env(lambda: (
        _assert_eq(
            LLMConfig(provider="ollama", model="mistral", api_key="sk-x").resolve_provider_model(),
            ("anthropic", "claude-sonnet-4-6"),
        )
    ))


def test_resolve_keeps_explicit_claude_model():
    _without_env(lambda: (
        _assert_eq(
            LLMConfig(model="claude-opus-4-7", api_key="sk-x").resolve_provider_model(),
            ("anthropic", "claude-opus-4-7"),
        )
    ))


def test_resolve_frontier_with_env_key():
    old = os.environ.get("ANTHROPIC_API_KEY")
    os.environ["ANTHROPIC_API_KEY"] = "sk-env"
    try:
        p, m = LLMConfig(provider="ollama", model="mistral").resolve_provider_model()
        assert (p, m) == ("anthropic", "claude-sonnet-4-6")
    finally:
        if old is None:
            os.environ.pop("ANTHROPIC_API_KEY", None)
        else:
            os.environ["ANTHROPIC_API_KEY"] = old


def _assert_eq(got, want):
    assert got == want, f"{got!r} != {want!r}"
