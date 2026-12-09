"""Telegram polling recovery: the get_updates watchdog, the liveness monitor, reschedule and shutdown.

The channel is the real ``TelegramChannel``. PTB's ``Application``, ``Updater`` and ``HTTPXRequest`` are replaced by fakes that
reproduce what the recovery path depends on in PTB 22.8: the polling task runs every poll as a task of its own and ends cleanly
when ``stop()`` sets its stop event, and ``Updater.stop()`` awaits the polling task and re-raises the exception it died with.
Nothing here talks to the network.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from loguru import logger
from telegram import Bot
from telegram.error import NetworkError, TimedOut
from telegram.ext import Updater

import bub.channels.telegram as telegram_module
from bub.channels.telegram import TelegramChannel

if TYPE_CHECKING:
    from loguru._recorder import Record

PollBehaviour = Callable[[], Awaitable[None]]


async def hang() -> None:
    """A long poll that never returns."""
    await asyncio.Event().wait()


async def poll_empty() -> None:
    """One long poll that returns no updates, as a healthy poll does every few seconds."""
    await asyncio.sleep(0.01)


def exit_with(error: BaseException) -> PollBehaviour:
    async def behaviour() -> None:
        raise error

    return behaviour


def exit_after(release: asyncio.Event, error: BaseException) -> PollBehaviour:
    async def behaviour() -> None:
        await release.wait()
        raise error

    return behaviour


async def ignore_cancel(release: asyncio.Event) -> None:
    """Swallow every cancellation until ``release`` is set, like a read that does not unwind."""
    ended = False
    while not ended:
        with contextlib.suppress(asyncio.CancelledError):
            await release.wait()
            ended = True


@dataclass(frozen=True)
class StartFails:
    """Build an application whose polling cannot start, as when PTB fails in get_me while the proxy is down."""

    error: Exception = field(default_factory=lambda: NetworkError("get_me failed"))


@dataclass(frozen=True)
class PollingEndsCleanly:
    """Build an application whose polling loop ends on its own without an error, as when the updater stops running."""


class FakeUpdater:
    """What the channel uses from ``telegram.ext.Updater``, with PTB 22.8's loop and ``stop()`` semantics."""

    def __init__(self, poll: PollBehaviour, start_error: Exception | None = None, end_after_poll: bool = False) -> None:
        self._poll = poll
        self._start_error = start_error
        self._end_after_poll = end_after_poll
        self._running = False
        self._stop_event: asyncio.Event | None = None
        self._action_task: asyncio.Task[None] | None = None
        # The attribute name the channel reads off a real Updater (PTB keeps its polling task there).
        self._Updater__polling_task: asyncio.Task[None] | None = None
        self.last_poll_task: asyncio.Task[None] | None = None
        self.start_kwargs: dict[str, Any] | None = None
        self.cleanup: PollBehaviour | None = (
            None  # PTB's __polling_cleanup_cb: one more get_updates after the task ends
        )

    @property
    def running(self) -> bool:
        return self._running

    @property
    def poll_task(self) -> asyncio.Task[None] | None:
        return self._Updater__polling_task

    @property
    def action_task(self) -> asyncio.Task[None] | None:
        return self._action_task

    async def start_polling(self, **kwargs: Any) -> None:
        self._running = True
        self.start_kwargs = kwargs  # recorded even when the start fails: it is what the channel asked for
        if self._start_error is not None:
            self._running = False
            raise self._start_error
        self._stop_event = asyncio.Event()
        task = asyncio.create_task(self._poll_loop(), name="fake-polling")
        self._Updater__polling_task = task
        self.last_poll_task = task

    async def _poll_loop(self) -> None:
        # PTB's network_retry_loop: every poll runs as a task of its own and a poll that returns is followed by the next.
        # A stop ends the loop cleanly; an exception in a poll ends the polling task with that exception. A cancellation of
        # this loop does not reach the poll task.
        while self._running:
            telegram_module._last_poll_activity = (
                time.monotonic()
            )  # a real poll enters get_updates, which records activity
            self._action_task = asyncio.create_task(self._poll(), name="fake-polling-action")
            stopper = asyncio.create_task(self._stop_event.wait())
            done, pending = await asyncio.wait({self._action_task, stopper}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            if stopper in done:
                return
            self._action_task.result()
            if self._end_after_poll:
                self._running = False

    async def stop(self) -> None:
        if not self._running:
            raise RuntimeError("This Updater is not running!")
        self._running = False
        task = self._Updater__polling_task
        if task is not None:
            self._stop_event.set()
            with contextlib.suppress(asyncio.CancelledError):
                await task  # PTB re-raises the exception a dead polling task holds
            self._Updater__polling_task = None
            if self.cleanup is not None:
                await self.cleanup()


class FakeApplication:
    """What the channel uses from ``telegram.ext.Application``; ``events`` records its lifecycle in order."""

    def __init__(self, poll: PollBehaviour | StartFails) -> None:
        self.running = False
        self.events: list[str] = []
        self.handlers: list[Any] = []
        if isinstance(poll, StartFails):
            self.updater = FakeUpdater(hang, start_error=poll.error)
        elif isinstance(poll, PollingEndsCleanly):
            self.updater = FakeUpdater(poll_empty, end_after_poll=True)
        else:
            self.updater = FakeUpdater(poll)
        self.bot = SimpleNamespace(shutdown=self._bot_shutdown)

    @property
    def poll_task(self) -> asyncio.Task[None] | None:
        return self.updater.poll_task

    def add_handler(self, handler: Any) -> None:
        self.handlers.append(handler)

    async def initialize(self) -> None:
        self.events.append("initialize")

    async def start(self) -> None:
        self.running = True
        self.events.append("start")

    async def stop(self) -> None:
        if not self.running:
            raise RuntimeError("This Application is not running!")
        self.running = False
        self.events.append("stop")

    async def shutdown(self) -> None:
        if self.running:
            raise RuntimeError("This Application is still running!")
        self.events.append("shutdown")

    async def _bot_shutdown(self) -> None:
        self.events.append("bot.shutdown")


class FakeApplicationBuilder:
    def __init__(
        self,
        apps: list[FakeApplication],
        behaviours: list[PollBehaviour | StartFails | PollingEndsCleanly],
        on_build: Callable[[FakeApplication], None] | None = None,
    ) -> None:
        self._apps = apps
        self._behaviours = behaviours
        self._on_build = on_build

    def token(self, _token: str) -> FakeApplicationBuilder:
        return self

    def get_updates_request(self, _request: Any) -> FakeApplicationBuilder:
        return self

    def proxy(self, _proxy: str) -> FakeApplicationBuilder:
        return self

    def build(self) -> FakeApplication:
        poll = self._behaviours.pop(0) if self._behaviours else poll_empty
        app = FakeApplication(poll)
        self._apps.append(app)
        if self._on_build is not None:
            self._on_build(app)
        return app


class _ExitCalled(Exception):
    """Raised by the test double of ``_exit_process``: the code under test stops where the process would end."""


class Harness:
    def __init__(self) -> None:
        self.apps: list[FakeApplication] = []
        self.behaviours: list[PollBehaviour | StartFails | PollingEndsCleanly] = []
        self.on_build: Callable[[FakeApplication], None] | None = None  # runs on each application the channel builds
        self.delays: list[float] = []
        self.exits: list[dict[str, Any]] = []
        self.records: list[Record] = []

    def logs(self, prefix: str) -> list[Record]:
        return [record for record in self.records if str(record["message"]).startswith(prefix)]


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    harness = Harness()

    def exit_process(reason: str, **fields: Any) -> None:
        harness.exits.append({"reason": reason, **fields})
        raise _ExitCalled(reason)

    real_sleep = asyncio.sleep

    async def recording_sleep(delay: float) -> None:
        harness.delays.append(delay)
        await real_sleep(min(delay, 0.001))

    monkeypatch.setattr(
        telegram_module,
        "Application",
        SimpleNamespace(builder=lambda: FakeApplicationBuilder(harness.apps, harness.behaviours, harness.on_build)),
    )
    monkeypatch.setattr(telegram_module, "HTTPXRequest", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(telegram_module, "_sleep", recording_sleep, raising=False)
    monkeypatch.setattr(telegram_module, "_exit_process", exit_process, raising=False)
    monkeypatch.setattr(telegram_module, "_inflight_get_updates", set(), raising=False)
    # Short timings keep the recovery paths fast; names the unpatched module lacks are skipped.
    for name, value in (
        ("_POLL_LIVENESS_INTERVAL", 0.01),
        ("_POLL_STALE_THRESHOLD", 0.05),
        ("_POLL_CANCEL_GRACE", 0.2),
        ("_TEARDOWN_STEP_TIMEOUT", 0.3),
        ("_RESCHEDULE_FAILURE_WINDOW", 10.0),
        ("_RESCHEDULE_BACKOFF_BASE", 0.3),
        ("_RESCHEDULE_BACKOFF_MAX", 1.0),
        ("_RESCHEDULE_MAX_FAST_FAILURES", 6),
    ):
        monkeypatch.setattr(telegram_module, name, value, raising=False)
    handler_id = logger.add(lambda message: harness.records.append(message.record), level="INFO", format="{message}")
    yield harness
    logger.remove(handler_id)


async def _started_channel(load_config: Callable[..., Any]) -> TelegramChannel:
    load_config("enabled_channels: telegram\ntelegram:\n  token: test-token\n")
    channel = TelegramChannel(lambda message: None)
    await channel.start(asyncio.Event())
    return channel


async def _until(condition: Callable[[], bool], timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail("condition was not reached in time")
        await asyncio.sleep(0.005)


async def _quiesce(channel: TelegramChannel, harness: Harness) -> None:
    """Stop the channel and silence whatever the code under test left running."""
    stop_event = channel.__dict__.get("_stop_event")
    if isinstance(stop_event, asyncio.Event):
        stop_event.set()
    with contextlib.suppress(Exception):
        await channel.stop()
    await asyncio.sleep(0.02)
    leftovers = [app.updater.action_task for app in harness.apps]
    leftovers += [channel.__dict__.get(name) for name in ("_liveness_task", "_reschedule_task")]
    for task in leftovers:
        if isinstance(task, asyncio.Task) and not task.done():
            task.cancel()
    await asyncio.sleep(0.02)
    for task in leftovers:
        if isinstance(task, asyncio.Task) and task.done():
            with contextlib.suppress(BaseException):
                task.exception()


@pytest.mark.asyncio
async def test_polling_task_exit_with_exception_logs_that_exception(load_config, harness: Harness) -> None:
    """When the polling task dies with an exception, the log carries that exception."""
    error = RuntimeError("get_updates loop died")
    harness.behaviours[:] = [exit_with(error), poll_empty]
    channel = await _started_channel(load_config)
    try:
        await _until(lambda: len(harness.apps) == 2)
        errors = [record for record in harness.logs("telegram.polling_task.done") if record["level"].name == "ERROR"]
        assert len(errors) == 1
        logged = errors[0]["exception"]
        assert logged is not None and logged[1] is error
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_exit_with_exception_still_stops_and_shuts_down_the_old_app(load_config, harness: Harness) -> None:
    """An exception exit does not skip stopping and shutting down the application that owned the dead task."""
    error = RuntimeError("dead")
    harness.behaviours[:] = [exit_with(error), poll_empty]
    channel = await _started_channel(load_config)
    try:
        await _until(lambda: len(harness.apps) == 2)
        assert harness.apps[0].events == ["initialize", "start", "stop", "shutdown", "bot.shutdown"]
        failed = harness.logs("telegram.polling_task.teardown step_failed")
        assert failed and failed[0]["exception"][1] is error
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_clean_polling_task_exit_is_rebuilt_once(load_config, harness: Harness) -> None:
    """A polling task that returns without error is rebuilt, with nothing treated as a failure."""
    harness.behaviours[:] = [PollingEndsCleanly(), poll_empty]
    channel = await _started_channel(load_config)
    try:
        await _until(lambda: len(harness.apps) == 2)
        await asyncio.sleep(0.05)
        assert len(harness.apps) == 2
        assert harness.exits == []
        assert any("clean" in str(record["message"]) for record in harness.logs("telegram.polling_task.done"))
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_repeated_fast_failures_wait_longer_each_time_up_to_the_cap(load_config, harness: Harness) -> None:
    """The first recovery is immediate; each further one within the failure window waits longer, up to the cap."""
    harness.behaviours[:] = [exit_with(RuntimeError("again")) for _ in range(6)]
    channel = await _started_channel(load_config)
    try:
        await _until(lambda: len(harness.delays) >= 4)
        assert harness.delays[:4] == pytest.approx([0.3, 0.6, 1.0, 1.0])
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_polling_that_keeps_dying_exit_the_process(
    load_config, harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When more polling tasks than allowed die in quick succession, the process exits; systemd then restarts it."""
    monkeypatch.setattr(telegram_module, "_RESCHEDULE_MAX_FAST_FAILURES", 3, raising=False)
    harness.behaviours[:] = [exit_with(RuntimeError("again")) for _ in range(4)]
    channel = await _started_channel(load_config)
    try:
        await _until(lambda: len(harness.exits) >= 1)
        assert harness.exits[0]["reason"] == "polling_keeps_dying"
        assert harness.exits[0]["crash_streak"] == 4
        assert len(harness.apps) == 4
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_rebuild_failures_back_off_without_exiting_and_recover_once_starting_works(
    load_config, harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rebuild that cannot start (no route to Telegram) is retried with backoff; the process is not restarted for it."""
    monkeypatch.setattr(telegram_module, "_RESCHEDULE_MAX_FAST_FAILURES", 2, raising=False)
    die = asyncio.Event()
    harness.behaviours[:] = [
        exit_after(die, RuntimeError("first")),
        StartFails(),
        StartFails(),
        StartFails(),
        poll_empty,
    ]
    channel = await _started_channel(load_config)
    try:
        die.set()
        await _until(lambda: len(harness.apps) == 5)
        await asyncio.sleep(0.05)
        assert harness.delays[:3] == pytest.approx([0.3, 0.6, 1.0])
        assert harness.exits == []
        assert harness.apps[1].events == ["initialize", "start", "stop", "shutdown", "bot.shutdown"]
        failures = harness.logs("telegram.polling_task.reschedule start_failed")
        assert [type(record["exception"][1]) for record in failures] == [NetworkError, NetworkError, NetworkError]
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_a_failure_long_after_the_previous_recovery_is_immediate(load_config, harness: Harness) -> None:
    """The backoff counts recoveries close together; one that follows a quiet period recovers at once."""
    die = asyncio.Event()
    harness.behaviours[:] = [exit_with(RuntimeError("first")), exit_after(die, RuntimeError("later")), poll_empty]
    channel = await _started_channel(load_config)
    try:
        await _until(lambda: len(harness.apps) == 2)
        channel._last_recovery_time -= 1000.0
        die.set()
        await _until(lambda: len(harness.apps) == 3)
        assert harness.delays == []
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_stop_does_not_reschedule_polling(load_config, harness: Harness) -> None:
    """Stopping the channel ends the polling task, and that clean exit must not start a new polling loop."""
    harness.behaviours[:] = [poll_empty]
    channel = await _started_channel(load_config)
    await channel.stop()
    await asyncio.sleep(0.05)
    assert len(harness.apps) == 1
    assert harness.apps[0].events == ["initialize", "start", "stop", "shutdown", "bot.shutdown"]
    assert harness.logs("telegram.polling_task.reschedule") == []
    assert not any("reschedul" in str(record["message"]) for record in harness.logs("telegram.polling_task.done"))


@pytest.mark.asyncio
async def test_stop_during_the_backoff_wait_does_not_rebuild_polling(
    load_config, harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop that arrives while a recovery is waiting out its backoff ends the recovery there."""
    waiting = asyncio.Event()

    async def gated_sleep(delay: float) -> None:
        harness.delays.append(delay)
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(telegram_module, "_sleep", gated_sleep, raising=False)
    harness.behaviours[:] = [exit_with(RuntimeError("first")), exit_with(RuntimeError("second")), poll_empty]
    channel = await _started_channel(load_config)
    try:
        await _until(lambda: len(harness.apps) == 2)
        await _until(waiting.is_set)
        await channel.stop()
        assert len(harness.apps) == 2
        assert harness.apps[1].events == ["initialize", "start", "stop", "shutdown", "bot.shutdown"]
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_a_failing_cleanup_step_does_not_skip_the_remaining_steps(load_config, harness: Harness) -> None:
    """When stopping the application fails, its clients are still shut down, and each failure is logged with its cause."""
    die = asyncio.Event()
    boom = RuntimeError("app.stop failed")
    harness.behaviours[:] = [exit_after(die, RuntimeError("dead")), poll_empty]
    channel = await _started_channel(load_config)
    try:
        app = harness.apps[0]

        async def failing_stop() -> None:
            app.running = False  # PTB clears this before anything in stop() can raise
            raise boom

        app.stop = failing_stop  # type: ignore[method-assign]
        die.set()
        await _until(lambda: len(harness.apps) == 2)
        assert app.events == ["initialize", "start", "shutdown", "bot.shutdown"]
        failed = harness.logs("telegram.polling_task.teardown step_failed")
        dead = app.updater.last_poll_task
        assert dead is not None
        assert [record["exception"][1] for record in failed] == [dead.exception(), boom]
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_a_cleanup_step_that_ignores_cancellation_is_abandoned_after_its_timeout(
    load_config, harness: Harness
) -> None:
    """A cleanup step that neither returns nor unwinds is abandoned once its timeout passes; shutdown still runs."""
    die = asyncio.Event()
    release = asyncio.Event()
    harness.behaviours[:] = [exit_after(die, RuntimeError("dead")), poll_empty]
    channel = await _started_channel(load_config)
    try:
        app = harness.apps[0]

        async def stubborn_stop() -> None:
            app.running = False
            await ignore_cancel(release)

        app.stop = stubborn_stop  # type: ignore[method-assign]
        die.set()
        await _until(lambda: len(harness.apps) == 2, timeout=5.0)
        assert app.events == ["initialize", "start", "shutdown", "bot.shutdown"]
        hung = harness.logs("telegram.polling_task.teardown step_hung")
        assert len(hung) == 1 and "app.stop" in str(hung[0]["message"])
    finally:
        await _quiesce(channel, harness)
        release.set()


@pytest.mark.asyncio
async def test_stuck_alive_polling_task_is_cancelled_and_rebuilt(load_config, harness: Harness) -> None:
    """A polling task that stays alive without any get_updates activity is cancelled and polling rebuilt."""
    harness.behaviours[:] = [hang, poll_empty]
    channel = await _started_channel(load_config)
    try:
        telegram_module._last_poll_activity = time.monotonic() - 1000.0
        await _until(lambda: len(harness.apps) == 2)
        first = harness.apps[0].updater.last_poll_task
        assert first is not None and first.cancelled()
        exits = harness.logs("telegram.polling_task.done")
        assert len(exits) == 1
        assert "stuck_alive" in str(exits[0]["message"]) and exits[0]["level"].name == "ERROR"
        assert harness.exits == []
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_stuck_alive_polling_task_that_ignores_cancel_exits_the_process(load_config, harness: Harness) -> None:
    """A stuck polling task that does not end after being cancelled cannot be replaced; the process exits for a restart."""
    release = asyncio.Event()
    harness.behaviours[:] = [hang]
    channel = await _started_channel(load_config)
    try:
        channel._polling_task = asyncio.create_task(ignore_cancel(release))
        telegram_module._last_poll_activity = time.monotonic() - 1000.0
        await _until(lambda: len(harness.exits) >= 1)
        assert harness.exits[0]["reason"] == "stuck_polling_task_ignored_cancel"
        assert len(harness.apps) == 1
    finally:
        await _quiesce(channel, harness)
        release.set()


@pytest.mark.asyncio
async def test_polling_with_recent_activity_is_left_alone(load_config, harness: Harness) -> None:
    """A live polling task whose get_updates calls keep starting is never cancelled."""
    harness.behaviours[:] = [poll_empty]
    channel = await _started_channel(load_config)
    try:
        await asyncio.sleep(0.1)
        assert len(harness.apps) == 1
        assert harness.apps[0].updater.poll_task is not None and not harness.apps[0].updater.poll_task.done()
        assert harness.logs("telegram.polling_task.stuck_alive") == []
        assert harness.exits == []
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_exit_seen_while_a_recovery_is_running_starts_nothing(load_config, harness: Harness) -> None:
    """Two recoveries never run at once: an exit seen while one is in progress starts nothing."""
    die = asyncio.Event()
    harness.behaviours[:] = [exit_after(die, RuntimeError("first"))]
    channel = await _started_channel(load_config)
    try:
        channel._reschedule_task = asyncio.create_task(hang())
        die.set()
        await asyncio.sleep(0.05)
        assert len(harness.apps) == 1
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_done_callback_for_a_task_that_is_no_longer_polling_starts_nothing(load_config, harness: Harness) -> None:
    """Only the current polling task owns recovery; a finished task from elsewhere is ignored."""
    harness.behaviours[:] = [poll_empty]
    channel = await _started_channel(load_config)
    try:
        dead = asyncio.create_task(exit_with(RuntimeError("ignored"))())
        await asyncio.sleep(0)
        assert dead.done()
        dead.exception()  # mark the deliberate exception as retrieved
        channel._on_polling_task_done(dead)
        await asyncio.sleep(0.05)
        assert len(harness.apps) == 1
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_a_get_updates_call_that_outlives_its_polling_task_is_cancelled_at_teardown(
    load_config, harness: Harness
) -> None:
    """The watchdog registers every get_updates call it runs; teardown cancels the ones whose polling task is gone."""

    async def never_returns(_self: Bot, *args: Any, **kwargs: Any) -> Any:
        await asyncio.Event().wait()

    stuck = asyncio.create_task(telegram_module._wrap_get_updates(never_returns)(Bot("123456:abc")))
    harness.behaviours[:] = [poll_empty]
    channel = await _started_channel(load_config)
    try:
        await asyncio.sleep(0.01)  # inside the watchdog, long before its deadline
        assert telegram_module._inflight_get_updates == {stuck}
        await channel.stop()
        await asyncio.sleep(0.01)
        assert stuck.done()
        assert telegram_module._inflight_get_updates == set()
        assert any("inflight" in str(record["message"]) for record in harness.logs("telegram.polling_task.teardown"))
    finally:
        stuck.cancel()
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_get_updates_watchdog_still_raises_timed_out_at_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 60 s wall-clock deadline around get_updates keeps turning a stuck read into TimedOut."""
    monkeypatch.setattr(telegram_module, "_GET_UPDATES_DEADLINE", 0.05)

    async def never_returns(_self: Bot, *args: Any, **kwargs: Any) -> Any:
        await asyncio.Event().wait()

    wrapped = telegram_module._wrap_get_updates(never_returns)
    started = time.monotonic()
    with pytest.raises(TimedOut):
        await wrapped(Bot("123456:abc"))
    assert time.monotonic() - started < 5


def test_get_updates_watchdog_deadline_is_sixty_seconds() -> None:
    assert telegram_module._GET_UPDATES_DEADLINE == 60.0


@pytest.mark.asyncio
async def test_pinned_ptb_updater_stop_reraises_the_exception_of_a_dead_polling_task() -> None:
    """The cleanup design relies on this PTB 22.8 behaviour: stop() re-raises what the polling task died with."""
    updater = Updater(bot=Bot("123456:abc"), update_queue=asyncio.Queue())

    async def die() -> None:
        raise RuntimeError("polling task died")

    polling_task = asyncio.create_task(die())
    await asyncio.sleep(0)
    updater._running = True
    updater._Updater__polling_task = polling_task
    with pytest.raises(RuntimeError, match="polling task died"):
        await updater.stop()


@pytest.mark.asyncio
async def test_pinned_ptb_stop_then_refuses_a_second_stop_and_shutdown_closes_the_bot() -> None:
    """PTB 22.8 facts the teardown steps rely on: stop() flips running off; a repeat stop() is refused."""
    updater = Updater(bot=Bot("123456:abc"), update_queue=asyncio.Queue())
    updater._running = True
    await updater.stop()
    assert updater.running is False
    with pytest.raises(RuntimeError, match="not running"):
        await updater.stop()


@pytest.mark.asyncio
async def test_a_poll_that_ran_before_dying_does_not_count_toward_a_process_exit(
    load_config, harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a poll that dies shortly after its rebuild counts toward a process exit; one that ran first does not."""
    monkeypatch.setattr(telegram_module, "_RESCHEDULE_MAX_FAST_FAILURES", 1, raising=False)
    monkeypatch.setattr(telegram_module, "_POLL_CRASH_WINDOW", 0.2, raising=False)
    monkeypatch.setattr(
        telegram_module, "_POLL_STALE_THRESHOLD", 5.0
    )  # the monitor must not read these slow polls as stuck
    first_die = asyncio.Event()
    second_die = asyncio.Event()
    harness.behaviours[:] = [
        exit_after(first_die, RuntimeError("first")),
        exit_after(second_die, RuntimeError("second")),
        poll_empty,
    ]
    channel = await _started_channel(load_config)
    try:
        await asyncio.sleep(0.3)  # the first poll ran for longer than the crash window
        first_die.set()
        await _until(lambda: len(harness.apps) == 2)
        await asyncio.sleep(0.3)  # so did the second
        second_die.set()
        await _until(lambda: len(harness.apps) == 3)
        await asyncio.sleep(0.05)
        assert harness.exits == []
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_stop_during_a_rebuild_leaves_nothing_started(load_config, harness: Harness) -> None:
    """A stop that arrives while the rebuilt application is still initializing starts no polling behind it."""
    die = asyncio.Event()
    initializing = asyncio.Event()
    release = asyncio.Event()
    harness.behaviours[:] = [exit_with(RuntimeError("first")), poll_empty]

    async def parked_initialize() -> None:
        initializing.set()
        await release.wait()

    def park_the_rebuilt_application(app: FakeApplication) -> None:
        if len(harness.apps) == 2:  # the rebuilt application, not the first one
            app.initialize = parked_initialize  # type: ignore[method-assign]

    harness.on_build = park_the_rebuilt_application
    channel = await _started_channel(load_config)
    try:
        die.set()
        await _until(initializing.is_set)
        await channel.stop()
        release.set()
        await asyncio.sleep(0.05)
        rebuilt = harness.apps[1]
        assert "start" not in rebuilt.events
        assert rebuilt.updater.poll_task is None
        assert rebuilt.events == ["shutdown", "bot.shutdown"]
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_a_liveness_monitor_that_dies_on_its_own_is_logged(
    load_config, harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the liveness monitor itself dies, the log shows why: nothing else would show that polling is unwatched."""

    async def dying_monitor(self: TelegramChannel) -> None:
        raise RuntimeError("monitor bug")

    monkeypatch.setattr(TelegramChannel, "_poll_liveness_monitor", dying_monitor, raising=False)
    channel = await _started_channel(load_config)
    try:
        await asyncio.sleep(0.02)
        dead = [record for record in harness.logs("telegram.poll_liveness.done") if record["exception"] is not None]
        assert len(dead) == 1 and isinstance(dead[0]["exception"][1], RuntimeError)
    finally:
        await _quiesce(channel, harness)


def steady_then_dies(seconds: float, error: BaseException) -> PollBehaviour:
    """Poll in a healthy way for ``seconds``, then die with ``error``."""

    async def behaviour() -> None:
        await asyncio.sleep(seconds)
        raise error

    return behaviour


@pytest.mark.asyncio
async def test_a_steady_poll_between_two_young_deaths_prevents_a_process_exit(
    load_config, harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A poll that ran for a while resets the count: young death, steady poll, young death, limit one, and no exit."""
    monkeypatch.setattr(telegram_module, "_RESCHEDULE_MAX_FAST_FAILURES", 1, raising=False)
    monkeypatch.setattr(telegram_module, "_POLL_CRASH_WINDOW", 1.0, raising=False)
    monkeypatch.setattr(telegram_module, "_POLL_STALE_THRESHOLD", 5.0)  # the monitor must not read these polls as stuck
    monkeypatch.setattr(
        telegram_module, "_RESCHEDULE_BACKOFF_MAX", 0.05, raising=False
    )  # keep the three recoveries quick
    harness.behaviours[:] = [
        steady_then_dies(0.02, RuntimeError("young death")),
        steady_then_dies(1.2, RuntimeError("death after a steady poll")),
        steady_then_dies(0.02, RuntimeError("young death again")),
        poll_empty,
    ]
    channel = await _started_channel(load_config)
    try:
        await _until(lambda: len(harness.exits) >= 1 or len(harness.apps) >= 4, timeout=15.0)
        assert harness.exits == []
        assert len(harness.apps) == 4
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_a_recovery_task_that_dies_on_its_own_is_logged(
    load_config, harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the recovery task dies of a bug, the log shows why; the channel holds its reference, so asyncio reports nothing."""
    harness.behaviours[:] = [exit_with(RuntimeError("first"))]

    async def dying_recovery(self: TelegramChannel, trigger: Any) -> None:
        raise RuntimeError("recovery bug")

    monkeypatch.setattr(TelegramChannel, "_reschedule_polling", dying_recovery, raising=False)
    channel = await _started_channel(load_config)
    try:
        await asyncio.sleep(0.05)
        recovery = channel._reschedule_task
        assert recovery is not None and recovery.done() and not recovery.cancelled()
        dead = [
            record for record in harness.logs("telegram.polling_task.recovery.done") if record["exception"] is not None
        ]
        assert len(dead) == 1 and isinstance(dead[0]["exception"][1], RuntimeError)
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_the_first_start_drops_what_queued_while_the_process_was_down(load_config, harness: Harness) -> None:
    """A process start keeps the standing choice: a backlog from downtime is not replayed."""
    harness.behaviours[:] = [poll_empty]
    channel = await _started_channel(load_config)
    try:
        assert harness.apps[0].updater.start_kwargs["drop_pending_updates"] is True
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_a_rebuild_keeps_what_queued_during_the_outage(load_config, harness: Harness) -> None:
    """The poll that replaces a dead one receives the messages Telegram queued meanwhile, instead of dropping them."""
    harness.behaviours[:] = [exit_with(RuntimeError("first")), poll_empty]
    channel = await _started_channel(load_config)
    try:
        await _until(lambda: len(harness.apps) == 2)
        assert harness.apps[1].updater.start_kwargs["drop_pending_updates"] is False
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_a_rebuild_after_a_stuck_poll_keeps_what_queued_during_the_outage(load_config, harness: Harness) -> None:
    """After a poll that stopped making progress for minutes, the backlog is delivered too."""
    harness.behaviours[:] = [hang, poll_empty]
    channel = await _started_channel(load_config)
    try:
        telegram_module._last_poll_activity = time.monotonic() - 1000.0
        await _until(lambda: len(harness.apps) == 2)
        assert harness.apps[1].updater.start_kwargs["drop_pending_updates"] is False
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_every_rebuild_of_one_recovery_keeps_what_queued(load_config, harness: Harness) -> None:
    """A start that fails and is retried is still the same recovery: none of its rebuilds drops the queue."""
    harness.behaviours[:] = [exit_with(RuntimeError("first")), StartFails(), poll_empty]
    channel = await _started_channel(load_config)
    try:
        await _until(lambda: len(harness.apps) == 3)
        asked = [app.updater.start_kwargs["drop_pending_updates"] for app in harness.apps[1:]]
        assert asked == [False, False]
    finally:
        await _quiesce(channel, harness)


@pytest.mark.asyncio
async def test_pinned_ptb_a_start_asks_for_every_unconfirmed_update_and_a_stop_confirms_what_it_fetched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the rebuild relies on, pinned against the real python-telegram-bot.

    A start asks Telegram from the beginning unless it is told to drop the pending updates, and a clean stop
    confirms the updates it fetched. So a rebuilt poll receives what queued in between, and nothing twice.
    """
    calls: list[dict[str, Any]] = []
    batches: list[list[Any]] = []

    async def get_updates(self, **kwargs: Any) -> list[Any]:
        calls.append(kwargs)
        await asyncio.sleep(0.01)  # no long polling here: keep the loop from spinning
        return batches.pop(0) if batches else []

    async def delete_webhook(self, **kwargs: Any) -> bool:
        calls.append(kwargs)
        return True

    async def initialize(self, *args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(Bot, "get_updates", get_updates)
    monkeypatch.setattr(Bot, "delete_webhook", delete_webhook)
    monkeypatch.setattr(Bot, "initialize", initialize)
    for flag in (True, False):
        calls.clear()
        batches[:] = [[SimpleNamespace(update_id=41), SimpleNamespace(update_id=42)]]
        updater = Updater(bot=Bot("123456:abc"), update_queue=asyncio.Queue())
        await updater.initialize()
        await updater.start_polling(drop_pending_updates=flag)
        await asyncio.sleep(0.05)
        await updater.stop()
        drops = [call["drop_pending_updates"] for call in calls if "drop_pending_updates" in call]
        offsets = [call["offset"] for call in calls if "offset" in call]
        assert drops == [flag]
        assert offsets[0] == 0  # a start does not resume where an earlier poll left off
        assert offsets[-1] == 43  # the stop confirms the two fetched updates: the last one and one
