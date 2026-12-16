"""Tests for debug_blocked(): why queued work is not running."""

import asyncio
import re
import time

import runcue


class TestDebugBlocked:
    """Each reason, with details that name the service and the limit."""

    async def test_full_service_does_not_raise(self):
        """A service at its concurrency limit is reported, not a crash."""
        cue = runcue.Cue()
        cue.service("api", concurrent=1)
        gate = asyncio.Event()

        @cue.task("call", uses="api")
        async def call(work):
            await gate.wait()
            return {}

        cue.start()
        await cue.submit("call")
        await asyncio.sleep(0.03)
        await cue.submit("call")

        blocked = cue.debug_blocked()
        assert len(blocked) == 1
        assert blocked[0]["reason"] == "service_full"
        assert blocked[0]["details"] == "Service 'api' at capacity (1/1 running)"

        gate.set()
        await cue.stop()

    async def test_rate_limited_service(self):
        """A service at its rate limit names the window."""
        cue = runcue.Cue()
        cue.service("api", rate="1/min")

        @cue.task("call", uses="api")
        def call(work):
            return {}

        cue.start()
        await cue.submit("call")
        await asyncio.sleep(0.03)
        await cue.submit("call")

        blocked = cue.debug_blocked()
        await cue.stop()
        assert blocked[0]["reason"] == "service_full"
        assert blocked[0]["details"] == "Service 'api' at its rate limit (1/1 in 60s)"

    async def test_paused_service(self):
        """A paused service reports 'paused' and the time left."""
        cue = runcue.Cue()
        cue.service("api")

        @cue.task("call", uses="api")
        def call(work):
            return {}

        cue.pause("api", time.time() + 30)
        await cue.submit("call")

        blocked = cue.debug_blocked()
        assert blocked[0]["reason"] == "paused"
        assert re.fullmatch(r"Service 'api' paused for (29\.\d|30\.0)s more", blocked[0]["details"])

    async def test_not_before(self):
        """Work held by not_before reports it."""
        cue = runcue.Cue()

        @cue.task("call")
        def call(work):
            return {}

        await cue.submit("call", not_before=time.time() + 30)

        blocked = cue.debug_blocked()
        assert blocked[0]["reason"] == "not_before"
        assert "not_before" in blocked[0]["details"]

    async def test_not_ready_and_runnable(self):
        """not_ready is reported; work that could run is not listed."""
        cue = runcue.Cue()

        @cue.task("call")
        def call(work):
            return {}

        cue.is_ready(lambda work: work.params["ready"])
        await cue.submit("call", params={"ready": False})
        await cue.submit("call", params={"ready": True})

        blocked = cue.debug_blocked()
        assert [b["reason"] for b in blocked] == ["not_ready"]
