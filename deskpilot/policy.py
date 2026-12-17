"""Key parsing and the rules that force a confirmation. Pure functions."""

from __future__ import annotations

import re

MODIFIERS = {
    "ctrl": "ctrl", "control": "ctrl",
    "shift": "shift",
    "alt": "alt", "option": "alt", "opt": "alt",
    "super": "logo", "win": "logo", "meta": "logo", "cmd": "logo", "logo": "logo", "mod": "logo",
    "altgr": "altgr",
}
MOD_ORDER = ["ctrl", "alt", "shift", "logo", "altgr"]
MOD_LABEL = {"ctrl": "CTRL", "alt": "ALT", "shift": "SHIFT", "logo": "SUPER", "altgr": "ALTGR"}
# Hyprland modmask bits
MOD_BITS = {"shift": 1, "ctrl": 4, "alt": 8, "logo": 64}

KEY_ALIASES = {
    "enter": "Return", "return": "Return", "kp_enter": "KP_Enter",
    "esc": "Escape", "escape": "Escape",
    "tab": "Tab", "space": "space", "spacebar": "space",
    "backspace": "BackSpace", "delete": "Delete", "del": "Delete", "insert": "Insert", "ins": "Insert",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "home": "Home", "end": "End",
    "pageup": "Prior", "pgup": "Prior", "prior": "Prior",
    "pagedown": "Next", "pgdn": "Next", "pgdown": "Next", "next": "Next",
    "print": "Print", "printscreen": "Print", "menu": "Menu", "capslock": "Caps_Lock",
    "plus": "plus", "minus": "minus",
}
PUNCTUATION = {
    "/": "slash", ".": "period", ",": "comma", "-": "minus", "=": "equal", "+": "plus",
    ";": "semicolon", "'": "apostrophe", "[": "bracketleft", "]": "bracketright",
    "\\": "backslash", "`": "grave", " ": "space", "*": "asterisk", "?": "question",
    "!": "exclam", "@": "at", "#": "numbersign", "$": "dollar", "%": "percent",
    "^": "asciicircum", "&": "ampersand", "(": "parenleft", ")": "parenright",
    "_": "underscore", ":": "colon", '"': "quotedbl", "<": "less", ">": "greater",
    "|": "bar", "~": "asciitilde", "{": "braceleft", "}": "braceright",
}

TERMINAL_RE = re.compile(
    r"alacritty|kitty|ghostty|foot|wezterm|konsole|terminal|xterm|urxvt|tilix|terminator|herdr|warp|rio$|st-256",
    re.IGNORECASE,
)
RISKY_BIND_RE = re.compile(
    r"\b(close|kill|quit|exit|log ?out|lock|power|shut ?down|reboot|restart|suspend|hibernate|system menu)\b",
    re.IGNORECASE,
)
RISKY_DISPATCHER_RE = re.compile(r"\((close|kill|exit|force_?kill)\w*\)", re.IGNORECASE)

# Common application shortcuts that close or delete without asking.
STATIC_RISKY = {
    (("alt",), "F4"): "закрывает окно",
    (("ctrl",), "q"): "закрывает приложение",
    (("ctrl",), "w"): "закрывает вкладку или окно",
    (("ctrl", "shift"), "w"): "закрывает окно",
    (("shift",), "Delete"): "удаляет без корзины",
    (("ctrl", "shift"), "Delete"): "очищает данные",
    (("ctrl", "alt"), "Delete"): "системное сочетание",
    (("ctrl", "alt"), "BackSpace"): "может завершить сессию",
}


class KeyError_(ValueError):
    pass


def split_keys(keys) -> list[str]:
    """Accept ["ctrl", "l"] or "ctrl+l". A lone "+" stays a key."""
    if isinstance(keys, str):
        text = keys.strip()
        if text in ("+", ""):
            return [text] if text else []
        parts = [p.strip() for p in re.split(r"\s*\+\s*", text)]
        if text.endswith("+") and len(text) > 1:  # "ctrl++"
            parts = [p for p in parts if p] + ["+"]
        return [p for p in parts if p]
    return [str(k).strip() for k in keys if str(k).strip()]


def normalize_key(name: str) -> str:
    lowered = name.lower()
    if lowered in KEY_ALIASES:
        return KEY_ALIASES[lowered]
    if re.fullmatch(r"f([1-9]|1\d|2[0-4])", lowered):
        return lowered.upper()
    if len(name) == 1:
        if name in PUNCTUATION:
            return PUNCTUATION[name]
        return name.lower() if name.isascii() and name.isalpha() else name
    if re.fullmatch(r"[A-Za-z0-9_]+", name):
        return name  # already an XKB keysym name such as "XF86AudioMute"
    raise KeyError_(f"unknown key {name!r}")


def parse_chord(keys) -> tuple[list[str], str | None]:
    """Return (modifiers in fixed order, key). The key may be None for a bare modifier."""
    parts = split_keys(keys)
    if not parts:
        raise KeyError_("no keys given")
    mods: list[str] = []
    key: str | None = None
    for part in parts:
        mod = MODIFIERS.get(part.lower())
        if mod:
            if mod not in mods:
                mods.append(mod)
        elif key is None:
            key = normalize_key(part)
        else:
            raise KeyError_(f"a chord takes one non-modifier key, got {key!r} and {part!r}")
    mods.sort(key=MOD_ORDER.index)
    return mods, key


def chord_label(mods: list[str], key: str | None) -> str:
    names = [MOD_LABEL[m] for m in mods]
    if key:
        names.append(key.upper() if len(key) == 1 else key)
    return " + ".join(names)


def wtype_chord_args(mods: list[str], key: str | None) -> list[str]:
    args: list[str] = []
    for mod in mods:
        args += ["-M", mod]
    if key:
        args += ["-k", key]
    for mod in reversed(mods):
        args += ["-m", mod]
    return args


def is_terminal(window_class: str | None) -> bool:
    return bool(window_class and TERMINAL_RE.search(window_class))


def modmask(mods: list[str]) -> int:
    return sum(MOD_BITS.get(m, 0) for m in mods)


def risky_bind(mods: list[str], key: str | None, binds: list[dict]) -> str | None:
    """Match the chord against compositor binds that close, kill, lock or power off."""
    if not key:
        return None
    mask = modmask(mods)
    for bind in binds or []:
        if bind.get("mouse") or bind.get("modmask") != mask:
            continue
        if str(bind.get("key", "")).lower() != key.lower():
            continue
        description = bind.get("description") or ""
        dispatcher = bind.get("dispatcher") or ""
        if RISKY_DISPATCHER_RE.search(dispatcher) or RISKY_BIND_RE.search(description):
            return f"сочетание Hyprland: {description or dispatcher}"
    return None


def chord_risk(mods: list[str], key: str | None, window_class: str | None, binds: list[dict]) -> str | None:
    """Reason this chord must be confirmed by the user, or None."""
    static = STATIC_RISKY.get((tuple(mods), key))
    if static:
        return f"{chord_label(mods, key)} {static}"
    bound = risky_bind(mods, key, binds)
    if bound:
        return bound
    if key in ("Return", "KP_Enter") and is_terminal(window_class):
        return "Enter в терминале запускает команду"
    return None


def text_risk(text: str, submit: bool, window_class: str | None) -> str | None:
    if is_terminal(window_class) and (submit or "\n" in text or "\r" in text):
        return "текст с Enter в терминале запускает команду"
    return None


def shorten(text: str, limit: int = 300) -> str:
    text = text.replace("\r", "")
    return text if len(text) <= limit else text[: limit - 1] + "…"
