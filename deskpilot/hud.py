#!/usr/bin/python3
"""On-screen HUD for deskpilot: status pill, screen frame, confirm dialog.

Runs as a child of the MCP server. Reads JSON commands on stdin and writes
JSON events on stdout. Exits when stdin closes, so a dead server never leaves
a stale "agent is in control" indicator on screen.

Commands: state, confirm, cancel_confirm, ripple, pill, quit.
Events:   ready, confirm, stop, resume.
"""

from ctypes import CDLL

CDLL("libgtk4-layer-shell.so")  # must load before libwayland-client

import json  # noqa: E402
import math  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

import cairo  # noqa: E402
import gi  # noqa: E402

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402
from gi.repository import Gtk4LayerShell as LS  # noqa: E402

CSS = """
window.dp { background: transparent; }
.pill {
  background: rgba(18, 18, 22, 0.94);
  border: 1px solid rgba(255, 255, 255, 0.14);
  border-radius: 999px;
  padding: 6px 8px 6px 16px;
  box-shadow: 0 8px 28px rgba(0, 0, 0, 0.45);
}
.pill label { color: #ececf1; font-size: 13px; font-weight: 500; }
.pill label.sub { color: rgba(236, 236, 241, 0.62); font-weight: 400; }
.dot { min-width: 9px; min-height: 9px; border-radius: 999px; background: #4ade80; }
.dot.active { animation: pulse 1.4s ease-in-out infinite; }
.dot.paused { background: #fbbf24; }
@keyframes pulse { 0% { opacity: 1; } 50% { opacity: 0.35; } 100% { opacity: 1; } }
button.dp {
  border-radius: 999px; padding: 4px 14px; min-height: 0;
  font-size: 13px; font-weight: 600; border: none; box-shadow: none;
  background-image: none; text-shadow: none;
}
button.dp.stop { background: #ef4444; color: #ffffff; }
button.dp.stop:hover { background: #f87171; }
button.dp.go { background: #4ade80; color: #06260f; }
button.dp.go:hover { background: #86efac; }
button.dp.ghost { background: rgba(255, 255, 255, 0.09); color: #ececf1; }
button.dp.ghost:hover { background: rgba(255, 255, 255, 0.17); }
button.dp:disabled { opacity: 0.45; }
.card {
  background: rgba(18, 18, 22, 0.97);
  border: 1px solid rgba(255, 255, 255, 0.16);
  border-radius: 18px;
  padding: 22px 24px 18px 24px;
  box-shadow: 0 18px 60px rgba(0, 0, 0, 0.6);
}
.card.danger { border-color: rgba(248, 113, 113, 0.75); }
.card label { color: #ececf1; }
.card .title { font-size: 16px; font-weight: 700; }
.card .intent { font-size: 14px; }
.card .detail {
  font-family: monospace; font-size: 12px;
  background: rgba(255, 255, 255, 0.07);
  border-radius: 10px; padding: 10px 12px;
}
.card .reason { font-size: 12px; color: #fca5a5; }
.card .timer { font-size: 12px; color: rgba(236, 236, 241, 0.5); }
.card button.dp { padding: 7px 16px; }
"""

ACCENT = {"active": (0.29, 0.87, 0.50), "paused": (0.98, 0.75, 0.14)}
RIPPLE_SECONDS = 0.55


def emit(**event):
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def layer_window(app, anchors=(), margins=None, exclusive=None):
    win = Gtk.Window(application=app)
    win.add_css_class("dp")
    win.set_decorated(False)
    LS.init_for_window(win)
    LS.set_namespace(win, "deskpilot")
    LS.set_layer(win, LS.Layer.OVERLAY)
    LS.set_keyboard_mode(win, LS.KeyboardMode.NONE)
    for edge in anchors:
        LS.set_anchor(win, edge, True)
    for edge, value in (margins or {}).items():
        LS.set_margin(win, edge, value)
    if exclusive is not None:
        LS.set_exclusive_zone(win, exclusive)
    return win


def button(text, style, handler):
    btn = Gtk.Button(label=text)
    btn.add_css_class("dp")
    btn.add_css_class(style)
    btn.set_can_focus(False)
    btn.connect("clicked", lambda *_: handler())
    return btn


class Hud:
    def __init__(self, app):
        self.app = app
        self.state = "idle"
        self.ripples = []  # (x, y, started)
        self.confirm_id = None
        self.deadline = 0.0
        self.timer_source = None
        self.tick_source = None

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS.encode())
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        self._build_frame()
        self._build_pill()
        self._build_card()

    # -- screen frame and click ripples (click-through) ----------------------
    def _build_frame(self):
        edges = (LS.Edge.TOP, LS.Edge.BOTTOM, LS.Edge.LEFT, LS.Edge.RIGHT)
        self.frame = layer_window(self.app, edges, exclusive=-1)
        self.canvas = Gtk.DrawingArea()
        self.canvas.set_draw_func(self._draw_frame)
        self.frame.set_child(self.canvas)
        self.frame.connect("map", self._pass_through)

    def _pass_through(self, win):
        surface = win.get_surface()
        if surface is not None:
            surface.set_input_region(cairo.Region())

    def _draw_frame(self, _area, cr, width, height):
        color = ACCENT.get(self.state)
        if color:
            for index, alpha in enumerate((0.85, 0.42, 0.2, 0.09, 0.04)):
                inset = 1 + index * 2
                cr.set_source_rgba(*color, alpha)
                cr.set_line_width(2)
                cr.rectangle(inset, inset, width - 2 * inset, height - 2 * inset)
                cr.stroke()
        now = time.monotonic()
        for x, y, started in self.ripples:
            progress = (now - started) / RIPPLE_SECONDS
            if not 0 <= progress <= 1:
                continue
            cr.set_source_rgba(0.29, 0.87, 0.50, 0.9 * (1 - progress))
            cr.set_line_width(3)
            cr.arc(x, y, 6 + 26 * progress, 0, 2 * math.pi)
            cr.stroke()

    def _tick(self):
        now = time.monotonic()
        self.ripples = [r for r in self.ripples if now - r[2] <= RIPPLE_SECONDS]
        self.canvas.queue_draw()
        if self.ripples:
            return True
        self.tick_source = None
        return False

    def ripple(self, x, y):
        self.ripples.append((x, y, time.monotonic()))
        if self.tick_source is None:
            self.tick_source = GLib.timeout_add(16, self._tick)

    # -- status pill ---------------------------------------------------------
    def _build_pill(self):
        self.pill = layer_window(self.app, (LS.Edge.BOTTOM,), {LS.Edge.BOTTOM: 26})
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, halign=Gtk.Align.CENTER)
        box.add_css_class("pill")
        self.dot = Gtk.Box(valign=Gtk.Align.CENTER)
        self.dot.add_css_class("dot")
        self.headline = Gtk.Label()
        self.subline = Gtk.Label()
        self.subline.add_css_class("sub")
        self.subline.set_ellipsize(Pango.EllipsizeMode.END)
        self.subline.set_max_width_chars(46)
        self.resume_btn = button("Продолжить", "go", lambda: emit(event="resume"))
        self.stop_btn = button("Стоп · Esc Esc", "stop", lambda: emit(event="stop"))
        for child in (self.dot, self.headline, self.subline, self.resume_btn, self.stop_btn):
            box.append(child)
        self.pill.set_child(box)

    def move_pill(self, edge):
        """Jump to the other screen edge so the agent can click under the pill."""
        top = edge == "top"
        LS.set_anchor(self.pill, LS.Edge.BOTTOM, not top)
        LS.set_anchor(self.pill, LS.Edge.TOP, top)
        LS.set_margin(self.pill, LS.Edge.TOP, 40 if top else 0)
        LS.set_margin(self.pill, LS.Edge.BOTTOM, 0 if top else 26)

    def set_state(self, state, text=""):
        self.state = state
        visible = state in ACCENT
        for name in ("active", "paused"):
            if name == state:
                self.dot.add_css_class(name)
            else:
                self.dot.remove_css_class(name)
        if state == "paused":
            self.headline.set_text("Пауза — вы взяли мышь")
        else:
            self.headline.set_text("Claude управляет рабочим столом")
        self.subline.set_text(text or "")
        self.subline.set_visible(bool(text) and state == "active")
        self.resume_btn.set_visible(state == "paused")
        self.frame.set_visible(visible)
        self.pill.set_visible(visible)
        self.canvas.queue_draw()

    # -- confirm dialog ------------------------------------------------------
    def _build_card(self):
        self.card_win = layer_window(self.app)
        self.card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.card.add_css_class("card")
        self.card.set_size_request(460, -1)
        self.title = self._label("title")
        self.intent = self._label("intent", wrap=True)
        self.detail = self._label("detail", wrap=True, lines=7)
        self.reason = self._label("reason", wrap=True)
        self.timer = self._label("timer")
        self.buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        for child in (self.title, self.intent, self.detail, self.reason, self.timer, self.buttons):
            self.card.append(child)
        self.card_win.set_child(self.card)

    def _label(self, style, wrap=False, lines=0):
        label = Gtk.Label(xalign=0)
        label.add_css_class(style)
        if wrap:
            label.set_wrap(True)
            label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            label.set_max_width_chars(54)
        if lines:
            label.set_lines(lines)
            label.set_ellipsize(Pango.EllipsizeMode.END)
        return label

    def confirm(self, msg):
        self._close_card()
        self.confirm_id = msg["id"]
        danger = msg.get("kind") == "danger"
        if danger:
            self.card.add_css_class("danger")
        else:
            self.card.remove_css_class("danger")
        self.title.set_text(msg.get("title", ""))
        self.intent.set_text(msg.get("intent", ""))
        self.detail.set_text(msg.get("detail", ""))
        self.detail.set_visible(bool(msg.get("detail")))
        self.reason.set_text(msg.get("reason", ""))
        self.reason.set_visible(bool(msg.get("reason")))

        while (child := self.buttons.get_first_child()) is not None:
            self.buttons.remove(child)
        if danger:
            choices = [("Отклонить", "ghost", "deny"), ("Разрешить", "stop", "allow")]
        else:
            minutes = msg.get("minutes", 15)
            choices = [
                ("Отклонить", "ghost", "deny"),
                ("Только это действие", "ghost", "once"),
                (f"Разрешить на {minutes} мин", "go", "session"),
            ]
        made = []
        for text, style, choice in choices:
            btn = button(text, style, lambda c=choice: self._answer(c))
            btn.set_sensitive(False)  # ignore a click that was already on its way
            self.buttons.append(btn)
            made.append(btn)
        GLib.timeout_add(600, lambda: [b.set_sensitive(True) for b in made] and False)

        self.deadline = time.monotonic() + float(msg.get("timeout", 45))
        self._update_timer()
        self.timer_source = GLib.timeout_add(250, self._update_timer)
        self.card_win.set_visible(True)

    def _update_timer(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            self.timer_source = None
            self._answer("timeout")
            return False
        self.timer.set_text(f"Без ответа будет отклонено через {math.ceil(left)} с")
        return True

    def _answer(self, choice):
        if self.confirm_id is None:
            return
        confirm_id = self.confirm_id
        self._close_card()
        emit(event="confirm", id=confirm_id, choice=choice)

    def _close_card(self):
        self.confirm_id = None
        if self.timer_source is not None:
            GLib.source_remove(self.timer_source)
            self.timer_source = None
        self.card_win.set_visible(False)

    # -- command dispatch ----------------------------------------------------
    def handle(self, msg):
        cmd = msg.get("cmd")
        if cmd == "state":
            self.set_state(msg.get("state", "idle"), msg.get("text", ""))
        elif cmd == "confirm":
            self.confirm(msg)
        elif cmd == "cancel_confirm":
            self._close_card()
        elif cmd == "pill":
            self.move_pill(msg.get("edge", "bottom"))
        elif cmd == "ripple":
            self.ripple(float(msg["x"]), float(msg["y"]))
        elif cmd == "quit":
            self.app.quit()
        return False


def read_commands(hud, app):
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        GLib.idle_add(hud.handle, msg)
    GLib.idle_add(app.quit)


def main():
    app = Gtk.Application(application_id=None, flags=Gio.ApplicationFlags.NON_UNIQUE)

    def activate(app):
        hud = Hud(app)
        app.hold()
        threading.Thread(target=read_commands, args=(hud, app), daemon=True).start()
        emit(event="ready")

    app.connect("activate", activate)
    app.run(None)


if __name__ == "__main__":
    main()
