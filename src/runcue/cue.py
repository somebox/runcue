"""Core Cue orchestrator class."""

from __future__ import annotations

import asyncio
import inspect
import math
import re
import time
import uuid
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any, Union

from runcue.models import PriorityContext, TaskType, WorkState, WorkUnit

# What a task or a work item may name as its services: one name, a list of
# names, or a callable that takes the work and returns either.
ServiceNames = Union[str, Iterable[str], None]
UsesSpec = Union[ServiceNames, Callable[[WorkUnit], ServiceNames]]

_UNIT_SECONDS = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
}
_WINDOW_RE = re.compile(r"(\d+(?:\.\d+)?)?\s*([a-z]+)")
_RATE_FORMS = "Use 'N/sec', 'N/min', 'N/hour', 'N/day', or a window like 'N/10s'."

# Times before this (September 2001) are taken to be durations passed by
# mistake, not Unix timestamps.
_MIN_TIMESTAMP = 1_000_000_000


def _timestamp(value: float | datetime, what: str) -> float:
    """Turn a Unix timestamp or a datetime into a Unix timestamp."""
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{what} must be a Unix timestamp or a datetime, not {value!r}")
    if not math.isfinite(value):
        raise ValueError(f"{what} must be a finite time, not {value!r}")
    if value < _MIN_TIMESTAMP:
        raise ValueError(
            f"{what}={value!r} looks like a duration; pass an absolute time, "
            f"such as time.time() + {value!r}"
        )
    return float(value)


def _as_names(names: ServiceNames) -> list[str]:
    """Turn None, one name or several names into a list without repeats."""
    if names is None:
        return []
    if isinstance(names, str):
        return [names]
    if not isinstance(names, Iterable):
        raise TypeError(f"Expected a service name or a list of names, not {names!r}")
    result: list[str] = []
    for name in names:
        if not isinstance(name, str):
            raise TypeError(f"A service name must be a string, not {name!r}")
        if name not in result:
            result.append(name)
    return result


class Cue:
    """
    Control tower for coordinating work across rate-limited services.
    
    runcue decides WHEN work runs. You decide WHAT it does.
    
    Fully in-memory. No persistence. Artifacts are the source of truth.
    
    Example:
        cue = runcue.Cue()
        cue.service("openai", rate="60/min", concurrent=5)
        
        @cue.task("extract", uses="openai")
        def extract(work):
            return {"text": "..."}
        
        @cue.is_ready
        def is_ready(work):
            return Path(work.params["input"]).exists()
        
        cue.start()
        await cue.submit("extract", params={"input": "doc.pdf"})
        await cue.stop()
    """
    
    def __init__(
        self,
        *,
        pending_timeout: float | None = None,
        pending_warn_after: float | None = None,
        stall_timeout: float | None = None,
        stall_warn_after: float | None = None,
    ) -> None:
        """
        Initialize the Cue orchestrator.
        
        Args:
            pending_timeout: Auto-fail work pending longer than this (seconds).
                            Use for simple pipelines where work shouldn't wait long.
                            None means no timeout (default).
            pending_warn_after: Emit warning for work pending longer than this (seconds).
                               None means no warning (default).
            stall_timeout: Auto-fail ALL pending work if no progress for this long (seconds).
                          "Progress" = any work starting, completing, or failing.
                          Better than pending_timeout for batch jobs with deep queues.
                          None means no stall detection (default).
            stall_warn_after: Emit warning if no progress for this long (seconds).
                             None means no warning (default).
        
        Example:
            # For API pipelines: fail individual work pending > 5 min
            cue = runcue.Cue(pending_timeout=300)
            
            # For batch jobs: fail if system stalls for > 60s
            cue = runcue.Cue(stall_warn_after=30, stall_timeout=60)
        """
        # Configuration
        self._pending_timeout = pending_timeout
        self._pending_warn_after = pending_warn_after
        self._stall_timeout = stall_timeout
        self._stall_warn_after = stall_warn_after
        
        # Task and service definitions
        self._tasks: dict[str, TaskType] = {}
        self._services: dict[str, dict] = {}
        # Limits for services created on demand (None: unknown names are errors)
        self._service_default: dict | None = None

        # Callbacks
        self._is_ready_callback: Callable | None = None
        self._is_stale_callback: Callable | None = None
        self._priority_callback: Callable | None = None
        self._on_complete_callback: Callable | None = None
        self._on_failure_callback: Callable | None = None
        self._on_skip_callback: Callable | None = None
        self._on_start_callback: Callable | None = None
        self._on_pending_warning_callback: Callable | None = None
        self._on_stall_warning_callback: Callable | None = None
        
        # Track which work has been warned about (to avoid spam)
        self._warned_work: set[str] = set()
        
        # Track progress for stall detection
        self._last_progress_at: float = 0.0  # Set when orchestrator starts
        self._stall_warned: bool = False  # Only warn once per stall

        # In-memory work storage
        self._queue: list[WorkUnit] = []              # Pending work
        self._active: dict[str, WorkUnit] = {}        # Running work
        self._completed: dict[str, WorkUnit] = {}     # Completed/failed/cancelled

        # Per service: running work ids, and dispatch times in the rate window
        self._service_active: dict[str, set[str]] = {}
        self._service_requests: dict[str, list[float]] = {}
        
        # Orchestrator state
        self._running = False
        self._orchestrator_task: asyncio.Task | None = None
        self._work_tasks: dict[str, asyncio.Task] = {}  # work_id -> task
    
    # --- Service Registration ---
    
    def service(
        self,
        name: str,
        *,
        rate: str | None = None,
        concurrent: int | None = None,
    ) -> None:
        """
        Register a rate-limited service.
        
        Args:
            name: Unique service identifier.
            rate: Rate limit string, e.g., "60/min", "1000/hour", "10/sec",
                  "500/day", "1/10s", "0.5/s".
            concurrent: Maximum simultaneous requests.

        Calling service() again for the same name replaces it and resets its
        tracking (running work and recent requests). To change limits while
        work runs, use limit().

        Example:
            cue.service("openai", rate="60/min", concurrent=5)
            cue.service("local", concurrent=4)  # No rate limit
        """
        rate_limit = None
        rate_window = None

        if rate:
            rate_limit, rate_window = self._parse_rate(rate)

        self._services[name] = {
            "name": name,
            "rate_limit": rate_limit,
            "rate_window": rate_window,
            "concurrent": concurrent,
            "paused_until": None,
            "pause_ended_at": None,  # End of the last pause that is over
        }

        # Initialize tracking structures
        self._service_active[name] = set()
        self._service_requests[name] = []

    def service_default(
        self,
        *,
        rate: str | None = None,
        concurrent: int | None = None,
    ) -> None:
        """
        Create services on demand, with these limits, for names not registered.

        Once set, a task or a work item may name any service: an unknown name
        is created the first time it is used, with these limits, and limit()
        and pause() accept it too. Without it, an unknown name is an error.
        Both arguments may be None, which accepts any name with no limits.

        Example:
            cue.service_default(rate="1/s", concurrent=2)

            @cue.task("fetch", uses=lambda work: f"direct:{work.params['host']}")
            def fetch(work): ...
        """
        if rate:
            self._parse_rate(rate)  # Fail now, not at first use
        self._service_default = {"rate": rate, "concurrent": concurrent}

    def limit(
        self,
        name: str,
        *,
        rate: str | None = None,
        concurrent: int | None = None,
    ) -> None:
        """
        Change a service's limits in place, while work runs.

        Unlike calling service() again, this keeps the service's running work
        and its recent requests, so the new limits count work already sent.
        An argument left as None keeps its current value. Lowering
        `concurrent` below the number running lets that work finish and
        dispatches nothing new until the count falls below the limit. Requests
        are kept only for the current window, so a longer new window counts
        only those sent within the old one.

        Args:
            name: A registered service, or any name if service_default() is set.
            rate: New rate limit string (see service()).
            concurrent: New maximum simultaneous requests.

        Example:
            @cue.on_complete
            def learn(work, result, duration):
                if result.get("limit"):
                    cue.limit("search", rate=f"{result['limit']}/min")
        """
        parsed = self._parse_rate(rate) if rate else None
        service = self._get_or_create_service(name)
        if parsed is not None:
            service["rate_limit"], service["rate_window"] = parsed
        if concurrent is not None:
            service["concurrent"] = concurrent

    def pause(self, name: str, until: float | datetime | None) -> None:
        """
        Dispatch nothing that uses this service until a given time.

        Work already running is not affected. Pending work that uses the
        service waits, and pending_timeout and stall_timeout do not count the
        time it waits; debug_blocked() reports it as 'paused'.

        Calling pause() again replaces the time, so pass the later one when
        two holds overlap. None, or a time already past, ends the pause.

        Args:
            name: A registered service, or any name if service_default() is set.
            until: Unix timestamp (as from time.time()) or a datetime.

        Example:
            @cue.on_failure
            def on_failure(work, error):
                if getattr(error, "retry_after", None):
                    cue.pause("search", time.time() + error.retry_after)
        """
        paused_until = None if until is None else _timestamp(until, "until")
        service = self._get_or_create_service(name)
        now = time.time()
        if paused_until is not None and paused_until <= now:
            paused_until = None  # A time already past ends the pause
        previous = service["paused_until"]
        if previous is not None and (paused_until is None or previous <= now):
            # The previous pause is over: it ended at its own time, or now if
            # this call cuts it short. Timeouts count held work from here.
            ended = min(previous, now)
            last = service["pause_ended_at"]
            service["pause_ended_at"] = ended if last is None else max(last, ended)
        service["paused_until"] = paused_until

    def _get_or_create_service(self, name: str) -> dict:
        """Return a service, creating it from service_default() if that is set."""
        service = self._services.get(name)
        if service is None:
            if self._service_default is None:
                raise ValueError(
                    f"Unknown service: {name}. Register it with service(), "
                    "or call service_default() to create services on demand."
                )
            self.service(name, **self._service_default)
            service = self._services[name]
        return service

    def _parse_rate(self, rate: str) -> tuple[int, float]:
        """
        Parse a rate string into (count, window in seconds).

        Accepts a count per unit ("60/min", "10/sec", "1000/hour", "500/day"),
        a window with a multiplier ("1/10s", "5/2min"), and a fractional count
        ("0.5/s"). A fractional count is spread evenly over the window:
        "0.5/s" allows one request every 2 s, "2.5/s" one every 0.4 s.
        """
        parts = rate.split("/")
        if len(parts) != 2:
            raise ValueError(f"Invalid rate format: {rate}. {_RATE_FORMS}")

        try:
            count = float(parts[0].strip())
        except ValueError:
            raise ValueError(f"Invalid rate format: {rate}. {_RATE_FORMS}") from None

        match = _WINDOW_RE.fullmatch(parts[1].strip().lower())
        if match is None:
            raise ValueError(f"Invalid rate format: {rate}. {_RATE_FORMS}")
        multiplier = float(match.group(1)) if match.group(1) else 1.0
        unit = match.group(2)
        if unit not in _UNIT_SECONDS:
            raise ValueError(f"Unknown rate unit: {unit}. Use 'sec', 'min', 'hour', or 'day'.")

        if not (math.isfinite(count) and count > 0 and multiplier > 0):
            raise ValueError(f"Invalid rate: {rate}. The count and the window must be positive.")

        window = multiplier * _UNIT_SECONDS[unit]
        if count.is_integer():
            return int(count), window
        return 1, window / count
    
    # --- Task Registration ---
    
    def task(
        self,
        name: str,
        *,
        uses: UsesSpec = None,
        retry: int = 1,
    ):
        """
        Decorator to register a task type.

        Args:
            name: Unique task identifier.
            uses: The service this task requires: a name, a list of names
                  (work waits until every one has room), or a callable that
                  takes the work and returns a name or a list of names. A
                  callable is called once per work item, when it is submitted.
            retry: Maximum attempts (reserved for future use).

        Example:
            @cue.task("extract", uses="openai")
            def extract(work):
                return {"text": call_api(work.params["input"])}

            # Draws from both its own limit and its provider's
            @cue.task("scrape", uses=["firecrawl:scrape", "firecrawl"])
            def scrape(work): ...
        """
        if uses is not None and not isinstance(uses, str) and not callable(uses):
            uses = list(uses)

        # Check fixed names now; names from a callable are checked at submit
        if not callable(uses) and self._service_default is None:
            for service_name in _as_names(uses):
                if service_name not in self._services:
                    raise ValueError(f"Unknown service: {service_name}")

        def decorator(func):
            self._tasks[name] = TaskType(
                name=name,
                service=uses,
                handler=func,
                retry=retry,
            )
            return func
        return decorator
    
    def get_task(self, name: str) -> TaskType | None:
        """Get a registered task type."""
        return self._tasks.get(name)
    
    # --- Artifact Check Callbacks ---
    
    def is_ready(self, func):
        """
        Decorator to register the readiness callback.
        
        Called before scheduling to check if inputs are valid.
        Return True if work can run, False to stay pending.
        
        Example:
            @cue.is_ready
            def is_ready(work) -> bool:
                if work.task == "extract":
                    return Path(work.params["input"]).exists()
                return True
        """
        self._is_ready_callback = func
        return func
    
    def is_stale(self, func):
        """
        Decorator to register the staleness callback.
        
        Called after is_ready passes. Return True if work should run,
        False to skip (output already valid).
        
        Example:
            @cue.is_stale
            def is_stale(work) -> bool:
                if work.task == "extract":
                    output = work.params["input"].replace(".pdf", ".txt")
                    return not Path(output).exists()
                return True  # Default: always run
        """
        self._is_stale_callback = func
        return func
    
    def priority(self, func):
        """
        Decorator to register the priority callback.
        
        Returns 0.0 (lowest) to 1.0 (highest). Higher priority runs first.
        
        Example:
            @cue.priority
            def prioritize(ctx) -> float:
                if ctx.work.params.get("urgent"):
                    return 1.0
                return 0.5
        """
        self._priority_callback = func
        return func
    
    # --- Event Callbacks ---
    
    def on_complete(self, func):
        """
        Decorator to register completion callback.
        
        Called after successful completion with (work, result, duration).
        
        Example:
            @cue.on_complete
            def on_complete(work, result, duration):
                logging.info(f"{work.task} completed in {duration:.2f}s")
        """
        self._on_complete_callback = func
        return func
    
    def on_failure(self, func):
        """
        Decorator to register failure callback.
        
        Called after failure with (work, error).
        
        Example:
            @cue.on_failure
            def on_failure(work, error):
                alerting.send(f"Failed: {work.task} - {error}")
        """
        self._on_failure_callback = func
        return func
    
    def on_skip(self, func):
        """
        Decorator to register skip callback.
        
        Called when work is skipped (is_stale returned False).
        
        Example:
            @cue.on_skip
            def on_skip(work):
                logging.debug(f"Skipped {work.task}")
        """
        self._on_skip_callback = func
        return func
    
    def on_start(self, func):
        """
        Decorator to register start callback.
        
        Called when work begins executing.
        
        Example:
            @cue.on_start
            def on_start(work):
                logging.info(f"Starting {work.task}")
        """
        self._on_start_callback = func
        return func
    
    def on_pending_warning(self, func):
        """
        Decorator to register pending warning callback.
        
        Called when work has been pending longer than pending_warn_after seconds.
        If not set and pending_warn_after is configured, a default warning is
        printed to stderr.
        
        Example:
            @cue.on_pending_warning
            def on_pending_warning(work, pending_seconds):
                logging.warning(f"{work.task} stuck for {pending_seconds:.1f}s")
        """
        self._on_pending_warning_callback = func
        return func
    
    def on_stall_warning(self, func):
        """
        Decorator to register stall warning callback.
        
        Called when no progress has been made for stall_warn_after seconds.
        "Progress" means any work starting, completing, or failing.
        If not set and stall_warn_after is configured, a default warning is
        printed to stderr.
        
        Example:
            @cue.on_stall_warning
            def on_stall_warning(seconds_since_progress, pending_count):
                logging.warning(f"No progress for {seconds_since_progress:.0f}s, {pending_count} pending")
        """
        self._on_stall_warning_callback = func
        return func
    
    # --- Lifecycle ---
    
    def start(self) -> None:
        """
        Start the orchestrator loop.
        
        Non-blocking - starts scheduling as a background asyncio task.
        """
        if self._running:
            return
        
        self._running = True
        self._last_progress_at = time.time()  # Initialize progress tracking
        self._stall_warned = False
        # Get the current event loop and create the orchestrator task
        loop = asyncio.get_event_loop()
        self._orchestrator_task = loop.create_task(self._run_orchestrator())
    
    async def stop(self, timeout: float | None = None) -> None:
        """
        Stop the orchestrator gracefully.
        
        Args:
            timeout: Max seconds to wait for running work. None = wait forever.
        
        Waits for currently running work to complete, or until timeout.
        """
        self._running = False
        
        # Cancel the orchestrator loop
        if self._orchestrator_task is not None:
            self._orchestrator_task.cancel()
            try:
                await self._orchestrator_task
            except asyncio.CancelledError:
                pass
            self._orchestrator_task = None
        
        # Wait for active work to complete
        if self._work_tasks:
            tasks = list(self._work_tasks.values())
            if timeout is not None:
                # Wait with timeout
                done, pending = await asyncio.wait(
                    tasks,
                    timeout=timeout,
                    return_when=asyncio.ALL_COMPLETED
                )
                # Cancel any tasks that didn't complete
                for task in pending:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            else:
                # Wait forever
                await asyncio.gather(*tasks, return_exceptions=True)
        
        self._work_tasks.clear()
    
    async def _run_orchestrator(self) -> None:
        """Background loop that dispatches pending work."""
        while self._running:
            # Check for warnings and timed-out pending work
            if self._pending_timeout is not None or self._pending_warn_after is not None:
                self._check_pending_timeouts()
            
            # Check for system stall (no progress while work pending)
            if self._stall_timeout is not None or self._stall_warn_after is not None:
                self._check_stall()
            
            # Collect work to dispatch (can't modify queue while iterating)
            to_dispatch = []
            remaining = []
            
            # Sort queue by priority (higher priority first)
            queue_depth = len(self._queue)
            sorted_queue = sorted(
                self._queue,
                key=lambda w: self._get_priority(w, queue_depth),
                reverse=True  # Higher priority first
            )
            
            for work in sorted_queue:
                task_type = self._tasks.get(work.task)
                if task_type is None:
                    remaining.append(work)
                    continue
                
                # Held until a set time (submit(..., not_before=))
                if work.not_before is not None and time.time() < work.not_before:
                    remaining.append(work)
                    continue
                
                # Check if work is ready (inputs valid)
                if not self._check_is_ready(work):
                    remaining.append(work)
                    continue
                
                # Check if work is stale (needs to run)
                if not self._check_is_stale(work):
                    # Skip this work - output is already valid
                    self._skip_work(work)
                    continue
                
                # Check service limits: every service the work uses needs room
                now = time.time()
                if any(self._service_block(name, now) for name in work.services):
                    remaining.append(work)
                    continue
                
                # Mark for dispatch and track in each service immediately
                # (so subsequent items in same loop see updated counts)
                for name in work.services:
                    self._service_active.setdefault(name, set()).add(work.id)
                    self._service_requests.setdefault(name, []).append(now)
                
                to_dispatch.append(work)
            
            # Update queue with remaining work
            self._queue = remaining
            
            # Dispatch collected work
            for work in to_dispatch:
                work.state = WorkState.RUNNING
                work.started_at = time.time()
                self._active[work.id] = work
                self._record_progress()  # Work starting = progress
                
                # Create task to execute work
                task = asyncio.create_task(self._execute_work(work))
                self._work_tasks[work.id] = task
            
            # Small sleep to avoid busy loop
            await asyncio.sleep(0.01)
    
    def _check_pending_timeouts(self) -> None:
        """Check for warnings and timeouts on pending work."""
        now = time.time()
        timed_out = []
        remaining = []
        
        for work in self._queue:
            # Work held on purpose (not_before, a paused service) is not
            # stuck; its pending clock starts when the hold ends.
            if self._is_held(work, now):
                remaining.append(work)
                continue
            
            released = self._hold_ended_at(work, now)
            started = work.created_at if released is None else released
            pending_time = now - started
            
            # Check for timeout first
            if self._pending_timeout is not None and pending_time > self._pending_timeout:
                timed_out.append((work, pending_time))
                continue
            
            # Check for warning (only once per work item)
            if (self._pending_warn_after is not None 
                and pending_time > self._pending_warn_after 
                and work.id not in self._warned_work):
                self._warned_work.add(work.id)
                self._emit_pending_warning(work, pending_time)
            
            remaining.append(work)
        
        # Update queue
        self._queue = remaining
        
        # Fail timed-out work
        for work, pending_time in timed_out:
            work.state = WorkState.FAILED
            work.completed_at = now
            work.error = f"Pending timeout: waited {pending_time:.1f}s (limit: {self._pending_timeout}s)"
            self._completed[work.id] = work
            
            # Emit failure callback
            if self._on_failure_callback:
                try:
                    error = TimeoutError(work.error)
                    self._on_failure_callback(work, error)
                except Exception:
                    pass  # Don't let callback errors disrupt orchestrator
    
    def _emit_pending_warning(self, work: WorkUnit, pending_time: float) -> None:
        """Emit a warning for work that has been pending too long."""
        if self._on_pending_warning_callback:
            try:
                self._on_pending_warning_callback(work, pending_time)
            except Exception:
                pass  # Don't let callback errors disrupt orchestrator
        else:
            # Default: print to stderr
            import sys
            print(
                f"⚠ Warning: {work.task}[{work.id}] pending for {pending_time:.1f}s "
                f"(threshold: {self._pending_warn_after}s)",
                file=sys.stderr,
                flush=True,
            )
    
    def _record_progress(self) -> None:
        """Record that progress was made (work started, completed, or failed)."""
        self._last_progress_at = time.time()
        self._stall_warned = False  # Reset stall warning on progress
    
    def _check_stall(self) -> None:
        """
        Check for system stall (no progress while work is pending).
        
        Only work that could run counts: work held on purpose (not_before, a
        paused service) is left alone, and while no other work is pending the
        clock does not run, so it starts when work begins to wait. Work
        released from a hold during a stall gets its own stall_timeout,
        counted from its release.
        """
        now = time.time()
        waiting = [work for work in self._queue if not self._is_held(work, now)]
        if not waiting:
            # Nothing can be stalled: restart the clock and the warning
            self._last_progress_at = now
            self._stall_warned = False
            return
        
        seconds_since_progress = now - self._last_progress_at
        pending_count = len(waiting)
        
        # Check for stall timeout first
        if self._stall_timeout is not None and seconds_since_progress > self._stall_timeout:
            # Fail the work that has waited, not held, for longer than the
            # limit: since the last progress, or since its hold ended.
            stalled = []
            for work in waiting:
                released = self._hold_ended_at(work, now)
                since = self._last_progress_at if released is None else max(self._last_progress_at, released)
                if now - since > self._stall_timeout:
                    stalled.append((work, now - since))
            
            for work, stalled_for in stalled:
                work.state = WorkState.FAILED
                work.completed_at = now
                work.error = f"Stall timeout: no progress for {stalled_for:.1f}s (limit: {self._stall_timeout}s)"
                self._completed[work.id] = work
                
                if self._on_failure_callback:
                    try:
                        error = TimeoutError(work.error)
                        self._on_failure_callback(work, error)
                    except Exception:
                        pass
            
            failed = {work.id for work, _ in stalled}
            self._queue = [work for work in self._queue if work.id not in failed]
            return
        
        # Check for stall warning (only once per stall)
        if (self._stall_warn_after is not None 
            and seconds_since_progress > self._stall_warn_after 
            and not self._stall_warned):
            self._stall_warned = True
            self._emit_stall_warning(seconds_since_progress, pending_count)
    
    def _emit_stall_warning(self, seconds_since_progress: float, pending_count: int) -> None:
        """Emit a warning that the system appears stalled."""
        if self._on_stall_warning_callback:
            try:
                self._on_stall_warning_callback(seconds_since_progress, pending_count)
            except Exception:
                pass
        else:
            import sys
            print(
                f"⚠ Stall warning: no progress for {seconds_since_progress:.1f}s "
                f"({pending_count} work items pending)",
                file=sys.stderr,
                flush=True,
            )
    
    def _check_is_ready(self, work: WorkUnit) -> bool:
        """Check if work is ready to run. Returns True if no callback registered."""
        if self._is_ready_callback is None:
            return True
        try:
            return bool(self._is_ready_callback(work))
        except Exception:
            # Exception in callback = treat as not ready
            return False
    
    def _check_is_stale(self, work: WorkUnit) -> bool:
        """Check if work output is stale. Returns True if no callback registered."""
        if self._is_stale_callback is None:
            return True  # Default: always stale, always run
        try:
            return bool(self._is_stale_callback(work))
        except Exception:
            # Exception in callback = treat as stale (run the work)
            return True
    
    def _get_priority(self, work: WorkUnit, queue_depth: int) -> float:
        """Get priority for work. Returns 0.5 if no callback registered."""
        if self._priority_callback is None:
            # Default: FIFO with starvation prevention
            # Older items get slightly higher priority (max 0.9)
            wait_time = time.time() - work.created_at
            return min(0.3 + wait_time / 3600, 0.9)
        
        try:
            ctx = PriorityContext(
                work=work,
                wait_time=time.time() - work.created_at,
                queue_depth=queue_depth,
            )
            priority = float(self._priority_callback(ctx))
            # Clamp to 0.0-1.0
            return max(0.0, min(1.0, priority))
        except Exception:
            # Exception in callback = default priority
            return 0.5
    
    def _skip_work(self, work: WorkUnit) -> None:
        """Skip work unit without running handler."""
        work.state = WorkState.COMPLETED  # Mark as completed (output valid)
        work.completed_at = time.time()
        self._completed[work.id] = work
        
        # Skipped work counts as progress (work was processed, just didn't need to run)
        self._record_progress()
        
        # Emit on_skip callback
        if self._on_skip_callback:
            try:
                self._on_skip_callback(work)
            except Exception:
                pass  # Don't let callback errors affect flow
    
    def _can_dispatch(self, service_name: str) -> bool:
        """Check if service limits allow dispatching more work."""
        return self._service_block(service_name, time.time()) is None
    
    def _service_block(self, service_name: str, now: float) -> str | None:
        """
        Say why a service cannot take more work now: 'paused', 'concurrency'
        or 'rate'. None means it has room.
        """
        service = self._services.get(service_name)
        if service is None:
            return None
        
        # Check pause
        paused_until = service.get("paused_until")
        if paused_until is not None and now < paused_until:
            return "paused"
        
        # Check concurrent limit
        concurrent_limit = service.get("concurrent")
        if concurrent_limit is not None:
            active_count = len(self._service_active.get(service_name, set()))
            if active_count >= concurrent_limit:
                return "concurrency"
        
        # Check rate limit
        rate_limit = service.get("rate_limit")
        rate_window = service.get("rate_window")
        if rate_limit is not None and rate_window is not None:
            window_start = now - rate_window
            
            # Clean old timestamps and count recent requests
            timestamps = self._service_requests.get(service_name, [])
            recent = [t for t in timestamps if t > window_start]
            self._service_requests[service_name] = recent
            
            if len(recent) >= rate_limit:
                return "rate"
        
        return None
    
    def _is_held(self, work: WorkUnit, now: float) -> bool:
        """True while work waits on purpose: for not_before, or a paused service."""
        if work.not_before is not None and now < work.not_before:
            return True
        for name in work.services:
            service = self._services.get(name)
            if service is None:
                continue
            paused_until = service.get("paused_until")
            if paused_until is not None and now < paused_until:
                return True
        return False
    
    def _hold_ended_at(self, work: WorkUnit, now: float) -> float | None:
        """
        When work's most recent hold ended: its not_before, or the end of a
        pause on one of its services. None if it was never held.

        Taken from the times set by submit() and pause(), not from what the
        orchestrator happened to see, so it holds across stop() and start().
        """
        ends = [work.not_before]
        for name in work.services:
            service = self._services.get(name)
            if service is None:
                continue
            ends.append(service.get("pause_ended_at"))
            paused_until = service.get("paused_until")
            if paused_until is not None and paused_until <= now:
                ends.append(paused_until)  # Expired on its own
        # A hold that ended before the work was submitted did not hold it
        held = [end for end in ends if end is not None and work.created_at < end <= now]
        return max(held) if held else None
    
    def _release_services(self, work: WorkUnit) -> None:
        """Free the slots a work item held in each of its services."""
        for name in work.services:
            active = self._service_active.get(name)
            if active is not None:
                active.discard(work.id)
    
    async def _execute_work(self, work: WorkUnit) -> None:
        """Execute a single work unit."""
        task_type = self._tasks.get(work.task)
        
        if task_type is None or task_type.handler is None:
            work.state = WorkState.FAILED
            work.error = f"No handler for task: {work.task}"
            work.completed_at = time.time()
            self._active.pop(work.id, None)
            self._completed[work.id] = work
            self._work_tasks.pop(work.id, None)
            self._release_services(work)
            return
        
        handler = task_type.handler
        start_time = time.time()
        
        # Emit on_start callback
        if self._on_start_callback:
            try:
                self._on_start_callback(work)
            except Exception:
                pass  # Don't let callback errors affect flow
        
        try:
            # Call handler (sync or async)
            if inspect.iscoroutinefunction(handler):
                result = await handler(work)
            else:
                # Run sync handlers in thread pool to avoid blocking event loop
                loop = asyncio.get_running_loop()
                result = await loop.run_in_executor(None, handler, work)
            
            # Success
            duration = time.time() - start_time
            work.state = WorkState.COMPLETED
            work.result = result
            work.completed_at = time.time()
            
            # Emit on_complete callback
            if self._on_complete_callback:
                try:
                    self._on_complete_callback(work, result, duration)
                except Exception:
                    pass  # Don't let callback errors affect flow
            
        except Exception as e:
            # Failure
            duration = time.time() - start_time
            work.state = WorkState.FAILED
            work.error = str(e)
            work.completed_at = time.time()
            
            # Emit on_failure callback
            if self._on_failure_callback:
                try:
                    self._on_failure_callback(work, e)
                except Exception:
                    pass  # Don't let callback errors affect flow
        
        finally:
            # Move from active to completed
            self._active.pop(work.id, None)
            self._completed[work.id] = work
            self._work_tasks.pop(work.id, None)
            # Release service slots
            self._release_services(work)
            # Record progress (work finished = progress, whether success or failure)
            self._record_progress()
    
    # --- Work Operations ---
    
    async def submit(
        self,
        task: str,
        *,
        params: dict[str, Any] | None = None,
        uses: UsesSpec = None,
        not_before: float | datetime | None = None,
    ) -> str:
        """
        Submit work to the queue.
        
        Args:
            task: Name of registered task type.
            params: Parameters for the handler.
            uses: Services for this work item, in place of the task's: a name,
                  a list of names, or a callable (see task()). An empty list
                  means no service. None (default) uses the task's.
            not_before: Do not dispatch before this time: a Unix timestamp (as
                  from time.time()) or a datetime. Until then the work is not
                  checked with is_ready, and pending_timeout and stall_timeout
                  do not count it.
            
        Returns:
            Work unit ID.
            
        Raises:
            ValueError: If task is not registered, or a service is unknown
                and service_default() is not set.
        
        Example:
            # Re-queue after a rate limit, without a timer of your own
            await cue.submit("search", params=work.params, not_before=retry_at)
        """
        task_type = self._tasks.get(task)
        if task_type is None:
            raise ValueError(f"Unknown task: {task}")
        
        work_id = uuid.uuid4().hex[:12]
        work = WorkUnit(
            id=work_id,
            task=task,
            params=params or {},
            state=WorkState.PENDING,
            created_at=time.time(),
            not_before=None if not_before is None else _timestamp(not_before, "not_before"),
        )
        
        # Resolve services once, so dispatch and diagnostics agree on them
        spec = task_type.service if uses is None else uses
        if callable(spec):
            spec = spec(work)
        work.services = _as_names(spec)
        for name in work.services:
            self._get_or_create_service(name)
        
        self._queue.append(work)
        return work_id
    
    async def get(self, work_id: str) -> WorkUnit | None:
        """
        Get a work unit by ID.
        
        Searches pending queue, active work, and completed work.
        
        Returns:
            WorkUnit if found, None otherwise.
        """
        # Check pending queue
        for work in self._queue:
            if work.id == work_id:
                return work
        
        # Check active work
        if work_id in self._active:
            return self._active[work_id]
        
        # Check completed work
        if work_id in self._completed:
            return self._completed[work_id]
        
        return None
    
    async def list(
        self,
        *,
        state: WorkState | None = None,
        task: str | None = None,
        limit: int = 100,
    ) -> list[WorkUnit]:
        """
        List work units with optional filters.
        
        Args:
            state: Filter by work state.
            task: Filter by task type name.
            limit: Maximum number of results.
            
        Returns:
            List of matching work units.
        """
        # Collect all work from all storage
        all_work: list[WorkUnit] = []
        all_work.extend(self._queue)
        all_work.extend(self._active.values())
        all_work.extend(self._completed.values())
        
        # Apply filters
        result = []
        for work in all_work:
            if state is not None and work.state != state:
                continue
            if task is not None and work.task != task:
                continue
            result.append(work)
            if len(result) >= limit:
                break
        
        return result
    
    async def cancel(self, work_id: str) -> bool:
        """
        Cancel a work unit.
        
        Args:
            work_id: ID of work to cancel.
            
        Returns:
            True if work was cancelled, False if not found or already completed.
        """
        # Check pending queue
        for i, work in enumerate(self._queue):
            if work.id == work_id:
                work.state = WorkState.CANCELLED
                work.completed_at = time.time()
                self._queue.pop(i)
                self._completed[work_id] = work
                return True
        
        # TODO: Handle cancelling running work in Phase 2
        # For now, can't cancel active work
        if work_id in self._active:
            return False
        
        # Already completed/failed/cancelled
        return False
    
    def debug_blocked(self) -> list[dict[str, Any]]:
        """
        Get diagnostic info about why queued work is blocked.
        
        Returns a list of dicts with:
        - work: The WorkUnit
        - reason: Why it's blocked ('unknown_task', 'not_before', 'not_ready',
          'paused', 'service_full')
        - details: Additional context
        
        Example:
            for item in cue.debug_blocked():
                print(f"{item['work'].task}: {item['reason']} - {item['details']}")
        """
        blocked = []
        
        for work in self._queue:
            now = time.time()
            
            # Check task registration
            task_type = self._tasks.get(work.task)
            if task_type is None:
                details = f"Task '{work.task}' not registered"
                blocked.append({"work": work, "reason": "unknown_task", "details": details})
                continue
            
            # Check not_before
            if work.not_before is not None and now < work.not_before:
                details = f"Held for {work.not_before - now:.1f}s more (not_before)"
                blocked.append({"work": work, "reason": "not_before", "details": details})
                continue
            
            # Check is_ready
            if not self._check_is_ready(work):
                details = f"is_ready returned False for {work.task}(params={work.params})"
                blocked.append({"work": work, "reason": "not_ready", "details": details})
                continue
            
            # Check each service the work uses
            for name in work.services:
                why = self._service_block(name, now)
                if why is None:
                    continue
                service = self._services[name]
                if why == "paused":
                    reason = "paused"
                    details = f"Service '{name}' paused for {service['paused_until'] - now:.1f}s more"
                elif why == "concurrency":
                    reason = "service_full"
                    active = len(self._service_active.get(name, set()))
                    details = f"Service '{name}' at capacity ({active}/{service['concurrent']} running)"
                else:
                    reason = "service_full"
                    sent = len(self._service_requests.get(name, []))
                    details = (
                        f"Service '{name}' at its rate limit "
                        f"({sent}/{service['rate_limit']} in {service['rate_window']:g}s)"
                    )
                blocked.append({"work": work, "reason": reason, "details": details})
                break
        
        return blocked
