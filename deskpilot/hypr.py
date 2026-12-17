"""Hyprland IPC over its control socket (no hyprctl process per call)."""

from __future__ import annotations

import json
import os
import socket


class HyprError(RuntimeError):
    pass


def _socket_path() -> str:
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    base = os.path.join(runtime, "hypr")
    signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    path = os.path.join(base, signature, ".socket.sock")
    if signature and os.path.exists(path):
        return path
    # The agent may outlive a compositor restart: fall back to the newest instance.
    try:
        candidates = [os.path.join(base, d, ".socket.sock") for d in os.listdir(base)]
    except OSError as exc:
        raise HyprError("Hyprland is not running (no IPC directory)") from exc
    candidates = [c for c in candidates if os.path.exists(c)]
    if not candidates:
        raise HyprError("Hyprland is not running (no IPC socket)")
    return max(candidates, key=os.path.getmtime)


def request(command: str, timeout: float = 3.0) -> str:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(_socket_path())
            sock.sendall(command.encode())
            chunks = []
            while chunk := sock.recv(65536):
                chunks.append(chunk)
    except OSError as exc:
        raise HyprError(f"Hyprland IPC failed for {command.split()[0]!r}: {exc}") from exc
    return b"".join(chunks).decode(errors="replace")


def query(name: str):
    text = request("j/" + name)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise HyprError(f"unexpected reply to {name}: {text[:120]!r}") from exc


def evaluate(lua: str) -> None:
    reply = request("eval " + lua).strip()
    if reply != "ok":
        raise HyprError(f"Hyprland eval failed: {reply[:200]}")


def cursor() -> tuple[int, int]:
    text = request("cursorpos")
    try:
        x, y = (int(float(part)) for part in text.split(","))
    except ValueError as exc:
        raise HyprError(f"unexpected cursorpos reply: {text!r}") from exc
    return x, y


def layout() -> dict:
    """Bounding box of all monitors in logical (layout) pixels."""
    boxes = []
    for mon in query("monitors"):
        scale = mon.get("scale") or 1
        width, height = mon["width"] / scale, mon["height"] / scale
        if mon.get("transform", 0) % 2 == 1:
            width, height = height, width
        boxes.append((mon["x"], mon["y"], mon["x"] + width, mon["y"] + height))
    if not boxes:
        raise HyprError("no monitors reported")
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[2] for b in boxes), max(b[3] for b in boxes)
    return {"x": int(x0), "y": int(y0), "width": int(round(x1 - x0)), "height": int(round(y1 - y0))}


def _brief(win: dict) -> dict:
    return {
        "address": win.get("address"),
        "class": win.get("class"),
        "title": (win.get("title") or "")[:90],
        "x": win.get("at", [0, 0])[0],
        "y": win.get("at", [0, 0])[1],
        "width": win.get("size", [0, 0])[0],
        "height": win.get("size", [0, 0])[1],
        "floating": bool(win.get("floating")),
        "workspace": (win.get("workspace") or {}).get("id"),
    }


def active_window() -> dict | None:
    win = query("activewindow")
    return _brief(win) if win.get("address") else None


def windows(all_workspaces: bool = False) -> list[dict]:
    visible = {m.get("activeWorkspace", {}).get("id") for m in query("monitors")}
    result = []
    for win in query("clients"):
        if not win.get("mapped", True) or win.get("hidden"):
            continue
        if all_workspaces or (win.get("workspace") or {}).get("id") in visible:
            result.append(_brief(win))
    return result


def window_at(x: float, y: float, candidates: list[dict], active: dict | None) -> dict | None:
    hits = [w for w in candidates if w["x"] <= x < w["x"] + w["width"] and w["y"] <= y < w["y"] + w["height"]]
    if not hits:
        return None
    if active and any(w["address"] == active["address"] for w in hits):
        return active
    floating = [w for w in hits if w["floating"]]
    return (floating or hits)[0]


def binds() -> list[dict]:
    return query("binds")
