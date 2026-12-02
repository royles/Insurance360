"""Normalize raw model text before JSON parsing (reasoning blocks, fences, prose)."""

from __future__ import annotations

import json
import re
from typing import Any

_REASONING_BLOCK = re.compile(
    r"<(think|thinking|reasoning)>[\s\S]*?</\1>",
    flags=re.IGNORECASE,
)
_UNCLOSED_REASONING = re.compile(r"<(think|thinking|reasoning)>[\s\S]*$", flags=re.IGNORECASE)
_HARMONY_FINAL = "<|channel|>final<|message|>"
_FENCE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", flags=re.IGNORECASE)


def strip_reasoning(text: str) -> str:
    """Drop reasoning-model scratchpad so only the final answer remains."""
    cleaned = text or ""
    if _HARMONY_FINAL in cleaned:
        cleaned = cleaned.rsplit(_HARMONY_FINAL, 1)[1]
        cleaned = cleaned.split("<|end|>", 1)[0].split("<|return|>", 1)[0]
    cleaned = _REASONING_BLOCK.sub("", cleaned)
    # Some servers strip the opening tag and only emit the closing one.
    for closer in ("</think>", "</thinking>", "</reasoning>"):
        idx = cleaned.lower().rfind(closer)
        if idx >= 0:
            cleaned = cleaned[idx + len(closer) :]
    cleaned = _UNCLOSED_REASONING.sub("", cleaned)
    return cleaned.strip()


def clean_model_text(text: str) -> str:
    """Strip reasoning blocks and unwrap the first markdown code fence, if any."""
    cleaned = strip_reasoning(text)
    fenced = _FENCE.search(cleaned)
    if fenced:
        return fenced.group(1).strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def extract_json_object(text: str) -> dict[str, Any]:
    """Return the first JSON object in model text; raise ValueError if none parses."""
    cleaned = clean_model_text(text)
    if not cleaned:
        raise ValueError("Model returned an empty response")
    decoder = json.JSONDecoder()
    start = cleaned.find("{")
    while start >= 0:
        try:
            data, _end = decoder.raw_decode(cleaned[start:])
        except json.JSONDecodeError:
            start = cleaned.find("{", start + 1)
            continue
        if isinstance(data, dict):
            return data
        start = cleaned.find("{", start + 1)
    raise ValueError("Model did not return JSON")


def preview(text: str, limit: int = 200) -> str:
    """Single-line snippet of raw model output for logs."""
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"
