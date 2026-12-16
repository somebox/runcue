"""Tests for submit(..., not_before=): holding one work item until a time."""

import asyncio
import time
from datetime import datetime, timedelta

import pytest

import runcue


def simple_cue(**cue_kwargs):
    """A cue with one task 'call' that records when each work item starts."""
    cue = runcue.Cue(**cue_kwargs)
    started = {}

    @cue.task("call")
    def call(work):
        started[work.params.get("name")] = time.time()
        return {}

    return cue, started


class TestNotBefore:
    """Work submitted with not_before waits until that time."""

    async def test_not_dispatched_before_time(self):
        """The handler does not run before not_before."""
        cue, started = simple_cue()
        begin = time.time()
        cue.start()
        await cue.submit("call", params={"name": "later"}, not_before=begin + 0.2)
        await cue.submit("call", params={"name": "now"})

        await asyncio.sleep(0.1)
        assert list(started) == ["now"]
        await asyncio.sleep(0.2)
        assert started["later"] - begin >= 0.19
        await cue.stop()

    async def test_past_time_runs_at_once(self):
        """A not_before already past does not delay the work."""
        cue, started = simple_cue()
        cue.start()
        await cue.submit("call", params={"name": "x"}, not_before=time.time() - 60)
        await asyncio.sleep(0.05)
        assert "x" in started
        await cue.stop()

    async def test_accepts_datetime(self):
        """not_before may be a datetime, and is stored on the work."""
        cue, started = simple_cue()
        when = datetime.now() + timedelta(seconds=10)
        work_id = await cue.submit("call", not_before=when)
        work = await cue.get(work_id)
        assert work.not_before == pytest.approx(when.timestamp())

    async def test_is_ready_not_called_while_held(self):
        """is_ready is asked only once the hold has passed."""
        cue, started = simple_cue()
        asked = []
        cue.is_ready(lambda work: asked.append(time.time()) or True)
        begin = time.time()
        cue.start()
        await cue.submit("call", params={"name": "x"}, not_before=begin + 0.15)
        await asyncio.sleep(0.25)
        await cue.stop()

        assert asked
        assert min(asked) - begin >= 0.14

    async def test_pending_timeout_counts_from_not_before(self):
        """pending_timeout ignores held work, then counts from not_before."""
        cue, started = simple_cue(pending_timeout=0.15)
        failures = []
        cue.is_ready(lambda work: False)
        cue.on_failure(lambda work, error: failures.append(time.time()))
        begin = time.time()
        cue.start()
        await cue.submit("call", not_before=begin + 0.3)

        await asyncio.sleep(0.38)
        assert failures == []
        await asyncio.sleep(0.25)
        assert len(failures) == 1
        assert failures[0] - begin >= 0.44
        await cue.stop()

    async def test_pending_warning_ignores_held_work(self):
        """No pending warning while work is held."""
        cue, started = simple_cue(pending_warn_after=0.05)
        warnings = []
        cue.on_pending_warning(lambda work, seconds: warnings.append(seconds))
        cue.start()
        await cue.submit("call", not_before=time.time() + 10)
        await asyncio.sleep(0.15)
        await cue.stop()
        assert warnings == []

    async def test_stall_timeout_ignores_held_work(self):
        """Held work is not failed by stall_timeout, and runs when due."""
        cue, started = simple_cue(stall_timeout=0.1)
        failures = []
        cue.on_failure(lambda work, error: failures.append(str(error)))
        cue.start()
        await cue.submit("call", params={"name": "x"}, not_before=time.time() + 0.3)
        await asyncio.sleep(0.45)
        await cue.stop()

        assert failures == []
        assert "x" in started

    async def test_stall_gives_released_work_its_own_clock(self):
        """Work whose not_before passes during a stall gets its own stall_timeout."""
        cue, started = simple_cue(stall_timeout=0.25)
        failures = []
        cue.is_ready(lambda work: False)
        cue.on_failure(lambda work, error: failures.append(work.params["name"]))
        begin = time.time()
        cue.start()
        await cue.submit("call", params={"name": "a"})
        await cue.submit("call", params={"name": "b"}, not_before=begin + 0.2)

        await asyncio.sleep(0.32)
        assert failures == ["a"]
        await asyncio.sleep(0.28)
        assert failures == ["a", "b"]
        await cue.stop()

    async def test_non_finite_time_is_an_error(self):
        """NaN or infinity would disable the hold or make it permanent."""
        cue, _ = simple_cue()
        for bad in (float("nan"), float("inf")):
            with pytest.raises(ValueError, match="finite"):
                await cue.submit("call", not_before=bad)
        assert cue._queue == []

    async def test_duration_instead_of_time_is_an_error(self):
        """A small number is a duration passed by mistake."""
        cue, _ = simple_cue()
        with pytest.raises(ValueError, match="looks like a duration"):
            await cue.submit("call", not_before=5)
