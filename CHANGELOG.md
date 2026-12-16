# Changelog

All notable changes to runcue. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [0.4.0] - Unreleased

Limits that change while work runs. A caller can now apply what it learns from
a service's responses (rate-limit headers, a 429's `Retry-After`, the plan an
API reports) without restarting, and route work to services named by the data.
runcue still has no built-in retry: these are the means for the caller's own
retry decision.

### Added

- `cue.limit(name, rate=, concurrent=)` changes a service's limits in place.
  Running work and recent requests stay counted, which calling `service()`
  again does not do. An argument left as `None` is unchanged.
- `cue.pause(name, until)` dispatches nothing that uses the service until a
  time (a Unix timestamp or a `datetime`; `None` ends the pause). Running work
  is not affected. `debug_blocked()` reports such work as `paused`.
- `submit(..., not_before=)` holds one work item until a time. `is_ready` is
  not called for it until then. `WorkUnit.not_before` holds the time.
  `pause()` and `not_before` refuse NaN, infinity, and small numbers that look
  like a duration.
- `uses` may be a list of services: the work waits until every one has room,
  and counts against each. This models nested limits, such as
  `uses=["firecrawl:scrape", "firecrawl"]`.
- `uses` may be a callable that takes the work and returns a name or a list.
  It is called once, at submit; `WorkUnit.services` holds the result.
- `submit(..., uses=)` replaces the task's services for one work item
  (`uses=[]` for none).
- `cue.service_default(rate=, concurrent=)` creates services on demand: a name
  that is not registered is created with these limits when first used, and
  `limit()` and `pause()` accept it.
- Rate strings with a multiplier (`1/10s`, `5/2min`), a fractional count
  (`0.5/s`, spread evenly: one request every 2 s), and days (`500/day`).

### Changed

- `pending_timeout`, `pending_warn_after`, `stall_timeout` and
  `stall_warn_after` ignore work held by `not_before` or a paused service. Its
  pending clock starts when the hold ends, even if the cue was stopped then. A
  stall fails only work that is not held, and work released during a stall
  gets its own `stall_timeout` from its release. The count passed to
  `on_stall_warning` is of work that is not held.
- `debug_blocked()` reports `not_before` and `paused`, and its `service_full`
  details say whether the concurrency or the rate limit is reached.
- `task(uses=)` accepts a name not yet registered when `service_default()` is
  set; without it, an unknown name still raises `ValueError`, as do
  `submit(uses=)`, `limit()` and `pause()`.

### Fixed

- `debug_blocked()` raised `AttributeError` when a service was at its
  concurrency limit.
- Work submitted to an idle cue after more than `stall_timeout` seconds was
  failed at once, because the stall clock kept running while nothing was
  pending.
- CI runs on `ubuntu-24.04` instead of `ubuntu-latest`, which is now Ubuntu
  26.04 and has no Python 3.9 for `actions/setup-python`.

## [0.3.0] - 2026-02-13

- Python 3.9 to 3.13 supported; 3.14 tested as experimental.

Earlier changes are in the Git history.
