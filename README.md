# deskpilot

MCP server that lets a coding agent see and drive a Hyprland (Wayland) desktop,
with the user in charge: control is granted on an on-screen dialog, risky
actions are confirmed one by one, touching the mouse pauses the agent, and
Stop or a double Escape ends control.

No daemon, no root, no uinput: the screen is `grim`, the mouse is the
`zwlr_virtual_pointer_v1` Wayland protocol spoken directly from Python, the
keyboard is `wtype`, windows come from Hyprland IPC. The HUD is GTK4 +
gtk4-layer-shell.

Needs: Hyprland 0.57+ (Lua config), `grim`, `wtype`, `python-gobject`,
`gtk4-layer-shell`. Python standard library only.

## Install

```sh
sudo pacman -S --needed grim wtype python-gobject gtk4 gtk4-layer-shell   # Arch / Omarchy
git clone https://github.com/riz3e/deskpilot ~/deskpilot
```

Then add the server to your agent. For pi (`~/.pi/agent/mcp.json`), Claude
Code (`.mcp.json`) or Cursor (`.cursor/mcp.json`), under `mcpServers`:

```json
"deskpilot": { "command": "/usr/bin/python3", "args": ["/home/you/deskpilot/deskpilot/server.py"], "timeout": 90 }
```

Use the system Python, not a virtualenv: the HUD needs the system `gi`
bindings. The path in `args` must be absolute. The HUD texts are in Russian.

## Use

Tools: `observe`, `click`, `drag`, `scroll`, `type_text`, `press_keys`,
`focus_window`, `status`, `stop`. Coordinates are layout pixels, and the
`observe` image has one pixel per coordinate.

The cursor glides to its target (eased, 0.1 to 0.45 s depending on distance)
so you can follow what the agent does; `DESKPILOT_SMOOTH=0` makes it jump.

## What the user controls

| Situation | What happens |
|---|---|
| First action that changes anything | Dialog: allow for 15 min, allow this one action, or deny. Shows the agent's stated intent and the exact action. No answer in 45 s is a denial. |
| Risky action during a session | Separate confirmation. Forced for shortcuts bound in Hyprland to close, kill, lock or power actions, for alt+F4, ctrl+w, ctrl+q, shift+Delete and the like, for Enter typed into a terminal, and for anything the agent marks `destructive`. |
| User moves the mouse | Agent pauses. Continue on the pill resumes; the agent's next action is refused once so it looks at the screen again. |
| User reaches for a dialog button | Not a takeover: mouse movement is ignored while a dialog is up and for 2.5 s after the answer. |
| Stop on the pill, or Escape twice | Control ends, held buttons are released, the agent is refused for 20 s without being able to show a dialog. |
| HUD cannot start or dies | Actions are refused. |
| Second agent session | Refused while another one holds control. |

`observe` never needs permission. Actions are logged (without typed text) to
`~/.local/state/deskpilot/actions.log`.

This is a guardrail for desktop actions, not a sandbox: an agent that can run
shell commands can do the same damage without it.

Settings (environment): `DESKPILOT_GRANT_MINUTES` (15),
`DESKPILOT_CONFIRM_TIMEOUT` (45), `DESKPILOT_PAUSE_WAIT` (40),
`DESKPILOT_STOP_COOLDOWN` (20), `DESKPILOT_GRACE` (2.5).

## What it changes in Hyprland, at runtime only

Nothing is written to config files; a config reload drops both.

- While a session is granted: a non-consuming bind on bare `ESCAPE`
  (description `deskpilot stop`) for the double-Escape stop. Removed when
  control ends. Skipped if you already have a bare Escape bind.
- `resolve_binds_by_sym = true` for the device `hl-virtual-keyboard-wtype`
  only, so shortcuts sent by wtype hit the bind for their symbol (see below).

## Things that bit during the build

- Hyprland resolves binds by key code through the first layout, and wtype
  numbers its keys from 9 up. Its first key therefore counted as Escape, and
  `super+q` would have fired `SUPER+ESCAPE`. Hence the per-device option above.
- A pointer move to where the cursor already rests produces no motion, so
  pointer focus is not re-evaluated and a click misses a window that appeared
  under the cursor. Every move goes one pixel aside first.
- Layers (notifications, the HUD pill) take clicks meant for windows below.
  The pill jumps to the other edge when the agent needs the spot under it.
- A virtual Escape sent to a focused agent terminal aborts the agent's tool
  call. The e2e tests refuse to send keys unless their own window has focus.

## Tests

```sh
python3 -m unittest tests.test_policy          # pure logic
python3 -m unittest tests.test_e2e             # real desktop, ~30 s, moves the cursor
```

The e2e tests open `tests/target.py`, drive it through the server and assert
on what that window received; `tests/fake_hud.py` answers the confirmations.

Limits: one monitor is tested (the click ripple assumes the HUD's monitor);
physical keyboard activity is not detected, only mouse movement.

## License

MIT, see [LICENSE](LICENSE).
