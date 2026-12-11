"""Show and switch the accounts of one other machine in the menu bar, over SSH.

Set ``menubar.remoteHost`` to an SSH host (an alias from ``~/.ssh/config``
works) that already has ccswap installed. The menu bar is then remote-only:
this Mac's own accounts are not polled, shown or switched. On the menu bar's
refresh interval (``menubar.refreshInterval``, at least a minute) it runs
``ccswap list --json`` there and shows each provider that has accounts as a
tab, e.g. "Claude Code · devbox".

``menubar.remoteAutoSwitch`` turns a systemd user service on the host on or
off: ``ccswap-auto-claude`` (and ``ccswap-auto-codex`` when the host has Codex
accounts) runs ``ccswap [codex] auto`` there with this Mac's
``autoswitch.threshold`` (and, for Claude, ``autoswitch.strategy``), so the host
keeps switching while this Mac sleeps. Each poll first brings the service in
line with the toggle and those settings (rewriting and restarting it only when
they changed), then reads its state for the popover. Hosts without systemd
show an error instead.

Nothing here talks to Anthropic or OpenAI. ``list`` runs the remote machine's
normal store-paced pass, so polling the remote more often does not add usage
requests (see poll_policy).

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
POLL_TIMEOUT_S = 90  # `list` may fetch usage for due accounts
ACTION_TIMEOUT_S = 60
MIN_INTERVAL_S = 60  # an ssh round trip plus two ccswap starts; more often shows nothing new
AUTO_KINDS = ("claude", "codex")  # providers with a `ccswap [kind] auto` loop
UNIT = "ccswap-auto-{}"  # the systemd user service per provider kind on the host
UNIT_DIR = '"$HOME/.config/systemd/user"'
# Read by ccswap to find its stores; set in the ssh shell, so carried into the unit.
SERVICE_ENV = ("CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR", "CODEX_HOME", "XDG_DATA_HOME")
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
        self.auto: dict[str, str] = {}  # kind -> the host's service state at the last poll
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
        """Worker thread: one ssh round trip. Align the auto-switch services, then ``list``."""
        self.polling, self.due, self.last_poll = True, False, time.monotonic()
        on = self._auto_kinds() if self.auto_on else []
        known = bool(self.providers) or not self.auto_on  # before the first list, leave Codex's alone
        command = "a=''; "
        for kind in AUTO_KINDS:
            if kind in on:
                command += _service_on(kind, threshold, strategy)
            elif known:
                command += _service_off(kind)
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
        state = self.auto.get(kind) if self.auto_on else None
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
                # not while the host is unreachable: its last state may be stale
                "running": self.auto_on and not self.error and state == "active",
                "failure": _service_failure(state, self.host),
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


def _service_on(kind: str, threshold: float | None, strategy: str | None) -> str:
    """Shell: write the kind's unit (restart it if that changed), enable and start it, read its state."""
    unit = UNIT.format(kind)
    args = [*([] if kind == "claude" else [kind]), "auto"]
    if threshold:
        args += ["--threshold", f"{threshold:g}"]
    if strategy and kind == "claude":  # `ccswap codex auto` has no --strategy
        args += ["--strategy", strategy]
    def quoted(*lines: str) -> str:
        return " ".join(shlex.quote(line) for line in lines)

    lines = " ".join((
        # The version changes the file on an upgrade there, which restarts the service onto it.
        '"# $("$c" --version 2>/dev/null)"',
        quoted("[Unit]", f"Description=ccswap auto-switch ({kind}), managed by the ccswap menu bar",
               "[Service]", "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin"),
        *(f'"${{{v}:+Environment=\\"{v}=${v}\\"}}"' for v in SERVICE_ENV),  # a blank line when unset
        '"ExecStart=$c "' + shlex.quote(shlex.join(args)),
        # on-failure: a clean exit (another auto-switch holds the lock) stays stopped and shows.
        quoted("Restart=on-failure", "RestartSec=30", "[Install]", "WantedBy=default.target"),
    ))
    return (
        f'f={UNIT_DIR}/{unit}.service; '
        f'c=$(command -v ccswap) && mkdir -p "${{f%/*}}" && printf \'%s\\n\' {lines} > "$f.new" && '
        f'if [ "$(cat "$f.new")" = "$(cat "$f" 2>/dev/null)" ]; then rm -f "$f.new"; '
        # A failed reload drops the file, so the next poll tries again.
        f'else mv "$f.new" "$f" && {{ systemctl --user daemon-reload && systemctl --user restart {unit} || rm -f "$f"; }}; '
        f'fi >/dev/null 2>&1; '
        f'systemctl --user enable {unit} >/dev/null 2>&1; '
        # Read the state before starting it again, so a service that died shows as such once.
        f's=$(systemctl --user is-active {unit} 2>/dev/null); '
        f'[ "$s" = active ] || systemctl --user start --no-block {unit} >/dev/null 2>&1; '
        # Without lingering, systemd stops the service once nobody is logged in.
        f'[ "$s" = active ] && [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" = no ] && s=nolinger; '
        f'a="$a {kind}=${{s:-none}}"; '
    )


def _service_off(kind: str) -> str:
    """Shell: stop, disable and delete the kind's unit if this menu bar ever wrote one."""
    unit = UNIT.format(kind)
    return (
        f'f={UNIT_DIR}/{unit}.service; if [ -e "$f" ]; then '
        f'systemctl --user disable --now {unit} && rm -f "$f" && systemctl --user daemon-reload; '
        f'fi >/dev/null 2>&1; '
    )


def _service_failure(state: str | None, host: str) -> str | None:
    """What the popover says about the host's auto-switch service; None when it's fine."""
    if state is None or state == "active":
        return None
    if state == "activating":  # Type=simple is active at once: this is waiting out RestartSec
        return f"auto-switch on {host} keeps exiting (journalctl --user -u ccswap-auto-*)"
    if state == "inactive":
        return f"auto-switch on {host} stopped; another `ccswap auto` may be running there"
    if state == "none":
        return f"auto-switch on {host} needs systemd (systemctl --user)"
    if state == "nolinger":
        return f"auto-switch on {host} stops when you log out there: run `loginctl enable-linger` on it"
    return f"auto-switch service is {state} on {host} (journalctl --user -u ccswap-auto-*)"


def parse_poll(stdout: str, stderr: str = "") -> tuple[list[dict], dict[str, str]]:
    """Split the poll's output into ``providers[]`` and each auto-switch service's state."""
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
