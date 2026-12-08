"""menubar.remoteHost: another machine's accounts in the popover, over SSH."""

from __future__ import annotations

import json
import subprocess

import pytest

from ccswap import menubar_popover
from ccswap.menubar_controller import _blank_passed_windows
from ccswap.menubar_remote import MARKER, RemoteHost, parse_poll, split_id, valid_host
from tests.test_menubar_controller import env  # noqa: F401 - fixture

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


def poll_output(auto="active", codex="inactive"):
    return json.dumps(LIST) + f"\n{MARKER} ccswap-auto={auto} ccswap-codex-auto={codex}"


def test_host_validation_and_ids():
    assert valid_host("devbox") and valid_host("me@10.0.0.2")
    assert not valid_host("-oProxyCommand=x") and not valid_host("a b") and not valid_host("a;b")
    with pytest.raises(ValueError):
        RemoteHost("-oProxyCommand=evil")
    assert split_id("claude@devbox") == ("claude", "devbox")
    assert split_id("claude") is None and split_id(None) is None


def test_parse_poll_and_errors():
    providers, auto = parse_poll(poll_output())
    assert [p["id"] for p in providers] == ["claude", "agy"]
    assert auto == {"ccswap-auto": "active", "ccswap-codex-auto": "inactive"}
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
    entries = remote.entries(0.0, _blank_passed_windows)
    assert [e["id"] for e in entries] == ["claude@devbox"]  # agy has no accounts
    e = entries[0]
    assert e["label"] == "Claude Code · devbox" and e["kind"] == "claude" and e["remote"] == "devbox"
    assert e["capabilities"]["disable"] is False and e["capabilities"]["switch"] is True
    assert e["autoSwitch"] == {"enabled": True, "running": True, "failure": None}
    assert e["accounts"][0]["plan"] == "Max 5x" and e["accounts"][0]["windows"][0]["pct"] == 40.0
    assert e["accounts"][1]["note"] == "usage: http-429"


def test_unreachable_keeps_last_data_with_error():
    ssh = FakeSSH(poll_output())
    remote = RemoteHost("devbox", run=ssh)
    remote.poll()
    ssh.stdout, ssh.stderr, ssh.returncode = "", "ssh: connect to host devbox: Operation timed out", 255
    remote.poll()
    entries = remote.entries(remote.checked_at + 300, _blank_passed_windows)
    assert len(entries[0]["accounts"]) == 2
    assert "timed out" in entries[0]["error"] and "last read 5m ago" in entries[0]["error"]
    fresh = RemoteHost("devbox", run=ssh)
    fresh.poll()
    [placeholder] = fresh.entries(0.0, _blank_passed_windows)
    assert placeholder["accounts"] == [] and "timed out" in placeholder["error"]


def test_poll_interval():
    remote = RemoteHost("devbox", run=FakeSSH(poll_output()))
    assert remote.is_due(300, now=0)  # first poll
    remote.poll()
    assert not remote.is_due(300, now=remote.last_poll + 299)
    assert remote.is_due(300, now=remote.last_poll + 300)
    remote.due = True
    assert remote.is_due(300, now=remote.last_poll)


def with_remote(env, ssh):  # noqa: F811
    env.ctl.remote = RemoteHost("devbox", run=ssh)
    env.ctl.tick()
    return env.ctl


def test_controller_polls_on_its_own_interval_and_adds_entries(env):  # noqa: F811
    ssh = FakeSSH(poll_output())
    ctl = with_remote(env, ssh)
    assert len(ssh.calls) == 1
    ctl.refresh()  # the menu bar's own timer must not poll the remote
    ctl.tick()
    assert len(ssh.calls) == 1
    ctl.refresh("claude@devbox", full=True)  # the user's explicit refresh does
    ctl.tick()
    assert len(ssh.calls) == 2
    ids = [p["id"] for p in ctl.payload()["providers"]]
    assert "claude@devbox" in ids and "claude" in ids


def test_remote_actions_run_over_ssh(env):  # noqa: F811
    ssh = FakeSSH(poll_output())
    ctl = with_remote(env, ssh)
    assert ctl.switch_to("claude@devbox", 2)
    assert ssh.calls[-1][-1].endswith("ccswap switch 2")
    assert env.notes[-1][1] == "claude@devbox: account switched"
    assert ctl.rotate("codex@devbox", "best")
    assert ssh.calls[-1][-1].endswith("ccswap codex switch --strategy best")
    assert ctl.set_auto("claude@devbox", False)
    assert ssh.calls[-1][-1].endswith("systemctl --user disable --now ccswap-auto")
    assert ctl.restart_engine("codex@devbox")
    assert ssh.calls[-1][-1].endswith("systemctl --user restart ccswap-codex-auto")
    assert not ctl.switch_to("claude@otherhost", 1)


def test_remote_action_failure_alerts(env):  # noqa: F811
    ssh = FakeSSH(poll_output())
    ctl = with_remote(env, ssh)
    ssh.returncode, ssh.stderr = 1, "Error: account 9 not found\n"
    assert not ctl.switch_to("claude@devbox", 9)
    assert env.alerts[-1][1] == "devbox: Error: account 9 not found"


def test_bridge_allows_only_remote_actions(env):  # noqa: F811
    ctl = with_remote(env, FakeSSH(poll_output()))
    ok = menubar_popover.dispatch(ctl, {"action": "switch", "provider": "claude@devbox", "number": 2})
    assert ok["ok"] is True
    for action in ("remove", "toggleDisabled", "addLogin"):
        reply = menubar_popover.dispatch(ctl, {"action": action, "provider": "claude@devbox", "number": 1, "disabled": True})
        assert reply["ok"] is False and reply["error"] == "not available for a remote host"


def test_malformed_remote_rows_are_dropped_on_the_worker():
    bad = {"providers": [{"id": "claude", "label": "Claude Code", "capabilities": "x",
                          "accounts": ["nope", {"number": 1, "email": "a@x.com", "active": True}]}]}
    remote = RemoteHost("devbox", run=FakeSSH(json.dumps(bad)))
    remote.poll()
    [entry] = remote.entries(0.0, _blank_passed_windows)
    assert [a["number"] for a in entry["accounts"]] == [1]
    assert entry["autoSwitch"] is None  # no capabilities -> no toggle


def test_unit_states():
    remote = RemoteHost("devbox", run=FakeSSH(poll_output(auto="activating")))
    remote.poll()
    auto = remote.entries(0.0, _blank_passed_windows)[0]["autoSwitch"]
    assert auto["enabled"] is True and auto["failure"] is None
    remote = RemoteHost("devbox", run=FakeSSH(poll_output(auto="")))
    remote.poll()
    auto = remote.entries(0.0, _blank_passed_windows)[0]["autoSwitch"]
    assert auto["enabled"] is False and auto["failure"] == "ccswap-auto is unknown on devbox"
    remote = RemoteHost("devbox", run=FakeSSH(poll_output(auto="missing")))
    remote.poll()
    auto = remote.entries(0.0, _blank_passed_windows)[0]["autoSwitch"]
    assert auto["enabled"] is False and auto["failure"].startswith("ccswap-auto isn't installed on devbox")
