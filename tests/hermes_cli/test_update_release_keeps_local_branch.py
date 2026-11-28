"""Local fork patch (t_9e2c245d): a release update must not silently detach a patch branch.

On 2026-11-24 a stable ``hermes update --force`` moved the live checkout from
``local/patches-v0.23.3`` to the bare v0.23.4 commit (detached), so every local
patch stopped running. ``updates.auto_switch_parked_branch: false`` only guarded
the main-branch path; these tests pin that it now guards the release path too.
"""
import pytest

from hermes_cli import update_cmd
from tests.hermes_cli.test_update_target_identity import git


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@example.com")
    monkeypatch.setattr(update_cmd._m(), "PROJECT_ROOT", root)
    (root / "cli.py").write_text("value = 1\n", encoding="utf8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    base = git(root, "rev-parse", "HEAD")
    (root / "cli.py").write_text("value = 2\n", encoding="utf8")
    git(root, "commit", "-qam", "release")
    release = git(root, "rev-parse", "HEAD")
    git(root, "update-ref", "refs/remotes/origin/main", release)
    git(root, "checkout", "-q", "-b", "local/patches", base)
    (root / "patch.py").write_text("patched = True\n", encoding="utf8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "local patch")
    return root, release


def _config(monkeypatch, value):
    monkeypatch.setattr(update_cmd, "_updates_config", lambda: {"auto_switch_parked_branch": value})


def _guard(root, release, *, switch_branch=False):
    update_cmd._refuse_release_over_local_branch(
        ["git"], "main", update_cmd._current_branch_name(["git"], check=True), release,
        switch_branch=switch_branch, _windows_gateway_resume=None)


def test_release_update_refuses_to_detach_a_patch_branch(checkout, monkeypatch, capsys):
    root, release = checkout
    _config(monkeypatch, False)
    stops = []
    monkeypatch.setattr(update_cmd, "_record_stop", stops.append)
    with pytest.raises(SystemExit) as exc:
        _guard(root, release)
    assert exc.value.code == 1
    assert stops == ["parked_branch_blocked"]
    assert git(root, "symbolic-ref", "--short", "HEAD") == "local/patches"
    out = capsys.readouterr().out
    assert "local/patches" in out and "SKIPPED" in out


def test_default_config_keeps_upstream_release_behaviour(checkout, monkeypatch):
    root, release = checkout
    _config(monkeypatch, True)
    _guard(root, release)  # no exit: upstream default still lands detached


def test_switch_branch_overrides_once(checkout, monkeypatch):
    root, release = checkout
    _config(monkeypatch, False)
    _guard(root, release, switch_branch=True)


def test_branch_already_contained_in_release_is_not_blocked(checkout, monkeypatch):
    root, release = checkout
    _config(monkeypatch, False)
    git(root, "checkout", "-q", "-B", "local/patches", release)
    _guard(root, release)


def test_detached_head_is_not_blocked(checkout, monkeypatch):
    root, release = checkout
    _config(monkeypatch, False)
    git(root, "checkout", "-q", "--detach")
    _guard(root, release)


def test_prepare_checkout_runs_the_guard_on_release_targets(checkout, monkeypatch):
    root, release = checkout
    _config(monkeypatch, False)
    monkeypatch.setattr(update_cmd, "_record_stop", lambda *_: None)
    with pytest.raises(SystemExit):
        update_cmd._prepare_checkout_for_update(
            ["git"], "main", update_cmd._current_branch_name(["git"], check=True),
            is_fork=False, assume_yes=True, gateway_mode=False, gw_input_fn=None,
            switch_branch=False, target_ref=release, _windows_gateway_resume=None)
    assert git(root, "symbolic-ref", "--short", "HEAD") == "local/patches"
