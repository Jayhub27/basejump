#!/usr/bin/env python3
"""Transparent, click-through screen overlay for Basejump annotations.

Runs as a small X11 GTK/Cairo helper process. Reads newline-delimited JSON on stdin:
  {"cmd":"show","elements":[...],"fg":"#eaf3ff","bg":"#0b1020","duration_ms":8000}
  {"cmd":"clear"}
  {"cmd":"quit"}

Elements are in screen pixels:
  {"kind":"text","text":"Click here","x":640,"y":90,"color":"#eaf3ff","size":18}
  {"kind":"circle","x":400,"y":300,"radius":48,"color":"#ffd574","text":"Search"}
  {"kind":"box","x":400,"y":300,"w":160,"h":48,"color":"#4f8dff"}
  {"kind":"arrow","x1":300,"y1":200,"x2":400,"y2":300,"color":"#4f8dff"}
  {"kind":"line","x1":300,"y1":200,"x2":400,"y2":300,"color":"#4f8dff"}
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import sys
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402
import cairo  # noqa: E402

STATE = {"elements": [], "fg": "#eaf3ff", "bg": "#0b1020"}
HIDE_SOURCE = None
WIN = None


def parse_color(value, fallback=(0.29, 0.55, 1.0, 1.0)):
    s = str(value or "").strip()
    if s.startswith("#"):
        h = s[1:]
        if len(h) == 3:
            h = "".join(ch * 2 for ch in h)
        if len(h) in (6, 8):
            try:
                r = int(h[0:2], 16) / 255.0
                g = int(h[2:4], 16) / 255.0
                b = int(h[4:6], 16) / 255.0
                a = int(h[6:8], 16) / 255.0 if len(h) == 8 else 1.0
                return (r, g, b, a)
            except Exception:
                pass
    return fallback


def rounded_rect(cr, x, y, w, h, r):
    r = min(r, w / 2.0, h / 2.0)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def wrap_text(text, max_chars=54):
    text = str(text or "").replace("\r", " ").strip()
    lines = []
    for para in text.split("\n"):
        words = para.split()
        if not words:
            lines.append("")
            continue
        cur = ""
        for word in words:
            cand = (cur + " " + word).strip()
            if len(cand) <= max_chars or not cur:
                cur = cand
            else:
                lines.append(cur)
                cur = word
        if cur:
            lines.append(cur)
    return lines[:5] or [""]


def draw_label(cr, text, x, y, fg, bg, size=18, centered=True, max_chars=54):
    lines = wrap_text(text, max_chars)
    if not lines:
        return
    pad_x, pad_y = 14, 10
    line_h = size * 1.32
    max_w = max((len(ln) for ln in lines), default=1)
    box_w = max(80, min(780, max_w * size * 0.56 + pad_x * 2))
    box_h = line_h * len(lines) + pad_y * 2
    bx = x - box_w / 2 if centered else x
    by = y - box_h / 2 if centered else y
    # keep on screen
    bx = max(12, min(bx, (WIN.get_allocated_width() if WIN else 1920) - box_w - 12))
    by = max(12, min(by, (WIN.get_allocated_height() if WIN else 1080) - box_h - 12))

    rounded_rect(cr, bx, by, box_w, box_h, 14)
    cr.set_source_rgba(bg[0], bg[1], bg[2], 0.92)
    cr.fill_preserve()
    cr.set_source_rgba(1, 1, 1, 0.22)
    cr.set_line_width(1.5)
    cr.stroke()

    cr.select_font_face("Inter", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    cr.set_font_size(size)
    cr.set_source_rgba(fg[0], fg[1], fg[2], 1.0)
    for i, ln in enumerate(lines):
        ext = cr.text_extents(ln)
        tx = bx + (box_w - ext.width) / 2 if centered else bx + pad_x
        ty = by + pad_y + size + i * line_h
        cr.move_to(tx, ty)
        cr.show_text(ln)


def draw_elements(cr, elements, fg_hex, bg_hex):
    fg = parse_color(fg_hex, (0.92, 0.95, 1.0, 1.0))
    bg = parse_color(bg_hex, (0.04, 0.06, 0.13, 1.0))
    screen_w = WIN.get_allocated_width() if WIN else 1920
    for el in elements or []:
        if not isinstance(el, dict):
            continue
        kind = str(el.get("kind") or ("text" if el.get("text") else "")).lower()
        color = parse_color(el.get("color") or "#4f8dff", (0.31, 0.55, 1.0, 1.0))
        try:
            x = float(el.get("x", screen_w / 2))
            y = float(el.get("y", 80))
        except Exception:
            x, y = screen_w / 2, 80
        if kind in ("circle", "ellipse"):
            r = max(8.0, min(600.0, float(el.get("radius", el.get("r", 48)))))
            cr.set_line_width(14)
            cr.set_source_rgba(color[0], color[1], color[2], 0.22)
            cr.arc(x, y, r + 6, 0, 2 * math.pi)
            cr.stroke()
            cr.set_line_width(4)
            cr.set_source_rgba(color[0], color[1], color[2], 0.98)
            cr.arc(x, y, r, 0, 2 * math.pi)
            cr.stroke()
            if el.get("text"):
                draw_label(cr, el.get("text"), x, min((WIN.get_allocated_height() if WIN else 1080) - 80, y + r + 36),
                           fg, bg, size=15, centered=True, max_chars=40)
        elif kind in ("box", "rect", "rectangle"):
            w = max(8.0, min(1200.0, float(el.get("w", el.get("width", 140)))))
            h = max(8.0, min(900.0, float(el.get("h", el.get("height", 52)))))
            rounded_rect(cr, x - w / 2, y - h / 2, w, h, 10)
            cr.set_line_width(4)
            cr.set_source_rgba(color[0], color[1], color[2], 0.98)
            cr.stroke()
            if el.get("text"):
                draw_label(cr, el.get("text"), x, min((WIN.get_allocated_height() if WIN else 1080) - 80, y + h / 2 + 32),
                           fg, bg, size=15, centered=True, max_chars=40)
        elif kind in ("arrow", "line"):
            x1 = float(el.get("x1", x - 60))
            y1 = float(el.get("y1", y - 40))
            x2 = float(el.get("x2", x))
            y2 = float(el.get("y2", y))
            cr.set_line_width(4)
            cr.set_source_rgba(color[0], color[1], color[2], 0.98)
            cr.move_to(x1, y1)
            cr.line_to(x2, y2)
            cr.stroke()
            if kind == "arrow":
                ang = math.atan2(y2 - y1, x2 - x1)
                head = 16
                cr.move_to(x2, y2)
                cr.line_to(x2 - head * math.cos(ang - 0.45), y2 - head * math.sin(ang - 0.45))
                cr.line_to(x2 - head * math.cos(ang + 0.45), y2 - head * math.sin(ang + 0.45))
                cr.close_path()
                cr.fill()
            if el.get("text"):
                draw_label(cr, el.get("text"), (x1 + x2) / 2, max(60, min(y1, y2) - 34),
                           fg, bg, size=15, centered=True, max_chars=40)
        else:
            # text banner / label
            size = max(12, min(34, int(el.get("size", 18))))
            has_xy = "x" in el and "y" in el
            if has_xy:
                draw_label(cr, el.get("text") or "", x, y, fg, bg, size=size, centered=True)
            else:
                draw_label(cr, el.get("text") or "", screen_w / 2, 70, fg, bg, size=size, centered=True)


def make_clickthrough(widget):
    """Remove the overlay window's input region so clicks pass through to apps below."""
    try:
        gdk_win = widget.get_window()
        if gdk_win is None:
            return
        xid = int(gdk_win.get_xid())
        x11 = ctypes.cdll.LoadLibrary("libX11.so.6")
        xfixes = ctypes.cdll.LoadLibrary("libXfixes.so.3")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        xfixes.XFixesCreateRegion.restype = ctypes.c_ulong
        xfixes.XFixesCreateRegion.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
        xfixes.XFixesSetWindowShapeRegion.restype = ctypes.c_int
        xfixes.XFixesSetWindowShapeRegion.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong,
        ]
        xfixes.XFixesDestroyRegion.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        dpy = x11.XOpenDisplay(os.environ.get("DISPLAY", ":0").encode())
        if not dpy:
            return
        region = xfixes.XFixesCreateRegion(dpy, None, 0)
        # ShapeInput = 2: empty region => clicks pass through to windows underneath.
        xfixes.XFixesSetWindowShapeRegion(dpy, xid, 2, 0, 0, region)
        xfixes.XFixesDestroyRegion(dpy, region)
        x11.XSync(dpy, 0)
        x11.XCloseDisplay(dpy)
    except Exception:
        pass


def on_draw(widget, cr):
    cr.set_operator(cairo.OPERATOR_CLEAR)
    cr.paint()
    cr.set_operator(cairo.OPERATOR_OVER)
    if STATE["elements"]:
        try:
            draw_elements(cr, STATE["elements"], STATE["fg"], STATE["bg"])
        except Exception:
            pass
    return False


def do_clear():
    global HIDE_SOURCE
    STATE["elements"] = []
    if WIN is not None:
        WIN.hide()
    HIDE_SOURCE = None
    return False


def clear_overlay():
    global HIDE_SOURCE
    if HIDE_SOURCE is not None:
        try:
            GLib.source_remove(HIDE_SOURCE)
        except Exception:
            pass
        HIDE_SOURCE = None
    do_clear()


def handle_command(obj):
    global HIDE_SOURCE
    if not isinstance(obj, dict):
        return False
    cmd = str(obj.get("cmd") or "").lower()
    if cmd == "quit":
        Gtk.main_quit()
        return False
    if cmd == "clear":
        clear_overlay()
        return False
    if cmd == "show":
        elements = obj.get("elements")
        if not isinstance(elements, list) or not elements:
            clear_overlay()
            return False
        STATE["elements"] = elements
        STATE["fg"] = str(obj.get("fg") or "#eaf3ff")
        STATE["bg"] = str(obj.get("bg") or "#0b1020")
        screen = WIN.get_screen()
        w, h = screen.get_width(), screen.get_height()
        WIN.set_default_size(w, h)
        WIN.resize(w, h)
        WIN.move(0, 0)
        WIN.show_all()
        WIN.queue_draw()
        GLib.idle_add(lambda: (make_clickthrough(WIN), False)[1])
        if HIDE_SOURCE is not None:
            try:
                GLib.source_remove(HIDE_SOURCE)
            except Exception:
                pass
        duration = max(1000, min(60000, int(obj.get("duration_ms") or 8000)))
        HIDE_SOURCE = GLib.timeout_add(duration, do_clear)
    return False


def stdin_reader():
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            GLib.idle_add(handle_command, obj)
    except Exception:
        pass
    try:
        GLib.idle_add(Gtk.main_quit)
    except Exception:
        pass


def main():
    global WIN
    win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
    WIN = win
    try:
        win.set_title("Basejump Overlay")
    except Exception:
        pass
    win.set_decorated(False)
    win.set_app_paintable(True)
    win.set_skip_taskbar_hint(True)
    win.set_skip_pager_hint(True)
    win.set_accept_focus(False)
    win.set_focus_on_map(False)
    win.set_keep_above(True)
    try:
        win.set_type_hint(Gdk.WindowTypeHint.UTILITY)
    except Exception:
        pass
    screen = win.get_screen()
    visual = screen.get_rgba_visual()
    if visual is not None:
        win.set_visual(visual)
    win.set_default_size(screen.get_width(), screen.get_height())
    win.connect("draw", on_draw)
    win.realize()
    win.hide()
    threading.Thread(target=stdin_reader, daemon=True).start()
    try:
        print("READY", flush=True)
    except Exception:
        pass
    Gtk.main()


if __name__ == "__main__":
    main()
