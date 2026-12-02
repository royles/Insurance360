"""Retention queue LLM JSON parsing and length limits."""

from __future__ import annotations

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
from customer360.bedrock.client import _parse_anthropic_response
from customer360.insights.parse import parse_insight_json
from customer360.llm.response_text import extract_json_object, strip_reasoning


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


@pytest.mark.parametrize(
    "raw",
    [
        '<think>The customer has {two} policies…</think>\n{"title": "Call Ana", "detail": "Phone her today."}',
        'Thinking about churn signals.</think>{"title": "Call Ana", "detail": "Phone her today."}',
        'Here is the snippet:\n```json\n{"title": "Call Ana", "detail": "Phone her today."}\n```\nHope that helps!',
        '{"title": "Call Ana", "detail": "Phone her today."}\n\nNote: based on {last_login}.',
        '<|channel|>analysis<|message|>reasoning<|end|><|start|>assistant<|channel|>final<|message|>'
        '{"title": "Call Ana", "detail": "Phone her today."}<|return|>',
    ],
)
def test_parse_tolerates_reasoning_fences_and_prose(raw: str) -> None:
    action = parse_single_action_json(raw, 7)["recommended_action"]
    assert action["title"] == "Call Ana"
    assert action["detail"] == "Phone her today."


def test_parse_salvages_truncated_json() -> None:
    raw = '{"title": "Call Ana about her lapsed home policy", "detail": "Phone today: she searched for cancel'
    action = parse_single_action_json(raw, 7)["recommended_action"]
    assert action["title"].startswith("Call Ana")
    assert action["detail"].startswith("Phone today")


@pytest.mark.parametrize("raw", ["", "<think>still reasoning when tokens ran out", "I cannot help."])
def test_parse_rejects_output_without_json(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_single_action_json(raw, 7)


def test_strip_reasoning_and_extract() -> None:
    assert strip_reasoning("<thinking>x</thinking> answer") == "answer"
    assert extract_json_object('prose {not json} then {"a": 1}') == {"a": 1}


def test_insight_parse_ignores_reasoning_block() -> None:
    raw = '<think>plan</think>{"summary": "S", "guidance": "Call them soon about renewal.", "primary_focus": "retention"}'
    assert parse_insight_json(raw)["summary"] == "S"


def test_anthropic_response_skips_thinking_blocks() -> None:
    body = {
        "content": [
            {"type": "thinking", "thinking": "plan"},
            {"type": "text", "text": '{"a": 1}'},
        ]
    }
    assert _parse_anthropic_response(body) == '{"a": 1}'


def _events(chunks: list[bytes]) -> list[tuple[str, dict]]:
    out = []
    for chunk in chunks:
        lines = chunk.decode("utf-8").strip().splitlines()
        out.append((lines[0][len("event: ") :], json.loads(lines[1][len("data: ") :])))
    return out


def _first_customer_id(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT CUSTOMER_ID FROM DIM_CUSTOMERS LIMIT 1").fetchone()[0])


def test_stream_retries_with_invoke_when_stream_has_no_json(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(retention_queue_llm, "is_llm_configured", lambda: True)
    monkeypatch.setattr(
        retention_queue_llm,
        "stream_text_chunks",
        lambda **_: iter(["<think>", "reasoning until the token budget ran out"]),
    )

    def fake_invoke(**kwargs):
        calls.append(kwargs["user_prompt"])
        return '{"title": "Call Ana", "detail": "Phone her today."}', "test-model"

    monkeypatch.setattr(retention_queue_llm, "invoke_text", fake_invoke)

    customer_id = _first_customer_id(conn)
    events = _events(list(stream_retention_action_events(conn, customer_id, locale="en")))
    kinds = [kind for kind, _ in events]
    assert kinds[-1] == "done"
    assert "error" not in kinds
    assert events[-1][1]["recommended_action"]["title"] == "Call Ana"
    assert len(calls) == 1 and retention_queue_llm.REPAIR_SUFFIX in calls[0]


def test_stream_reports_error_when_retry_also_fails(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retention_queue_llm, "is_llm_configured", lambda: True)
    monkeypatch.setattr(retention_queue_llm, "stream_text_chunks", lambda **_: iter([]))
    monkeypatch.setattr(retention_queue_llm, "invoke_text", lambda **_: ("no json here", "m"))

    events = _events(list(stream_retention_action_events(conn, _first_customer_id(conn))))
    assert events[-1][0] == "error"
    assert "did not return JSON" in events[-1][1]["detail"]


def test_retention_prompt_uses_title_detail_language_instruction(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, str] = {}
    monkeypatch.setattr(retention_queue_llm, "is_llm_configured", lambda: True)

    def fake_stream(**kwargs):
        seen["system"] = kwargs["system_prompt"]
        yield '{"title": "Appeler Ana", "detail": "Appel aujourd\'hui."}'

    monkeypatch.setattr(retention_queue_llm, "stream_text_chunks", fake_stream)
    list(stream_retention_action_events(conn, _first_customer_id(conn), locale="fr"))
    assert '"title" and "detail"' in seen["system"]
    for insight_key in ("preamble", "suggested_actions", "experience_note", "primary_focus"):
        assert insight_key not in seen["system"]
