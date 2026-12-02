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
from customer360.llm.errors import LLMError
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


def _sse(deltas: list[dict], finish_reason: str | None = None) -> bytes:
    chunks = [{"choices": [{"delta": d}]} for d in deltas]
    if finish_reason:
        chunks.append({"choices": [{"delta": {}, "finish_reason": finish_reason}]})
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return body.encode()


def _capture_stream_requests(monkeypatch: pytest.MonkeyPatch, responses: list) -> list[dict]:
    sent: list[dict] = []

    def fake_urlopen(request, **_):
        sent.append(json.loads(request.data))
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return _FakeResponse(result)

    monkeypatch.setattr(openai_compatible.urllib.request, "urlopen", fake_urlopen)
    return sent


def _stream(**kwargs) -> str:
    return "".join(
        openai_compatible.stream_openai_compatible_text(
            system_prompt="s", user_prompt="u", config=PRIVATEAI, **kwargs
        )
    )


def test_privateai_disables_thinking_and_requests_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _capture_stream_requests(
        monkeypatch,
        [_sse([{"reasoning_content": "short plan"}, {"content": json.dumps(ACTION)}])],
    )
    assert json.loads(_stream(json_mode=True)) == ACTION
    assert sent[0]["chat_template_kwargs"] == {"enable_thinking": False}
    assert sent[0]["response_format"] == {"type": "json_object"}


def test_privateai_stream_never_returns_reasoning_as_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _capture_stream_requests(
        monkeypatch,
        [_sse([{"reasoning_content": "We need to produce a JSON object"}], "length")],
    )
    with pytest.raises(LLMError, match="finish_reason=length"):
        _stream(json_mode=True)


def test_privateai_retries_without_optional_params_on_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rejected = openai_compatible.urllib.error.HTTPError(
        "http://llm.local", 400, "Bad Request", {}, io.BytesIO(b"Unrecognized request argument: chat_template_kwargs")
    )
    sent = _capture_stream_requests(monkeypatch, [rejected, _sse([{"content": json.dumps(ACTION)}])])
    assert json.loads(_stream(json_mode=True)) == ACTION
    assert "chat_template_kwargs" not in sent[1] and "response_format" not in sent[1]


def test_privateai_invoke_reports_missing_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "choices": [
            {"message": {"content": None, "reasoning": "We need to"}, "finish_reason": "length"}
        ]
    }
    monkeypatch.setattr(openai_compatible, "_post_chat_completion", lambda **_: payload)
    with pytest.raises(LLMError, match="raise max tokens"):
        openai_compatible.invoke_openai_compatible_text(
            system_prompt="s", user_prompt="u", config=PRIVATEAI, json_mode=True
        )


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
