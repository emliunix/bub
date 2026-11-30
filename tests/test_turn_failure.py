"""A model turn that ends in an error must reach its channel as a failed turn.

The stream a `run_model_stream` hook returns can end with an `ErrorEvent`, as when the agent loop behind it dies
(a failed model call, the step limit). The turn then has no reply to give, even if it produced text before the
error. The failure travels on the turn's own outbound: kind "error" and the reason in its context.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pluggy
import pytest
from republic import AsyncStreamEvents, ErrorEvent, FinalEvent, TextEvent

from bub import configure
from bub.channels.message import ChannelMessage
from bub.envelope import field_of
from bub.framework import BubFramework
from bub.hook_runtime import HookRuntime
from bub.hookspecs import BUB_HOOK_NAMESPACE, BubHookSpecs, hookimpl

THE_ERROR = RuntimeError("stream ended without final event")
REASON = "RuntimeError: stream ended without final event"


def _stream(*events: Any) -> AsyncStreamEvents:
    async def iterator() -> Iterator[Any]:
        for event in events:
            yield event

    return AsyncStreamEvents(iterator())


def _dying_stream() -> AsyncStreamEvents:
    """Some text, then the error the agent loop raises when its model call fails."""

    return _stream(TextEvent(content="partial"), ErrorEvent(error=THE_ERROR))


def _healthy_stream() -> AsyncStreamEvents:
    return _stream(TextEvent(content="all"), TextEvent(content=" good"), FinalEvent(result=None))


class TurnPlugin:
    """The hooks one turn needs, with a scripted model stream and a record of what leaves the turn."""

    def __init__(self, stream: AsyncStreamEvents, renders: str = "dict") -> None:
        self.stream = stream
        self.renders = renders
        self.rendered: list[Any] = []
        self.saved: list[str] = []
        self.errors: list[tuple[str, str]] = []

    @hookimpl
    def resolve_session(self, message) -> str:
        return "session"

    @hookimpl
    def load_state(self, message, session_id) -> dict[str, str]:
        return {}

    @hookimpl
    def build_prompt(self, message, session_id, state) -> str:
        return "prompt"

    @hookimpl
    async def run_model_stream(self, prompt, session_id, state) -> AsyncStreamEvents:
        return self.stream

    @hookimpl
    async def save_state(self, session_id, state, message, model_output) -> None:
        self.saved.append(model_output)

    @hookimpl
    async def on_error(self, stage: str, error: Exception, message) -> None:
        self.errors.append((stage, str(error)))

    @hookimpl
    def render_outbound(self, message, session_id, state, model_output):
        if self.renders == "dict":
            outbound: Any = {"content": model_output, "channel": "cli", "chat_id": "room"}
        else:
            outbound = ChannelMessage(
                session_id=session_id, channel="cli", chat_id="room", content=model_output, kind="normal"
            )
        self.rendered.append(outbound)
        return [outbound]


def _framework_with(plugin: Any) -> BubFramework:
    framework = BubFramework()
    framework._plugin_manager.register(plugin, name="turn")
    return framework


def _inbound() -> ChannelMessage:
    return ChannelMessage(session_id="s", channel="cli", chat_id="room", content="hi")


@pytest.fixture
def isolated_config(write_config: Callable[..., Path], monkeypatch: pytest.MonkeyPatch) -> Path:
    config_file = write_config("")
    monkeypatch.chdir(config_file.parent)
    configure._global_config.clear()
    configure.load(config_file)
    return config_file


@pytest.mark.asyncio
async def test_turn_that_ends_in_an_error_is_failed_without_streaming(isolated_config: Path) -> None:
    plugin = TurnPlugin(_dying_stream())
    framework = _framework_with(plugin)

    result = await framework.process_inbound(_inbound())

    assert result.model_output == "partial"  # the text before the error is kept
    assert plugin.saved == ["partial"]
    assert [field_of(outbound, "kind") for outbound in result.outbounds] == ["error"]
    assert field_of(result.outbounds[0], "context") == {"error": REASON}
    assert field_of(result.outbounds[0], "content") == "partial"
    assert plugin.errors == []  # no separate error message for the channel


@pytest.mark.asyncio
async def test_turn_that_ends_in_an_error_is_failed_with_streaming(isolated_config: Path) -> None:
    plugin = TurnPlugin(_dying_stream())
    framework = _framework_with(plugin)

    result = await framework.process_inbound(_inbound(), stream_output=True)

    assert result.model_output == "partial"
    assert [field_of(outbound, "kind") for outbound in result.outbounds] == ["error"]
    assert field_of(result.outbounds[0], "context") == {"error": REASON}
    # Streaming keeps the error notice it already sent on an error event.
    assert plugin.errors == [("run_model", "stream ended without final event")]


@pytest.mark.parametrize("stream_output", [False, True])
@pytest.mark.asyncio
async def test_turn_that_ends_normally_is_not_marked(isolated_config: Path, stream_output: bool) -> None:
    plugin = TurnPlugin(_healthy_stream())
    framework = _framework_with(plugin)

    result = await framework.process_inbound(_inbound(), stream_output=stream_output)

    assert result.model_output == "all good"
    assert [field_of(outbound, "kind") for outbound in result.outbounds] == [None]
    assert not field_of(result.outbounds[0], "context")
    assert plugin.errors == []


@pytest.mark.asyncio
async def test_reason_on_a_failed_turn_is_bounded(isolated_config: Path) -> None:
    from bub.framework import ERROR_TEXT_LIMIT

    plugin = TurnPlugin(_stream(ErrorEvent(error=RuntimeError("x" * 5000))))
    framework = _framework_with(plugin)

    result = await framework.process_inbound(_inbound())

    reason = field_of(result.outbounds[0], "context")["error"]
    assert reason == "RuntimeError: " + "x" * (ERROR_TEXT_LIMIT - len("RuntimeError: "))


@pytest.mark.asyncio
async def test_fallback_outbound_of_a_failed_turn_is_marked(isolated_config: Path) -> None:
    class NoRenderer(TurnPlugin):
        renders = "none"

        @hookimpl
        def render_outbound(self, message, session_id, state, model_output):
            return None

    framework = _framework_with(NoRenderer(_dying_stream()))

    result = await framework.process_inbound(_inbound())

    assert result.outbounds == [
        {
            "content": "partial",
            "session_id": "session",
            "channel": "cli",
            "chat_id": "room",
            "kind": "error",
            "context": {"error": REASON},
        }
    ]


@pytest.mark.asyncio
async def test_channel_message_of_a_failed_turn_is_marked_as_a_copy(isolated_config: Path) -> None:
    plugin = TurnPlugin(_dying_stream(), renders="message")
    framework = _framework_with(plugin)

    result = await framework.process_inbound(_inbound())

    outbound = result.outbounds[0]
    assert isinstance(outbound, ChannelMessage)
    assert outbound.kind == "error"
    assert outbound.context["error"] == REASON
    assert outbound.context["chat_id"] == "room"  # the message's own context is kept
    assert outbound.content == "partial"
    assert [field_of(message, "kind") for message in plugin.rendered] == ["normal"]  # the plugin's object is untouched


@pytest.mark.asyncio
async def test_collecting_a_failed_stream_raises_instead_of_returning_its_text() -> None:
    manager = pluggy.PluginManager(BUB_HOOK_NAMESPACE)
    manager.add_hookspecs(BubHookSpecs)
    from bub.hook_runtime import ModelStreamError

    manager.register(TurnPlugin(_dying_stream()), name="turn")
    runtime = HookRuntime(manager)

    with pytest.raises(ModelStreamError) as raised:
        await runtime.run_model(prompt="prompt", session_id="session", state={})

    assert raised.value.error is THE_ERROR
    assert raised.value.partial_output == "partial"
    assert str(raised.value) == REASON


@pytest.mark.asyncio
async def test_collecting_a_healthy_stream_returns_its_text() -> None:
    manager = pluggy.PluginManager(BUB_HOOK_NAMESPACE)
    manager.add_hookspecs(BubHookSpecs)
    manager.register(TurnPlugin(_healthy_stream()), name="turn")
    runtime = HookRuntime(manager)

    assert await runtime.run_model(prompt="prompt", session_id="session", state={}) == "all good"
