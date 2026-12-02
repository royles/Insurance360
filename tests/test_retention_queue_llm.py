"""Retention queue LLM JSON parsing and length limits."""

from __future__ import annotations

import io
import json
import sqlite3

import pytest

from customer360.api import retention_queue_llm
from customer360.api.retention_queue_llm import (
    MAX_DETAIL_LEN,
    MAX_TITLE_LEN,
    _clamp,
    parse_single_action_json,
    stream_retention_action_events,
)
from customer360.llm import openai_compatible
from customer360.llm_provider import LlmProviderConfig

ACTION = {"title": "Call Ana", "detail": "Phone her today."}
PRIVATEAI = LlmProviderConfig(
    provider_type="openai_compatible",
    openai_base_url="http://llm.local/v1",
    openai_model_id="test-model",
    openai_api_token="t",
)


def test_parse_single_action_json_and_clamp_lengths() -> None:
    raw = """
    {
      "title": "Call Ron in Netanya about open billing question on pension policy",
      "detail": "Phone today — he searched help center twice this month and has an unresolved agent ticket about premium timing."
    }
    """
    row = parse_single_action_json(raw, 101)
    assert row["customer_id"] == 101
    action = row["recommended_action"]
    assert len(action["title"]) <= MAX_TITLE_LEN
    assert len(action["detail"]) <= MAX_DETAIL_LEN


def test_clamp_adds_ellipsis() -> None:
    long = "x" * 80
    assert len(_clamp(long, 20)) == 20
    assert _clamp(long, 20).endswith("…")


def test_parse_tolerates_prose_around_json() -> None:
    raw = f"Here is the snippet:\n```json\n{json.dumps(ACTION)}\n```"
    assert parse_single_action_json(raw, 7)["recommended_action"]["title"] == "Call Ana"


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_privateai_stream_uses_reasoning_content_when_content_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deltas = [{"reasoning_content": json.dumps(ACTION)[:10]}, {"reasoning_content": json.dumps(ACTION)[10:]}]
    body = "".join(
        f"data: {json.dumps({'choices': [{'delta': d}]})}\n\n" for d in deltas
    ) + "data: [DONE]\n\n"
    monkeypatch.setattr(
        openai_compatible.urllib.request,
        "urlopen",
        lambda *a, **k: _FakeResponse(body.encode()),
    )
    text = "".join(
        openai_compatible.stream_openai_compatible_text(
            system_prompt="s", user_prompt="u", config=PRIVATEAI, json_mode=True
        )
    )
    assert json.loads(text) == ACTION


def test_privateai_stream_prefers_content_over_reasoning(monkeypatch: pytest.MonkeyPatch) -> None:
    deltas = [{"reasoning_content": "thinking"}, {"content": json.dumps(ACTION)}]
    body = "".join(f"data: {json.dumps({'choices': [{'delta': d}]})}\n\n" for d in deltas)
    monkeypatch.setattr(
        openai_compatible.urllib.request,
        "urlopen",
        lambda *a, **k: _FakeResponse(body.encode()),
    )
    text = "".join(
        openai_compatible.stream_openai_compatible_text(
            system_prompt="s", user_prompt="u", config=PRIVATEAI
        )
    )
    assert json.loads(text) == ACTION


def test_privateai_invoke_uses_reasoning_field_when_content_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {"choices": [{"message": {"content": None, "reasoning": json.dumps(ACTION)}}]}
    monkeypatch.setattr(openai_compatible, "_post_chat_completion", lambda **_: payload)
    text, _model = openai_compatible.invoke_openai_compatible_text(
        system_prompt="s", user_prompt="u", config=PRIVATEAI, json_mode=True
    )
    assert json.loads(text) == ACTION


def _first_customer_id(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT CUSTOMER_ID FROM DIM_CUSTOMERS LIMIT 1").fetchone()[0])


@pytest.mark.parametrize("locale,language", [("fr", "French"), ("he", "Modern Hebrew"), ("en", "English")])
def test_retention_prompt_requests_title_detail_in_ui_language(
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    locale: str,
    language: str,
) -> None:
    seen: dict[str, str] = {}
    monkeypatch.setattr(retention_queue_llm, "is_llm_configured", lambda: True)

    def fake_stream(**kwargs):
        seen.update(kwargs)
        yield json.dumps(ACTION)

    monkeypatch.setattr(retention_queue_llm, "stream_text_chunks", fake_stream)
    events = list(stream_retention_action_events(conn, _first_customer_id(conn), locale=locale))

    assert events[-1].startswith(b"event: done")
    assert f"in {language}" in seen["user_prompt"]
    assert f'"title" and "detail" values in {language}' in seen["system_prompt"]
    for insight_key in ("preamble", "suggested_actions", "experience_note", "primary_focus"):
        assert insight_key not in seen["system_prompt"]
