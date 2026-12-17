#!/usr/bin/python3
"""Test window. Reports what it receives as JSON lines on stdout."""
import json
import sys

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402


def emit(**event):
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def activate(app):
    win = Gtk.ApplicationWindow(application=app, title="deskpilot-target")
    win.set_decorated(False)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=8, margin_bottom=8,
                  margin_start=8, margin_end=8)
    widgets = {}

    pad = Gtk.Label(label="CLICK PAD")
    pad.set_size_request(-1, 90)
    click = Gtk.GestureClick(button=0)
    click.connect("pressed", lambda g, n, x, y: emit(
        e="press", button=g.get_current_button(), n=n,
        ctrl=bool(g.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK)))
    pad.add_controller(click)
    box.append(pad)
    widgets["pad"] = pad

    entry = Gtk.Entry()
    entry.connect("changed", lambda w: emit(e="text", value=w.get_text()))
    entry.connect("activate", lambda w: emit(e="activate"))
    box.append(entry)
    widgets["entry"] = entry

    scroller = Gtk.ScrolledWindow()
    scroller.set_size_request(-1, 120)
    tall = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    for index in range(80):
        tall.append(Gtk.Label(label=f"row {index}"))
    scroller.set_child(tall)
    scroller.get_vadjustment().connect("value-changed", lambda a: emit(e="scroll", value=round(a.get_value())))
    box.append(scroller)
    widgets["scroller"] = scroller

    canvas = Gtk.DrawingArea()
    canvas.set_size_request(-1, 120)
    canvas.set_vexpand(True)
    drag = Gtk.GestureDrag()
    drag.connect("drag-begin", lambda g, x, y: emit(e="drag_begin", x=round(x), y=round(y)))
    drag.connect("drag-end", lambda g, dx, dy: emit(e="drag_end", dx=round(dx), dy=round(dy)))
    canvas.add_controller(drag)
    box.append(canvas)
    widgets["canvas"] = canvas

    keys = Gtk.EventControllerKey()
    keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    keys.connect("key-pressed", lambda c, keyval, code, state: emit(e="key", key=Gdk.keyval_name(keyval)) and False)
    win.add_controller(keys)
    win.connect("close-request", lambda w: emit(e="closed") and False)

    win.set_child(box)
    win.present()

    def layout():
        out = {}
        for name, widget in widgets.items():
            ok, rect = widget.compute_bounds(win)
            if ok:
                out[name] = [round(rect.get_x()), round(rect.get_y()), round(rect.get_width()), round(rect.get_height())]
        emit(e="layout", widgets=out)
        return False

    GLib.timeout_add(700, layout)


GLib.set_prgname("deskpilot-target")
app = Gtk.Application(application_id=None, flags=Gio.ApplicationFlags.NON_UNIQUE)
app.connect("activate", activate)
app.run(None)
