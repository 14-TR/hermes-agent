"""Remote-human turns (Teams bridge, t_1b19a76f): a phone sender never gets a desktop panel.

Real imports against a temp HERMES_HOME; the approval callback stands in for the desktop panel
and must never be called while the remote marker is bound.
"""
import json

import pytest


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")   # desktop/CLI: a panel WOULD be shown
    monkeypatch.delenv("HERMES_YOLO_MODE", raising=False)
    return home


@pytest.fixture
def remote():
    from approval.context import reset_remote_human_context, set_remote_human_context
    token = set_remote_human_context("teams")
    yield
    reset_remote_human_context(token)


def _panel(calls):
    def callback(*args, **kwargs):
        calls.append(args)
        return "once"
    return callback


def test_dangerous_command_is_denied_with_text_not_a_panel(home, remote):
    from approval.gate import check_all_command_guards
    calls = []
    result = check_all_command_guards("rm -rf /tmp/some-dir", "local", approval_callback=_panel(calls))
    assert calls == []
    assert result["approved"] is False
    assert "teams (phone)" in result["message"] and "approve t_xxxx" in result["message"]


def test_execute_code_is_denied_without_a_panel(home, remote):
    from approval.gate import check_execute_code_guard
    result = check_execute_code_guard("print(1)", "local", has_host_access=True)
    assert result["approved"] is False
    assert "teams (phone)" in result["message"]


def test_without_marker_the_desktop_panel_is_still_used(home, monkeypatch):
    # Hermetic: kanban workers / -q runs export these; the desktop-panel path needs a clean env.
    import os
    for var in [k for k in os.environ if k.startswith("HERMES_") and k != "HERMES_HOME"]:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    from approval.gate import check_all_command_guards
    from approval.context import remote_human_channel
    assert remote_human_channel() == ""
    calls = []
    check_all_command_guards("rm -rf /tmp/some-dir", "local", approval_callback=_panel(calls))
    assert len(calls) == 1


def test_clarify_returns_text_instruction(home, remote):
    from tools.clarify_tool import clarify_tool
    asked = []
    out = json.loads(clarify_tool([{"question": "Proceed?"}], callback=lambda q: asked.append(q)))
    assert asked == []
    assert "phone" in out["error"]


def test_deliver_rejects_malformed_remote_channel(tmp_path):
    # v0.22.5 admits Bot Chat through the authority RPC (no local mailbox to round-trip); the
    # marker is still validated before any dial so a bad sender fails fast.
    from bots import live_delivery as mailbox
    owner = dict(profile_home=str(tmp_path.resolve()), session_id="s", lease_id="l", live_session_id="s")
    with pytest.raises(ValueError, match="remote_channel"):
        mailbox.deliver_to_live_owner(tmp_path, owner, "hi", remote_channel="Teams; rm")


# v1.0.0 refuses remote repository writes in turns Hermes started itself (34a314972c). A remote-human
# turn is a request TR typed in Teams, so it keeps v0.23.6 behaviour; a Hermes-started turn that
# also carries the marker still refuses (its own context has person_asked=False). t_9d599708.

def _remote_vcs_env(monkeypatch):
    for name in ("HERMES_CRON_SESSION", "HERMES_SINGLE_QUERY_SESSION", "HERMES_GATEWAY_SESSION",
                 "HERMES_EXEC_ASK", "HERMES_SESSION_PLATFORM", "HERMES_YOLO_MODE"):
        monkeypatch.delenv(name, raising=False)
    from approval import context as approval_context
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(approval_context, "_get_remote_approval_mode", lambda: "deny")
    monkeypatch.setattr(approval_context, "_get_unattended_approval_mode", lambda: "deny")


def test_remote_human_turn_pushes_and_merges_as_before(home, remote, monkeypatch):
    _remote_vcs_env(monkeypatch)
    from approval.gate import check_all_command_guards
    calls = []
    for command in ("git push origin main", "gh pr merge 60 --squash --delete-branch"):
        result = check_all_command_guards(command, "local", approval_callback=_panel(calls))
        assert result["approved"] is True, (command, result)
    assert calls == []
    # Dangerous commands still deny with the text instruction (remote_mode: deny).
    assert check_all_command_guards("rm -rf /tmp/some-dir", "local")["approved"] is False


def test_hermes_started_turn_with_remote_marker_still_refuses_remote_writes(home, remote, monkeypatch):
    _remote_vcs_env(monkeypatch)
    from approval.gate import check_all_command_guards
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource
    from gateway.session_context import clear_session_vars, set_session_vars
    event = MessageEvent(text="wake", source=SessionSource(platform=Platform.TELEGRAM, chat_id="1"), internal=True)
    event.set_turn_origin("kanban_wake")
    token = set_session_vars(platform="telegram", chat_id="1", session_key="agent:main:telegram:dm:1",
                             turn_event=event)
    try:
        result = check_all_command_guards("git push origin main", "local")
    finally:
        clear_session_vars(token)
    assert result["approved"] is False
    assert "remote repository" in result["message"]
