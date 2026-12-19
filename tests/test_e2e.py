"""End-to-end tests on the real desktop.

They open a small test window, drive it through the MCP server over stdio and
check what the window actually received. Confirmations are answered by
tests/fake_hud.py. The mouse cursor moves for a few seconds while they run.

    python3 -m unittest tests.test_e2e -v
"""

import base64
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from deskpilot import hypr  # noqa: E402
from deskpilot.wl_pointer import VirtualPointer  # noqa: E402

TARGET_CLASS = "deskpilot-target"


def on_hyprland() -> bool:
    try:
        hypr.cursor()
        return True
    except Exception:
        return False


class Lines:
    """Collect JSON lines from a pipe on a thread."""

    def __init__(self, stream):
        self.items = []
        self.cond = threading.Condition()
        threading.Thread(target=self._pump, args=(stream,), daemon=True).start()

    def _pump(self, stream):
        for line in stream:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            with self.cond:
                self.items.append(item)
                self.cond.notify_all()

    def wait(self, predicate, timeout=3.0, start=0):
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                for item in self.items[start:]:
                    if predicate(item):
                        return item
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self.cond.wait(left)

    def mark(self):
        with self.cond:
            return len(self.items)


class Client:
    def __init__(self, **env):
        handle, self.hud_log = tempfile.mkstemp(prefix="dp-hud-", suffix=".log")
        os.close(handle)
        full = dict(os.environ)
        full.update({
            "DESKPILOT_HUD": os.path.join(ROOT, "tests", "fake_hud.py"),
            "FAKE_HUD_LOG": self.hud_log,
            "FAKE_HUD_GRANT": "session", "FAKE_HUD_DANGER": "deny",
            "DESKPILOT_CONFIRM_TIMEOUT": "3", "DESKPILOT_PAUSE_WAIT": "3", "DESKPILOT_STOP_COOLDOWN": "1.5",
            "DESKPILOT_GRACE": "0.3",
            "XDG_STATE_HOME": tempfile.mkdtemp(prefix="dp-state-"),
        })
        full.update(env)
        self.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "deskpilot", "server.py")],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, encoding="utf-8", env=full)
        self.replies = Lines(self.proc.stdout)
        self.next_id = 0
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "test", "version": "0"}})
        self.notify("notifications/initialized")

    def notify(self, method, params=None):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}}) + "\n")
        self.proc.stdin.flush()

    def request(self, method, params=None, timeout=20):
        self.next_id += 1
        msg_id = self.next_id
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": msg_id, "method": method,
                                          "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        reply = self.replies.wait(lambda m: m.get("id") == msg_id, timeout)
        if reply is None:
            raise AssertionError(f"no reply to {method}")
        return reply

    def call(self, name, **args):
        """Return (is_error, text, image_bytes_or_None)."""
        args.setdefault("screenshot", False) if name not in ("observe", "status", "stop") else None
        result = self.request("tools/call", {"name": name, "arguments": args})["result"]
        text = "".join(c["text"] for c in result["content"] if c["type"] == "text")
        images = [base64.b64decode(c["data"]) for c in result["content"] if c["type"] == "image"]
        return bool(result.get("isError")), text, (images[0] if images else None)

    def ok(self, name, **args):
        error, text, _ = self.call(name, **args)
        if error:
            raise AssertionError(f"{name} failed: {text}")
        return json.loads(text)

    def hud_commands(self):
        with open(self.hud_log, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(4)
        except Exception:
            self.proc.kill()
        self.proc.stdout.close()


def escape_binds():
    return [b for b in hypr.binds() if str(b.get("key", "")).lower() == "escape" and b.get("modmask") == 0]


@unittest.skipUnless(on_hyprland(), "needs a running Hyprland session")
class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.target = subprocess.Popen(["/usr/bin/python3", os.path.join(ROOT, "tests", "target.py")],
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        cls.events = Lines(cls.target.stdout)
        layout = cls.events.wait(lambda e: e.get("e") == "layout", 8)
        assert layout, "the test window did not open"
        time.sleep(0.4)  # let the tiling animation finish
        win = next(w for w in hypr.windows() if w["class"] == TARGET_CLASS)
        cls.address = win["address"]
        cls.window = win
        cls.spots = {}
        for name, (x, y, w, h) in layout["widgets"].items():
            cls.spots[name] = (win["x"] + x + w // 2, win["y"] + y + h // 2)
        cls.clients = []

    @classmethod
    def tearDownClass(cls):
        for client in cls.clients:
            client.close()
        cls.target.terminate()
        cls.target.wait(3)
        leftovers = escape_binds()
        if leftovers:
            hypr.evaluate('hl.unbind("ESCAPE")')
            raise AssertionError(f"Escape bind left behind: {leftovers}")

    def client(self, **env):
        time.sleep(0.7)  # keep clicks of separate scenarios from merging into a double click
        client = Client(**env)
        self.clients.append(client)
        return client

    def assert_target_focused(self):
        """Keys must never land in the user's own windows."""
        active = hypr.active_window()
        if not active or active["class"] != TARGET_CLASS:
            self.fail(f"refusing to send keys: focus is on {active and active['class']}")

    def click_pad(self, c, **args):
        x, y = self.spots["pad"]
        return c.call("click", x=x, y=y, intent="тест: клик по площадке", **args)

    def expect(self, predicate, start, timeout=3.0):
        event = self.events.wait(predicate, timeout, start)
        self.assertIsNotNone(event, "the test window did not receive the expected input")
        return event

    def expect_none(self, predicate, start, wait=0.6):
        self.assertIsNone(self.events.wait(predicate, wait, start), "the test window received input it should not")

    # -- protocol -------------------------------------------------------------
    def test_01_protocol_and_observe(self):
        c = self.client()
        tools = c.request("tools/list")["result"]["tools"]
        self.assertEqual([t["name"] for t in tools],
                         ["observe", "click", "drag", "scroll", "type_text", "press_keys",
                          "focus_window", "status", "stop"])
        for tool in tools:
            if tool["name"] not in ("observe", "status", "stop"):
                self.assertIn("intent", tool["inputSchema"]["required"])
        self.assertIn("error", c.request("no/such"))

        error, text, image = c.call("observe")
        self.assertFalse(error)
        info = json.loads(text)
        self.assertEqual(image[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", image[16:24]),
                         (info["screen"]["width"], info["screen"]["height"]))
        self.assertIn(TARGET_CLASS, [w["class"] for w in info["windows"]])
        self.assertEqual(info["control"], "idle")
        self.assertEqual(c.hud_commands(), [], "observe must not need the HUD or a grant")

        error, text, image = c.call("observe", region={"x": 100, "y": 100, "width": 200, "height": 100})
        info = json.loads(text)
        width, height = struct.unpack(">II", image[16:24])
        self.assertAlmostEqual(width / 200, info["image_scale"], places=2)
        self.assertAlmostEqual(height / 100, info["image_scale"], places=1)

    def test_02_bad_requests_never_reach_the_user(self):
        c = self.client()
        error, text, _ = c.call("click", x=99999, y=5, intent="x")
        self.assertTrue(error)
        self.assertIn("outside the screen", text)
        error, text, _ = c.call("click", x=5, y=5)
        self.assertTrue(error)
        self.assertIn("intent", text)
        error, text, _ = c.call("press_keys", keys="a+b", intent="x")
        self.assertTrue(error)
        self.assertEqual(c.hud_commands(), [])

    # -- grant dialog ---------------------------------------------------------
    def test_03_denied_grant_does_nothing(self):
        c = self.client(FAKE_HUD_GRANT="deny")
        mark = self.events.mark()
        before = hypr.cursor()
        error, text, _ = self.click_pad(c)
        self.assertTrue(error)
        self.assertIn("DENIED", text)
        self.expect_none(lambda e: e["e"] == "press", mark)
        self.assertEqual(hypr.cursor(), before, "a denied click must not even move the mouse")
        self.assertEqual(c.ok("status")["control"], "idle")

    def test_04_unanswered_grant_times_out(self):
        c = self.client(FAKE_HUD_GRANT="none", DESKPILOT_CONFIRM_TIMEOUT="1")
        mark = self.events.mark()
        error, text, _ = self.click_pad(c)
        self.assertTrue(error)
        self.assertIn("did not answer", text)
        self.expect_none(lambda e: e["e"] == "press", mark)

    def test_05_once_grant_covers_one_action(self):
        c = self.client(FAKE_HUD_GRANT="once")
        mark = self.events.mark()
        error, text, _ = self.click_pad(c)
        self.assertFalse(error, text)
        self.expect(lambda e: e["e"] == "press", mark)
        self.assertEqual(json.loads(text)["control"], "idle")
        self.click_pad(c)
        confirms = [m for m in c.hud_commands() if m["cmd"] == "confirm"]
        self.assertEqual(len(confirms), 2, "each single-action grant must ask again")
        self.assertEqual(escape_binds(), [])

    def test_055_click_lands_on_a_window_that_appeared_under_the_cursor(self):
        """Regression: a move to where the cursor already rests must still focus the new window."""
        def open_second():
            proc = subprocess.Popen(["/usr/bin/python3", os.path.join(ROOT, "tests", "target.py")],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            events = Lines(proc.stdout)
            layout = events.wait(lambda e: e.get("e") == "layout", 8)
            time.sleep(0.4)
            mine = [w for w in hypr.windows() if w["class"] == TARGET_CLASS and w["address"] != self.address]
            x, y, w, h = layout["widgets"]["pad"]
            return proc, events, (mine[0]["x"] + x + 60, mine[0]["y"] + y + h // 2)

        proc, events, spot = open_second()
        proc.terminate()
        proc.wait(3)
        time.sleep(0.5)
        lay = hypr.layout()
        mouse = VirtualPointer()
        mouse.move_abs(spot[0] - lay["x"], spot[1] - lay["y"], lay["width"], lay["height"])
        mouse.close()
        proc, events, again = open_second()
        try:
            self.assertEqual(again, spot, "the second window did not open in the same place")
            self.assertEqual(hypr.cursor(), spot)
            c = self.client(FAKE_HUD_GRANT="once")
            error, text, _ = c.call("click", x=spot[0], y=spot[1], intent="тест: окно под курсором")
            self.assertFalse(error, text)
            self.assertIsNotNone(events.wait(lambda e: e["e"] == "press", 2), "the click missed the new window")
        finally:
            proc.terminate()
            proc.wait(3)
            time.sleep(0.5)

    # -- the main session -----------------------------------------------------
    def test_06_session(self):
        c = self.client(FAKE_HUD_RESUME="0.5")

        # click: the first action asks for control and shows what it will do
        mark = self.events.mark()
        error, text, _ = self.click_pad(c)
        self.assertFalse(error, text)
        press = self.expect(lambda e: e["e"] == "press", mark)
        self.assertEqual((press["button"], press["n"]), (1, 1))
        confirm = next(m for m in c.hud_commands() if m["cmd"] == "confirm")
        self.assertEqual(confirm["kind"], "grant")
        self.assertEqual(confirm["intent"], "тест: клик по площадке")
        self.assertIn("Клик", confirm["detail"])
        self.assertIn(TARGET_CLASS, confirm["detail"])
        self.assertEqual(c.ok("status")["control"], "active")
        self.assertEqual(len(escape_binds()), 1)

        mark = self.events.mark()
        self.click_pad(c, count=2)
        self.expect(lambda e: e["e"] == "press" and e["n"] == 2, mark)
        mark = self.events.mark()
        self.click_pad(c, button="right")
        self.expect(lambda e: e["e"] == "press" and e["button"] == 3, mark)
        mark = self.events.mark()
        self.click_pad(c, modifiers=["ctrl"])
        self.expect(lambda e: e["e"] == "press" and e["ctrl"], mark)
        mark = self.events.mark()
        self.click_pad(c, count=0)
        self.expect_none(lambda e: e["e"] == "press", mark, 0.4)
        self.assertEqual(len([m for m in c.hud_commands() if m["cmd"] == "confirm"]), 1,
                         "a session grant must not ask again for ordinary actions")

        # keyboard
        ex, ey = self.spots["entry"]
        c.ok("click", x=ex, y=ey, intent="тест: поле ввода")
        self.assert_target_focused()
        sample = "Привет, deskpilot! 123 -x ёЁ @#"
        mark = self.events.mark()
        c.ok("type_text", text=sample, intent="тест: ввод текста")
        self.expect(lambda e: e["e"] == "text" and e["value"] == sample, mark)
        self.assert_target_focused()
        mark = self.events.mark()
        c.ok("press_keys", keys="ctrl+a", intent="тест: выделить всё")
        c.ok("type_text", text="z", submit=True, intent="тест: заменить")
        self.expect(lambda e: e["e"] == "text" and e["value"] == "z", mark)
        self.expect(lambda e: e["e"] == "activate", mark)
        mark = self.events.mark()
        c.ok("press_keys", keys=["BackSpace"], repeat=1, intent="тест: стереть")
        self.expect(lambda e: e["e"] == "text" and e["value"] == "", mark)

        # the agent's own double Escape must not count as the user's stop
        self.assert_target_focused()
        c.ok("press_keys", keys="Escape", repeat=2, intent="тест: Escape")
        time.sleep(0.5)
        self.assertEqual(c.ok("status")["control"], "active")

        # scroll and drag
        sx, sy = self.spots["scroller"]
        mark = self.events.mark()
        c.ok("scroll", x=sx, y=sy, amount=5, intent="тест: прокрутка")
        self.expect(lambda e: e["e"] == "scroll" and e["value"] > 0, mark)
        mark = self.events.mark()
        c.ok("scroll", x=sx, y=sy, amount=-20, intent="тест: прокрутка назад")
        self.expect(lambda e: e["e"] == "scroll" and e["value"] == 0, mark)
        cx, cy = self.spots["canvas"]
        mark = self.events.mark()
        c.ok("drag", **{"from": {"x": cx - 60, "y": cy - 10}, "to": {"x": cx + 60, "y": cy + 10}},
             intent="тест: перетаскивание")
        self.expect(lambda e: e["e"] == "drag_begin", mark)
        end = self.expect(lambda e: e["e"] == "drag_end", mark)
        self.assertAlmostEqual(end["dx"], 120, delta=3)
        self.assertAlmostEqual(end["dy"], 20, delta=3)

        # risky actions are confirmed even inside a session; the fake user says no
        self.assert_target_focused()
        error, text, _ = c.call("press_keys", keys="super+q", intent="тест: закрыть окно")
        self.assertTrue(error)
        self.assertIn("DENIED", text)
        danger = [m for m in c.hud_commands() if m["cmd"] == "confirm" and m["kind"] == "danger"][-1]
        self.assertIn("Close window", danger["reason"])
        time.sleep(0.4)
        self.assertIsNone(self.target.poll(), "the window was closed although the user denied it")
        mark = self.events.mark()
        error, text, _ = self.click_pad(c, destructive=True)
        self.assertTrue(error)
        self.expect_none(lambda e: e["e"] == "press", mark)

        # the user grabs the mouse: the agent pauses and must look again
        time.sleep(0.5)  # past the grace period that follows the dialog above
        self.click_pad(c)
        mouse = VirtualPointer()
        mouse.nudge(70, 40)
        mouse.close()
        time.sleep(0.5)
        self.assertEqual(c.ok("status")["control"], "paused")
        mark = self.events.mark()
        error, text, _ = self.click_pad(c)  # the fake user presses Continue after 0.5 s
        self.assertTrue(error)
        self.assertIn("took the mouse", text)
        self.expect_none(lambda e: e["e"] == "press", mark)
        c.call("observe")
        mark = self.events.mark()
        error, text, _ = self.click_pad(c)
        self.assertFalse(error, text)
        self.expect(lambda e: e["e"] == "press", mark)

        # the user presses Escape twice: control ends at once
        c.ok("click", x=ex, y=ey, intent="тест: поле ввода")
        self.assert_target_focused()
        subprocess.run(["wtype", "-k", "Escape"], check=True)
        time.sleep(0.15)
        subprocess.run(["wtype", "-k", "Escape"], check=True)
        time.sleep(0.6)
        status = c.ok("status")
        self.assertEqual(status["control"], "idle")
        self.assertTrue(status["stopped_by_user"])
        self.assertEqual(escape_binds(), [], "the Escape bind must be removed when control ends")
        mark = self.events.mark()
        asked = len([m for m in c.hud_commands() if m["cmd"] == "confirm"])
        error, text, _ = self.click_pad(c)
        self.assertTrue(error)
        self.assertIn("stopped by the user", text)
        self.expect_none(lambda e: e["e"] == "press", mark)
        self.assertEqual(len([m for m in c.hud_commands() if m["cmd"] == "confirm"]), asked,
                         "right after Stop the agent must not be able to pop a new dialog")

        # after the cooldown a new grant is needed, and stop gives control back
        time.sleep(1.6)
        error, text, _ = self.click_pad(c)
        self.assertFalse(error, text)
        self.assertEqual(len([m for m in c.hud_commands() if m["cmd"] == "confirm"]), asked + 1)

        # only one agent session controls the desktop at a time
        other = self.client()
        error, text, _ = self.click_pad(other)
        self.assertTrue(error)
        self.assertIn("Another agent session", text)

        self.assertEqual(c.ok("stop")["control"], "idle")
        self.assertEqual(escape_binds(), [])
        error, text, _ = self.click_pad(other)
        self.assertFalse(error, text)
        other.close()
        time.sleep(0.3)
        self.assertEqual(escape_binds(), [], "a server that exits must clean up its Escape bind")

    def test_065_reaching_for_the_dialog_is_not_a_takeover(self):
        """Regression: the user moves the mouse to press Allow; the confirmed action must still run."""
        c = self.client(FAKE_HUD_DANGER="allow", FAKE_HUD_DELAY="1.0", DESKPILOT_GRACE="1.0")
        self.click_pad(c)  # grants the session (the grant is delayed too)
        time.sleep(1.2)

        def move_mouse(dx, dy):
            mouse = VirtualPointer()
            mouse.nudge(dx, dy)
            mouse.close()

        result = {}
        mark = self.events.mark()
        worker = threading.Thread(target=lambda: result.update(r=self.click_pad(c, destructive=True)))
        worker.start()
        time.sleep(0.4)
        move_mouse(90, 60)   # on the way to the Allow button, while the dialog is up
        worker.join(8)
        error, text, _ = result["r"]
        self.assertFalse(error, text)
        self.expect(lambda e: e["e"] == "press", mark)
        move_mouse(-60, 40)  # the hand leaves the button right after the click
        time.sleep(0.4)
        self.assertEqual(c.ok("status")["control"], "active", "moving away from the dialog must not pause")

        time.sleep(1.0)      # grace over: a real takeover still pauses
        move_mouse(70, 30)
        time.sleep(0.5)
        self.assertEqual(c.ok("status")["control"], "paused")
        c.ok("stop")

    def test_066_cursor_glides_instead_of_jumping(self):
        """The cursor travels through the points between start and target, never backwards."""
        c = self.client(FAKE_HUD_GRANT="once")
        x, y = self.spots["pad"]
        lay = hypr.layout()
        # start inside the test window: hovering another window would move focus and the layout
        win = self.window
        start = (win["x"] + 30, win["y"] + win["height"] - 40)
        mouse = VirtualPointer()
        mouse.move_abs(start[0] - lay["x"], start[1] - lay["y"], lay["width"], lay["height"])
        mouse.close()
        time.sleep(0.2)
        total = ((x - start[0]) ** 2 + (y - start[1]) ** 2) ** 0.5
        seen, done = [], threading.Event()

        def sample():
            while not done.is_set():
                seen.append(hypr.cursor())
                time.sleep(0.004)

        sampler = threading.Thread(target=sample)
        sampler.start()
        mark = self.events.mark()
        error, text, _ = c.call("click", x=x, y=y, intent="тест: плавное движение")
        done.set()
        sampler.join()
        self.assertFalse(error, text)
        self.expect(lambda e: e["e"] == "press", mark)
        self.assertEqual(hypr.cursor(), (x, y), "the glide must end exactly on the target")

        progress = [((px - start[0]) * (x - start[0]) + (py - start[1]) * (y - start[1])) / total for px, py in seen]
        between = sorted(set(round(p) for p in progress if 5 < p < total - 5))
        self.assertGreaterEqual(len(between), 12, f"expected a glide, saw only {len(between)} points on the way")
        self.assertLess(max(b - a for a, b in zip([0] + between, between + [total])), total * 0.25,
                        "the cursor jumped over a quarter of the way in one step")
        for (px, py), along in zip(seen, progress):
            off_line = abs((px - start[0]) * (y - start[1]) - (py - start[1]) * (x - start[0])) / total
            self.assertLess(off_line, 4, "the cursor left the straight line to the target")
        self.assertEqual(progress, sorted(progress), "the cursor went backwards")

    def test_07_allowed_shortcut_reaches_the_right_bind(self):
        """super+q, once the user allows it, closes the focused window and nothing else."""
        proc = subprocess.Popen(["/usr/bin/python3", os.path.join(ROOT, "tests", "target.py")],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        events = Lines(proc.stdout)
        self.assertIsNotNone(events.wait(lambda e: e.get("e") == "layout", 8))
        time.sleep(0.4)
        try:
            before = {w["address"] for w in hypr.windows(all_workspaces=True)}
            second = [w for w in hypr.windows() if w["class"] == TARGET_CLASS and w["address"] != self.address][0]
            self.assertEqual(hypr.active_window()["address"], second["address"])
            c = self.client(FAKE_HUD_DANGER="allow")
            # make the shortcut the first key the virtual keyboard sends: that is the case
            # where key-code matching would mistake it for another bind
            error, text, _ = c.call("press_keys", keys="super+q", intent="тест: закрыть тестовое окно")
            self.assertFalse(error, text)
            self.assertIn("Close window", next(m for m in c.hud_commands() if m["cmd"] == "confirm")["reason"])
            proc.wait(3)
            time.sleep(0.4)
            after = {w["address"] for w in hypr.windows(all_workspaces=True)}
            self.assertEqual(before - after, {second["address"]}, "exactly the focused test window must close")
            self.assertEqual(after - before, set(), "the shortcut opened something else")
            self.assertIsNone(self.target.poll())
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(3)
            time.sleep(0.5)


if __name__ == "__main__":
    unittest.main()
