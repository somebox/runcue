"""Tests for rate strings: windows with a multiplier, fractions, and days."""

import asyncio

import pytest

import runcue


class TestRateParsing:
    """Rate strings parse into (count, window in seconds)."""

    @pytest.mark.parametrize(
        ("rate", "expected"),
        [
            ("10/sec", (10, 1)),
            ("60/min", (60, 60)),
            ("1000/hour", (1000, 3600)),
            ("500/day", (500, 86400)),
            ("2/days", (2, 86400)),
            ("1/10s", (1, 10)),
            ("5/2min", (5, 120)),
            ("3/ 1 hour", (3, 3600)),
            ("1/0.5s", (1, 0.5)),
            ("60/MIN", (60, 60)),
        ],
    )
    def test_count_per_window(self, rate, expected):
        """A count per unit, optionally with a multiplier on the unit."""
        assert runcue.Cue()._parse_rate(rate) == expected

    @pytest.mark.parametrize(
        ("rate", "expected"),
        [
            ("0.5/s", (1, 2)),       # one every 2 s
            ("2.5/s", (1, 0.4)),     # one every 0.4 s
            ("0.25/min", (1, 240)),  # one every 4 min
            ("1.0/s", (1, 1)),       # a whole number stays a count
        ],
    )
    def test_fractional_count_is_spread_evenly(self, rate, expected):
        """A fractional count becomes one request per (window / count)."""
        count, window = runcue.Cue()._parse_rate(rate)
        assert count == expected[0]
        assert window == pytest.approx(expected[1])

    @pytest.mark.parametrize(
        ("rate", "message"),
        [
            ("invalid", "Invalid rate format"),
            ("1/2/3", "Invalid rate format"),
            ("abc/min", "Invalid rate format"),
            ("10/", "Invalid rate format"),
            ("1/10", "Invalid rate format"),
            ("60/fortnight", "Unknown rate unit"),
            ("0/min", "Invalid rate"),
            ("-1/min", "Invalid rate"),
            ("1/0s", "Invalid rate"),
            ("nan/s", "Invalid rate"),
            ("inf/s", "Invalid rate"),
        ],
    )
    def test_bad_rates_are_rejected(self, rate, message):
        """Malformed or non-positive rates raise a clear ValueError."""
        with pytest.raises(ValueError, match=message):
            runcue.Cue().service("bad", rate=rate)


class TestRateStringsAtRuntime:
    """The new forms limit dispatch like the old ones."""

    async def test_window_with_multiplier_spaces_requests(self):
        """'1/0.2s' lets one request through every 0.2 s."""
        cue = runcue.Cue()
        cue.service("slow", rate="1/0.2s")
        started = []

        @cue.task("call", uses="slow")
        def call(work):
            started.append(work.params["i"])
            return {}

        for i in range(3):
            await cue.submit("call", params={"i": i})
        cue.start()

        await asyncio.sleep(0.1)
        assert len(started) == 1
        await asyncio.sleep(0.2)  # t = 0.3: second window open
        assert len(started) == 2
        await cue.stop()

    async def test_fractional_rate_spaces_requests(self):
        """'2.5/s' allows one request every 0.4 s, not a burst of 2."""
        cue = runcue.Cue()
        cue.service("paced", rate="2.5/s")
        started = []

        @cue.task("call", uses="paced")
        def call(work):
            started.append(work.params["i"])
            return {}

        for i in range(3):
            await cue.submit("call", params={"i": i})
        cue.start()

        await asyncio.sleep(0.2)
        assert len(started) == 1
        await asyncio.sleep(0.35)  # t = 0.55: one more
        assert len(started) == 2
        await cue.stop()

    def test_day_rate_is_registered(self):
        """N/day sets a one-day window."""
        cue = runcue.Cue()
        cue.service("quota", rate="1000/day")
        assert cue._services["quota"]["rate_limit"] == 1000
        assert cue._services["quota"]["rate_window"] == 86400
