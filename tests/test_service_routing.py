"""Tests for choosing services per work item, on demand, and in lists."""

import asyncio

import pytest

import runcue


class TestServicesOnDemand:
    """service_default() creates services for names not registered."""

    async def test_callable_uses_routes_per_work(self):
        """A callable picks the service from the work; each host gets its own."""
        cue = runcue.Cue()
        cue.service_default(concurrent=1)
        gate = asyncio.Event()
        running = []

        @cue.task("fetch", uses=lambda work: f"direct:{work.params['host']}")
        async def fetch(work):
            running.append(work.params["host"])
            await gate.wait()
            return {}

        cue.start()
        for host in ["a.example", "a.example", "b.example"]:
            await cue.submit("fetch", params={"host": host})
        await asyncio.sleep(0.05)

        # One per host at a time: a.example's second request waits
        assert sorted(running) == ["a.example", "b.example"]
        assert cue._services["direct:a.example"]["concurrent"] == 1
        gate.set()
        await asyncio.sleep(0.05)
        assert sorted(running) == ["a.example", "a.example", "b.example"]
        await cue.stop()

    async def test_callable_is_called_once_at_submit(self):
        """The callable runs once per work item, and the result is stored."""
        cue = runcue.Cue()
        cue.service("api")
        calls = []

        def pick(work):
            calls.append(work.id)
            return "api"

        @cue.task("call", uses=pick)
        def call(work):
            return {}

        work_id = await cue.submit("call")
        assert calls == [work_id]
        cue.start()
        await asyncio.sleep(0.05)
        await cue.stop()
        assert calls == [work_id]
        assert (await cue.get(work_id)).services == ["api"]

    async def test_unknown_name_without_default_fails_at_submit(self):
        """A callable naming an unknown service raises at submit."""
        cue = runcue.Cue()

        @cue.task("call", uses=lambda work: "nowhere")
        def call(work):
            return {}

        with pytest.raises(ValueError, match="Unknown service: nowhere"):
            await cue.submit("call")
        assert cue._queue == []

    async def test_default_allows_unknown_fixed_name(self):
        """With a default, task(uses=) may name a service not registered yet."""
        cue = runcue.Cue()
        cue.service_default(rate="5/min", concurrent=2)

        @cue.task("call", uses="later")
        def call(work):
            return {}

        assert "later" not in cue._services
        await cue.submit("call")
        assert cue._services["later"]["rate_limit"] == 5
        assert cue._services["later"]["concurrent"] == 2

    def test_default_rate_is_checked_at_once(self):
        """A bad default rate raises when set, not at first use."""
        with pytest.raises(ValueError, match="Unknown rate unit"):
            runcue.Cue().service_default(rate="1/fortnight")

    def test_default_lets_limit_and_pause_create(self):
        """limit() and pause() create an unknown name from the default."""
        cue = runcue.Cue()
        cue.service_default(concurrent=4)
        cue.limit("x", rate="1/10s")
        assert cue._services["x"]["concurrent"] == 4
        assert cue._services["x"]["rate_window"] == 10

        cue.pause("y", None)
        assert cue._services["y"]["concurrent"] == 4

    def test_registered_service_is_not_replaced(self):
        """The default applies only to names that are not registered."""
        cue = runcue.Cue()
        cue.service("api", concurrent=9)
        cue.service_default(concurrent=1)
        cue.limit("api", rate="1/s")
        assert cue._services["api"]["concurrent"] == 9


class TestSubmitUses:
    """submit(..., uses=) chooses services for one work item."""

    async def test_overrides_task_service(self):
        """The work uses the services given at submit, not the task's."""
        cue = runcue.Cue()
        cue.service("busy")
        cue.service("other")

        @cue.task("call", uses="busy")
        def call(work):
            return {}

        cue.pause("busy", 2_000_000_000)
        cue.start()
        work_id = await cue.submit("call", uses="other")
        await asyncio.sleep(0.05)
        await cue.stop()

        work = await cue.get(work_id)
        assert work.services == ["other"]
        assert work.state == runcue.WorkState.COMPLETED

    async def test_empty_list_means_no_service(self):
        """uses=[] runs the work without any service limit."""
        cue = runcue.Cue()
        cue.service("busy")

        @cue.task("call", uses="busy")
        def call(work):
            return {}

        cue.pause("busy", 2_000_000_000)
        cue.start()
        work_id = await cue.submit("call", uses=[])
        await asyncio.sleep(0.05)
        await cue.stop()
        assert (await cue.get(work_id)).state == runcue.WorkState.COMPLETED

    async def test_unknown_name_raises(self):
        """submit(uses=) checks names like task(uses=)."""
        cue = runcue.Cue()

        @cue.task("call")
        def call(work):
            return {}

        with pytest.raises(ValueError, match="Unknown service"):
            await cue.submit("call", uses="nowhere")

    async def test_non_string_name_raises(self):
        """Service names must be strings."""
        cue = runcue.Cue()
        cue.service_default()

        @cue.task("call")
        def call(work):
            return {}

        with pytest.raises(TypeError):
            await cue.submit("call", uses=["ok", 3])
        with pytest.raises(TypeError):
            await cue.submit("call", uses=3)


class TestServiceLists:
    """A list of services: work waits until every one has room."""

    async def test_waits_for_every_service(self):
        """A full parent holds work whose own key has room."""
        cue = runcue.Cue()
        cue.service("firecrawl", concurrent=1)
        cue.service("firecrawl:scrape", concurrent=5)
        gate = asyncio.Event()
        started = []

        @cue.task("crawl", uses="firecrawl")
        async def crawl(work):
            started.append("crawl")
            await gate.wait()
            return {}

        @cue.task("scrape", uses=["firecrawl:scrape", "firecrawl"])
        async def scrape(work):
            started.append("scrape")
            return {}

        cue.start()
        await cue.submit("crawl")
        await asyncio.sleep(0.03)
        await cue.submit("scrape")
        await asyncio.sleep(0.05)
        assert started == ["crawl"]

        blocked = cue.debug_blocked()
        assert [b["reason"] for b in blocked] == ["service_full"]
        assert "'firecrawl'" in blocked[0]["details"]

        gate.set()
        await asyncio.sleep(0.05)
        assert started == ["crawl", "scrape"]
        await cue.stop()

    async def test_counts_against_every_service(self):
        """Work in a list takes a slot and a request in each service."""
        cue = runcue.Cue()
        cue.service("firecrawl", rate="2/min")
        cue.service_default()
        started = []

        @cue.task("op", uses=lambda work: [f"firecrawl:{work.params['op']}", "firecrawl"])
        def op(work):
            started.append(work.params["op"])
            return {}

        cue.start()
        for name in ["scrape", "map", "search"]:
            await cue.submit("op", params={"op": name})
        await asyncio.sleep(0.05)
        await cue.stop()

        # The parent's 2/min covers all three child keys
        assert len(started) == 2
        assert len(cue._service_requests["firecrawl"]) == 2
        assert len(cue._service_requests["firecrawl:scrape"]) == 1

    async def test_releases_every_service(self):
        """Slots are freed in each service on success and on failure."""
        cue = runcue.Cue()
        cue.service("a", concurrent=1)
        cue.service("b", concurrent=1)

        @cue.task("ok", uses=["a", "b"])
        def ok(work):
            return {}

        @cue.task("bad", uses=["a", "b"])
        def bad(work):
            raise RuntimeError("boom")

        cue.start()
        await cue.submit("ok")
        await cue.submit("bad")
        await asyncio.sleep(0.1)
        await cue.stop()

        assert cue._service_active["a"] == set()
        assert cue._service_active["b"] == set()
        assert len(cue._completed) == 2

    async def test_repeated_names_count_once(self):
        """A name listed twice is used once."""
        cue = runcue.Cue()
        cue.service("a", concurrent=1)

        @cue.task("call", uses=["a", "a"])
        def call(work):
            return {}

        work_id = await cue.submit("call")
        assert (await cue.get(work_id)).services == ["a"]
        cue.start()
        await asyncio.sleep(0.05)
        await cue.stop()
        assert (await cue.get(work_id)).state == runcue.WorkState.COMPLETED

    def test_task_checks_every_fixed_name(self):
        """task(uses=[...]) rejects any unknown name without a default."""
        cue = runcue.Cue()
        cue.service("a")
        with pytest.raises(ValueError, match="Unknown service: b"):
            cue.task("call", uses=["a", "b"])

    def test_single_name_is_kept_as_given(self):
        """TaskType.service still holds a single name as a string."""
        cue = runcue.Cue()
        cue.service("a")
        cue.service("b")
        cue.task("one", uses="a")(lambda work: {})
        cue.task("two", uses=("a", "b"))(lambda work: {})
        assert cue.get_task("one").service == "a"
        assert cue.get_task("two").service == ["a", "b"]
