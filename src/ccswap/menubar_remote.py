"""Show and switch the accounts of one other machine in the menu bar, over SSH.

Set ``menubar.remoteHost`` to an SSH host (an alias from ``~/.ssh/config``
works) that already has ccswap installed. Every ``menubar.remoteRefreshInterval``
seconds the menu bar runs ``ccswap list --json`` there and shows each provider
that has accounts as an extra tab, e.g. "Claude Code · devbox".

Nothing here talks to Anthropic or OpenAI. The remote ``list`` runs the remote
machine's normal store-paced pass, the same one its ``ccswap auto`` reads, so
polling the remote more often does not add usage requests (see poll_policy).

Auto-switch runs on the remote machine as systemd user units, so it keeps
working while this Mac sleeps: ``ccswap-auto`` (``ccswap auto``) and
``ccswap-codex-auto`` (``ccswap codex auto``). The menu bar only starts and
stops them.

Threading: ``poll`` and ``run`` block (ssh); call them from a worker thread.
They only rebind plain attributes, like the controller's refresh workers.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import time

SSH_OPTS = (
    "-o", "BatchMode=yes",  # never prompt: a launchd app has no terminal
    "-o", "ConnectTimeout=5",
    "-o", "ServerAliveInterval=5",
    "-o", "ServerAliveCountMax=2",
)
# A non-interactive ssh shell often lacks ~/.local/bin, where uv and pipx install ccswap.
REMOTE_PATH = 'export PATH="$HOME/.local/bin:$PATH"; '
POLL_TIMEOUT_S = 45  # `list` may fetch usage for due accounts
ACTION_TIMEOUT_S = 60
AUTO_UNITS = {"claude": "ccswap-auto", "codex": "ccswap-codex-auto"}
MARKER = "@@ccswap-auto@@"
_HOST_RE = re.compile(r"^[A-Za-z0-9_.@:\[\]-]+$")
REMOTE_ACTIONS = frozenset({"refresh", "switch", "rotate", "toggleAuto", "restartEngine"})


def valid_host(host: str) -> bool:
    return bool(_HOST_RE.match(host)) and not host.startswith("-")


def split_id(provider_id: object) -> tuple[str, str] | None:
    """``"claude@devbox"`` -> ``("claude", "devbox")``; None for a local id."""
    if not isinstance(provider_id, str) or "@" not in provider_id:
        return None
    kind, _, host = provider_id.partition("@")
    return kind, host


class RemoteHost:
    def __init__(self, host: str, run=subprocess.run) -> None:
        if not valid_host(host):
            raise ValueError(f"menubar.remoteHost {host!r} is not a valid SSH host")
        self.host = host
        self._run = run  # tests swap in a fake
        self.providers: list[dict] = []  # the remote `list --json` providers[], as received
        self.auto: dict[str, str] = {}  # unit -> `systemctl is-active` state
        self.error: str | None = None
        self.checked_at: float | None = None  # epoch of the last good poll
        self.last_poll: float | None = None  # monotonic start of the last poll
        self.polling = False
        self.due = True  # poll at the next tick, whatever the interval
        self.dirty = False  # a poll finished; the shell should repaint

    # ---- ssh ---------------------------------------------------------------
    def run(self, command: str, timeout: float = ACTION_TIMEOUT_S) -> subprocess.CompletedProcess:
        return self._run(
            ["ssh", *SSH_OPTS, "--", self.host, REMOTE_PATH + command],
            capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
        )

    def ccswap(self, kind: str, *args: str) -> str | None:
        """Run ``ccswap [kind] args`` remotely; None on success, else the error."""
        prefix = [] if kind == "claude" else [kind]
        return self._check(shlex.join(["ccswap", *prefix, *args]))

    def systemctl(self, verb: str, kind: str) -> str | None:
        unit = AUTO_UNITS.get(kind)
        if unit is None:
            return f"No remote auto-switch unit for {kind}"
        args = {"enable": ["enable", "--now"], "disable": ["disable", "--now"]}.get(verb, [verb])
        return self._check(shlex.join(["systemctl", "--user", *args, unit]))

    def _check(self, command: str) -> str | None:
        try:
            proc = self.run(command)
        except subprocess.TimeoutExpired:
            return f"{self.host}: timed out"
        except OSError as e:
            return f"ssh failed: {e}"
        if proc.returncode == 0:
            return None
        lines = [line for line in (proc.stderr or proc.stdout or "").splitlines() if line.strip()]
        return f"{self.host}: {lines[-1].strip() if lines else f'exit {proc.returncode}'}"

    # ---- polling -----------------------------------------------------------
    def is_due(self, interval: float, now: float | None = None) -> bool:
        if self.polling:
            return False
        now = time.monotonic() if now is None else now
        return self.due or self.last_poll is None or now - self.last_poll >= interval

    def poll(self) -> None:
        """Worker thread: one ssh round trip for the accounts and the auto units."""
        self.polling, self.due, self.last_poll = True, False, time.monotonic()
        units = " ".join(AUTO_UNITS.values())
        command = (
            f"ccswap list --json; printf '\\n{MARKER}'; "
            f"for u in {units}; do s=$(systemctl --user is-active \"$u\" 2>/dev/null); "
            f"systemctl --user cat \"$u\" >/dev/null 2>&1 || s=missing; "  # is-active says inactive
            f"printf ' %s=%s' \"$u\" \"$s\"; done"
        )
        try:
            proc = self.run(command, timeout=POLL_TIMEOUT_S)
            self.providers, self.auto = parse_poll(proc.stdout or "", proc.stderr or "")
            self.error, self.checked_at = None, time.time()
        except subprocess.TimeoutExpired:
            self.error = f"{self.host}: timed out"
        except (OSError, ValueError) as e:
            self.error = str(e) if isinstance(e, ValueError) else f"ssh failed: {e}"
        finally:
            self.polling, self.dirty = False, True

    # ---- payload -----------------------------------------------------------
    def entries(self, now: float, blank_passed) -> list[dict]:
        """popover ``providers[]`` items for this host (only providers with accounts)."""
        out = [self._entry(p, now, blank_passed) for p in self.providers if p.get("accounts")]
        if self.error:
            stale = f" (last read {_ago(now - self.checked_at)})" if self.checked_at else ""
            message = self.error + stale
            if not out:
                out = [self._placeholder(message)]
            for entry in out:
                entry["error"] = message
        return out

    def _entry(self, provider: dict, now: float, blank_passed) -> dict:
        kind = provider.get("id") or "claude"
        caps = dict(provider.get("capabilities") or {})
        unit = AUTO_UNITS.get(kind)
        caps.update(disable=False, sessionMode=False, autoSwitch=bool(caps.get("autoSwitch") and unit))
        state = self.auto.get(unit, "") if unit else ""
        broken = state not in ("active", "activating", "inactive")  # failed, missing, or no user systemd
        failure = (f"{unit} isn't installed on {self.host} (see docs/dashboard.md)" if state == "missing"
                   else f"{unit} is {state or 'unknown'} on {self.host}")
        return {
            **provider,
            "id": f"{kind}@{self.host}",
            "kind": kind,
            "remote": self.host,
            "label": f"{provider.get('label') or kind} · {self.host}",
            "capabilities": caps,
            "accounts": [_row(a, now, blank_passed) for a in provider.get("accounts") or []],
            "autoSwitch": {
                "enabled": state in ("active", "activating"),
                "running": state == "active",
                "failure": failure if broken else None,
            } if caps["autoSwitch"] else None,
            "refreshing": self.polling,
            "addToken": False,
        }

    def _placeholder(self, message: str) -> dict:
        return {
            "id": f"claude@{self.host}", "kind": "claude", "remote": self.host,
            "label": f"Claude Code · {self.host}", "schemaVersion": 1,
            "capabilities": {"switch": False, "strategies": [], "disable": False, "autoSwitch": False,
                             "restartAfterSwitch": False, "sessionMode": False},
            "activeAccountNumber": None, "accounts": [], "error": message,
            "autoSwitch": None, "refreshing": self.polling, "addToken": False,
        }


def parse_poll(stdout: str, stderr: str = "") -> tuple[list[dict], dict[str, str]]:
    """Split the poll's output into ``providers[]`` and the units' states."""
    body, _, tail = stdout.rpartition(MARKER)
    if not _:
        body, tail = stdout, ""
    try:
        data = json.loads(body.strip())
    except ValueError:
        lines = [line for line in (stderr or body).splitlines() if line.strip()]
        raise ValueError(lines[-1].strip() if lines else "remote ccswap printed no JSON") from None
    if not isinstance(data, dict):
        raise ValueError("remote ccswap printed unexpected JSON")
    if isinstance(data.get("error"), dict):
        raise ValueError(f"remote ccswap: {data['error'].get('message')}")
    providers = data.get("providers")
    if not isinstance(providers, list):
        raise ValueError("remote ccswap is too old for this (no providers[]); upgrade it there")
    auto = dict(pair.split("=", 1) for pair in tail.split() if "=" in pair)
    return [_clean(p) for p in providers if isinstance(p, dict)], auto


def _clean(provider: dict) -> dict:
    """Drop what isn't the expected shape here, on the worker, so painting never raises."""
    accounts = provider.get("accounts")
    return {
        **provider,
        "id": provider.get("id") if isinstance(provider.get("id"), str) else "claude",
        "capabilities": provider.get("capabilities") if isinstance(provider.get("capabilities"), dict) else {},
        "accounts": [a for a in accounts if isinstance(a, dict)] if isinstance(accounts, list) else [],
    }


def _row(account: dict, now: float, blank_passed) -> dict:
    """A ``list --json`` row in the popover's account-row shape."""
    row = dict(account)
    row["windows"] = [dict(w) for w in account.get("windows") or [] if isinstance(w, dict)]
    plan = account.get("plan")
    row["plan"] = plan.get("label") if isinstance(plan, dict) else plan if isinstance(plan, str) else None
    error = account.get("usageError")
    row["note"] = f"usage: {error}" if error and not row["windows"] else None
    row["loginNote"] = None
    return blank_passed(row, now)


def _ago(seconds: float) -> str:
    minutes = int(max(0, seconds) // 60)
    return "just now" if minutes < 1 else f"{minutes}m ago" if minutes < 60 else f"{minutes // 60}h ago"
