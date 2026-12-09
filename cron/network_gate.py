"""Hold due cron jobs while the machine has no network (seconds after a wake, a DarkWake).

A laptop that wakes from sleep/hibernate runs the catch-up wave on the first ticker pass,
often before Wi-Fi/VPN/DNS is back. Every job in that wave then fails — an agent job with
"can't reach the model provider", a script with its own connection error — and records
``last_status: error``. A maintenance DarkWake (lid closed, no network at all) does the same.

The gate runs once per tick, BEFORE the due scan (which persists one-shot claims and
dispatch stamps) and only when a read-only peek finds a job due, so a deferred tick touches
nothing and an idle tick never probes: the due jobs keep their ``next_run_at`` and are simply
picked up by the first tick that sees the network (the ticker runs every 60s). Nothing is
recorded for a deferred job — no ``error``, no run, no skip row — and the usual
late/catch-up rules apply when it does fire.

Online = a TCP connect (which includes DNS) to any of ``cron.network_gate.hosts`` succeeds.
The verdict is cached briefly, so a multiplex ticker serving many profiles probes once per
cycle. A machine that is genuinely offline for long must still run its local-only jobs, so
after ``max_defer_minutes`` of continuous AWAKE offline time the gate lets the tick through
(and logs it). A gap between offline probes longer than a few ticks means the machine slept,
which starts a fresh episode; repeated DarkWakes therefore never add up to the cap.

Config (all optional)::

    cron:
      network_gate:
        enabled: true                 # false (or ``network_gate: false``) disables the gate
        hosts: ["api.github.com:443", "api.githubcopilot.com:443"]
        max_defer_minutes: 10
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from typing import Any, Iterable, Optional

logger = logging.getLogger("cron.scheduler")

# The services the scheduled jobs actually use (gh api, Copilot provider), not a generic
# resolver: networks that block 443 to public DNS hosts must not hold jobs for the cap.
DEFAULT_HOSTS: tuple[str, ...] = ("api.github.com:443", "api.githubcopilot.com:443")
DEFAULT_MAX_DEFER_MINUTES = 10
PROBE_TIMEOUT_SECONDS = 3.0
# One probe serves every profile ticked in the same cycle.
CACHE_TTL_SECONDS = 20.0
# Offline probes further apart than this (wall clock) mean the machine slept in between.
SLEEP_GAP_SECONDS = 180.0

_lock = threading.Lock()
_cache: dict[str, Any] = {"at": None, "key": None, "online": None}
_episode: dict[str, Optional[float]] = {"since": None, "last": None, "gave_up": None}


def gate_settings(cfg: Optional[dict]) -> tuple[bool, tuple[str, ...], float]:
    """``(enabled, hosts, max_defer_seconds)`` from ``cron.network_gate``; ON by default."""
    cron_cfg = (cfg or {}).get("cron") if isinstance(cfg, dict) else None
    raw = cron_cfg.get("network_gate") if isinstance(cron_cfg, dict) else None
    if raw is False:
        return False, DEFAULT_HOSTS, 0.0
    gate = raw if isinstance(raw, dict) else {}
    enabled = gate.get("enabled", True) is not False
    hosts_raw = gate.get("hosts")
    if isinstance(hosts_raw, str):
        hosts_raw = [hosts_raw]
    hosts = tuple(str(h).strip() for h in (hosts_raw or ()) if str(h).strip()) or DEFAULT_HOSTS
    try:
        minutes = float(gate.get("max_defer_minutes", DEFAULT_MAX_DEFER_MINUTES))
    except (TypeError, ValueError):
        minutes = float(DEFAULT_MAX_DEFER_MINUTES)
    return enabled, hosts, max(0.0, minutes) * 60.0


def _split_host(entry: str) -> tuple[str, int]:
    host, sep, port = entry.rpartition(":")
    if sep and port.isdigit() and host:
        return host.strip("[]"), int(port)
    return entry, 443


def probe(hosts: Iterable[str], timeout: float = PROBE_TIMEOUT_SECONDS) -> bool:
    """True when a TCP connection (DNS included) to any host succeeds."""
    for entry in hosts:
        host, port = _split_host(entry)
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def network_ready(hosts: tuple[str, ...]) -> bool:
    """Cached :func:`probe` verdict (``CACHE_TTL_SECONDS``)."""
    now = time.monotonic()
    with _lock:
        if (_cache["key"] == hosts and _cache["at"] is not None
                and now - _cache["at"] < CACHE_TTL_SECONDS):
            return bool(_cache["online"])
    online = probe(hosts)
    with _lock:
        _cache.update(at=time.monotonic(), key=hosts, online=online)
    return online


def reset() -> None:
    """Forget the cached verdict and the offline episode (tests, config reload)."""
    with _lock:
        _cache.update(at=None, key=None, online=None)
        _episode.update(since=None, last=None, gave_up=None)


def should_defer(due_count: int, cfg: Optional[dict] = None, *, now: Optional[float] = None) -> bool:
    """True when this tick must leave its *due_count* due jobs untouched because the network
    is down. Never raises: any internal error lets the tick through (the pre-gate behaviour)."""
    if due_count <= 0:
        return False
    try:
        enabled, hosts, max_defer_s = gate_settings(cfg)
        if not enabled:
            return False
        online = network_ready(hosts)
        wall = time.time() if now is None else now
        with _lock:
            if online:
                since = _episode["since"]
                if since is not None:
                    logger.info(
                        "Cron network gate: network is back after %.0fs offline; "
                        "dispatching %d due job(s)", max(0.0, wall - since), due_count)
                _episode.update(since=None, last=None, gave_up=None)
                return False
            last = _episode["last"]
            if _episode["since"] is None or last is None or wall - last > SLEEP_GAP_SECONDS:
                _episode.update(since=wall, gave_up=None)  # new episode (first probe, or after sleep)
            _episode["last"] = wall
            offline_for = wall - float(_episode["since"] or wall)
            if offline_for >= max_defer_s:
                if not _episode["gave_up"]:
                    _episode["gave_up"] = wall
                    logger.warning(
                        "Cron network gate: still offline after %.0f min (%s unreachable); "
                        "dispatching %d due job(s) anyway",
                        offline_for / 60.0, ", ".join(hosts), due_count)
                return False
        logger.info(
            "Cron network gate: no network (%s unreachable); deferring %d due job(s) "
            "to the next tick — nothing recorded", ", ".join(hosts), due_count)
        return True
    except Exception:  # health: allow BLE001 -- the gate must never stop the scheduler
        logger.debug("Cron network gate failed open", exc_info=True)
        return False
