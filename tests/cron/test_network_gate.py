"""Cron network gate (cron/network_gate.py): a tick with no network defers, records nothing,
and the first tick with network runs the due jobs normally.

Background: after a wake from sleep/hibernate the catch-up wave fired before Wi-Fi/DNS was
back, and every job in it recorded ``last_status: error`` ("Hermes can't reach the model
provider", ``gh api`` connection errors). A lid-closed DarkWake did the same.
"""

from datetime import timedelta

import pytest

import cron.jobs as J
import cron.scheduler as S
from cron import network_gate as G
from cron import unreachable_retry as ur

pytestmark = pytest.mark.real_network_gate


@pytest.fixture
def cron_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "cron").mkdir(parents=True)
    (home / "scripts").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(J, "HERMES_DIR", home)
    monkeypatch.setattr(J, "CRON_DIR", home / "cron")
    monkeypatch.setattr(J, "JOBS_FILE", home / "cron" / "jobs.json")
    monkeypatch.setattr(J, "OUTPUT_DIR", home / "cron" / "output")
    monkeypatch.setattr(S, "_hermes_home", home)
    monkeypatch.setattr(S, "_sweep_mcp_orphans", lambda: None)
    S._running_job_ids.clear()
    G.reset()
    return home


class _Net:
    """Stub for ``network_gate.probe`` with a switchable verdict and a call counter."""

    def __init__(self, online: bool):
        self.online = online
        self.calls = 0

    def __call__(self, hosts, timeout=G.PROBE_TIMEOUT_SECONDS):
        self.calls += 1
        return self.online


def _make_due(job_id: str) -> str:
    stored = J.load_jobs()
    slot = (J._hermes_now() - timedelta(minutes=1)).replace(microsecond=0).isoformat()
    next(r for r in stored if r["id"] == job_id)["next_run_at"] = slot
    J.save_jobs(stored)
    return slot


# --- settings -------------------------------------------------------------------------------

def test_settings_default_on_and_disable_forms():
    assert G.gate_settings({}) == (True, G.DEFAULT_HOSTS, G.DEFAULT_MAX_DEFER_MINUTES * 60.0)
    assert G.gate_settings({"cron": {"network_gate": False}})[0] is False
    assert G.gate_settings({"cron": {"network_gate": {"enabled": False}}})[0] is False
    enabled, hosts, cap = G.gate_settings(
        {"cron": {"network_gate": {"hosts": "api.githubcopilot.com:443", "max_defer_minutes": 2}}})
    assert enabled and hosts == ("api.githubcopilot.com:443",) and cap == 120.0
    # Garbage falls back to defaults instead of disabling the scheduler.
    assert G.gate_settings({"cron": {"network_gate": {"max_defer_minutes": "x", "hosts": []}}}) == (
        True, G.DEFAULT_HOSTS, G.DEFAULT_MAX_DEFER_MINUTES * 60.0)


def test_default_probe_hosts_are_the_services_jobs_use():
    # gh api jobs and the Copilot provider; not public resolvers that some networks block.
    assert G.DEFAULT_HOSTS == ("api.github.com:443", "api.githubcopilot.com:443")
    assert G.DEFAULT_MAX_DEFER_MINUTES == 10


def test_disabled_gate_never_probes(monkeypatch):
    net = _Net(online=False)
    monkeypatch.setattr(G, "probe", net)
    assert G.should_defer(3, {"cron": {"network_gate": False}}) is False
    assert net.calls == 0


# --- episode logic --------------------------------------------------------------------------

def test_offline_defers_until_cap_then_lets_jobs_through(monkeypatch):
    net = _Net(online=False)
    monkeypatch.setattr(G, "probe", net)
    monkeypatch.setattr(G, "CACHE_TTL_SECONDS", 0.0)
    cfg = {"cron": {"network_gate": {"max_defer_minutes": 10}}}
    t0 = 1_000_000.0
    # Awake and offline, one tick a minute: deferred for 10 minutes...
    for minute in range(10):
        assert G.should_defer(2, cfg, now=t0 + 60 * minute) is True
    # ...then a genuinely offline machine still runs its (local-only) jobs.
    assert G.should_defer(2, cfg, now=t0 + 600) is False
    # Network back: the episode resets, and the next outage defers again.
    net.online = True
    assert G.should_defer(2, cfg, now=t0 + 660) is False
    net.online = False
    assert G.should_defer(2, cfg, now=t0 + 720) is True


def test_sleep_between_darkwakes_starts_a_new_episode(monkeypatch):
    """Repeated short DarkWakes with no network must never add up to the give-up cap."""
    monkeypatch.setattr(G, "probe", _Net(online=False))
    monkeypatch.setattr(G, "CACHE_TTL_SECONDS", 0.0)
    cfg = {"cron": {"network_gate": {"max_defer_minutes": 2}}}
    t = 2_000_000.0
    for _darkwake in range(20):          # 20 maintenance wakes over the night
        for minute in range(2):          # each awake ~1-2 ticks, offline throughout
            assert G.should_defer(1, cfg, now=t + 60 * minute) is True
        t += 3600                        # asleep for an hour: a gap, so a new episode


def test_probe_is_cached_across_profiles(monkeypatch):
    net = _Net(online=True)
    monkeypatch.setattr(G, "probe", net)
    for _profile in range(8):            # a multiplex ticker serving 8 profiles in one cycle
        assert G.should_defer(1, {}) is False
    assert net.calls == 1


def test_idle_or_internal_error_never_defers(monkeypatch):
    def boom(hosts, timeout=0):
        raise RuntimeError("probe exploded")
    monkeypatch.setattr(G, "probe", boom)
    assert G.should_defer(0, {}) is False
    assert G.should_defer(1, {}) is False  # fail open: pre-gate behaviour


def test_real_probe_reports_offline_for_unresolvable_host():
    assert G.probe(("does-not-exist.invalid:443",), timeout=1.0) is False


# --- end to end through the real tick -------------------------------------------------------

def test_tick_defers_with_no_network_then_runs_ok_when_network_returns(cron_home, monkeypatch, caplog):
    """The DoD proof: a simulated no-network start defers (nothing recorded, slot kept), then
    the first tick with network runs the job to ``last_status: ok``."""
    net = _Net(online=False)
    monkeypatch.setattr(G, "probe", net)
    monkeypatch.setattr(G, "CACHE_TTL_SECONDS", 0.0)
    script = cron_home / "scripts" / "fetch.sh"
    script.write_text("#!/bin/sh\necho fetched\n", encoding="utf-8")
    script.chmod(0o755)
    job = J.create_job(prompt=None, schedule="every 1h", name="needs-network", script="fetch.sh",
                       no_agent=True, deliver="local")
    slot = _make_due(job["id"])

    with caplog.at_level("INFO", logger="cron.scheduler"):
        for _tick in range(3):            # three offline ticks after the wake
            assert S.tick(verbose=False, headless=True) == 0
    stored = J.get_job(job["id"])
    assert stored["next_run_at"] == slot, "the slot is held, not consumed or fast-forwarded"
    assert stored["last_run_at"] is None and stored["last_status"] is None
    assert stored.get("last_error") is None and "last_dispatch" not in stored
    assert not (cron_home / "cron" / "output" / job["id"]).exists()
    assert any("deferring 1 due job" in r.getMessage() for r in caplog.records)
    assert net.calls == 3

    net.online = True
    with caplog.at_level("INFO", logger="cron.scheduler"):
        assert S.tick(verbose=False, headless=True) == 1
    stored = J.get_job(job["id"])
    assert stored["last_status"] == "ok", stored.get("last_error")
    assert stored["next_run_at"] != slot
    assert any("network is back" in r.getMessage() for r in caplog.records)


def test_idle_tick_never_probes(cron_home, monkeypatch):
    net = _Net(online=False)
    monkeypatch.setattr(G, "probe", net)
    J.create_job(prompt="later", schedule="every 1h", name="not-due", deliver="local")
    assert S.tick(verbose=False, headless=True) == 0
    assert net.calls == 0


# --- the +1 retry: the existing unreachable ladder must see the agent's offline failure -------

_OFFLINE = RuntimeError(
    "Hermes can't reach the model provider. You may be offline. "
    "Check your internet connection and try again.")


class _Agent:
    session_api_calls = 0


def test_offline_turn_failure_is_flagged_for_the_unreachable_retry_ladder():
    """A turn whose every API attempt failed on DNS ends as a RuntimeError carrying only the
    offline summary; it must reach the existing 5/15/30-min ladder (it never did before)."""
    job = {"id": "x", "schedule": {"kind": "interval", "minutes": 1440}}
    assert ur.flag_transient_retry_failure(job, _OFFLINE, _Agent()) == ur.MODEL_UNREACHABLE_CAUSE
    assert job["_model_unreachable"] is True


def test_offline_failure_after_a_model_call_or_on_a_script_job_is_not_flagged():
    class Called:
        session_api_calls = 1
    assert ur.flag_transient_retry_failure({"id": "x"}, _OFFLINE, Called()) is None
    # Script jobs keep the documented exclusion (the script may have consumed its trigger);
    # the network gate covers them by not starting the run at all while offline.
    assert ur.flag_transient_retry_failure({"id": "x", "script": "s.py"}, _OFFLINE, _Agent()) is None
    assert ur.flag_transient_retry_failure({"id": "x"}, RuntimeError("boom"), _Agent()) is None
