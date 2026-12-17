"""Minimal Wayland client that drives zwlr_virtual_pointer_v1.

Speaks the wire protocol over the compositor socket with the standard
library only, so no ydotool daemon, uinput access or compiled helper is
needed. Works on wlroots-style compositors (Hyprland, Sway).
"""

from __future__ import annotations

import os
import socket
import struct
import time

BTN = {"left": 0x110, "right": 0x111, "middle": 0x112}
MANAGER = "zwlr_virtual_pointer_manager_v1"

# zwlr_virtual_pointer_v1 request opcodes
_MOTION, _MOTION_ABS, _BUTTON, _AXIS, _FRAME, _AXIS_SOURCE, _AXIS_STOP, _AXIS_DISCRETE = range(8)


class WaylandError(RuntimeError):
    pass


def encode_string(text: str) -> bytes:
    raw = text.encode() + b"\0"
    return struct.pack("<I", len(raw)) + raw + b"\0" * (-len(raw) % 4)


def encode_message(obj: int, opcode: int, payload: bytes = b"") -> bytes:
    size = 8 + len(payload)
    return struct.pack("<II", obj, (size << 16) | opcode) + payload


def fixed(value: float) -> int:
    """Wayland 24.8 signed fixed point."""
    return int(round(value * 256))


def socket_path() -> str:
    display = os.environ.get("WAYLAND_DISPLAY", "wayland-0")
    if os.path.isabs(display):
        return display
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        raise WaylandError("XDG_RUNTIME_DIR is not set")
    return os.path.join(runtime, display)


class VirtualPointer:
    def __init__(self, path: str | None = None):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(3)
        try:
            self.sock.connect(path or socket_path())
        except OSError as exc:
            raise WaylandError(f"cannot connect to the Wayland socket: {exc}") from exc
        self._buf = b""
        self._next_id = 2
        registry = self._new_id()
        self._send(1, 1, struct.pack("<I", registry))  # wl_display.get_registry
        globals_ = self._roundtrip(collect_from=registry)
        if MANAGER not in globals_:
            raise WaylandError(f"the compositor does not offer {MANAGER}")
        name, _version = globals_[MANAGER]
        manager = self._new_id()
        self._send(registry, 0, struct.pack("<I", name) + encode_string(MANAGER) + struct.pack("<II", 1, manager))
        self.pointer = self._new_id()
        # create_virtual_pointer(seat = null, id)
        self._send(manager, 0, struct.pack("<II", 0, self.pointer))
        self._roundtrip()

    # -- wire plumbing -----------------------------------------------------
    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id - 1

    def _send(self, obj: int, opcode: int, payload: bytes = b"") -> None:
        try:
            self.sock.sendall(encode_message(obj, opcode, payload))
        except OSError as exc:
            raise WaylandError(f"Wayland connection lost: {exc}") from exc

    def _read_message(self) -> tuple[int, int, bytes]:
        while True:
            if len(self._buf) >= 8:
                obj, word = struct.unpack_from("<II", self._buf)
                size = word >> 16
                if len(self._buf) >= size:
                    body, self._buf = self._buf[8:size], self._buf[size:]
                    return obj, word & 0xFFFF, body
            try:
                chunk = self.sock.recv(4096)
            except OSError as exc:
                raise WaylandError(f"Wayland connection lost: {exc}") from exc
            if not chunk:
                raise WaylandError("Wayland connection closed by the compositor")
            self._buf += chunk

    def _roundtrip(self, collect_from: int | None = None) -> dict[str, tuple[int, int]]:
        """wl_display.sync and wait for it, so earlier requests are processed."""
        callback = self._new_id()
        self._send(1, 0, struct.pack("<I", callback))
        found: dict[str, tuple[int, int]] = {}
        while True:
            obj, opcode, body = self._read_message()
            if obj == callback:
                return found
            if obj == 1 and opcode == 0:  # wl_display.error
                _oid, code = struct.unpack_from("<II", body)
                length = struct.unpack_from("<I", body, 8)[0]
                text = body[12:12 + length - 1].decode(errors="replace")
                raise WaylandError(f"Wayland protocol error {code}: {text}")
            if obj == collect_from and opcode == 0:  # wl_registry.global
                name, length = struct.unpack_from("<II", body)
                iface = body[8:8 + length - 1].decode()
                version = struct.unpack_from("<I", body, 8 + length + (-length % 4))[0]
                found[iface] = (name, version)

    @staticmethod
    def _now() -> int:
        return int(time.monotonic() * 1000) & 0xFFFFFFFF

    def _req(self, opcode: int, payload: bytes = b"") -> None:
        self._send(self.pointer, opcode, payload)

    # -- pointer actions ---------------------------------------------------
    def move_abs(self, x: float, y: float, width: int, height: int) -> None:
        """Move to (x, y) inside a layout that is width x height."""
        self._req(_MOTION_ABS, struct.pack("<IIIII", self._now(), int(round(x)), int(round(y)), width, height))
        self._req(_FRAME)
        self._roundtrip()

    def move_to(self, x: float, y: float, width: int, height: int) -> None:
        """Move so that the compositor always sees motion.

        A move to the spot where the cursor already rests produces no motion,
        and then pointer focus is not re-evaluated: a click would go to
        whatever had focus before, not to a window that appeared underneath.
        """
        side = x + 1 if x + 1 < width else x - 1
        self.move_abs(side, y, width, height)
        self.move_abs(x, y, width, height)

    def nudge(self, dx: float = 0.0, dy: float = 0.0) -> None:
        self._req(_MOTION, struct.pack("<Iii", self._now(), fixed(dx), fixed(dy)))
        self._req(_FRAME)
        self._roundtrip()

    def button(self, name: str, pressed: bool) -> None:
        self._req(_BUTTON, struct.pack("<III", self._now(), BTN[name], 1 if pressed else 0))
        self._req(_FRAME)
        self._roundtrip()

    def click(self, name: str = "left", count: int = 1, hold: float = 0.04, gap: float = 0.09) -> None:
        for index in range(count):
            self.button(name, True)
            time.sleep(hold)
            self.button(name, False)
            if index + 1 < count:
                time.sleep(gap)

    def scroll(self, notches: int, horizontal: bool = False) -> None:
        """Positive notches scroll down (or right)."""
        axis = 1 if horizontal else 0
        step = 1 if notches > 0 else -1
        for _ in range(abs(notches)):
            self._req(_AXIS_SOURCE, struct.pack("<I", 0))  # wheel
            self._req(_AXIS_DISCRETE, struct.pack("<IIii", self._now(), axis, fixed(15 * step), step))
            self._req(_FRAME)
            self._roundtrip()
            time.sleep(0.015)

    def release_all(self) -> None:
        for name in BTN:
            self._req(_BUTTON, struct.pack("<III", self._now(), BTN[name], 0))
        self._req(_FRAME)
        self._roundtrip()

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass
