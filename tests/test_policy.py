import unittest

from deskpilot import policy
from deskpilot.wl_pointer import encode_message, encode_string, fixed

BINDS = [
    {"modmask": 64, "key": "Q", "description": "Close window", "dispatcher": "HL.Dispatcher(close)", "mouse": False},
    {"modmask": 65, "key": "Q", "description": "Calculator", "dispatcher": "HL.Dispatcher(exec_cmd)", "mouse": False},
    {"modmask": 64, "key": "ESCAPE", "description": "System menu", "dispatcher": "HL.Dispatcher(global)", "mouse": False},
    {"modmask": 64, "key": "2", "description": "Switch to workspace 2", "dispatcher": "HL.Dispatcher(focus)", "mouse": False},
]


class ParseChord(unittest.TestCase):
    def test_string_and_list_forms_agree(self):
        self.assertEqual(policy.parse_chord("Ctrl+Shift+T"), (["ctrl", "shift"], "t"))
        self.assertEqual(policy.parse_chord(["shift", "ctrl", "t"]), (["ctrl", "shift"], "t"))

    def test_aliases(self):
        self.assertEqual(policy.parse_chord("enter"), ([], "Return"))
        self.assertEqual(policy.parse_chord("cmd+pgdn"), (["logo"], "Next"))
        self.assertEqual(policy.parse_chord("alt+f4"), (["alt"], "F4"))
        self.assertEqual(policy.parse_chord("ctrl+/"), (["ctrl"], "slash"))
        self.assertEqual(policy.parse_chord("ctrl++"), (["ctrl"], "plus"))
        self.assertEqual(policy.parse_chord("XF86AudioMute"), ([], "XF86AudioMute"))

    def test_bare_modifier(self):
        self.assertEqual(policy.parse_chord("super"), (["logo"], None))

    def test_rejects_two_keys_and_garbage(self):
        with self.assertRaises(policy.KeyError_):
            policy.parse_chord("a+b")
        with self.assertRaises(policy.KeyError_):
            policy.parse_chord("ctrl+not a key")
        with self.assertRaises(policy.KeyError_):
            policy.parse_chord([])

    def test_wtype_args_release_in_reverse(self):
        self.assertEqual(
            policy.wtype_chord_args(["ctrl", "shift"], "t"),
            ["-M", "ctrl", "-M", "shift", "-k", "t", "-m", "shift", "-m", "ctrl"],
        )


class Risk(unittest.TestCase):
    def risk(self, keys, window="zen"):
        return policy.chord_risk(*policy.parse_chord(keys), window, BINDS)

    def test_compositor_close_bind_is_risky(self):
        self.assertIn("Close window", self.risk("super+q"))
        self.assertIn("System menu", self.risk("super+escape"))

    def test_same_key_other_modifiers_is_not(self):
        self.assertIsNone(self.risk("super+shift+q"))
        self.assertIsNone(self.risk("super+2"))
        self.assertIsNone(self.risk("q"))

    def test_static_shortcuts(self):
        for keys in ("alt+f4", "ctrl+w", "ctrl+q", "shift+delete", "ctrl+shift+w"):
            self.assertIsNotNone(self.risk(keys), keys)
        for keys in ("ctrl+c", "ctrl+l", "delete", "escape", "tab", "ctrl+a"):
            self.assertIsNone(self.risk(keys), keys)

    def test_enter_only_risky_in_a_terminal(self):
        self.assertIsNone(self.risk("enter", "zen"))
        for terminal in ("Alacritty", "kitty", "com.mitchellh.ghostty", "foot", "herdr-app"):
            self.assertIsNotNone(self.risk("enter", terminal), terminal)

    def test_text_risk(self):
        self.assertIsNone(policy.text_risk("ls -la", False, "kitty"))
        self.assertIsNotNone(policy.text_risk("ls -la", True, "kitty"))
        self.assertIsNotNone(policy.text_risk("ls\nrm x", False, "kitty"))
        self.assertIsNone(policy.text_risk("hello\nworld", True, "org.telegram.desktop"))
        self.assertIsNone(policy.text_risk("x", True, None))


class Wire(unittest.TestCase):
    def test_string_is_length_prefixed_nul_terminated_and_padded(self):
        self.assertEqual(encode_string("abc"), b"\x04\0\0\0abc\0")
        self.assertEqual(encode_string("abcd"), b"\x05\0\0\0abcd\0\0\0\0")
        self.assertEqual(len(encode_string("zwlr_virtual_pointer_manager_v1")) % 4, 0)

    def test_message_header(self):
        # object 3, opcode 2, 4 byte payload -> size 12 in the high half
        self.assertEqual(encode_message(3, 2, b"\1\0\0\0"), b"\x03\0\0\0\x02\0\x0c\0\1\0\0\0")

    def test_fixed_point(self):
        self.assertEqual(fixed(1), 256)
        self.assertEqual(fixed(-15), -3840)
        self.assertEqual(fixed(0.5), 128)


if __name__ == "__main__":
    unittest.main()
