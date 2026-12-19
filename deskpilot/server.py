#!/usr/bin/python3
"""deskpilot: MCP server that lets an agent see and drive a Hyprland desktop.

Screen capture is grim, the mouse is a Wayland virtual pointer, the keyboard
is wtype, window data is Hyprland IPC. Every action that changes the desktop
goes through Session.guard(): the user grants control on an on-screen dialog,
risky actions are confirmed one by one, moving the physical mouse pauses the
agent, and Stop or a double Escape ends control.
"""

from __future__ import annotations

import atexit
import base64
import fcntl
import json
import math
import os
import queue
import re
import signal
import struct
import subprocess
import sys
import threading
import time

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from deskpilot import hypr, policy  # noqa: E402
from deskpilot.wl_pointer import VirtualPointer, WaylandError  # noqa: E402

VERSION = "0.1.0"
PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")
HERE = os.path.dirname(os.path.abspath(__file__))
RUNTIME = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "deskpilot")
STATE_DIR = os.path.join(os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")), "deskpilot")
ESC_FILE = os.path.join(RUNTIME, "esc")
LOCK_FILE = os.path.join(RUNTIME, "control.lock")
ESC_BIND_NAME = "deskpilot stop"
VIRTUAL_KEYBOARD = "hl-virtual-keyboard-wtype"  # how Hyprland names wtype's device

GRANT_MINUTES = int(os.environ.get("DESKPILOT_GRANT_MINUTES", "15"))
CONFIRM_TIMEOUT = float(os.environ.get("DESKPILOT_CONFIRM_TIMEOUT", "45"))
PAUSE_WAIT = float(os.environ.get("DESKPILOT_PAUSE_WAIT", "40"))
STOP_COOLDOWN = float(os.environ.get("DESKPILOT_STOP_COOLDOWN", "20"))
# After the user answers a dialog their hand is still on the mouse: for this long
# its movement is not treated as taking control back.
GRACE = float(os.environ.get("DESKPILOT_GRACE", "2.5"))
DEADBAND_PX = 4
# The cursor glides to its target instead of jumping, so the user can follow it.
SMOOTH = os.environ.get("DESKPILOT_SMOOTH", "1") != "0"
GLIDE_FRAME = 0.008  # seconds between pointer positions, about 120 per second
DOUBLE_ESCAPE_SECONDS = 0.7


class Refused(Exception):
    """The action was not performed. The message is for the agent."""


def log(*parts) -> None:
    print("deskpilot:", *parts, file=sys.stderr, flush=True)


def audit(**entry) -> None:
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        entry["time"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(os.path.join(STATE_DIR, "actions.log"), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# HUD process
# ---------------------------------------------------------------------------
class Hud:
    def __init__(self, on_event):
        self.on_event = on_event
        self.proc: subprocess.Popen | None = None
        self.ready = threading.Event()
        self.lock = threading.Lock()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def ensure(self) -> None:
        if self.alive():
            return
        self.ready.clear()
        command = [os.environ.get("DESKPILOT_HUD_PYTHON", "/usr/bin/python3"),
                   os.environ.get("DESKPILOT_HUD", os.path.join(HERE, "hud.py"))]
        try:
            self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
        except OSError as exc:
            raise Refused(f"The confirmation HUD cannot start ({exc}), so desktop actions are disabled.") from exc
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()
        if not self.ready.wait(6):
            self.close()
            raise Refused("The confirmation HUD did not start, so desktop actions are disabled.")

    def _read(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("event") == "ready":
                self.ready.set()
            else:
                self.on_event(event)
        self.on_event({"event": "hud_exit"})

    def send(self, **message) -> bool:
        with self.lock:
            if not self.alive():
                return False
            try:
                self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                self.proc.stdin.flush()
                return True
            except (OSError, ValueError):
                return False

    def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(1.5)
        except subprocess.TimeoutExpired:
            proc.kill()


# ---------------------------------------------------------------------------
# Control session: grants, confirmations, pause, stop
# ---------------------------------------------------------------------------
class Session:
    def __init__(self):
        self.lock = threading.RLock()
        self.state = "idle"  # idle | active | paused
        self.once = False
        self.granted_until = 0.0
        self.cooldown_until = 0.0
        self.stale = False  # the user took over and resumed: the agent must look again
        self.acting = False
        self.expected_cursor: tuple[int, int] | None = None
        self.stop_seq = 0
        self.stop_reason = ""
        self.answers: queue.Queue = queue.Queue()
        self.confirm_seq = 0
        self.cancelled: set = set()
        self.current_request = None
        self.child: subprocess.Popen | None = None
        self.pointer: VirtualPointer | None = None
        self.lock_handle = None
        self.esc_bound = False
        self.esc_offset = 0
        self.esc_last = 0.0
        self.own_escape_until = 0.0
        self.pill_edge = "bottom"
        self.keyboard_ready = -1e9
        self.confirming = False
        self.grace_until = 0.0
        self.hud = Hud(self._hud_event)
        self.watcher: threading.Thread | None = None

    # -- status ------------------------------------------------------------
    def status(self) -> dict:
        with self.lock:
            info = {"control": self.state}
            if self.state != "idle" and not self.once:
                info["grant_seconds_left"] = max(0, int(self.granted_until - time.monotonic()))
            left = self.cooldown_until - time.monotonic()
            if left > 0:
                info["stopped_by_user"] = True
                info["cooldown_seconds_left"] = int(math.ceil(left))
            return info

    # -- HUD events (reader thread) -----------------------------------------
    def _hud_event(self, event: dict) -> None:
        kind = event.get("event")
        if kind == "confirm":
            self.answers.put(event)
        elif kind == "stop":
            self.user_stop("the user pressed Stop")
        elif kind == "resume":
            with self.lock:
                if self.state == "paused":
                    self.state = "active"
                    self.stale = True
                    self.expected_cursor = None
                    self.hud.send(cmd="state", state="active", text="")
        elif kind == "hud_exit":
            with self.lock:
                if self.state != "idle":
                    self._end("the HUD closed", cooldown=False)

    # -- stopping ------------------------------------------------------------
    def user_stop(self, reason: str) -> None:
        with self.lock:
            self.stop_seq += 1
            self.stop_reason = reason
            self.cooldown_until = time.monotonic() + STOP_COOLDOWN
            self._end(reason, cooldown=True)

    def _end(self, reason: str, cooldown: bool = False) -> None:
        """Drop the grant and release everything. Caller holds the lock."""
        was = self.state
        self.state, self.once, self.stale = "idle", False, False
        self.expected_cursor = None
        child = self.child
        if child is not None and child.poll() is None:
            child.kill()
        if self.pointer is not None:
            try:
                self.pointer.release_all()
            except WaylandError:
                self._drop_pointer()
        self._unbind_escape()
        self._release_lock()
        self.hud.send(cmd="cancel_confirm")
        self.hud.send(cmd="state", state="idle")
        if was != "idle":
            audit(event="control_ended", reason=reason)

    def shutdown(self) -> None:
        with self.lock:
            self._end("server exit")
            self._drop_pointer()
        self.hud.close()

    # -- cross-session lock --------------------------------------------------
    def _acquire_lock(self) -> None:
        os.makedirs(RUNTIME, mode=0o700, exist_ok=True)
        handle = open(LOCK_FILE, "w")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise Refused("Another agent session is controlling the desktop right now. Do not retry; tell the user.")
        self.lock_handle = handle

    def _release_lock(self) -> None:
        handle, self.lock_handle = self.lock_handle, None
        if handle is not None:
            try:
                fcntl.flock(handle, fcntl.LOCK_UN)
            finally:
                handle.close()

    # -- double Escape -------------------------------------------------------
    def _bind_escape(self) -> None:
        try:
            foreign = False
            for bind in hypr.binds():
                if str(bind.get("key", "")).lower() == "escape" and bind.get("modmask") == 0:
                    if bind.get("description") != ESC_BIND_NAME:
                        foreign = True
            if foreign:
                log("a bare Escape bind already exists; double-Escape stop is off")
                return
            open(ESC_FILE, "w").close()
            self.esc_offset, self.esc_last = 0, 0.0
            hypr.evaluate('hl.unbind("ESCAPE")')
            hypr.evaluate(
                'hl.bind("ESCAPE", hl.dsp.exec_cmd([[sh -c \'date +%s.%N >> ' + ESC_FILE + "']]), "
                '{ non_consuming = true, description = "' + ESC_BIND_NAME + '" })'
            )
            self.esc_bound = True
        except (hypr.HyprError, OSError) as exc:
            log("could not install the double-Escape stop:", exc)

    def _unbind_escape(self) -> None:
        if not self.esc_bound:
            return
        self.esc_bound = False
        try:
            hypr.evaluate('hl.unbind("ESCAPE")')
        except hypr.HyprError as exc:
            log("could not remove the Escape bind:", exc)

    def _poll_escape(self) -> bool:
        """True when the user pressed Escape twice quickly."""
        try:
            with open(ESC_FILE, encoding="ascii", errors="replace") as handle:
                handle.seek(self.esc_offset)
                data = handle.read()
                self.esc_offset = handle.tell()
        except OSError:
            return False
        if not data or time.monotonic() < self.own_escape_until:
            return False  # nothing new, or it is the agent's own Escape
        for line in data.split():
            try:
                stamp = float(line)
            except ValueError:
                continue
            if 0 < stamp - self.esc_last <= DOUBLE_ESCAPE_SECONDS:
                return True
            self.esc_last = stamp
        return False

    # -- watcher thread ------------------------------------------------------
    def _watch(self) -> None:
        while True:
            time.sleep(0.12)
            with self.lock:
                if self.state == "idle":
                    self.watcher = None
                    return
                if not self.hud.alive():
                    self._end("the HUD closed")
                    continue
                if self.esc_bound and self._poll_escape():
                    self.user_stop("the user pressed Escape twice")
                    continue
                if not self.once and time.monotonic() > self.granted_until:
                    self._end("the grant expired")
                    continue
                if self.state == "active" and not self.acting:
                    self._check_takeover()

    def _check_takeover(self) -> bool:
        """Pause when the physical mouse moved since the agent's last action."""
        if self.expected_cursor is None or self.confirming:
            return False  # nothing to compare with, or the user is reaching for our own dialog
        try:
            x, y = hypr.cursor()
        except hypr.HyprError:
            return False
        if time.monotonic() < self.grace_until:
            self.expected_cursor = (x, y)  # the hand is leaving the dialog button: follow it
            return False
        ex, ey = self.expected_cursor
        if abs(x - ex) <= DEADBAND_PX and abs(y - ey) <= DEADBAND_PX:
            return False
        self.state = "paused"
        self.expected_cursor = None
        if self.pointer is not None:
            try:
                self.pointer.release_all()
            except WaylandError:
                self._drop_pointer()
        self.hud.send(cmd="state", state="paused")
        audit(event="paused", reason="physical mouse moved")
        return True

    def _start_watcher(self) -> None:
        if self.watcher is None:
            self.watcher = threading.Thread(target=self._watch, daemon=True)
            self.watcher.start()

    # -- confirmation --------------------------------------------------------
    def _confirm(self, kind: str, title: str, intent: str, detail: str, reason: str) -> str:
        with self.lock:
            self.confirming = True
        try:
            return self._ask(kind, title, intent, detail, reason)
        finally:
            with self.lock:
                self.confirming = False
                self.grace_until = time.monotonic() + GRACE

    def _ask(self, kind: str, title: str, intent: str, detail: str, reason: str) -> str:
        self.confirm_seq += 1
        confirm_id = self.confirm_seq
        seq = self.stop_seq
        if not self.hud.send(cmd="confirm", id=confirm_id, kind=kind, title=title, intent=intent,
                             detail=detail, reason=reason, timeout=CONFIRM_TIMEOUT, minutes=GRANT_MINUTES):
            return "deny"
        deadline = time.monotonic() + CONFIRM_TIMEOUT + 3
        while time.monotonic() < deadline:
            if self.stop_seq != seq:
                return "stop"
            if self.current_request in self.cancelled or not self.hud.alive():
                self.hud.send(cmd="cancel_confirm")
                return "cancelled"
            try:
                answer = self.answers.get(timeout=0.1)
            except queue.Empty:
                continue
            if answer.get("id") == confirm_id:
                return answer.get("choice", "deny")
        self.hud.send(cmd="cancel_confirm")
        return "timeout"

    def guard(self, intent: str, detail: str, risk: str | None) -> None:
        """Return only when the user allows this action. Otherwise raise Refused."""
        left = self.cooldown_until - time.monotonic()
        if left > 0:
            raise Refused(
                f"Desktop control was stopped by the user ({self.stop_reason}). The action was NOT performed. "
                "Stop using desktop actions and tell the user; do not retry unless they ask you to continue."
            )
        self.hud.ensure()

        with self.lock:
            if self.state == "active" and not self.once and time.monotonic() > self.granted_until:
                self._end("the grant expired")
            if self.state == "active":
                self._check_takeover()
            paused = self.state == "paused"
        if paused:
            deadline = time.monotonic() + PAUSE_WAIT
            while self.state == "paused" and time.monotonic() < deadline:
                if self.current_request in self.cancelled:
                    break
                time.sleep(0.1)
            if self.state == "paused":
                raise Refused(
                    "Paused: the user is using the mouse, so the action was NOT performed. Wait for the user. "
                    "They resume with the Continue button on the on-screen pill. Do not retry in a loop."
                )
            if self.state == "idle":
                raise Refused("Desktop control was stopped by the user. The action was NOT performed. Do not retry.")

        with self.lock:
            if self.stale:
                self.stale = False
                raise Refused(
                    "The user took the mouse and then pressed Continue. The action was NOT performed because the "
                    "screen may have changed. Call observe, then decide what to do."
                )
            state = self.state
            if state == "idle":
                self._acquire_lock()

        if state == "idle":
            title = "Claude хочет управлять мышью и клавиатурой"
            choice = self._confirm("grant", title, intent, detail, risk or "")
            with self.lock:
                if choice == "session":
                    self.state, self.once = "active", False
                    self.granted_until = time.monotonic() + GRANT_MINUTES * 60
                    self._bind_escape()
                elif choice == "once":
                    self.state, self.once = "active", True
                else:
                    self._release_lock()
                    raise Refused(self._denied(choice))
                self.hud.send(cmd="state", state="active", text=intent)
                self._start_watcher()
            audit(event="control_granted", scope=choice, intent=intent)
        elif risk:
            choice = self._confirm("danger", "Подтвердите действие", intent, detail, risk)
            if choice != "allow":
                raise Refused(self._denied(choice))
            if self.state != "active":
                raise Refused("Desktop control ended while waiting. The action was NOT performed.")

    @staticmethod
    def _denied(choice: str) -> str:
        if choice == "timeout":
            return ("The user did not answer the on-screen confirmation in time, so the action was NOT performed. "
                    "Tell the user and wait; do not retry on your own.")
        if choice == "cancelled":
            return "The request was cancelled. The action was NOT performed."
        if choice == "stop":
            return "The user stopped desktop control. The action was NOT performed. Do not retry."
        return ("The user DENIED this action on the on-screen confirmation. It was NOT performed. "
                "Do not retry it or work around it; ask the user how to proceed.")

    # -- running an action ---------------------------------------------------
    def begin(self, intent: str) -> int:
        with self.lock:
            if self.state != "active":
                raise Refused("Desktop control ended. The action was NOT performed.")
            self.acting = True
            self.expected_cursor = None
            self.hud.send(cmd="state", state="active", text=intent)
            return self.stop_seq

    def finish(self) -> None:
        with self.lock:
            self.acting = False
            if self.state != "active":
                return
            if self.once:
                self._end("single action done")
                return
            time.sleep(0.05)  # a focus change may warp the cursor; record where it ends up
            try:
                self.expected_cursor = hypr.cursor()
            except hypr.HyprError:
                self.expected_cursor = None

    def check(self, seq: int) -> None:
        if self.stop_seq != seq or self.state != "active":
            raise Refused("The user stopped desktop control in the middle of the action. Do not retry.")

    def run(self, args: list[str], seq: int, stdin: str | None = None, timeout: float = 30) -> None:
        self.check(seq)
        child = subprocess.Popen(args, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.child = child
        try:
            _out, err = child.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            raise Refused(f"{args[0]} timed out")
        finally:
            self.child = None
        self.check(seq)
        if child.returncode != 0:
            raise Refused(f"{args[0]} failed: {(err or '').strip()[:200]}")

    def prepare_keyboard(self) -> None:
        """Make Hyprland match binds against the symbols wtype sends.

        By default binds are resolved by key code through the user's first
        layout, but wtype numbers its keys from scratch: its first key would
        count as Escape and "super+q" could fire some other bind. The option
        is set for wtype's virtual device only and lasts until a config reload.
        """
        if time.monotonic() - self.keyboard_ready < 20:
            return
        try:
            hypr.evaluate('hl.device({ name = "' + VIRTUAL_KEYBOARD + '", resolve_binds_by_sym = true })')
        except hypr.HyprError as exc:
            raise Refused(f"Keyboard control is unavailable: cannot configure the virtual keyboard ({exc}).")
        self.keyboard_ready = time.monotonic()

    def get_pointer(self) -> VirtualPointer:
        if self.pointer is None:
            self.pointer = VirtualPointer()
        return self.pointer

    def _drop_pointer(self) -> None:
        if self.pointer is not None:
            self.pointer.close()
            self.pointer = None


# ---------------------------------------------------------------------------
# Screen capture
# ---------------------------------------------------------------------------
def png_size(data: bytes) -> tuple[int, int]:
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise Refused("grim did not return a PNG")
    return struct.unpack(">II", data[16:24])


def capture(region: dict | None = None) -> bytes:
    args = ["grim", "-c", "-t", "png"]
    if region:
        args += ["-g", f"{int(region['x'])},{int(region['y'])} {int(region['width'])}x{int(region['height'])}"]
    else:
        args += ["-s", "1"]  # one image pixel per layout pixel, so coordinates match
    try:
        done = subprocess.run(args + ["-"], capture_output=True, timeout=8)
    except FileNotFoundError:
        raise Refused("grim is not installed (pacman -S grim)")
    except subprocess.TimeoutExpired:
        raise Refused("grim timed out")
    if done.returncode != 0 or not done.stdout:
        raise Refused(f"grim failed: {done.stderr.decode(errors='replace').strip()[:200]}")
    return done.stdout


def image_block(data: bytes) -> dict:
    return {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": "image/png"}


def text_block(payload) -> dict:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return {"type": "text", "text": text}


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------
POINT = {"type": "object", "properties": {"x": {"type": "number"}, "y": {"type": "number"}},
         "required": ["x", "y"], "additionalProperties": False}
COMMON = {
    "intent": {"type": "string", "description": "One short sentence, in the user's language, saying what this "
               "action is for. It is shown to the user on screen."},
    "destructive": {"type": "boolean", "description": "Set true when the action sends, submits, pays, deletes, "
                    "closes, overwrites, installs or runs something. The user then confirms it on screen."},
    "screenshot": {"type": "boolean", "description": "Return a screenshot taken after the action. Default true."},
    "wait_ms": {"type": "integer", "minimum": 0, "maximum": 5000,
                "description": "Time to let the UI settle before that screenshot. Default 400."},
}


def schema(properties: dict, required: list[str], common: bool = True) -> dict:
    props = dict(properties)
    if common:
        props.update(COMMON)
        required = required + ["intent"]
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


TOOLS = [
    {
        "name": "observe",
        "description": (
            "Screenshot of the whole desktop plus cursor position, the active window and the windows on screen. "
            "One image pixel is one screen coordinate, so read x and y for the other tools straight off the image. "
            "Pass region to get a sharper, native-resolution crop of small text (the reply says how to map it back). "
            "A thin coloured border and a status pill are deskpilot's own HUD; never click them."
        ),
        "inputSchema": schema({"region": {
            "type": "object", "description": "Area to capture, in screen coordinates.",
            "properties": {"x": {"type": "number"}, "y": {"type": "number"},
                           "width": {"type": "number"}, "height": {"type": "number"}},
            "required": ["x", "y", "width", "height"], "additionalProperties": False}}, [], common=False),
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "click",
        "description": (
            "Move the mouse to a point and click. count 2 is a double click, count 0 only hovers. "
            "The first action of a session asks the user for control on screen; a denied or paused action "
            "is not performed and must not be retried."
        ),
        "inputSchema": schema({
            "x": {"type": "number"}, "y": {"type": "number"},
            "button": {"type": "string", "enum": ["left", "right", "middle"]},
            "count": {"type": "integer", "minimum": 0, "maximum": 3},
            "modifiers": {"type": "array", "items": {"type": "string", "enum": ["ctrl", "shift", "alt", "super"]},
                          "description": "Keys held during the click."},
        }, ["x", "y"]),
    },
    {
        "name": "drag",
        "description": "Press the left button at one point, move to another and release.",
        "inputSchema": schema({"from": POINT, "to": POINT}, ["from", "to"]),
    },
    {
        "name": "scroll",
        "description": "Scroll the wheel at a point. Positive amount scrolls down (or right), negative up (or left).",
        "inputSchema": schema({
            "x": {"type": "number"}, "y": {"type": "number"},
            "amount": {"type": "integer", "minimum": -50, "maximum": 50, "description": "Wheel notches."},
            "horizontal": {"type": "boolean"},
        }, ["x", "y", "amount"]),
    },
    {
        "name": "type_text",
        "description": (
            "Type text into the focused window, any language. Click the field first. submit presses Enter after it. "
            "Typing with Enter into a terminal always needs the user's confirmation."
        ),
        "inputSchema": schema({"text": {"type": "string"}, "submit": {"type": "boolean"}}, ["text"]),
    },
    {
        "name": "press_keys",
        "description": (
            "Press one key or chord, for example \"ctrl+l\", \"Escape\", \"super+2\" or [\"ctrl\",\"shift\",\"t\"]. "
            "Shortcuts that close windows, quit apps, delete or lock always need the user's confirmation."
        ),
        "inputSchema": schema({
            "keys": {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
            "repeat": {"type": "integer", "minimum": 1, "maximum": 50},
        }, ["keys"]),
    },
    {
        "name": "focus_window",
        "description": "Focus a window (switching workspace if needed) by address from observe, or by a "
                       "case-insensitive regex on its class or title. More reliable than clicking a window.",
        "inputSchema": schema({"address": {"type": "string"}, "class": {"type": "string"},
                               "title": {"type": "string"}}, []),
    },
    {
        "name": "status",
        "description": "Whether the agent currently has desktop control (idle, active or paused).",
        "inputSchema": schema({}, [], common=False),
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "stop",
        "description": "Give up desktop control: release held input and hide the HUD. Call it when the task is done.",
        "inputSchema": schema({}, [], common=False),
    },
]


class Tools:
    def __init__(self, session: Session):
        self.s = session

    # -- helpers -------------------------------------------------------------
    def _screen_state(self) -> dict:
        state = {"screen": hypr.layout()}
        cx, cy = hypr.cursor()
        state["cursor"] = {"x": cx, "y": cy}
        state["active_window"] = hypr.active_window()
        return state

    def _after(self, args: dict, result: dict) -> list[dict]:
        blocks = []
        if args.get("screenshot", True):
            time.sleep(min(5000, max(0, int(args.get("wait_ms", 400)))) / 1000)
            try:
                blocks.append(image_block(capture()))
            except Refused as exc:  # the action itself already happened
                result["screenshot_error"] = str(exc)
        try:
            result.update(self._screen_state())
        except hypr.HyprError:
            pass
        result.update(self.s.status())
        blocks.append(text_block(result))
        return blocks

    @staticmethod
    def _intent(args: dict) -> str:
        intent = str(args.get("intent", "")).strip()
        if not intent:
            raise Refused("intent is required: say in one sentence what this action is for.")
        return policy.shorten(intent, 160)

    def _point(self, x, y, lay: dict) -> tuple[float, float]:
        x, y = float(x), float(y)
        if not (lay["x"] <= x < lay["x"] + lay["width"] and lay["y"] <= y < lay["y"] + lay["height"]):
            raise Refused(f"Point ({x:g}, {y:g}) is outside the screen {lay['width']}x{lay['height']}.")
        return x, y

    def _where(self, x: float, y: float) -> str:
        try:
            win = hypr.window_at(x, y, hypr.windows(), hypr.active_window())
        except hypr.HyprError:
            win = None
        if not win:
            return ""
        return f"\nОкно: {win['class']} — {policy.shorten(win['title'], 60)}"

    def _dodge_pill(self, x: float, y: float) -> None:
        """Move the HUD pill to the other edge when it covers the click target."""
        try:
            layers = hypr.query("layers")
        except hypr.HyprError:
            return
        for monitor in layers.values():
            for level in (monitor.get("levels") or {}).values():
                for layer in level:
                    if layer.get("namespace") != "deskpilot" or layer.get("h", 0) > 120:
                        continue
                    if (layer["x"] - 8 <= x <= layer["x"] + layer["w"] + 8
                            and layer["y"] - 8 <= y <= layer["y"] + layer["h"] + 8):
                        self.s.pill_edge = "top" if self.s.pill_edge == "bottom" else "bottom"
                        self.s.hud.send(cmd="pill", edge=self.s.pill_edge)
                        time.sleep(0.3)
                        return

    def _move(self, x: float, y: float, lay: dict, seq: int | None = None, slow: bool = False) -> None:
        """Glide the cursor to (x, y), easing in and out. slow is for drags, which apps must be able to follow."""
        pointer = self.s.get_pointer()
        width, height = lay["width"], lay["height"]
        tx, ty = x - lay["x"], y - lay["y"]
        if SMOOTH:
            try:
                cx, cy = hypr.cursor()
            except hypr.HyprError:
                cx = cy = None
            if cx is not None:
                cx, cy = cx - lay["x"], cy - lay["y"]
                distance = math.hypot(tx - cx, ty - cy)
                if distance > 3:
                    duration = min(0.45, 0.10 + distance / 3000)
                    if slow:
                        duration = max(duration, 0.30)
                    steps = max(2, int(duration / GLIDE_FRAME))
                    for index in range(1, steps):
                        if seq is not None:
                            self.s.check(seq)
                        t = index / steps
                        eased = t * t * (3 - 2 * t)
                        pointer.move_abs(cx + (tx - cx) * eased, cy + (ty - cy) * eased, width, height)
                        time.sleep(duration / steps)
        # the last hop always produces motion, even when the cursor was already there
        pointer.move_to(tx, ty, width, height)

    def _act(self, intent: str, body) -> None:
        """Run body(seq) as one guarded action; reconnect the pointer once if needed."""
        seq = self.s.begin(intent)
        try:
            try:
                body(seq)
            except WaylandError:
                self.s._drop_pointer()
                self.s.check(seq)
                body(seq)
        except WaylandError as exc:
            raise Refused(f"Mouse control failed: {exc}")
        finally:
            self.s.finish()

    # -- tools ---------------------------------------------------------------
    def observe(self, args: dict) -> list[dict]:
        region = args.get("region")
        data = capture(region)
        info = self._screen_state()
        info.update(self.s.status())
        if region:
            width, _height = png_size(data)
            scale = round(width / float(region["width"]), 4)
            info["region"] = {k: int(region[k]) for k in ("x", "y", "width", "height")}
            info["image_scale"] = scale
            info["note"] = "screen_x = region.x + image_x / image_scale; same for y"
        else:
            info["windows"] = hypr.windows()
            with self.s.lock:
                self.s.stale = False
        return [image_block(data), text_block(info)]

    def click(self, args: dict) -> list[dict]:
        intent = self._intent(args)
        lay = hypr.layout()
        x, y = self._point(args["x"], args["y"], lay)
        button = args.get("button", "left")
        count = int(args.get("count", 1))
        mods, _key = policy.parse_chord(args["modifiers"]) if args.get("modifiers") else ([], None)
        names = {"left": "левая", "right": "правая", "middle": "средняя"}
        if count == 0:
            detail = f"Навести курсор на ({x:g}, {y:g})"
        else:
            held = (policy.chord_label(mods, None) + " + ") if mods else ""
            detail = f"Клик: {held}{names[button]} кнопка{' ×' + str(count) if count > 1 else ''} в ({x:g}, {y:g})"
        detail += self._where(x, y)
        risk = "агент пометил действие как необратимое" if args.get("destructive") else None
        self.s.guard(intent, detail, risk)

        def body(seq: int) -> None:
            self._dodge_pill(x, y)
            self._move(x, y, lay, seq)
            time.sleep(0.08)
            self.s.check(seq)
            if count == 0:
                return
            self.s.hud.send(cmd="ripple", x=x - lay["x"], y=y - lay["y"])
            holder = None
            if mods:
                self.s.prepare_keyboard()
                hold_args = ["wtype"]
                for mod in mods:
                    hold_args += ["-M", mod]
                hold_args += ["-s", str(250 + 140 * count)]
                for mod in reversed(mods):
                    hold_args += ["-m", mod]
                holder = subprocess.Popen(hold_args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                time.sleep(0.12)
            try:
                self.s.get_pointer().click(button, count)
            finally:
                if holder is not None:
                    holder.wait(3)

        self._act(intent, body)
        audit(tool="click", intent=intent, x=x, y=y, button=button, count=count)
        return self._after(args, {"ok": True, "did": f"{button} click x{count} at ({x:g}, {y:g})"})

    def drag(self, args: dict) -> list[dict]:
        intent = self._intent(args)
        lay = hypr.layout()
        x0, y0 = self._point(args["from"]["x"], args["from"]["y"], lay)
        x1, y1 = self._point(args["to"]["x"], args["to"]["y"], lay)
        detail = f"Перетащить из ({x0:g}, {y0:g}) в ({x1:g}, {y1:g})" + self._where(x0, y0)
        risk = "агент пометил действие как необратимое" if args.get("destructive") else None
        self.s.guard(intent, detail, risk)

        def body(seq: int) -> None:
            self._dodge_pill(x0, y0)
            self._dodge_pill(x1, y1)
            pointer = self.s.get_pointer()
            self._move(x0, y0, lay, seq)
            time.sleep(0.08)
            self.s.check(seq)
            pointer.button("left", True)
            try:
                time.sleep(0.08)
                self._move(x1, y1, lay, seq, slow=True)
                time.sleep(0.08)
            finally:
                pointer.button("left", False)

        self._act(intent, body)
        audit(tool="drag", intent=intent, start=[x0, y0], end=[x1, y1])
        return self._after(args, {"ok": True, "did": f"drag ({x0:g}, {y0:g}) -> ({x1:g}, {y1:g})"})

    def scroll(self, args: dict) -> list[dict]:
        intent = self._intent(args)
        lay = hypr.layout()
        x, y = self._point(args["x"], args["y"], lay)
        amount = max(-50, min(50, int(args["amount"])))
        horizontal = bool(args.get("horizontal"))
        if horizontal:
            direction = "вправо" if amount > 0 else "влево"
        else:
            direction = "вниз" if amount > 0 else "вверх"
        detail = f"Прокрутка {direction} на {abs(amount)} в ({x:g}, {y:g})" + self._where(x, y)
        self.s.guard(intent, detail, None)

        def body(seq: int) -> None:
            self._dodge_pill(x, y)
            self._move(x, y, lay, seq)
            time.sleep(0.06)
            self.s.check(seq)
            self.s.get_pointer().scroll(amount, horizontal)

        self._act(intent, body)
        audit(tool="scroll", intent=intent, x=x, y=y, amount=amount, horizontal=horizontal)
        return self._after(args, {"ok": True, "did": f"scroll {amount} at ({x:g}, {y:g})"})

    def type_text(self, args: dict) -> list[dict]:
        intent = self._intent(args)
        text = str(args["text"])
        submit = bool(args.get("submit"))
        if not text and not submit:
            raise Refused("text is empty")
        active = hypr.active_window()
        window_class = active["class"] if active else None
        shown = policy.shorten(text, 280).replace("\n", "⏎\n")
        detail = f"Текст: {shown}{' + Enter' if submit else ''}"
        if active:
            detail += f"\nОкно: {active['class']} — {policy.shorten(active['title'], 60)}"
        risk = policy.text_risk(text, submit, window_class)
        if not risk and args.get("destructive"):
            risk = "агент пометил действие как необратимое"
        self.s.guard(intent, detail, risk)

        def body(seq: int) -> None:
            self.s.prepare_keyboard()
            lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            for index, line in enumerate(lines):
                if line:
                    self.s.run(["wtype", "-d", "6", "-"], seq, stdin=line, timeout=20 + len(line) * 0.05)
                if index + 1 < len(lines) or submit:
                    self.s.run(["wtype", "-k", "Return"], seq)
                    time.sleep(0.03)

        self._act(intent, body)
        audit(tool="type_text", intent=intent, chars=len(text), submit=submit, window=window_class)
        return self._after(args, {"ok": True, "did": f"typed {len(text)} characters{' + Enter' if submit else ''}"})

    def press_keys(self, args: dict) -> list[dict]:
        intent = self._intent(args)
        try:
            mods, key = policy.parse_chord(args["keys"])
        except policy.KeyError_ as exc:
            raise Refused(str(exc))
        repeat = max(1, min(50, int(args.get("repeat", 1))))
        label = policy.chord_label(mods, key)
        active = hypr.active_window()
        window_class = active["class"] if active else None
        try:
            binds = hypr.binds()
        except hypr.HyprError:
            binds = []
        detail = f"Клавиши: {label}{' ×' + str(repeat) if repeat > 1 else ''}"
        if active:
            detail += f"\nОкно: {active['class']} — {policy.shorten(active['title'], 60)}"
        risk = policy.chord_risk(mods, key, window_class, binds)
        if not risk and args.get("destructive"):
            risk = "агент пометил действие как необратимое"
        self.s.guard(intent, detail, risk)

        def body(seq: int) -> None:
            self.s.prepare_keyboard()
            for index in range(repeat):
                if key == "Escape":
                    self.s.own_escape_until = time.monotonic() + 0.8
                self.s.run(["wtype"] + policy.wtype_chord_args(mods, key), seq)
                if index + 1 < repeat:
                    time.sleep(0.04)

        self._act(intent, body)
        audit(tool="press_keys", intent=intent, keys=label, repeat=repeat, window=window_class)
        return self._after(args, {"ok": True, "did": f"pressed {label} x{repeat}"})

    def focus_window(self, args: dict) -> list[dict]:
        intent = self._intent(args)
        candidates = hypr.windows(all_workspaces=True)
        matches = candidates
        try:
            if args.get("address"):
                matches = [w for w in matches if w["address"] == args["address"]]
            if args.get("class"):
                pattern = re.compile(args["class"], re.IGNORECASE)
                matches = [w for w in matches if pattern.search(w["class"] or "")]
            if args.get("title"):
                pattern = re.compile(args["title"], re.IGNORECASE)
                matches = [w for w in matches if pattern.search(w["title"] or "")]
        except re.error as exc:
            raise Refused(f"bad regex: {exc}")
        if not (args.get("address") or args.get("class") or args.get("title")):
            raise Refused("give address, class or title")
        if not matches:
            raise Refused("No window matches. Call observe to list the windows.")
        if len(matches) > 1:
            listing = "; ".join(f"{w['address']} {w['class']} — {w['title'][:40]}" for w in matches[:8])
            raise Refused(f"{len(matches)} windows match, pick one by address: {listing}")
        win = matches[0]
        if not re.fullmatch(r"0x[0-9a-fA-F]+", win["address"] or ""):
            raise Refused("unexpected window address")
        detail = f"Переключиться на окно: {win['class']} — {policy.shorten(win['title'], 60)}"
        self.s.guard(intent, detail, None)

        def body(_seq: int) -> None:
            hypr.evaluate('hl.dispatch(hl.dsp.focus({ window = "address:' + win["address"] + '" }))')
            time.sleep(0.15)

        self._act(intent, body)
        audit(tool="focus_window", intent=intent, window=win["class"])
        return self._after(args, {"ok": True, "did": f"focused {win['class']}"})

    def status(self, _args: dict) -> list[dict]:
        return [text_block(self.s.status())]

    def stop(self, _args: dict) -> list[dict]:
        with self.s.lock:
            self.s._end("the agent finished")
        return [text_block({"ok": True, "control": "idle"})]


# ---------------------------------------------------------------------------
# MCP over stdio (line-delimited JSON-RPC)
# ---------------------------------------------------------------------------
class Server:
    def __init__(self):
        self.session = Session()
        self.tools = Tools(self.session)
        self.inbox: queue.Queue = queue.Queue()
        self.out_lock = threading.Lock()

    def _read_stdin(self) -> None:
        for raw in sys.stdin.buffer:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                self._write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            if isinstance(message, dict) and message.get("method") == "notifications/cancelled":
                self.session.cancelled.add((message.get("params") or {}).get("requestId"))
                continue
            self.inbox.put(message)
        self.inbox.put(None)

    def _write(self, message: dict) -> None:
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        with self.out_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    def call_tool(self, name: str, args: dict) -> dict:
        handler = getattr(self.tools, name, None) if any(t["name"] == name for t in TOOLS) else None
        if handler is None:
            return {"content": [text_block(f"Unknown tool: {name}")], "isError": True}
        try:
            return {"content": handler(args or {})}
        except Refused as exc:
            audit(tool=name, refused=str(exc)[:160])
            return {"content": [text_block(str(exc))], "isError": True}
        except (hypr.HyprError, WaylandError) as exc:
            return {"content": [text_block(f"Desktop unavailable: {exc}")], "isError": True}
        except (KeyError, TypeError, ValueError) as exc:
            return {"content": [text_block(f"Bad arguments for {name}: {exc!r}")], "isError": True}

    def handle(self, message: dict) -> None:
        method, msg_id = message.get("method"), message.get("id")
        params = message.get("params") or {}
        if method is None or msg_id is None:
            return  # a response or a notification: nothing to answer
        if method == "initialize":
            wanted = params.get("protocolVersion")
            result = {
                "protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[-1],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "deskpilot", "version": VERSION},
                "instructions": (
                    "Desktop control for Hyprland. Call observe first and read coordinates from the image. "
                    "The user approves control on screen and can pause or stop you at any time. When a tool "
                    "says an action was denied, paused or stopped, it was not performed: do not retry it or "
                    "route around it with other tools. Call stop when the task is done."
                ),
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            self.session.current_request = msg_id
            try:
                result = self.call_tool(params.get("name", ""), params.get("arguments") or {})
            finally:
                self.session.current_request = None
                self.session.cancelled.discard(msg_id)
        else:
            self._write({"jsonrpc": "2.0", "id": msg_id,
                         "error": {"code": -32601, "message": f"Method not found: {method}"}})
            return
        self._write({"jsonrpc": "2.0", "id": msg_id, "result": result})

    def serve(self) -> None:
        atexit.register(self.session.shutdown)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        threading.Thread(target=self._read_stdin, daemon=True).start()
        while True:
            message = self.inbox.get()
            if message is None:
                return
            if isinstance(message, dict):
                self.handle(message)


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in ("-V", "--version"):
        print(f"deskpilot {VERSION}")
        return
    Server().serve()


if __name__ == "__main__":
    main()
