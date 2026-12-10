"""Show and switch the accounts of one other machine in the menu bar, over SSH.

Set ``menubar.remoteHost`` to an SSH host (an alias from ``~/.ssh/config``
works) that already has ccswap installed. The menu bar is then remote-only:
this Mac's own accounts are not polled, shown or switched. On the menu bar's
refresh interval (``menubar.refreshInterval``, at least a minute) it runs
``ccswap list --json`` there and shows each provider that has accounts as a
tab, e.g. "Claude Code · devbox".

With ``menubar.remoteAutoSwitch`` on, the same ssh call first runs
``ccswap [codex] auto --once`` with this Mac's ``autoswitch.threshold`` (and,
for Claude, ``autoswitch.strategy``),
so one interval drives both the display and the switching. Switching happens
only while this Mac is awake and can reach the host.

Nothing here talks to Anthropic or OpenAI. ``list`` and ``auto --once`` run the
remote machine's normal store-paced pass, so polling the remote more often
does not add usage requests (see poll_policy).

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
POLL_TIMEOUT_S = 90  # `auto --once` and `list` may each fetch usage for due accounts
ACTION_TIMEOUT_S = 60
MIN_INTERVAL_S = 60  # an ssh round trip plus two ccswap starts; more often shows nothing new
AUTO_KINDS = ("claude", "codex")  # providers with `ccswap [kind] auto --once`
AUTO_FAILED = (1, 127)  # `auto --once` exit codes: 0 switched, 2 nothing to do, 3 blocked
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
        self.host = host
        # An invalid host still means remote mode (never fall back to polling local
        # accounts); it shows as an error and nothing is run.
        self.invalid = None if valid_host(host) else f"menubar.remoteHost {host!r} is not a valid SSH host"
        self._run = run  # tests swap in a fake
        self.providers: list[dict] = []  # the remote `list --json` providers[], as received
        self.auto: dict[str, str] = {}  # kind -> exit code of the last `auto --once`
        self.auto_on = False  # menubar.remoteAutoSwitch, kept current by the controller
        self.error: str | None = self.invalid
        self.checked_at: float | None = None  # epoch of the last good poll
        self.last_poll: float | None = None  # monotonic start of the last poll
        self.polling = False
        self.due = True  # poll at the next tick, whatever the interval
        self.dirty = False  # a poll finished; the shell should repaint

    # ---- ssh ---------------------------------------------------------------
    def run(self, command: str, timeout: float = ACTION_TIMEOUT_S) -> subprocess.CompletedProcess:
        if self.invalid:
            raise OSError(self.invalid)
        return self._run(
            ["ssh", *SSH_OPTS, "--", self.host, REMOTE_PATH + command],
            capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
        )

    def ccswap(self, kind: str, *args: str) -> str | None:
        """Run ``ccswap [kind] args`` remotely; None on success, else the error."""
        prefix = [] if kind == "claude" else [kind]
        return self._check(shlex.join(["ccswap", *prefix, *args]))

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
        interval = max(interval, MIN_INTERVAL_S)
        return self.due or self.last_poll is None or now - self.last_poll >= interval

    def poll(self, threshold: float | None = None, strategy: str | None = None) -> None:
        """Worker thread: one ssh round trip. With auto on, ``auto --once`` first, then ``list``."""
        self.polling, self.due, self.last_poll = True, False, time.monotonic()
        command = "a=''; "
        for kind in self._auto_kinds() if self.auto_on else ():
            args = ["ccswap", *([] if kind == "claude" else [kind]), "auto", "--once"]
            if threshold:
                args += ["--threshold", f"{threshold:g}"]
            if strategy and kind == "claude":  # `ccswap codex auto` has no --strategy
                args += ["--strategy", strategy]
            command += f'{shlex.join(args)} >/dev/null 2>&1; a="$a {kind}=$?"; '
        command += f"ccswap list --json; printf '\\n{MARKER}%s' \"$a\""
        try:
            proc = self.run(command, timeout=POLL_TIMEOUT_S)
            self.providers, self.auto = parse_poll(proc.stdout or "", proc.stderr or "")
            self.error, self.checked_at = None, time.time()
        except subprocess.TimeoutExpired:
            self.error = f"{self.host}: timed out"
        except (OSError, ValueError) as e:
            self.error = self.invalid or (str(e) if isinstance(e, ValueError) else f"ssh failed: {e}")
        finally:
            self.polling, self.dirty = False, True

    def _auto_kinds(self) -> list[str]:
        """Providers the remote has accounts for (Claude before the first poll)."""
        kinds = [p["id"] for p in self.providers if p["id"] in AUTO_KINDS and p["accounts"]]
        return kinds or ["claude"]

    # ---- payload -----------------------------------------------------------
    def title_id(self) -> str:
        """The remote provider the menu bar icon follows: the first with an active account."""
        for p in self.providers:
            if any(a.get("active") for a in p["accounts"]):
                return f"{p['id']}@{self.host}"
        return f"claude@{self.host}"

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
        caps.update(disable=False, sessionMode=False,
                    autoSwitch=bool(caps.get("autoSwitch") and kind in AUTO_KINDS))
        code = self.auto.get(kind) if self.auto_on else None
        failed = code is not None and code.isdigit() and int(code) in AUTO_FAILED
        return {
            **provider,
            "id": f"{kind}@{self.host}",
            "kind": kind,
            "remote": self.host,
            "label": f"{provider.get('label') or kind} · {self.host}",
            "capabilities": caps,
            "accounts": [_row(a, now, blank_passed) for a in provider.get("accounts") or []],
            "autoSwitch": {
                "enabled": self.auto_on,
                "running": self.auto_on and not self.error,  # not while the host is unreachable
                "failure": f"auto-switch check failed on {self.host} (exit {code})" if failed else None,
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
    """Split the poll's output into ``providers[]`` and each ``auto --once`` exit code."""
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
