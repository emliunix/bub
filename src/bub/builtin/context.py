"""Tape context helpers."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from republic import TapeContext, TapeEntry
from republic.tape.context import ReasoningStrategy
from republic.tape.session import prompt_entry


def default_tape_context() -> TapeContext:
    """Return the default context selection for Bub."""
    from bub.builtin.settings import load_settings

    settings = load_settings()
    strategy = settings.reasoning_strategy
    if isinstance(strategy, dict):
        strategy = strategy.get("default")
    if strategy:
        try:
            return TapeContext(
                select=_select_messages,
                reasoning_strategy=ReasoningStrategy(strategy),
            )
        except ValueError:
            pass
    return TapeContext(select=_select_messages)


def _select_messages(entries: Iterable[TapeEntry], _context: TapeContext) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    pending_calls: list[dict[str, Any]] = []

    for entry in entries:
        match entry.kind:
            case "anchor":
                _append_anchor_entry(messages, entry)
            case "message":
                _append_message_entry(messages, entry)
            case "tool_call":
                pending_calls = _extract_tool_calls(entry)
            case "tool_result":
                _append_tool_result_entry(messages, pending_calls, entry)
                pending_calls = []
    return messages


def _append_anchor_entry(messages: list[dict[str, Any]], entry: TapeEntry) -> None:
    messages.append({"role": "assistant", "content": _anchor_text(entry)})


def _anchor_text(entry: TapeEntry) -> str:
    payload = entry.payload
    return f"[Anchor created: {payload.get('name')}]: {json.dumps(payload.get('state'), ensure_ascii=False)}"


def _append_message_entry(messages: list[dict[str, Any]], entry: TapeEntry) -> None:
    payload = entry.payload
    if isinstance(payload, dict):
        messages.append(dict(payload))


def _extract_tool_calls(entry: TapeEntry) -> list[dict[str, Any]]:
    """Extract tool calls from a tool_call entry for pairing with tool_result entries.

    Does NOT append to messages — the assistant message with tool_calls is already
    present in the preceding message entry."""
    return _normalize_tool_calls(entry.payload.get("calls"))


def _append_tool_result_entry(
    messages: list[dict[str, Any]],
    pending_calls: list[dict[str, Any]],
    entry: TapeEntry,
) -> None:
    results = entry.payload.get("results")
    if not isinstance(results, list):
        return
    for index, result in enumerate(results):
        messages.append(_build_tool_result_message(result, pending_calls, index))


def _build_tool_result_message(
    result: object,
    pending_calls: list[dict[str, Any]],
    index: int,
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "tool", "content": _render_tool_result(result)}
    if index >= len(pending_calls):
        return message

    call = pending_calls[index]
    call_id = call.get("id")
    if isinstance(call_id, str) and call_id:
        message["tool_call_id"] = call_id

    function = call.get("function")
    if isinstance(function, dict):
        name = function.get("name")
        if isinstance(name, str) and name:
            message["name"] = name
    return message


def _normalize_tool_calls(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    calls: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, dict):
            calls.append(dict(item))
    return calls


def _render_tool_result(result: object) -> str:
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False)
    except TypeError:
        return str(result)


REOPEN_PROMPT = (
    "The tape was re-anchored by the tool calls below; entries before the newest anchor are no longer in context."
)


def reopen_entry(
    entries: list[TapeEntry],
    calls: list[dict[str, Any]],
    results: list[Any],
    **meta: Any,
) -> TapeEntry | None:
    """Return the user turn that re-opens the context window a tool step cut with an anchor, if needed.

    An anchor drops the tool turn the next model call would answer, so the window it opens must be
    re-opened by a user turn: the anchors and the tool results of that step, carried over as one message.
    A user message the step appended after the anchor re-opens the window by itself.
    """
    anchors = [entry for entry in entries if entry.kind == "anchor"]
    if not anchors:
        return None
    if any(entry.payload.get("role") == "user" for entry in entries[entries.index(anchors[-1]) + 1 :]):
        return None
    lines = [REOPEN_PROMPT, *(_anchor_text(anchor) for anchor in anchors), "Tool results:"]
    for call, result in zip(calls, results, strict=True):
        lines.append(f"[{call.get('function', {}).get('name')}] {_render_tool_result(result)}")
    return prompt_entry("\n".join(lines), **meta)
