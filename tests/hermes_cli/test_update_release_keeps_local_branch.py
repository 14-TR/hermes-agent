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


# ---------------------------------------------------------------------------
# Local fork patch: the knob is install-wide. A Desktop update ran with
# HERMES_HOME=<root>/profiles/big, read only that profile's config (knob unset,
# default true), missed the root config's ``false`` and detached
# local/patches-v1.0.4. These run the real config readers, not a stub.
# ---------------------------------------------------------------------------

def _write_updates(home, value):
    home.mkdir(parents=True, exist_ok=True)
    body = "model: {}\n" if value is None else f"updates:\n  auto_switch_parked_branch: {value}\n"
    (home / "config.yaml").write_text(body, encoding="utf8")


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """Install root + a named profile under it; HERMES_HOME points at the profile."""
    root = tmp_path / "hermes-root"
    profile = root / "profiles" / "big"
    profile.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(profile))
    return root, profile


def _refuses(root_dir, release):
    with pytest.raises(SystemExit) as exc:
        _guard(root_dir, release)
    return exc.value.code == 1


def test_install_false_refuses_when_profile_leaves_knob_unset(checkout, homes, monkeypatch):
    root_dir, release = checkout
    install, profile = homes
    _write_updates(install, "false")
    _write_updates(profile, None)
    monkeypatch.setattr(update_cmd, "_record_stop", lambda *_: None)
    assert _refuses(root_dir, release)
    assert git(root_dir, "symbolic-ref", "--short", "HEAD") == "local/patches"


def test_profile_true_cannot_override_install_false(checkout, homes, monkeypatch):
    root_dir, release = checkout
    install, profile = homes
    _write_updates(install, "false")
    _write_updates(profile, "true")
    monkeypatch.setattr(update_cmd, "_record_stop", lambda *_: None)
    assert _refuses(root_dir, release)


def test_install_false_under_native_root_refuses(checkout, tmp_path, monkeypatch):
    """The incident layout: ~/.hermes/config.yaml says false, HERMES_HOME=~/.hermes/profiles/big."""
    root_dir, release = checkout
    user_home = tmp_path / "user"
    native = user_home / ".hermes"
    _write_updates(native, "false")
    _write_updates(native / "profiles" / "big", None)
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.delenv("HERMES_DATA_DIR_SUFFIX", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(native / "profiles" / "big"))
    monkeypatch.setattr(update_cmd, "_record_stop", lambda *_: None)
    assert _refuses(root_dir, release)


def test_install_false_still_yields_to_switch_branch_once(checkout, homes):
    root_dir, release = checkout
    install, profile = homes
    _write_updates(install, "false")
    _write_updates(profile, None)
    assert update_cmd.parked_branch_auto_switch_allowed() is False
    _guard(root_dir, release, switch_branch=True)  # no exit: --switch-branch overrides once


def test_both_unset_keeps_upstream_release_behaviour(checkout, homes):
    root_dir, release = checkout
    install, profile = homes
    _write_updates(install, None)
    _write_updates(profile, None)
    assert update_cmd.parked_branch_auto_switch_allowed() is True
    _guard(root_dir, release)  # no exit: lands detached as upstream does


def _spoil_install_config(install, how):
    path = install / "config.yaml"
    if how == "missing":
        return False
    path.write_text({"syntax": "updates: [unclosed\n", "list": "- just\n- a list\n",
                     "unreadable": "updates:\n  auto_switch_parked_branch: false\n"}[how], encoding="utf8")
    if how == "unreadable":
        path.chmod(0)
    return True


@pytest.mark.parametrize("how", ["syntax", "list", "unreadable", "missing"])
def test_unreadable_install_config_keeps_the_default(checkout, homes, caplog, how):
    root_dir, release = checkout
    install, profile = homes
    _write_updates(profile, None)
    read_fails = _spoil_install_config(install, how)
    try:
        with caplog.at_level("DEBUG", logger="hermes_cli.update_cmd"):
            assert update_cmd.parked_branch_auto_switch_allowed() is True
            _guard(root_dir, release)  # no crash, no refusal: the old default
    finally:
        (install / "config.yaml").exists() and (install / "config.yaml").chmod(0o600)
    assert ("Could not read install updates.auto_switch_parked_branch" in caplog.text) is read_fails


def test_unreadable_install_config_does_not_mask_profile_false(checkout, homes, monkeypatch):
    root_dir, release = checkout
    install, profile = homes
    (install / "config.yaml").write_text("updates: [unclosed\n", encoding="utf8")
    _write_updates(profile, "false")
    monkeypatch.setattr(update_cmd, "_record_stop", lambda *_: None)
    assert update_cmd.parked_branch_auto_switch_allowed() is False
    assert _refuses(root_dir, release)
