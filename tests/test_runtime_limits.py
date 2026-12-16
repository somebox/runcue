"""Tests for changing limits while work runs: cue.limit() and cue.pause()."""

import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest

import runcue


def gated_cue(**service_kwargs):
    """A cue with one service 'api' and a task whose work waits for a gate."""
    cue = runcue.Cue()
    cue.service("api", **service_kwargs)
    gate = asyncio.Event()
    started = []

    @cue.task("call", uses="api")
    async def call(work):
        started.append(work.params.get("i"))
        await gate.wait()
        return {}

    return cue, gate, started


class TestLimit:
    """cue.limit() changes a service in place."""

    async def test_keeps_running_work_counted(self):
        """Running work still holds its slot after limit(), unlike service()."""
        cue, gate, started = gated_cue(concurrent=1)
        cue.start()
        await cue.submit("call", params={"i": 0})
        await asyncio.sleep(0.05)
        assert started == [0]

        cue.limit("api", concurrent=1)
        await cue.submit("call", params={"i": 1})
        await asyncio.sleep(0.05)
        assert started == [0]  # Still one running, so the second waits

        gate.set()
        await asyncio.sleep(0.05)
        assert started == [0, 1]
        await cue.stop()

    async def test_raising_concurrency_dispatches_more(self):
        """Raising concurrent lets waiting work start at once."""
        cue, gate, started = gated_cue(concurrent=1)
        cue.start()
        for i in range(3):
            await cue.submit("call", params={"i": i})
        await asyncio.sleep(0.05)
        assert len(started) == 1

        cue.limit("api", concurrent=3)
        await asyncio.sleep(0.05)
        assert len(started) == 3
        gate.set()
        await cue.stop()

    async def test_lowering_concurrency_lets_running_work_finish(self):
        """Lowering concurrent below the number running waits for them."""
        cue, gate, started = gated_cue(concurrent=3)
        cue.start()
        for i in range(3):
            await cue.submit("call", params={"i": i})
        await asyncio.sleep(0.05)
        assert len(started) == 3

        cue.limit("api", concurrent=1)
        await cue.submit("call", params={"i": 3})
        await asyncio.sleep(0.05)
        assert len(started) == 3  # Three running against a limit of one

        gate.set()
        await asyncio.sleep(0.05)
        assert len(started) == 4
        await cue.stop()

    async def test_keeps_request_log(self):
        """Requests already sent count against a new rate."""
        cue = runcue.Cue()
        cue.service("api", rate="2/min")
        started = []

        @cue.task("call", uses="api")
        def call(work):
            started.append(work.params["i"])
            return {}

        cue.start()
        for i in range(2):
            await cue.submit("call", params={"i": i})
        await asyncio.sleep(0.05)
        assert len(started) == 2

        cue.limit("api", rate="3/min")
        for i in range(2, 4):
            await cue.submit("call", params={"i": i})
        await asyncio.sleep(0.05)
        assert len(started) == 3  # 2 already sent + 1 more = 3 per minute
        await cue.stop()

    def test_none_keeps_current_value(self):
        """An argument left as None is not changed."""
        cue = runcue.Cue()
        cue.service("api", rate="60/min", concurrent=5)

        cue.limit("api", concurrent=2)
        assert cue._services["api"]["rate_limit"] == 60
        assert cue._services["api"]["concurrent"] == 2

        cue.limit("api", rate="1/10s")
        assert cue._services["api"]["rate_limit"] == 1
        assert cue._services["api"]["rate_window"] == 10
        assert cue._services["api"]["concurrent"] == 2

    def test_bad_rate_leaves_service_unchanged(self):
        """A rate that does not parse raises and changes nothing."""
        cue = runcue.Cue()
        cue.service("api", rate="60/min")
        with pytest.raises(ValueError):
            cue.limit("api", rate="60/fortnight")
        assert cue._services["api"]["rate_limit"] == 60

    def test_unknown_service_is_an_error(self):
        """limit() on an unregistered name raises without service_default()."""
        with pytest.raises(ValueError, match="Unknown service"):
            runcue.Cue().limit("nope", concurrent=1)


class TestPause:
    """cue.pause() holds a service until a time."""

    async def test_holds_dispatch_until_time(self):
        """Nothing that uses a paused service starts before the time."""
        cue = runcue.Cue()
        cue.service("api")
        started = []

        @cue.task("call", uses="api")
        def call(work):
            started.append(time.time())
            return {}

        cue.pause("api", time.time() + 0.2)
        begin = time.time()
        cue.start()
        await cue.submit("call")

        await asyncio.sleep(0.1)
        assert started == []
        await asyncio.sleep(0.2)
        assert len(started) == 1
        assert started[0] - begin >= 0.19
        await cue.stop()

    async def test_other_services_keep_running(self):
        """A pause holds only the work that uses that service."""
        cue = runcue.Cue()
        cue.service("held")
        cue.service("free")
        done = []

        @cue.task("a", uses="held")
        def a(work):
            done.append("a")
            return {}

        @cue.task("b", uses="free")
        def b(work):
            done.append("b")
            return {}

        cue.pause("held", time.time() + 10)
        cue.start()
        await cue.submit("a")
        await cue.submit("b")
        await asyncio.sleep(0.05)
        assert done == ["b"]
        await cue.stop()

    async def test_accepts_datetime(self):
        """until may be a datetime."""
        cue = runcue.Cue()
        cue.service("api")
        cue.pause("api", datetime.now(timezone.utc) + timedelta(seconds=10))
        assert cue._services["api"]["paused_until"] == pytest.approx(time.time() + 10, abs=1)

    async def test_none_ends_pause(self):
        """pause(name, None) releases held work at once."""
        cue = runcue.Cue()
        cue.service("api")
        done = []

        @cue.task("call", uses="api")
        def call(work):
            done.append(work.id)
            return {}

        cue.pause("api", time.time() + 10)
        cue.start()
        await cue.submit("call")
        await asyncio.sleep(0.05)
        assert done == []

        cue.pause("api", None)
        await asyncio.sleep(0.05)
        assert len(done) == 1
        await cue.stop()

    async def test_pause_again_replaces_time(self):
        """A second pause replaces the first, earlier or later."""
        cue = runcue.Cue()
        cue.service("api")
        cue.pause("api", time.time() + 100)
        later = time.time() + 5
        cue.pause("api", later)
        assert cue._services["api"]["paused_until"] == later

    async def test_pending_timeout_ignores_paused_work(self):
        """Work held by a pause is not failed by pending_timeout."""
        cue = runcue.Cue(pending_timeout=0.1)
        cue.service("api")
        done, failures = [], []

        @cue.task("call", uses="api")
        def call(work):
            done.append(work.id)
            return {}

        cue.on_failure(lambda work, error: failures.append(str(error)))
        cue.pause("api", time.time() + 0.3)
        cue.start()
        await cue.submit("call")
        await asyncio.sleep(0.45)
        await cue.stop()

        assert failures == []
        assert len(done) == 1

    async def test_pending_clock_restarts_after_pause(self):
        """After a pause, pending_timeout counts from when the pause ended."""
        cue = runcue.Cue(pending_timeout=0.15)
        cue.service("api")
        failures = []

        @cue.task("call", uses="api")
        def call(work):
            return {}

        cue.is_ready(lambda work: False)
        cue.on_failure(lambda work, error: failures.append(time.time()))
        begin = time.time()
        cue.pause("api", begin + 0.3)
        cue.start()
        await cue.submit("call")

        await asyncio.sleep(0.38)
        assert failures == []  # Not before 0.3 + 0.15
        await asyncio.sleep(0.25)
        assert len(failures) == 1
        assert failures[0] - begin >= 0.44
        await cue.stop()

    async def test_stall_timeout_ignores_paused_work(self):
        """Work held by a pause does not count as a stall."""
        cue = runcue.Cue(stall_timeout=0.1)
        cue.service("api")
        done, failures = [], []

        @cue.task("call", uses="api")
        def call(work):
            done.append(work.id)
            return {}

        cue.on_failure(lambda work, error: failures.append(str(error)))
        cue.pause("api", time.time() + 0.3)
        cue.start()
        await cue.submit("call")
        await asyncio.sleep(0.45)
        await cue.stop()

        assert failures == []
        assert len(done) == 1

    async def test_stall_clock_starts_after_pause(self):
        """Stall time is counted only once paused work could run."""
        cue = runcue.Cue(stall_timeout=0.15)
        cue.service("api")
        failures = []

        @cue.task("call", uses="api")
        def call(work):
            return {}

        cue.is_ready(lambda work: False)
        cue.on_failure(lambda work, error: failures.append(time.time()))
        begin = time.time()
        cue.pause("api", begin + 0.3)
        cue.start()
        await cue.submit("call")

        await asyncio.sleep(0.38)
        assert failures == []
        await asyncio.sleep(0.25)
        assert len(failures) == 1
        assert failures[0] - begin >= 0.44
        await cue.stop()

    async def test_stall_fails_only_work_that_is_not_held(self):
        """A stall fails waiting work and leaves held work queued."""
        cue = runcue.Cue(stall_timeout=0.1)
        cue.service("held")
        cue.service("free")
        failures = []

        @cue.task("a", uses="held")
        def a(work):
            return {}

        @cue.task("b", uses="free")
        def b(work):
            return {}

        cue.is_ready(lambda work: work.task == "a")  # b never becomes ready
        cue.on_failure(lambda work, error: failures.append(work.task))
        cue.pause("held", time.time() + 10)
        cue.start()
        a_id = await cue.submit("a")
        await cue.submit("b")
        await asyncio.sleep(0.25)
        await cue.stop()

        assert failures == ["b"]
        assert (await cue.get(a_id)).state == runcue.WorkState.PENDING

    async def test_pending_clock_starts_at_pause_end_while_stopped(self):
        """A pause that expires while the cue is stopped still restarts the pending clock."""
        cue = runcue.Cue(pending_timeout=0.2)
        cue.service("api")
        failures = []

        @cue.task("call", uses="api")
        def call(work):
            return {}

        cue.is_ready(lambda work: False)
        cue.on_failure(lambda work, error: failures.append(work.id))
        cue.pause("api", time.time() + 0.3)
        await cue.submit("call")
        await asyncio.sleep(0.35)  # The pause ends before the cue starts

        cue.start()
        await asyncio.sleep(0.05)
        assert failures == []  # Pending 0.1s since the pause ended, not 0.4s
        await asyncio.sleep(0.25)
        assert len(failures) == 1
        await cue.stop()

    async def test_pending_clock_starts_when_pause_is_cut_short(self):
        """pause(name, None) ends the hold at that moment, seen or not."""
        cue = runcue.Cue(pending_timeout=0.2)
        cue.service("api")
        failures = []

        @cue.task("call", uses="api")
        def call(work):
            return {}

        cue.is_ready(lambda work: False)
        cue.on_failure(lambda work, error: failures.append(work.id))
        cue.pause("api", time.time() + 100)
        await cue.submit("call")
        await asyncio.sleep(0.3)
        cue.pause("api", None)

        cue.start()
        await asyncio.sleep(0.05)
        assert failures == []
        await asyncio.sleep(0.25)
        assert len(failures) == 1
        await cue.stop()

    async def test_stall_gives_released_work_its_own_clock(self):
        """Work released during a stall is not failed with the work that stalled."""
        cue = runcue.Cue(stall_timeout=0.25)
        cue.service("held")
        cue.service("free")
        failures = []

        @cue.task("a", uses="free")
        def a(work):
            return {}

        @cue.task("b", uses="held")
        def b(work):
            return {}

        cue.is_ready(lambda work: False)
        cue.on_failure(lambda work, error: failures.append(work.task))
        cue.pause("held", time.time() + 0.2)
        cue.start()
        await cue.submit("a")
        await cue.submit("b")

        await asyncio.sleep(0.32)
        assert failures == ["a"]  # b has waited only since 0.2
        await asyncio.sleep(0.28)
        assert failures == ["a", "b"]
        await cue.stop()

    def test_non_finite_time_is_an_error(self):
        """An infinite or NaN time is refused rather than holding forever or never."""
        cue = runcue.Cue()
        cue.service("api")
        for bad in (float("inf"), float("nan")):
            with pytest.raises(ValueError, match="finite"):
                cue.pause("api", bad)

    def test_past_time_ends_pause(self):
        """A time already past ends the pause, as None does."""
        cue = runcue.Cue()
        cue.service("api")
        cue.pause("api", time.time() + 100)
        cue.pause("api", time.time() - 1)
        assert cue._services["api"]["paused_until"] is None
        assert cue._can_dispatch("api")

    def test_unknown_service_is_an_error(self):
        """pause() on an unregistered name raises without service_default()."""
        with pytest.raises(ValueError, match="Unknown service"):
            runcue.Cue().pause("nope", time.time() + 1)

    def test_duration_instead_of_time_is_an_error(self):
        """A small number is a duration passed by mistake."""
        cue = runcue.Cue()
        cue.service("api")
        with pytest.raises(ValueError, match="looks like a duration"):
            cue.pause("api", 30)

    def test_wrong_type_is_an_error(self):
        """until must be a number or a datetime."""
        cue = runcue.Cue()
        cue.service("api")
        with pytest.raises(TypeError):
            cue.pause("api", "tomorrow")
