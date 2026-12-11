"""menubar.remoteHost: the menu bar shows and switches another machine's accounts over SSH."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from ccswap import menubar_controller as mc
from ccswap import menubar_popover, settings
from ccswap.menubar_controller import _blank_passed_windows
from ccswap.menubar_remote import (
    MARKER,
    MIN_INTERVAL_S,
    RemoteHost,
    _service_off,
    _service_on,
    parse_poll,
    split_id,
    valid_host,
)
from tests.test_menubar_controller import FakeSwitcher, snap, usage

CAPS = {"switch": True, "strategies": ["best"], "disable": True, "autoSwitch": True,
        "restartAfterSwitch": False, "sessionMode": True}
LIST = {
    "claude": {},
    "providers": [
        {"id": "claude", "label": "Claude Code", "schemaVersion": 1, "capabilities": CAPS,
         "activeAccountNumber": 1, "error": None,
         "accounts": [
             {"number": 1, "email": "a@x.com", "active": True, "usageStatus": "ok",
              "plan": {"label": "Max 5x", "tier": "x"},
              "windows": [{"id": "five_hour", "pct": 40.0, "resetsAt": "2999-01-01T00:00:00Z"}]},
             {"number": 2, "email": "b@x.com", "active": False, "usageStatus": "unavailable",
              "usageError": "http-429", "windows": []},
         ]},
        {"id": "agy", "label": "Antigravity", "capabilities": CAPS, "accounts": [], "error": None},
    ],
}


class FakeSSH:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.calls, self.stdout, self.returncode, self.stderr = [], stdout, returncode, stderr

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


def poll_output(auto=""):
    return json.dumps(LIST) + f"\n{MARKER}{auto}"


def entry(remote):
    return remote.entries(0.0, _blank_passed_windows)[0]


def test_host_validation_and_ids():
    assert valid_host("devbox") and valid_host("me@10.0.0.2")
    assert not valid_host("-oProxyCommand=x") and not valid_host("a b") and not valid_host("a;b")
    ssh = FakeSSH(poll_output())
    bad = RemoteHost("-oProxyCommand=evil", run=ssh)  # still remote mode: an error, nothing run
    bad.poll()
    assert ssh.calls == [] and "not a valid SSH host" in entry(bad)["error"]
    assert bad.ccswap("claude", "switch", "1").endswith("not a valid SSH host")
    assert split_id("claude@devbox") == ("claude", "devbox")
    assert split_id("claude") is None and split_id(None) is None


def test_parse_poll_and_errors():
    providers, auto = parse_poll(poll_output(" claude=2"))
    assert [p["id"] for p in providers] == ["claude", "agy"]
    assert auto == {"claude": "2"}
    with pytest.raises(ValueError, match="too old"):
        parse_poll(json.dumps({"claude": {}}))
    with pytest.raises(ValueError, match="remote ccswap: boom"):
        parse_poll(json.dumps({"schemaVersion": 1, "error": {"message": "boom"}}))
    with pytest.raises(ValueError, match="command not found"):
        parse_poll("", "bash: ccswap: command not found\n")


def test_poll_builds_remote_entries():
    ssh = FakeSSH(poll_output())
    remote = RemoteHost("devbox", run=ssh)
    remote.poll()
    argv = ssh.calls[0]
    assert argv[0] == "ssh" and "BatchMode=yes" in argv and argv[argv.index("--") + 1] == "devbox"
    assert "ccswap list --json" in argv[-1] and ".local/bin" in argv[-1]
    assert "enable" not in argv[-1]  # auto-switch off: no service started
    entries = remote.entries(0.0, _blank_passed_windows)
    assert [e["id"] for e in entries] == ["claude@devbox"]  # agy has no accounts
    e = entries[0]
    assert e["label"] == "Claude Code · devbox" and e["kind"] == "claude" and e["remote"] == "devbox"
    assert e["capabilities"]["disable"] is False and e["capabilities"]["switch"] is True
    assert e["autoSwitch"] == {"enabled": False, "running": False, "failure": None}
    assert e["accounts"][0]["plan"] == "Max 5x" and e["accounts"][0]["windows"][0]["pct"] == 40.0
    assert e["accounts"][1]["note"] == "usage: http-429"
    assert remote.title_id() == "claude@devbox"


def test_auto_on_starts_the_service_before_list():
    ssh = FakeSSH(poll_output(" claude=active"))
    remote = RemoteHost("devbox", run=ssh)
    remote.auto_on = True
    remote.poll(threshold=85.0, strategy="consume-first")
    command = ssh.calls[0][-1]
    assert "'auto --threshold 85 --strategy consume-first'" in command
    assert command.index("enable ccswap-auto-claude") < command.index("ccswap list --json")
    assert "ccswap-auto-codex" not in command  # Codex unknown before the first list: left alone
    assert entry(remote)["autoSwitch"] == {"enabled": True, "running": True, "failure": None}
    remote.poll(threshold=85.0)
    assert "disable --now ccswap-auto-codex" in ssh.calls[-1][-1]  # no remote Codex accounts
    for state, running, failure in (
        ("failed", False, "auto-switch service is failed on devbox"),
        ("activating", False, "keeps exiting"),  # crashed, waiting to restart
        ("inactive", False, "another `ccswap auto` may be running"),
        ("none", False, "needs systemd"),
        ("nolinger", False, "loginctl enable-linger"),
    ):
        ssh.stdout = poll_output(f" claude={state}")
        remote.poll(threshold=85.0)
        got = entry(remote)["autoSwitch"]
        assert got["running"] is running
        assert got["failure"] is None if failure is None else failure in got["failure"]
    remote.auto_on = False  # the toggle off: the last state no longer shows
    assert entry(remote)["autoSwitch"] == {"enabled": False, "running": False, "failure": None}


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
def test_service_script_against_a_fake_systemd(tmp_path):
    """Run the generated shell for real, with systemctl/loginctl/ccswap faked on PATH."""
    bin_dir, home = tmp_path / "bin", tmp_path / "home"
    bin_dir.mkdir()
    log = tmp_path / "systemctl.log"
    fakes = {
        "systemctl": f'echo "$*" >> {log}; [ "$2" = is-active ] && echo "${{STATE:-active}}"; exit 0',
        "loginctl": "echo yes",
        "ccswap": 'echo "ccswap $V"',
    }
    for name, body in fakes.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / name).chmod(0o755)

    def run(script, version="1.5.0", **extra):
        env = {"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin", "V": version, **extra}
        out = subprocess.run(["bash", "-c", "a=''; " + script + 'printf %s "$a"'],
                             env=env, capture_output=True, text=True, check=True).stdout
        calls, _ = log.read_text().splitlines() if log.exists() else [], log.unlink(missing_ok=True)
        return out, calls

    unit = home / ".config/systemd/user/ccswap-auto-claude.service"
    out, calls = run(_service_on("claude", 90.0, "consume-first"), CLAUDE_CONFIG_DIR="/c d")
    assert out == " claude=active"
    text = unit.read_text()
    assert text.startswith("# ccswap 1.5.0\n")
    assert f"ExecStart={bin_dir}/ccswap auto --threshold 90 --strategy consume-first\n" in text
    assert 'Environment="CLAUDE_CONFIG_DIR=/c d"\n' in text and "CODEX_HOME" not in text
    assert "Restart=on-failure" in text and "WantedBy=default.target" in text
    assert calls == ["--user daemon-reload", "--user restart ccswap-auto-claude",
                     "--user enable ccswap-auto-claude", "--user is-active ccswap-auto-claude"]
    _, calls = run(_service_on("claude", 90.0, "consume-first"), CLAUDE_CONFIG_DIR="/c d")  # unchanged
    assert calls == ["--user enable ccswap-auto-claude", "--user is-active ccswap-auto-claude"]
    out, calls = run(_service_on("claude", 90.0, "consume-first"), CLAUDE_CONFIG_DIR="/c d", STATE="failed")
    assert out == " claude=failed"  # reported as it was, then started again for the next poll
    assert calls[-1] == "--user start --no-block ccswap-auto-claude"
    _, calls = run(_service_on("claude", 90.0, "consume-first"), "1.6.0", CLAUDE_CONFIG_DIR="/c d")
    assert "--user restart ccswap-auto-claude" in calls  # upgraded there: onto the new code
    _, calls = run(_service_on("claude", 80.0, "consume-first"))  # a new threshold: restart
    assert "--user restart ccswap-auto-claude" in calls and "--threshold 80" in unit.read_text()
    _, calls = run(_service_off("claude"))
    assert not unit.exists() and calls[0] == "--user disable --now ccswap-auto-claude"
    _, calls = run(_service_off("claude"))  # nothing installed: no systemctl at all
    assert calls == []


def test_malformed_remote_rows_are_dropped_on_the_worker():
    bad = {"providers": [{"id": "claude", "label": "Claude Code", "capabilities": "x",
                          "accounts": ["nope", {"number": 1, "email": "a@x.com", "active": True}]}]}
    remote = RemoteHost("devbox", run=FakeSSH(json.dumps(bad)))
    remote.poll()
    assert [a["number"] for a in entry(remote)["accounts"]] == [1]
    assert entry(remote)["autoSwitch"] is None  # no capabilities -> no toggle


def test_unreachable_keeps_last_data_with_error():
    ssh = FakeSSH(poll_output())
    remote = RemoteHost("devbox", run=ssh)
    remote.poll()
    ssh.stdout, ssh.stderr, ssh.returncode = "", "ssh: connect to host devbox: Operation timed out", 255
    remote.poll()
    entries = remote.entries(remote.checked_at + 300, _blank_passed_windows)
    assert len(entries[0]["accounts"]) == 2
    assert "timed out" in entries[0]["error"] and "last read 5m ago" in entries[0]["error"]
    remote.auto_on = True  # can't vouch for a host it can't reach: no "A"
    assert entry(remote)["autoSwitch"] == {"enabled": True, "running": False, "failure": None}
    fresh = RemoteHost("devbox", run=ssh)
    fresh.poll()
    placeholder = entry(fresh)
    assert placeholder["accounts"] == [] and "timed out" in placeholder["error"]


def test_poll_interval_has_a_floor():
    remote = RemoteHost("devbox", run=FakeSSH(poll_output()))
    assert remote.is_due(15, now=0)  # first poll
    remote.poll()
    assert not remote.is_due(15, now=remote.last_poll + MIN_INTERVAL_S - 1)
    assert remote.is_due(15, now=remote.last_poll + MIN_INTERVAL_S)
    assert not remote.is_due(300, now=remote.last_poll + 299)
    remote.due = True
    assert remote.is_due(300, now=remote.last_poll)


# ---- the controller in remote mode ------------------------------------------------

@pytest.fixture
def remote_env(tmp_path):
    """A controller with menubar.remoteHost set; its ssh is faked, threads run inline."""
    settings.set_setting(tmp_path, "menubar.remoteHost", "devbox")
    claude = FakeSwitcher(snap((1, "a@x.com", usage())), config_path=tmp_path / "claude.json")
    notes, alerts = [], []
    ctl = mc.MenuBarController(claude, tmp_path, tmp_path / "claude-swap.log",
                               notify=lambda *a: notes.append(a), alert=lambda *a: alerts.append(a))
    ssh = FakeSSH(poll_output())
    ctl.remote._run = ssh
    ctl._spawn = lambda fn, *a: fn(*a)
    ctl.tick()
    return ctl, ssh, claude, notes, alerts


def test_remote_mode_never_reads_local_accounts(remote_env):
    ctl, _ssh, claude, *_ = remote_env
    ctl.start()
    ctl.refresh()
    ctl.refresh(full=True)
    ctl.tick()
    assert claude.fetches == []  # the Mac's own accounts are not polled
    payload = ctl.payload()
    assert [p["id"] for p in payload["providers"]] == ["claude@devbox"]
    assert payload["title"]["resolved"] == "claude@devbox"
    assert payload["health"] == {"label": "", "attention": False}
    assert ctl.title_label() == "devbox"
    assert payload["lastCheckedAt"] == ctl.remote.checked_at is not None


def test_remote_polls_on_the_refresh_interval(remote_env):
    ctl, ssh, *_ = remote_env
    assert len(ssh.calls) == 1
    ctl.refresh()  # the timer's refresh: the interval decides
    ctl.tick()
    assert len(ssh.calls) == 1
    ctl.refresh("claude@devbox", full=True)  # the user's explicit refresh polls now
    ctl.tick()
    assert len(ssh.calls) == 2


def test_remote_actions(remote_env):
    ctl, ssh, _claude, notes, alerts = remote_env
    assert ctl.switch_to("claude@devbox", 2)
    assert ssh.calls[-1][-1].endswith("ccswap switch 2")
    assert notes[-1][1] == "claude@devbox: account switched"
    assert ctl.rotate("codex@devbox", "best")
    assert ssh.calls[-1][-1].endswith("ccswap codex switch --strategy best")
    assert not ctl.switch_to("claude@otherhost", 1)
    calls = len(ssh.calls)
    assert ctl.set_auto("claude@devbox", True)  # a setting, no ssh of its own
    assert len(ssh.calls) == calls
    assert settings.load_menubar_settings(ctl.backup_root).remote_auto_switch is True
    ctl.tick()  # the toggle asks for a poll now, which starts the service there
    assert "enable ccswap-auto-claude" in ssh.calls[-1][-1]
    assert ctl.set_threshold(70)  # a new threshold reaches the service at the next tick
    ctl.tick()
    assert "--threshold 70" in ssh.calls[-1][-1]
    assert ctl.set_auto("claude@devbox", False)
    ctl.tick()
    assert "disable --now ccswap-auto-claude" in ssh.calls[-1][-1]
    ssh.returncode, ssh.stderr = 1, "Error: account 9 not found\n"
    assert not ctl.switch_to("claude@devbox", 9)
    assert alerts[-1][1] == "devbox: Error: account 9 not found"


def test_bridge_allows_only_remote_actions(remote_env):
    ctl, *_ = remote_env
    ok = menubar_popover.dispatch(ctl, {"action": "switch", "provider": "claude@devbox", "number": 2})
    assert ok["ok"] is True
    for action in ("remove", "toggleDisabled", "addLogin"):
        reply = menubar_popover.dispatch(ctl, {"action": action, "provider": "claude@devbox", "number": 1, "disabled": True})
        assert reply["ok"] is False and reply["error"] == "not available for a remote host"
