# Dashboard and menu bar

## Interactive dashboard (TUI)

Run `ccswap` on its own (or `ccswap tui`) for the full-screen dashboard: Claude Code and Codex appear together in labelled sections, with live usage, provider-correct switching, and auto-switching, all keyboard-driven. Arrow-key and Vim-style menu navigation wraps at both ends. The menu's **Settings…** screen cycles the theme, dashboard view, auto-switch threshold, and strategy, and toggles **Mask account info**. Masking hides email addresses and organization names on the dashboard, the `w` watch page, and the auto-switch view — including its candidate list and event log — while slot numbers and aliases stay visible so you can still switch. `m` toggles it from any screen, and the footer shows `Mask on` or `Mask off`. The same switch is `ccswap config set ui.mask on` (off by default). The dashboard view can show both providers or only Claude Code / Codex without stopping background updates for the hidden provider. `ccswap watch` opens straight into the live monitor using the selected dashboard view. Sections, add-login entries and view choices come from the provider registry, and each provider's actions follow its capabilities: a usage-only provider shows its accounts but offers no switch, auto-switch or disable entries. A usage window whose reset time has passed shows no figure, because the stored percentage describes the window that ended: its gauge reads `usage unknown` with `reset 3h 5m ago` and the time it ended, until the next reading arrives. Each account also shows its use plan (`use now`, `after 14:30`, `blocked until 14:30`, `~42% of 7d unused at reset 14:30`; a short marker on the compact rows), plus the same extra-usage, binding-limit, per-model share and early-reset markers as `ccswap list`; [commands.md](commands.md) explains what they mean. Works on macOS, Linux, and Windows.

Hover over a menu option for a short explanation. With the keyboard, highlight
a row and press `?` to read the same help; Esc closes it without activating the option.

## Menu bar (macOS)

Needs the `menubar` extra (macOS only):

```bash
uv tool install 'ccswap[menubar]'   # or: pipx install 'ccswap[menubar]'
ccswap menubar
```

Shows every account's 5h / 7d / spend usage and switches with a click (specific / rotate / best / next-available), plus the TUI's add / disable-enable / remove / refresh actions. Enable *Settings → Auto-switch accounts* to run the same engine as [`ccswap auto`](auto-switching.md) in the background; it shares the `autoswitch.*` settings, so the menu bar and CLI stay in sync. Off until you turn it on.

The icon is owned by a small wrapper bundle, `/Applications/ccswap Menubar.app`, that `ccswap menubar` builds (and refreshes after upgrades) on every start before hopping into it. That gives the process the bundle identifier `com.ccswap.menubar`, which is what menu bar managers (Dimble, Ice, Bartender, SaneBar) key on to list, hide and order an icon; a bare Python process has none and is invisible to them. It has to be `/Applications`: macOS resolves a status item's owner from the app's location, and for an app anywhere else the item's identity is nil, so the first time a manager hides anything the icon goes down with it. If `/Applications` is not writable the bundle lands in the data directory and you get a one-line warning. Set `CCSWAP_NO_BUNDLE=1` to run in the plain interpreter instead.

**Launch at login.** In the menu bar, open **Settings → General** and turn on **Launch at login**. In the classic menu, the switch is directly under **Settings**. At your next sign-in, macOS starts the menu bar without opening Terminal. Turn the switch off to skip future logins. You can keep using the menu bar for the rest of the session either way.

The CLI manages the same login agent and can also start or stop it immediately.

```bash
ccswap menubar --install-service     # start now, and at every login
ccswap menubar --service-status      # installed? loaded? pid?
ccswap menubar --uninstall-service   # stop it and remove the plist
```

The agent lives at `~/Library/LaunchAgents/com.ccswap.menubar.plist` and logs to `~/Library/Logs/com.ccswap.menubar.{log,err}`. Click **Update** in the menu to install the new version and restart the menu bar once any in-progress account switch finishes. With a plain uv installation, Update records the `menubar` extra so future upgrades keep the GUI libraries. A terminal `ccswap upgrade` does the same, and leaves the menu bar on its old version if the new one can't load the GUI.

### Another machine over SSH

The menu bar can watch the accounts of another machine (e.g. a Linux box you SSH into) instead of this Mac's. ccswap must be installed there and `ssh devbox` must work without a password prompt (key in your agent).

```bash
ccswap config set menubar.remoteHost devbox   # an SSH host or ~/.ssh/config alias
ccswap config unset menubar.remoteHost        # back to this Mac's own accounts
```

Restart the menu bar after changing it. With a remote host set, the menu bar is remote-only: this Mac's own accounts are not polled, shown or switched. That way accounts saved on both machines are never read from two places at once. The popover shows tabs such as "Claude Code · devbox" with Switch and the switch strategies; adding and removing accounts stays on the remote.

At each `menubar.refreshInterval` (at least 60 seconds for the remote) the menu bar runs one SSH command, `ccswap list --json` there. It goes through the remote's own usage cache, which decides when Anthropic or OpenAI is actually asked (no more than its normal 3-10 minute cadence per account), so a shorter interval adds no usage requests.

The remote's Auto-switch toggle (`menubar.remoteAutoSwitch`) runs auto-switch on the remote itself, so it keeps switching while this Mac sleeps or is away. Turning it on installs and starts a systemd user service there, `ccswap-auto-claude` (plus `ccswap-auto-codex` when the remote has Codex accounts), which runs `ccswap auto` with this Mac's threshold and strategy. Turning it off stops the service and deletes its unit file. Each poll brings the service in line with the toggle and those settings, restarting it only when they changed, and reads its state: the ring shows the "A" only while the service is active. The remote needs systemd and lingering (`loginctl enable-linger`), or the service stops when you log out there; the popover says so when either is missing. Logs: `journalctl --user -u ccswap-auto-claude` on the remote. A toggle change made while the remote is unreachable applies at the next poll that reaches it. The service also restarts onto a new ccswap after an upgrade there, and carries `CLAUDE_CONFIG_DIR`, `CODEX_HOME` and `XDG_DATA_HOME` from your SSH shell. This Mac's toggle owns the service: a second menu bar pointed at the same host with its toggle off removes it. Turn the toggle off before unsetting or changing `menubar.remoteHost`, or the service keeps running there; to stop it by hand, run `systemctl --user disable --now ccswap-auto-claude` on the remote.
