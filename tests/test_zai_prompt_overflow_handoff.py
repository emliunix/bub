"""The automatic hand-off at the context limit must recognise the provider's real refusal.

ZAI answers a prompt over the model's limit with HTTP 400 and the error object
`{'error': {'code': '1261', 'message': 'Prompt exceeds max length'}}` (gateway journal, 2026-11-01, three times).
The client keeps that object only as text, and the detector did not match it, so the hand-off never ran.

The tests drive the real agent loop, TapeService and TapeSession over an in-memory tape with the Bub context
selector; only the chat client is scripted. All content is synthetic; the error text is the one the journal holds.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from republic import AsyncStreamEvents
from republic.core.errors import ErrorKind, RepublicError
from republic.core.results import ErrorEvent, FinalEvent, LLMResult, PreparedChat, StreamEvent, TextEvent
from republic.tape.context import TapeContext

import bub.builtin.tools  # noqa: F401  (registers the builtin tools)
from bub.builtin.agent import CONTEXT_EXCEEDED_HAND_OFF_PROMPT, Agent, _is_context_length_error
from bub.builtin.context import _select_messages
from bub.builtin.settings import AgentSettings

TAPE_NAME = "telegram:1"
SYSTEM = "system"
PROMPT = "synthetic prompt"
REPLY = "synthetic reply"
_SCRIPTED_REQUEST = PreparedChat(model="", provider="", entries=[], run_id="scripted")

# The provider's refusal as the gateway logged it: the message of the RepublicError the agent catches.
ZAI_PROMPT_OVERFLOW_MESSAGE = (
    "zai:GLM-5.3: Error code: 400 - {'error': {'code': '1261', 'message': 'Prompt exceeds max length'}}"
)

type Turn = Callable[[Agent, dict[str, Any], list[str]], Awaitable[str]]


def _zai_refusal() -> RepublicError:
    return RepublicError(ErrorKind.INVALID_INPUT, ZAI_PROMPT_OVERFLOW_MESSAGE)


def test_the_zai_prompt_overflow_is_a_context_length_error() -> None:
    """The text the agent catches for the logged failure is the text the detector is given."""
    assert str(_zai_refusal()) == f"[{ErrorKind.INVALID_INPUT.value}] {ZAI_PROMPT_OVERFLOW_MESSAGE}"
    assert _is_context_length_error(str(_zai_refusal()))


@pytest.mark.parametrize(
    "text",
    [
        '[invalid_input] zai:GLM-5.3: Error code: 400 - {"error": {"code": "1261", "message": "Prompt exceeds max length"}}',
        "[invalid_input] zai:GLM-5.3: Error code: 400 - {'error': {'code': 1261, 'message': 'Prompt exceeds max length'}}",
    ],
    ids=["json", "numeric-code"],
)
def test_the_zai_prompt_overflow_is_recognised_in_other_printings(text: str) -> None:
    """Another client version may print the provider's object as JSON, or with the code as a number."""
    assert _is_context_length_error(text)


@pytest.mark.parametrize(
    "text",
    [
        "[invalid_input] zai:GLM-5.3: Error code: 400 - {'error': {'code': '1214', 'message': 'messages parameter is invalid'}}",
        "[temporary] zai:GLM-5.3: Error code: 429 - {'error': {'code': '1302', 'message': 'The rate limit has been reached'}}",
        "[invalid_input] zai:GLM-5.3: Error code: 400 - {'error': {'code': '12610', 'message': 'another refusal'}}",
        "[tool] bash: the command failed and printed: Prompt exceeds max length",
        "[provider] other:model: the service is unavailable",
    ],
    ids=["1214", "429", "longer-code", "tool-error-quoting-the-words", "outage"],
)
def test_ordinary_errors_are_not_context_length_errors(text: str) -> None:
    """Only the provider's code 1261 means a prompt over the limit: not its wording, not any other code."""
    assert not _is_context_length_error(text)


class _ScriptedChat:
    """Stands in for the chat client: records the messages of every call and replies from a script."""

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


@pytest.mark.parametrize("turn", [_run_stream, _run], ids=["stream", "non-stream"])
@pytest.mark.asyncio
async def test_the_real_zai_overflow_runs_the_auto_handoff_and_hands_the_model_a_user_turn(
    turn: Turn, tmp_path: Any
) -> None:
    """The logged refusal starts the hand-off, and the model call after it opens with the note for the model."""
    agent, chat = _make_agent([_zai_refusal(), _text(REPLY)])

    assert await turn(agent, _state(agent, tmp_path), ["bash"]) == REPLY

    assert [_roles(call) for call in chat.calls] == [[SYSTEM, "user"], [SYSTEM, "user"]]
    # Like any prompt, the note keeps the newlines of its source text; its words are what the model reads.
    assert chat.calls[1][-1]["content"].strip() == CONTEXT_EXCEEDED_HAND_OFF_PROMPT.strip()


@pytest.mark.asyncio
async def test_a_second_zai_overflow_after_the_handoff_is_not_handed_off_again(tmp_path: Any) -> None:
    """One hand-off per turn: a refusal that survives it is raised, and the model is not called a third time."""
    agent, chat = _make_agent([_zai_refusal(), _zai_refusal()])

    with pytest.raises(RepublicError, match="max auto handoffs reached"):
        await _run(agent, _state(agent, tmp_path), ["bash"])
    assert len(chat.calls) == 2
