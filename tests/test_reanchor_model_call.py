"""The first model call after a tool step anchors the tape must carry a turn for the model.

After `tape.handoff`, `compact` (an anchor plus an assistant summary), `tape.reset` or an auto
handoff, the context window opens after the anchor and holds nothing that addresses the model.
GLM rejects such a request with error 1214, `messages parameter is invalid`.

The tests drive the real agent loop, TapeService, TapeSession and ToolExecutor over an in-memory
store with the Bub context selector; only the chat client is scripted. All content is synthetic.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import replace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from republic import AsyncStreamEvents, ToolContext
from republic.core.errors import ErrorKind, RepublicError
from republic.core.results import ErrorEvent, FinalEvent, LLMResult, PreparedChat, StreamEvent, TextEvent
from republic.tape.context import TapeContext
from republic.tape.entries import TapeEntry

import bub.builtin.tools  # noqa: F401  (registers the builtin tools)
from bub.builtin.agent import Agent
from bub.builtin.context import _select_messages
from bub.builtin.settings import AgentSettings
from bub.tools import REGISTRY, tool

TAPE_NAME = "telegram:1"
SYSTEM = "system"
PROMPT = "synthetic prompt"
SUMMARY = "synthetic summary"
REPLY = "synthetic reply"
CONTEXT_LENGTH_ERROR = RepublicError(ErrorKind.INVALID_INPUT, "maximum context length exceeded")
_SCRIPTED_REQUEST = PreparedChat(model="", provider="", entries=[], run_id="scripted")

type Turn = Callable[[Agent, dict[str, Any], list[str]], Awaitable[str]]


class _ScriptedChat:
    """Stands in for ChatClient: records the messages of every call and replies from a script."""

    def __init__(self, replies: list[LLMResult | RepublicError]) -> None:
        self.replies = replies
        self.calls: list[list[dict[str, Any]]] = []

    async def chat(self, prepared: PreparedChat, messages: list[dict[str, Any]]) -> LLMResult:
        self.calls.append(messages)
        reply = self.replies[len(self.calls) - 1]
        if isinstance(reply, RepublicError):
            raise reply
        return replace(reply, request=prepared)

    async def stream(self, prepared: PreparedChat, messages: list[dict[str, Any]]) -> AsyncStreamEvents[LLMResult]:
        self.calls.append(messages)
        reply = self.replies[len(self.calls) - 1]

        async def iterator() -> AsyncIterator[StreamEvent[LLMResult]]:
            match reply:
                case RepublicError() as error:
                    yield ErrorEvent(error=error)
                case LLMResult() as result:
                    if result.text:
                        yield TextEvent(content=result.text)
                    yield FinalEvent(result=replace(result, request=prepared))

        return AsyncStreamEvents(iterator())


def _text(text: str) -> LLMResult:
    return LLMResult(request=_SCRIPTED_REQUEST, text=text)


def _tool_call(name: str, arguments: dict[str, Any]) -> LLMResult:
    return LLMResult(
        request=_SCRIPTED_REQUEST,
        tool_calls=[{"id": "call_1", "type": "function", "function": {"name": name, "arguments": arguments}}],
    )


def _make_agent(replies: list[LLMResult | RepublicError]) -> tuple[Agent, _ScriptedChat]:
    """Build an Agent on an in-memory tape with the Bub context selector and a scripted chat client."""
    framework = MagicMock()
    framework.get_tape_store.return_value = None  # no store: TapeService falls back to InMemoryTapeStore
    framework.get_system_prompt.return_value = ""
    framework.build_tape_context.return_value = TapeContext(select=_select_messages)

    with patch.object(Agent, "__init__", lambda self, fw: None):
        agent = Agent.__new__(Agent)
    agent.settings = AgentSettings.model_construct(model="test:model", api_key="k", api_base="b")
    agent.framework = framework
    agent._resolve_model = lambda override: ("zai", "GLM-5.4")
    chat = _ScriptedChat(replies)
    agent._chat = chat
    return agent, chat


def _state(agent: Agent, tmp_path: Any) -> dict[str, Any]:
    return {"session_id": TAPE_NAME, "_runtime_workspace": str(tmp_path), "_runtime_agent": agent}


async def _run(agent: Agent, state: dict[str, Any], allowed_tools: list[str]) -> str:
    return await agent.run(tape_name=TAPE_NAME, prompt=PROMPT, steering=None, state=state, allowed_tools=allowed_tools)


async def _run_stream(agent: Agent, state: dict[str, Any], allowed_tools: list[str]) -> str:
    stream = await agent.run_stream(
        tape_name=TAPE_NAME, prompt=PROMPT, steering=None, state=state, allowed_tools=allowed_tools
    )
    events = [event async for event in stream]
    return "".join(event.content or "" for event in events if isinstance(event, TextEvent))


def _roles(messages: list[dict[str, Any]]) -> list[str]:
    return [message["role"] for message in messages]


@pytest.fixture
def register_compact_tool() -> Iterator[Callable[[str], str]]:
    """Register a tool that writes what `compact` writes, through the same TapeService calls."""
    names: list[str] = []

    def register(summary_role: str) -> str:
        @tool(name=f"tests_compact_{summary_role}", context=True)
        async def compact(*, context: ToolContext) -> str:
            """Write a compaction anchor, then the summary message, to the current tape."""
            agent = context.state["_runtime_agent"]
            tape = context.tape or ""
            await agent.tapes.handoff(tape, name="compaction")
            await agent.tapes.append_entry(
                tape,
                TapeEntry.message({"role": summary_role, "content": SUMMARY, "reasoning_content": ""}),
            )
            return "MkUnit :: Unit"

        names.append(compact.name)
        return compact.name

    yield register
    for name in names:
        REGISTRY.pop(name, None)


@pytest.mark.parametrize("turn", [_run_stream, _run], ids=["stream", "non-stream"])
@pytest.mark.parametrize(
    ("tool_name", "arguments", "result_fragment"),
    [
        ("tape_handoff", {"name": "closing", "summary": SUMMARY}, "anchor added: closing/"),
        ("tape_reset", {}, "ok"),
    ],
    ids=["handoff", "reset"],
)
@pytest.mark.asyncio
async def test_model_call_after_tape_anchoring_tool_ends_with_turn_for_model(
    turn: Turn, tool_name: str, arguments: dict[str, Any], result_fragment: str, tmp_path: Any
) -> None:
    agent, chat = _make_agent([_tool_call(tool_name, arguments), _text(REPLY)])
    state = _state(agent, tmp_path)
    allowed_tools = [tool_name.replace("_", ".")]

    assert await turn(agent, state, allowed_tools) == REPLY

    assert [_roles(call) for call in chat.calls] == [[SYSTEM, "user"], [SYSTEM, "user"]]
    reopened = chat.calls[1][-1]["content"]
    assert result_fragment in reopened
    if "summary" in arguments:  # only the handoff tool is given a summary to carry over
        assert SUMMARY in reopened

    # The next turn keeps reading the window the anchor opened.
    chat.replies.append(_text("second reply"))
    assert await turn(agent, state, allowed_tools) == "second reply"
    assert _roles(chat.calls[2]) == [SYSTEM, "user", "assistant", "user"]


@pytest.mark.parametrize(
    ("summary_role", "expected"), [("assistant", [SYSTEM, "assistant", "user"]), ("user", [SYSTEM, "user"])]
)
@pytest.mark.asyncio
async def test_model_call_after_compact_ends_with_turn_for_model(
    register_compact_tool: Callable[[str], str], summary_role: str, expected: list[str], tmp_path: Any
) -> None:
    tool_name = register_compact_tool(summary_role)
    agent, chat = _make_agent([_tool_call(tool_name, {}), _text(REPLY)])

    assert await _run_stream(agent, _state(agent, tmp_path), [tool_name]) == REPLY

    assert [_roles(call) for call in chat.calls] == [[SYSTEM, "user"], expected]
    last = chat.calls[1][-1]["content"]
    # A user summary re-opens the window by itself; an assistant summary needs the carried tool results.
    assert last == SUMMARY if summary_role == "user" else "MkUnit :: Unit" in last


@pytest.mark.parametrize("turn", [_run_stream, _run], ids=["stream", "non-stream"])
@pytest.mark.asyncio
async def test_model_call_after_auto_handoff_ends_with_turn_for_model(turn: Turn, tmp_path: Any) -> None:
    agent, chat = _make_agent([CONTEXT_LENGTH_ERROR, _text(REPLY)])

    assert await turn(agent, _state(agent, tmp_path), ["bash"]) == REPLY

    assert [_roles(call) for call in chat.calls] == [[SYSTEM, "user"], [SYSTEM, "user"]]
    assert "auto handoff anchor was inserted" in chat.calls[1][-1]["content"]
