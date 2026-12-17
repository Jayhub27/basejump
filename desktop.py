"""Native Linux app control for Basejump over XWayland/X11.

Opens real desktop apps on the X11 display, captures their real window pixels via
XGetImage, and drives them with real XTest mouse/keyboard events.  Apps are launched
with X11 backends so their windows are observable and controllable on this GNOME
Wayland desktop (GNOME Shell denies portal/DBus desktop screenshots).
"""
from __future__ import annotations

import ctypes
import io
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from PIL import Image

RUNTIME_DIR = Path(f"/run/user/{os.getuid()}")

# Xlib's default error handler exits the whole process on BadWindow (e.g. a dialog closes
# between window discovery and capture). Install a no-op handler so transient races are safe.
_XErrorHandler = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)


def _ignore_x_error(display, event):
    return 0


_IGNORE_X_ERROR = _XErrorHandler(_ignore_x_error)


def _find_xauth() -> str:
    env_auth = os.environ.get("XAUTHORITY")
    if env_auth and Path(env_auth).exists():
        return env_auth
    candidates = sorted(RUNTIME_DIR.glob(".mutter-Xwaylandauth.*"))
    if candidates:
        return str(candidates[0])
    return str(Path.home() / ".Xauthority")


def build_desktop_env() -> dict:
    env = os.environ.copy()
    env.setdefault("XDG_RUNTIME_DIR", str(RUNTIME_DIR))
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={RUNTIME_DIR}/bus")
    if "WAYLAND_DISPLAY" not in env and (RUNTIME_DIR / "wayland-0").exists():
        env["WAYLAND_DISPLAY"] = "wayland-0"
    env.setdefault("DISPLAY", ":0")
    xauth = _find_xauth()
    if Path(xauth).exists():
        env.setdefault("XAUTHORITY", xauth)
    env.setdefault("XDG_CURRENT_DESKTOP", "ubuntu:GNOME")
    env.setdefault("XDG_SESSION_DESKTOP", "ubuntu")
    env.setdefault("DESKTOP_SESSION", "ubuntu")
    env.setdefault("XDG_SESSION_TYPE", "wayland")
    # Force controlled app windows onto XWayland so XGetImage/XTest work reliably.
    env["GDK_BACKEND"] = "x11"
    env["QT_QPA_PLATFORM"] = "xcb"
    env["ELECTRON_OZONE_PLATFORM_HINT"] = "x11"
    env["MOZ_ENABLE_WAYLAND"] = "0"
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin:/snap/bin")
    if "/snap/bin" not in env["PATH"]:
        env["PATH"] = env["PATH"] + ":/snap/bin"
    return env


# Keep the server process's Xlib display connection env aligned with the desktop env.
_DESKTOP_ENV = build_desktop_env()
for _k in ("DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
    if _DESKTOP_ENV.get(_k) and not os.environ.get(_k):
        os.environ[_k] = _DESKTOP_ENV[_k]


# Known desktop apps (aliases are matched case-insensitively in goals).
APPS: list[dict] = [
    {
        "key": "files", "name": "Files",
        "aliases": ["files", "file manager", "nautilus", "my files", "file browser"],
        "class_hints": ["nautilus"],
        "command": ["nautilus", "--new-window"],
        "desktop_id": "org.gnome.Nautilus.desktop",
    },
    {
        "key": "calculator", "name": "Calculator",
        "aliases": ["calculator", "calc", "gnome calculator"],
        "class_hints": ["gnome-calculator", "xcalc"],
        "command": ["gnome-calculator"],
        "fallback_command": ["xcalc"],
        "desktop_id": "org.gnome.Calculator.desktop",
    },
    {
        "key": "text-editor", "name": "Text Editor",
        "aliases": ["text editor", "texteditor", "gedit", "editor"],
        "class_hints": ["gnome-text-editor"],
        "command": ["gnome-text-editor", "--standalone"],
        "desktop_id": "org.gnome.TextEditor.desktop",
    },
    {
        "key": "terminal", "name": "Terminal",
        "aliases": ["terminal", "command line", "shell", "console"],
        "class_hints": ["gnome-terminal"],
        "command": ["/usr/bin/gnome-terminal", "--app-id=org.gnome.BasejumpTerm", "--window"],
        "desktop_id": "org.gnome.Terminal.desktop",
    },
    {
        "key": "settings", "name": "Settings",
        "aliases": ["settings", "control center", "system settings", "gnome settings"],
        "class_hints": ["gnome-control-center"],
        "command": ["gnome-control-center"],
        "desktop_id": "org.gnome.Settings.desktop",
    },
    {
        "key": "codium", "name": "VSCodium",
        "aliases": ["vscodium", "vs code", "vscode", "codium"],
        "class_hints": ["codium"],
        "command": ["/snap/bin/codium", "--new-window", "--ozone-platform=x11"],
        "desktop_id": "codium_codium.desktop",
    },
    {
        "key": "obsidian", "name": "Obsidian",
        "aliases": ["obsidian"],
        "class_hints": ["obsidian"],
        "command": ["/snap/bin/obsidian", "--ozone-platform=x11"],
        "desktop_id": "obsidian_obsidian.desktop",
    },
    {
        "key": "disk-usage-analyzer", "name": "Disk Usage Analyzer",
        "aliases": ["disk usage analyzer", "disk analyzer", "disk usage", "baobab", "storage analyzer"],
        "class_hints": ["baobab"],
        "command": ["baobab"],
        "desktop_id": "org.gnome.baobab.desktop",
    },
    {
        "key": "app-center", "name": "App Center",
        "aliases": ["app center", "appcenter", "app store", "software center", "software store",
                    "ubuntu software", "snap store"],
        "class_hints": ["snap-store"],
        "command": ["/usr/bin/snap", "run", "--shell", "snap-store", "-c",
                    "GDK_BACKEND=x11 QT_QPA_PLATFORM=xcb exec /snap/snap-store/current/bin/snap-store"],
        "desktop_id": "snap-store_snap-store.desktop",
    },
]


def _alias_pattern() -> str:
    aliases = []
    for app in APPS:
        aliases.extend(re.escape(a) for a in app["aliases"])
    aliases.sort(key=len, reverse=True)
    return "|".join(aliases)


_ALIAS_TO_APP: dict[str, dict] = {}
for _app in APPS:
    for _a in _app["aliases"]:
        _ALIAS_TO_APP[_a.lower()] = _app


def find_app_spec(name_or_alias: str) -> dict | None:
    low = re.sub(r"\s+", " ", str(name_or_alias or "").strip().lower())
    if low in _ALIAS_TO_APP:
        return _ALIAS_TO_APP[low]
    for app in APPS:
        if low == app["key"] or low == app["name"].lower():
            return app
        if any(a in low or low in a for a in app["aliases"]):
            return app
    return None


_DESKTOP_ENTRY_CACHE: dict[str, dict] | None = None


def _desktop_entries() -> dict[str, dict]:
    """Best-effort registry of installed GUI apps by normalized display name."""
    global _DESKTOP_ENTRY_CACHE
    if _DESKTOP_ENTRY_CACHE is not None:
        return _DESKTOP_ENTRY_CACHE
    entries: dict[str, dict] = {}
    dirs = [
        Path("/usr/share/applications"),
        Path("/usr/local/share/applications"),
        Path("/var/lib/snapd/desktop/applications"),
        Path("/var/lib/flatpak/exports/share/applications"),
        Path.home() / ".local" / "share" / "flatpak" / "exports" / "share" / "applications",
        Path.home() / ".local" / "share" / "applications",
    ]
    for d in dirs:
        if not d.is_dir():
            continue
        for path in sorted(d.glob("*.desktop")):
            try:
                raw = path.read_text(errors="replace")
            except Exception:
                continue
            meta: dict[str, str] = {}
            in_main = False
            for line in raw.splitlines():
                line = line.strip()
                if line.startswith("[") and line.endswith("]"):
                    in_main = (line == "[Desktop Entry]")
                    continue
                if not in_main or "=" not in line or line.startswith("#"):
                    continue
                k, v = line.split("=", 1)
                if k not in meta:
                    meta[k] = v.strip()
            if meta.get("Type", "Application") != "Application":
                continue
            if meta.get("NoDisplay", "").lower() == "true" or meta.get("Hidden", "").lower() == "true":
                continue
            name = meta.get("Name", "").strip()
            exec_line = meta.get("Exec", "").strip()
            if not name or not exec_line:
                continue
            try:
                tokens = shlex.split(exec_line)
            except Exception:
                continue
            while tokens and tokens[0] == "env":
                tokens = tokens[1:]
                while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
                    tokens = tokens[1:]
            tokens = [t for t in tokens if not re.fullmatch(r"%[a-zA-Z%]", t)]
            if not tokens:
                continue
            exe = tokens[0]
            if not ("/" in exe and Path(exe).exists()) and not shutil.which(exe, path=_DESKTOP_ENV.get("PATH")):
                continue
            terminal_flag = meta.get("Terminal", "").lower() == "true"
            if terminal_flag and Path(exe).name not in ("gnome-terminal", "xterm", "kgx"):
                tokens = ["/usr/bin/gnome-terminal", "--app-id=org.gnome.BasejumpTerm", "--window", "--"] + tokens
            hints = []
            base = Path(tokens[0]).name.lower() if tokens and "/" in tokens[0] else (tokens[0].lower() if tokens else "")
            if tokens and str(tokens[0]).startswith("/snap/bin/"):
                # Snap desktop-launch can force Wayland; run inside snap shell with X11 Gtk/Qt backends.
                snap_name = Path(tokens[0]).name
                applet = snap_name
                args = tokens[1:]
                inner = f"GDK_BACKEND=x11 QT_QPA_PLATFORM=xcb exec /snap/{snap_name}/current/bin/{applet}"
                if args:
                    inner += " " + " ".join(shlex.quote(str(a)) for a in args)
                tokens = ["/usr/bin/snap", "run", "--shell", snap_name, "-c", inner]
                base = snap_name.lower()
            if base == "gnome-terminal":
                hints = ["gnome-terminal"]
            elif base:
                hints = [base]
            key = "desktop-" + re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
            entries[name.lower()] = {
                "key": key,
                "name": name,
                "aliases": [name.lower()],
                "class_hints": hints,
                "command": tokens,
                "desktop_id": path.name,
            }
    _DESKTOP_ENTRY_CACHE = entries
    return entries


def find_desktop_app(name: str) -> dict | None:
    low = re.sub(r"\s+", " ", str(name or "").strip().lower())
    if not low:
        return None
    entries = _desktop_entries()
    if low in entries:
        return entries[low]
    # Allow simple suffix/prefix alias like "image viewer" vs "Image Viewer".
    for k, spec in entries.items():
        if low == k or (len(low) >= 3 and (low in k.split() or k.startswith(low + " ") or k.endswith(" " + low))):
            return spec
    return None


def match_app_goal(goal: str) -> dict | None:
    """If the goal asks to open/use a known native desktop app, return {app, pure_open, phrase}."""
    g = re.sub(r"\s+", " ", str(goal or "").strip())
    if not g:
        return None
    alias_pat = _alias_pattern()
    # Primary: explicit open/launch/use style trigger.
    trig = re.search(
        rf"\b(?P<verb>open|launch|start|switch\s+to|focus|bring\s+up|show(?:\s+me)?|use|go\s+to)\s+"
        rf"(?:the\s+|my\s+)?(?P<alias>{alias_pat})\b(?:\s+(?:app|application|window))?",
        g, re.I,
    )
    if trig:
        app = _ALIAS_TO_APP.get(trig.group("alias").lower())
        if app:
            remainder = (g[:trig.start()] + " " + g[trig.end():]).strip(" .,!?:;-")
            pure = not remainder
            return {"app": app, "pure_open": pure, "phrase": trig.group(0)}
    # Secondary: "compute 12*7 in calculator" / "write hello with text editor".
    within = re.search(
        rf"\b(?:in|with|using|via|on)\s+(?:the\s+)?(?P<alias>{alias_pat})\b(?:\s+(?:app|application|window))?",
        g, re.I,
    )
    if within:
        app = _ALIAS_TO_APP.get(within.group("alias").lower())
        if app:
            return {"app": app, "pure_open": False, "phrase": within.group(0)}
    # Generic fallback: any installed .desktop application by display name.
    generic = re.search(
        r"\b(?P<verb>open|launch|start|switch\s+to|focus|bring\s+up|show(?:\s+me)?|use)\s+"
        r"(?:the\s+|my\s+)?(?P<name>[A-Za-z][A-Za-z0-9 &+.-]{1,40}?)(?:\s+(?:app|application|window))?"
        r"(?=\s+(?:and|then|to|with)\b|[.,!?;:]|$)",
        g, re.I,
    )
    if generic:
        gname = re.sub(r"\s+", " ", generic.group("name").strip().lower())
        if gname not in ("browser", "web browser", "brave", "brave browser", "chrome", "google chrome", "firefox"):
            spec = find_desktop_app(gname)
            if spec:
                remainder = (g[:generic.start()] + " " + g[generic.end():]).strip(" .,!?:;-")
                return {"app": spec, "pure_open": not remainder, "phrase": generic.group(0)}
    return None


def infer_app_goal(goal: str) -> dict | None:
    """Infer an appropriate native app for code/file/terminal goals with no explicit app name."""
    g = re.sub(r"\s+", " ", str(goal or "").strip())
    if not g:
        return None
    low = g.lower()
    code = re.search(
        r"\b(script|scripts|code|coding|program|function|class|source file|python|javascript|typescript|"
        r"node(?:\.js)?|bash|shell script|html file|css file|json file|yaml|java|c\+\+|rust|ruby|php|sql|"
        r"hello world|web app|automation)\b",
        low,
    )
    run = re.search(r"\b(run|execute|compile|debug|terminal|shell|command line|cli)\b", low)
    file_word = re.search(r"\b(file|text file|document|markdown)\b", low)
    if code or run:
        if run and not re.search(r"\b(vscode|vscodium|text editor|sublime|atom)\b", low):
            return _ALIAS_TO_APP.get("terminal")
        return _ALIAS_TO_APP.get("vscodium") or _ALIAS_TO_APP.get("codium") or _ALIAS_TO_APP.get("text-editor")
    if file_word and re.search(r"\b(write|create|make|edit|save|open)\b", low):
        if re.search(r"\b(document|letter|markdown)\b", low) and not re.search(r"\b(script|code|program)\b", low):
            return _ALIAS_TO_APP.get("text-editor")
        return _ALIAS_TO_APP.get("vscodium") or _ALIAS_TO_APP.get("text-editor")
    return None


def match_close_app_goal(goal: str) -> dict | None:
    """If the goal asks to close/quit a native desktop app, return {app, phrase}."""
    g = re.sub(r"\s+", " ", str(goal or "").strip())
    m = re.match(
        r"^(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:close|quit|exit|shut\s+down|kill)\s+"
        r"(?:the\s+|my\s+)?(?P<name>.+?)(?:\s+(?:app|application|window))?[.!?]*$",
        g, re.I,
    )
    if not m:
        return None
    name = re.sub(r"\s+", " ", m.group("name").strip().lower())
    if name in ("browser", "web browser", "brave", "brave browser", "chrome", "google chrome", "firefox"):
        return None
    if name in _ALIAS_TO_APP:
        return {"app": _ALIAS_TO_APP[name], "phrase": m.group(0)}
    for app in APPS:
        if name in (app.get("key", "").lower(), app.get("name", "").lower()):
            return {"app": app, "phrase": m.group(0)}
    spec = find_desktop_app(name)
    if spec:
        return {"app": spec, "phrase": m.group(0)}
    return None


class _XImage(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_int), ("height", ctypes.c_int),
        ("xoffset", ctypes.c_int), ("format", ctypes.c_int),
        ("data", ctypes.c_void_p),
        ("byte_order", ctypes.c_int), ("bitmap_unit", ctypes.c_int),
        ("bitmap_bit_order", ctypes.c_int), ("bitmap_pad", ctypes.c_int),
        ("depth", ctypes.c_int), ("bytes_per_line", ctypes.c_int),
        ("bits_per_pixel", ctypes.c_int),
        ("red_mask", ctypes.c_ulong), ("green_mask", ctypes.c_ulong), ("blue_mask", ctypes.c_ulong),
    ]


class _XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int), ("y", ctypes.c_int),
        ("width", ctypes.c_int), ("height", ctypes.c_int),
        ("border_width", ctypes.c_int), ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p), ("root", ctypes.c_ulong),
        ("c_class", ctypes.c_int), ("bit_gravity", ctypes.c_int), ("win_gravity", ctypes.c_int),
        ("backing_store", ctypes.c_int), ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong), ("save_under", ctypes.c_int),
        ("colormap", ctypes.c_ulong), ("map_installed", ctypes.c_int),
        ("map_state", ctypes.c_int), ("all_event_masks", ctypes.c_long),
        ("your_event_mask", ctypes.c_long), ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", ctypes.c_int), ("screen", ctypes.c_void_p),
    ]


# XTest key names for US layout text typing.
_KEY_ALIASES = {
    "enter": "Return", "return": "Return", "tab": "Tab", "esc": "Escape", "escape": "Escape",
    "backspace": "BackSpace", "delete": "Delete", "del": "Delete", "space": "space",
    "arrowleft": "Left", "arrowright": "Right", "arrowup": "Up", "arrowdown": "Down",
    "left": "Left", "right": "Right", "up": "Up", "down": "Down",
    "pageup": "Prior", "pagedown": "Next", "home": "Home", "end": "End",
    "control": "Control_L", "ctrl": "Control_L", "shift": "Shift_L", "alt": "Alt_L",
    "meta": "Super_L", "super": "Super_L", "cmd": "Super_L",
}
_UNSHIFTED_NAMES = {
    " ": "space", "-": "minus", "=": "equal", "[": "bracketleft", "]": "bracketright",
    "\\": "backslash", ";": "semicolon", "'": "apostrophe", ",": "comma", ".": "period",
    "/": "slash", "`": "grave", "\n": "Return", "\t": "Tab",
}
_SHIFTED_CHARS = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8",
    "(": "9", ")": "0", "_": "minus", "+": "equal", "{": "bracketleft", "}": "bracketright",
    "|": "backslash", ":": "semicolon", '"': "apostrophe", "<": "comma", ">": "period",
    "?": "slash", "~": "grave",
}


def find_mentioned_apps(goal: str) -> list[dict]:
    """Return distinct known native apps mentioned in a goal, ordered by first mention."""
    g = re.sub(r"\s+", " ", str(goal or "").strip())
    if not g:
        return []
    found: list[tuple[int, dict]] = []
    seen: set[str] = set()
    seen_names: set[str] = set()
    for app in APPS:
        best = None
        for alias in app.get("aliases") or []:
            m = re.search(r"(?<![A-Za-z0-9])" + re.escape(alias) + r"(?![A-Za-z0-9])", g, re.I)
            if m and (best is None or m.start() < best):
                best = m.start()
        if best is not None and app.get("key") not in seen:
            seen.add(app.get("key"))
            seen_names.add(str(app.get("name") or "").lower())
            found.append((best, app))
    # Longer multi-word desktop display names (e.g. "Disk Usage Analyzer")
    try:
        entries = _desktop_entries()
    except Exception:
        entries = {}
    for name, spec in entries.items():
        if len(name) < 6 or " " not in name:
            continue
        key = spec.get("key")
        if key in seen or name.lower() in seen_names:
            continue
        m = re.search(r"(?<![A-Za-z0-9])" + re.escape(name) + r"(?![A-Za-z0-9])", g, re.I)
        if m:
            seen.add(key)
            seen_names.add(name.lower())
            found.append((m.start(), spec))
    found.sort(key=lambda x: x[0])
    return [spec for _, spec in found]


class _XClientMessageData(ctypes.Union):
    _fields_ = [("b", ctypes.c_char * 20), ("s", ctypes.c_short * 10), ("l", ctypes.c_long * 5)]


class _XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p), ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong), ("format", ctypes.c_int),
        ("data", _XClientMessageData),
    ]


class _XEvent(ctypes.Union):
    _fields_ = [("type", ctypes.c_int), ("xclient", _XClientMessageEvent), ("pad", ctypes.c_long * 24)]


class Desktop:
    """X11/XWayland window capture, app launching and real XTest input."""

    def __init__(self):
        self.env = dict(_DESKTOP_ENV)
        self.lock = threading.RLock()
        self.mouse_speed = "normal"
        self._last_xy = None
        self._dpy = None
        self._x = None
        self._t = None
        self._setup_xlib()

    def _setup_xlib(self):
        try:
            self._x = ctypes.cdll.LoadLibrary("libX11.so.6")
            self._t = ctypes.cdll.LoadLibrary("libXtst.so.6")
            try:
                self._x.XInitThreads()
            except Exception:
                pass
            self._x.XOpenDisplay.restype = ctypes.c_void_p
            self._x.XOpenDisplay.argtypes = [ctypes.c_char_p]
            self._x.XCloseDisplay.argtypes = [ctypes.c_void_p]
            self._x.XDefaultRootWindow.restype = ctypes.c_ulong
            self._x.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            self._x.XGetImage.restype = ctypes.POINTER(_XImage)
            self._x.XGetImage.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                                          ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_int]
            self._x.XDestroyImage.argtypes = [ctypes.POINTER(_XImage)]
            self._x.XGetWindowAttributes.restype = ctypes.c_int
            self._x.XGetWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_XWindowAttributes)]
            self._x.XTranslateCoordinates.restype = ctypes.c_int
            self._x.XTranslateCoordinates.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
                                                      ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int),
                                                      ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_ulong)]
            self._x.XRaiseWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            self._x.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            self._x.XFlush.argtypes = [ctypes.c_void_p]
            self._x.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
            self._x.XMoveWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int]
            self._x.XFetchName.restype = ctypes.c_int
            self._x.XFetchName.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_char_p)]
            self._x.XFree.argtypes = [ctypes.c_void_p]
            self._x.XSetErrorHandler.restype = ctypes.c_void_p
            self._x.XSetErrorHandler.argtypes = [_XErrorHandler]
            self._x.XSetErrorHandler(_IGNORE_X_ERROR)
            self._x.XInternAtom.restype = ctypes.c_ulong
            self._x.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
            self._x.XSendEvent.restype = ctypes.c_int
            self._x.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_long, ctypes.c_void_p]
            self._x.XStringToKeysym.restype = ctypes.c_ulong
            self._x.XStringToKeysym.argtypes = [ctypes.c_char_p]
            self._x.XKeysymToKeycode.restype = ctypes.c_ubyte
            self._x.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            self._t.XTestFakeMotionEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]
            self._t.XTestFakeButtonEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
            self._t.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
        except Exception:
            self._x = None
            self._t = None

    def _display(self):
        if self._x is None or self._t is None:
            raise RuntimeError("X11 libraries are not available")
        if self._dpy is None:
            dpy = self._x.XOpenDisplay((self.env.get("DISPLAY") or ":0").encode())
            if not dpy:
                raise RuntimeError("Could not open X11 display")
            self._dpy = dpy
        return self._dpy

    def available(self) -> bool:
        try:
            with self.lock:
                self._display()
            return True
        except Exception:
            return False

    # ---------- window discovery ----------
    def _win_title(self, wid: int) -> str:
        try:
            d = self._display()
            name = ctypes.c_char_p()
            if self._x.XFetchName(d, wid, ctypes.byref(name)) and name.value:
                title = name.value.decode("utf-8", "replace")
                self._x.XFree(name)
                return title
        except Exception:
            pass
        return ""

    def _attrs(self, wid: int):
        a = _XWindowAttributes()
        try:
            d = self._display()
            if self._x.XGetWindowAttributes(d, wid, ctypes.byref(a)):
                return a
        except Exception:
            pass
        return None

    def list_windows(self) -> list[dict]:
        """Mapped, reasonably sized X11 client windows with title, class and geometry."""
        with self.lock:
            try:
                out = subprocess.run(
                    ["xwininfo", "-root", "-tree"], env=self.env,
                    capture_output=True, text=True, timeout=4,
                ).stdout
            except Exception:
                return []
            rows: list[dict] = []
            seen_ids = set()
            for line in out.splitlines():
                m = re.match(
                    r'^\s+(0x[0-9a-f]+)\s+"([^"]*)":\s+\("([^"]*)"\s+"([^"]*)"\)\s+'
                    r'(\d+)x(\d+)\+(-?\d+)\+(-?\d+)\s+\+(-?\d+)\+(-?\d+)',
                    line,
                )
                if not m:
                    continue
                try:
                    wid = int(m.group(1), 16)
                except Exception:
                    continue
                if wid in seen_ids:
                    continue
                seen_ids.add(wid)
                title, instance, cls = m.group(2), m.group(3), m.group(4)
                w, h = int(m.group(5)), int(m.group(6))
                if w < 120 or h < 100:
                    continue
                low_cls = cls.lower()
                if not cls or low_cls in ("mutter-x11-frames", "brave") and w < 300:
                    continue
                if low_cls == "mutter-x11-frames":
                    continue
                attrs = self._attrs(wid)
                if attrs is None or attrs.map_state != 2:  # IsViewable
                    continue
                try:
                    d = self._display()
                    root = self._x.XDefaultRootWindow(d)
                    rx, ry = ctypes.c_int(0), ctypes.c_int(0)
                    child = ctypes.c_ulong(0)
                    self._x.XTranslateCoordinates(d, wid, root, 0, 0, ctypes.byref(rx), ctypes.byref(ry), ctypes.byref(child))
                    ax, ay = rx.value, ry.value
                except Exception:
                    ax, ay = int(m.group(9)), int(m.group(10))
                rows.append({
                    "id": wid, "title": title, "instance": instance, "cls": cls,
                    "x": ax, "y": ay, "w": attrs.width or w, "h": attrs.height or h,
                })
            rows.sort(key=lambda r: (r["w"] * r["h"]), reverse=True)
            return rows

    def window_info(self, wid: int) -> dict | None:
        for w in self.list_windows():
            if w["id"] == wid:
                return w
        return None

    def _app_matches(self, spec: dict, w: dict) -> bool:
        hints = [h.lower() for h in spec.get("class_hints") or []]
        cls = (w.get("cls") or "").lower()
        instance = (w.get("instance") or "").lower()
        if any(h and (h in cls or h in instance) for h in hints):
            return True
        # Generic .desktop apps: fall back to the display name in the title/class.
        name = re.sub(r"\s+", " ", str(spec.get("name") or "").strip().lower())
        if len(name) >= 3:
            name_h = name.replace(" ", "-")
            title = (w.get("title") or "").lower()
            if name in title or name in instance or name in cls or name_h in cls or name_h in instance:
                return True
        return False

    def window_stacking(self) -> list[int]:
        """Managed client windows from bottom to top of the X11 stacking order."""
        try:
            out = subprocess.run(
                ["xprop", "-root", "_NET_CLIENT_LIST_STACKING"], env=self.env,
                capture_output=True, text=True, timeout=3,
            ).stdout
            if "#" in out:
                return [int(tok.rstrip(","), 16) for tok in out.split("#", 1)[1].split() if tok.startswith("0x")]
        except Exception:
            pass
        return []

    def _window_meta(self, wid: int) -> dict:
        """Read modal/dialog flags for a client window."""
        meta = {"modal": False, "dialog": False, "transient_for": None}
        try:
            out = subprocess.run(
                ["xprop", "-id", hex(wid), "_NET_WM_STATE", "_NET_WM_WINDOW_TYPE", "WM_TRANSIENT_FOR"],
                env=self.env, capture_output=True, text=True, timeout=3,
            ).stdout
            if "_NET_WM_STATE_MODAL" in out:
                meta["modal"] = True
            if "_NET_WM_WINDOW_TYPE_DIALOG" in out:
                meta["dialog"] = True
            m = re.search(r"WM_TRANSIENT_FOR\(WINDOW\): window id # (0x[0-9a-fA-F]+)", out)
            if m:
                meta["transient_for"] = int(m.group(1), 16)
        except Exception:
            pass
        return meta

    def find_app_windows(self, spec: dict) -> list[dict]:
        rows = [w for w in self.list_windows() if self._app_matches(spec, w)]
        stack = self.window_stacking()
        order = {wid: i for i, wid in enumerate(stack)}
        # Topmost window first; dialogs/modals take precedence when they float above the app.
        rows.sort(key=lambda r: (order.get(r["id"], -1), 1 if (self._window_meta(r["id"]).get("modal") or self._window_meta(r["id"]).get("dialog")) else 0, r["w"] * r["h"]), reverse=True)
        return rows

    def find_app_window(self, spec: dict) -> dict | None:
        rows = self.find_app_windows(spec)
        return rows[0] if rows else None

    def resolve_active_window(self, spec: dict, current_wid: int | None) -> int | None:
        """Follow modal dialogs/popups that open as separate top-level windows of the same app."""
        rows = self.find_app_windows(spec)
        if not rows:
            return None
        ids = [r["id"] for r in rows]
        if current_wid in ids:
            # If a higher window (dialog or new top-level) of this app is above the current one, follow it.
            stack = self.window_stacking()
            order = {wid: i for i, wid in enumerate(stack)}
            cur_pos = order.get(current_wid, -1)
            above = [r for r in rows if r["id"] != current_wid and order.get(r["id"], -1) > cur_pos]
            if above:
                return above[0]["id"]
            return current_wid
        return ids[0]

    def _window_pid(self, wid: int) -> int | None:
        try:
            out = subprocess.run(["xprop", "-id", hex(wid), "_NET_WM_PID"], env=self.env, capture_output=True, text=True, timeout=3).stdout
            m = re.search(r"=\s*(\d+)", out)
            if m:
                return int(m.group(1))
        except Exception:
            pass
        return None

    def _send_wm_delete(self, wid: int) -> bool:
        try:
            d = self._display()
            wm_protocols = self._x.XInternAtom(d, b"WM_PROTOCOLS", 0)
            wm_delete = self._x.XInternAtom(d, b"WM_DELETE_WINDOW", 0)
            ev = _XEvent()
            ctypes.memset(ctypes.byref(ev), 0, ctypes.sizeof(ev))
            ev.xclient.type = 33  # ClientMessage
            ev.xclient.serial = 0
            ev.xclient.send_event = 1
            ev.xclient.display = ctypes.c_void_p(d)
            ev.xclient.window = wid
            ev.xclient.message_type = wm_protocols
            ev.xclient.format = 32
            ev.xclient.data.l[0] = int(wm_delete)
            ev.xclient.data.l[1] = 0
            self._x.XSendEvent(d, wid, 0, 0, ctypes.byref(ev))
            self._x.XFlush(d)
            self._x.XSync(d, 0)
            return True
        except Exception:
            return False

    def close_app(self, spec: dict, wait: float = 1.0) -> tuple[bool, str]:
        """Ask an app's X11 windows to close (graceful WM_DELETE_WINDOW, then SIGTERM/SIGKILL)."""
        name = spec.get("name") or "app"
        with self.lock:
            rows = self.find_app_windows(spec)
            if not rows:
                return True, f"{name} was not open."
            pids = set()
            for w in rows:
                pid = self._window_pid(w["id"])
                if pid and pid > 1 and pid != os.getpid():
                    pids.add(pid)
                self._send_wm_delete(w["id"])
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                if not self.find_app_windows(spec):
                    return True, f"Closed {name}."
                time.sleep(0.08)
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGTERM)
                except Exception:
                    pass
            time.sleep(0.35)
            if not self.find_app_windows(spec):
                return True, f"Closed {name}."
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass
            time.sleep(0.25)
            if not self.find_app_windows(spec):
                return True, f"Closed {name}."
            return False, f"Could not close {name}."

    # ---------- focus / launch ----------
    def focus_window(self, wid: int) -> bool:
        with self.lock:
            try:
                d = self._display()
                # Keep newly opened app windows fully on the visible desktop before focusing.
                attrs = self._attrs(wid)
                if attrs is not None:
                    ox, oy = self._origin(wid)
                    if ox < 0 or oy < 0:
                        self._x.XMoveWindow(d, wid, max(60, ox), max(70, oy))
                        self._x.XSync(d, 0)
                self._x.XRaiseWindow(d, wid)
                self._x.XSetInputFocus(d, wid, 2, 0)  # RevertToParent, CurrentTime
                self._x.XSync(d, 0)
                self._x.XFlush(d)
                time.sleep(0.05)
                return True
            except Exception:
                return False

    def launch_app(self, app: dict, timeout: float = 12.0) -> tuple[dict | None, str]:
        """Open (or focus) a desktop app window. Returns (window, error_message)."""
        with self.lock:
            existing = self.find_app_window(app)
            if existing:
                self.focus_window(existing["id"])
                return existing, ""
            before = {w["id"] for w in self.list_windows()}
            commands = []
            if app.get("command"):
                cmd = list(app["command"])
                if app.get("key") == "text-editor":
                    # Open an empty scratch file so the user's previous editor session/files are never touched.
                    scratch = Path("/tmp/opencode/basejump_scratch.txt")
                    try:
                        scratch.parent.mkdir(parents=True, exist_ok=True)
                        scratch.write_text("")
                        cmd += ["--ignore-session", str(scratch)]
                    except Exception:
                        pass
                commands.append(cmd)
            if app.get("fallback_command"):
                commands.append(app["fallback_command"])
            if not commands:
                return None, f"No launch command configured for {app.get('name')}"
            proc = None
            last_err = ""
            for cmd in commands:
                exe = cmd[0]
                if "/" not in exe:
                    # resolve via PATH in desktop env
                    import shutil
                    if not shutil.which(exe, path=self.env.get("PATH")):
                        last_err = f"{exe} not installed"
                        continue
                elif not Path(exe).exists():
                    last_err = f"{exe} not found"
                    continue
                try:
                    proc = subprocess.Popen(
                        cmd, env=self.env, stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    last_err = ""
                    break
                except Exception as exc:
                    last_err = str(exc)[:160]
            if proc is None:
                return None, last_err or "Could not launch app"
            deadline = time.monotonic() + timeout
            spec_hints = [h.lower() for h in app.get("class_hints") or []]
            while time.monotonic() < deadline:
                rows = self.list_windows()
                # Prefer a window matching app class hints, including a newly created one.
                by_hint = [w for w in rows if any(h in (w["cls"] or "").lower() or h in (w["instance"] or "").lower() for h in spec_hints)]
                new_any = [w for w in rows if w["id"] not in before and (w.get("cls") or "")]
                pick = None
                if by_hint:
                    new_hint = [w for w in by_hint if w["id"] not in before]
                    pick = max(new_hint or by_hint, key=lambda r: r["w"] * r["h"])
                elif new_any:
                    pick = max(new_any, key=lambda r: r["w"] * r["h"])
                if pick and pick.get("title"):
                    title_low = str(pick.get("title") or "").strip().lower()
                    if title_low in ("loading…", "loading...", "loading"):
                        time.sleep(0.18)
                        continue
                    self.focus_window(pick["id"])
                    return pick, ""
                time.sleep(0.22)
            return None, f"{app.get('name')} window did not appear within {int(timeout)}s"

    # ---------- capture / input ----------
    def capture_window(self, wid: int, quality: int = 72) -> tuple[bytes | None, int, int]:
        with self.lock:
            try:
                d = self._display()
                attrs = self._attrs(wid)
                if attrs is None or attrs.width < 2 or attrs.height < 2:
                    return None, 0, 0
                w, h = attrs.width, attrs.height
                p = self._x.XGetImage(d, wid, 0, 0, w, h, 0xFFFFFFFF, 2)  # AllPlanes, ZPixmap
                if not p:
                    return None, 0, 0
                try:
                    im = p.contents
                    if not im.data:
                        return None, 0, 0
                    raw = ctypes.string_at(im.data, im.bytes_per_line * im.height)
                    if im.bits_per_pixel == 32:
                        mode = "BGRX"
                    elif im.bits_per_pixel == 24:
                        mode = "BGR"
                    else:
                        mode = "BGRX"
                    img = Image.frombuffer("RGB", (im.width, im.height), raw, "raw", mode, im.bytes_per_line, 1)
                    if img.mode != "RGB":
                        img = img.convert("RGB")
                finally:
                    self._x.XDestroyImage(p)
                bio = io.BytesIO()
                img.save(bio, format="JPEG", quality=quality)
                return bio.getvalue(), w, h
            except Exception:
                return None, 0, 0

    def _origin(self, wid: int) -> tuple[int, int]:
        d = self._display()
        root = self._x.XDefaultRootWindow(d)
        rx, ry = ctypes.c_int(0), ctypes.c_int(0)
        child = ctypes.c_ulong(0)
        self._x.XTranslateCoordinates(d, wid, root, 0, 0, ctypes.byref(rx), ctypes.byref(ry), ctypes.byref(child))
        return rx.value, ry.value

    def _keycode(self, d, keysym_name: str) -> int:
        ks = self._x.XStringToKeysym(keysym_name.encode())
        if not ks:
            return 0
        return int(self._x.XKeysymToKeycode(d, ks))

    def _press(self, d, keysym_name: str, shift: bool = False):
        kc = self._keycode(d, keysym_name)
        if not kc:
            return
        shift_kc = self._keycode(d, "Shift_L") if shift else 0
        if shift and shift_kc:
            self._t.XTestFakeKeyEvent(d, shift_kc, 1, 0)
        self._t.XTestFakeKeyEvent(d, kc, 1, 0)
        self._t.XTestFakeKeyEvent(d, kc, 0, 0)
        if shift and shift_kc:
            self._t.XTestFakeKeyEvent(d, shift_kc, 0, 0)

    def _type_text(self, d, text: str):
        # Normalize common Unicode punctuation XTest keysyms cannot type directly.
        repl = {"—": "-", "–": "-", "’": "'", "‘": "'", "“": '"', "”": '"', "…": "...", "•": "*", "×": "*", "÷": "/"}
        for ch in str(text):
            ch = repl.get(ch, ch)
            if ch == "\r":
                continue
            if ch in _SHIFTED_CHARS:
                self._press(d, _SHIFTED_CHARS[ch], shift=True)
            elif ch.isalpha() and ch.isupper():
                self._press(d, ch.lower(), shift=True)
            elif ch.isascii() and (ch.islower() or ch.isdigit()):
                self._press(d, ch)
            elif ch in _UNSHIFTED_NAMES:
                self._press(d, _UNSHIFTED_NAMES[ch])
            elif ord(ch) > 127:
                # Best-effort ASCII fallback for characters without a keysym mapping.
                try:
                    norm = __import__("unicodedata").normalize("NFKD", ch).encode("ascii", "ignore").decode("ascii")
                except Exception:
                    norm = ""
                for c in norm:
                    if c in _UNSHIFTED_NAMES:
                        self._press(d, _UNSHIFTED_NAMES[c])
                    elif c.isupper():
                        self._press(d, c.lower(), shift=True)
                    elif c.strip():
                        self._press(d, c)
            self._x.XFlush(d)
        self._x.XSync(d, 0)

    def _key_combo(self, d, raw_key: str):
        raw = str(raw_key or "").strip()
        if not raw:
            return
        if "+" in raw:
            parts = [p.strip() for p in raw.split("+") if p.strip()]
        else:
            parts = [raw]
        mapped = []
        for part in parts:
            low = part.lower()
            if low in _KEY_ALIASES:
                mapped.append(_KEY_ALIASES[low])
            elif part in _UNSHIFTED_NAMES:
                mapped.append(_UNSHIFTED_NAMES[part])
            elif len(part) == 1 and part.isalpha():
                mapped.append(part.lower())
            else:
                mapped.append(part)
        codes = []
        for name in mapped:
            if name == "Shift_L" or name == "Control_L" or name == "Alt_L" or name == "Super_L":
                codes.append(self._keycode(d, name))
            else:
                kc = self._keycode(d, name)
                if not kc and len(name) == 1:
                    kc = self._keycode(d, name.lower())
                codes.append(kc)
        for kc in codes:
            if kc:
                self._t.XTestFakeKeyEvent(d, kc, 1, 0)
        for kc in reversed(codes):
            if kc:
                self._t.XTestFakeKeyEvent(d, kc, 0, 0)
        self._x.XSync(d, 0)

    def _move_pointer(self, d, x: int, y: int):
        """Move the real X11 pointer; slow mode visibly glides so cursor motion is easy to follow."""
        speed = str(getattr(self, "mouse_speed", "normal") or "normal").lower()
        if speed == "fast":
            self._t.XTestFakeMotionEvent(d, 0, x, y, 0)
            self._x.XSync(d, 0)
            self._last_xy = (x, y)
            return
        start = self._last_xy
        if start is None:
            start = (max(0, x - 160), max(0, y - 90)) if speed == "slow" else (x, y)
        sx, sy = start
        steps, delay = (18, 0.018) if speed == "slow" else (5, 0.006)
        if sx == x and sy == y:
            steps = 1
        for i in range(1, steps + 1):
            mx = int(round(sx + (x - sx) * i / steps))
            my = int(round(sy + (y - sy) * i / steps))
            self._t.XTestFakeMotionEvent(d, 0, mx, my, 0)
            self._x.XSync(d, 0)
            if delay and i < steps:
                time.sleep(delay)
        self._last_xy = (x, y)

    def execute_action(self, wid: int, action: dict) -> str:
        """Execute a planner action inside an X11 window with real XTest input."""
        atype = str(action.get("type") or "").lower()
        with self.lock:
            try:
                d = self._display()
                self.focus_window(wid)
                ox, oy = self._origin(wid)

                def pt(kx="x", ky="y"):
                    return ox + int(round(float(action.get(kx, 0)))), oy + int(round(float(action.get(ky, 0))))

                if atype == "click":
                    x, y = pt()
                    self._move_pointer(d, x, y)
                    btn = {"left": 1, "middle": 2, "right": 3}.get(str(action.get("button") or "left"), 1)
                    self._t.XTestFakeButtonEvent(d, btn, 1, 0)
                    self._t.XTestFakeButtonEvent(d, btn, 0, 0)
                    self._x.XSync(d, 0)
                    time.sleep(0.16)
                    return f"Clicked at ({int(action.get('x', 0))}, {int(action.get('y', 0))})."
                if atype == "double_click":
                    x, y = pt()
                    self._move_pointer(d, x, y)
                    for _ in range(2):
                        self._t.XTestFakeButtonEvent(d, 1, 1, 0)
                        self._t.XTestFakeButtonEvent(d, 1, 0, 0)
                        self._x.XFlush(d)
                        time.sleep(0.08)
                    self._x.XSync(d, 0)
                    time.sleep(0.18)
                    return f"Double-clicked at ({int(action.get('x', 0))}, {int(action.get('y', 0))})."
                if atype == "right_click":
                    x, y = pt()
                    self._move_pointer(d, x, y)
                    self._t.XTestFakeButtonEvent(d, 3, 1, 0)
                    self._t.XTestFakeButtonEvent(d, 3, 0, 0)
                    self._x.XSync(d, 0)
                    time.sleep(0.16)
                    return f"Right-clicked at ({int(action.get('x', 0))}, {int(action.get('y', 0))})."
                if atype == "move":
                    x, y = pt()
                    self._move_pointer(d, x, y)
                    return f"Moved mouse to ({int(action.get('x', 0))}, {int(action.get('y', 0))})."
                if atype == "drag":
                    x1, y1 = ox + int(action.get("x1", 0)), oy + int(action.get("y1", 0))
                    x2, y2 = ox + int(action.get("x2", 0)), oy + int(action.get("y2", 0))
                    self._move_pointer(d, x1, y1)
                    self._t.XTestFakeButtonEvent(d, 1, 1, 0)
                    for i in range(1, 13):
                        self._t.XTestFakeMotionEvent(d, 0, x1 + (x2 - x1) * i // 12, y1 + (y2 - y1) * i // 12, 0)
                        time.sleep(0.012)
                    self._t.XTestFakeButtonEvent(d, 1, 0, 0)
                    self._x.XSync(d, 0)
                    time.sleep(0.16)
                    return f"Dragged from ({action.get('x1')}, {action.get('y1')}) to ({action.get('x2')}, {action.get('y2')})."
                if atype == "scroll":
                    x, y = ox + int(action.get("x", 600)), oy + int(action.get("y", 380))
                    dy = float(action.get("dy", 400))
                    self._t.XTestFakeMotionEvent(d, 0, x, y, 0)
                    btn = 5 if dy >= 0 else 4
                    clicks = max(1, min(10, int(round(abs(dy) / 100.0)) or 1))
                    for _ in range(clicks):
                        self._t.XTestFakeButtonEvent(d, btn, 1, 0)
                        self._t.XTestFakeButtonEvent(d, btn, 0, 0)
                        self._x.XFlush(d)
                        time.sleep(0.03)
                    self._x.XSync(d, 0)
                    return f"Scrolled {'down' if dy >= 0 else 'up'} {abs(int(dy))} px at ({action.get('x', 600)}, {action.get('y', 380)})."
                if atype == "type":
                    text = str(action.get("text") or "")
                    self._type_text(d, text)
                    # GTK/XWayland needs a moment to process XTest keys and repaint before capture.
                    time.sleep(0.36)
                    return f'Typed "{text[:80]}".'
                if atype == "key":
                    self._key_combo(d, str(action.get("key") or ""))
                    time.sleep(0.24)
                    return f"Pressed {action.get('key')}."
                if atype == "wait":
                    ms = max(50, min(15000, int(action.get("ms", 600))))
                    time.sleep(ms / 1000.0)
                    return f"Waited {ms} ms."
                if atype in ("navigate", "go_back", "reload"):
                    return f"Error: {atype} is a browser action; this is a native desktop app window."
                return f"Error: unknown desktop action type '{atype}'."
            except Exception as exc:
                msg = str(exc).splitlines()[0][:180] if str(exc) else exc.__class__.__name__
                return f"Error executing desktop {atype}: {msg}"

    def find_browser_window(self) -> dict | None:
        """Locate the dedicated Skydive/Basejump Brave window on X11 (for focus/browser mode)."""
        rows = self.list_windows()
        for w in rows:
            cls = (w.get("cls") or "").lower()
            title = (w.get("title") or "").lower()
            if "brave" in cls and ("skydive" in title or "basejump" in title or " - brave" in title or "lab" in title):
                return w
        for w in rows:
            if "brave" in (w.get("cls") or "").lower() and w["w"] >= 800:
                return w
        return None
