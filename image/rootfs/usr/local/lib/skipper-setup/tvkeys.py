#!/usr/bin/env python3
"""the keyboard on the tv, for signing in (skipper-keys.service, in the desktop session).

the phone moves the tv's pointer (tvpointer.py); this is what it clicks on. it sits over the bottom of the full-screen
browser, below google's own form, and hands each key to skipper_setup.py on this box, which puts it in the page. nothing
typed is kept, logged or sent anywhere else. it asks the setup when to show, and leaves when the sign-in is over.
  python3 tvkeys.py [http://127.0.0.1:80]
"""
import json
import queue
import sys
import threading
import time
import urllib.error
import urllib.request

LETTERS = ["1234567890", "qwertyuiop-", "asdfghjkl@_", "zxcvbnm."]
SYMBOLS = ["1234567890", "!#$%^&*()=-", "+/\\|~`'\":;_", "?,<>[]{}€£@"]
WIDE = {".com": 2, "space": 6, "Hide": 2, "Next": 2}      # in columns, of 11
GONE_S = 10                # the setup page's server is closed: so is this


def rows(shift, symbols):
    """the keys, as (what it says, what it does): ("text", x), ("key", name) or ("do", what)."""
    def key(c):
        c = c.upper() if shift and not symbols else c
        return c, ("text", c)
    out = [[key(c) for c in line] for line in (SYMBOLS if symbols else LETTERS)]
    out[0].append(("⌫", ("key", "Backspace")))
    if not symbols:
        out[3] = [("Shift", ("do", "shift")), *out[3], (".com", ("text", ".com"))]
    out.append([("abc" if symbols else "#+=", ("do", "symbols")), ("space", ("text", " ")), ("Hide", ("do", "hide")),
                ("Next", ("key", "Enter"))])
    return out


def main(base="http://127.0.0.1:80"):
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("GtkLayerShell", "0.1")
    from gi.repository import Gdk, GLib, Gtk, GtkLayerShell

    def ask(path, body):
        r = urllib.request.Request(base + path, json.dumps(body).encode(),
                                   {"Content-Type": "application/json", "X-Skipper": "1"})
        return json.loads(urllib.request.urlopen(r, timeout=10).read())

    display = Gdk.Display.get_default()
    if display is None or display.get_n_monitors() == 0:
        print("keys: no screen yet", file=sys.stderr)
        return 1                     # systemd tries again
    mon = display.get_monitor(0)
    px = mon.get_geometry().height / 1080

    win = Gtk.Window()
    GtkLayerShell.init_for_window(win)
    GtkLayerShell.set_layer(win, GtkLayerShell.Layer.OVERLAY)
    GtkLayerShell.set_monitor(win, mon)
    GtkLayerShell.set_anchor(win, GtkLayerShell.Edge.BOTTOM, True)
    GtkLayerShell.set_margin(win, GtkLayerShell.Edge.BOTTOM, round(14 * px))
    win.set_app_paintable(True)
    rgba = win.get_screen().get_rgba_visual()
    if rgba:
        win.set_visual(rgba)
    css = Gtk.CssProvider()
    css.load_from_data(("""
        window { background: transparent; }
        #keys { background: #161614; border: %(line)dpx solid #34332f; border-radius: %(round)dpx; padding: %(pad)dpx; }
        button { background: #2b2b28; background-image: none; color: #f6f4ee; border: none; box-shadow: none; text-shadow: none;
          border-radius: %(inner)dpx; font-family: Inter, sans-serif; font-weight: 500; font-size: %(text)dpx;
          padding: 0; min-height: %(key)dpx; min-width: %(wide)dpx; outline: none; }
        button.other { background: #1f1f1d; color: #b5b3aa; font-size: %(small)dpx; }
        button.on { color: #ff7a33; }
        button:hover { background: #55534c; color: #ffffff; }
        button.next { background: #ff7a33; color: #1d0d03; font-weight: 600; }
        button.next:hover { background: #ff9a62; color: #1d0d03; }
        """ % {k: max(1, round(v * px)) for k, v in
               {"line": 1, "round": 22, "pad": 12, "inner": 11, "text": 27, "small": 21, "key": 52, "wide": 84}.items()}).encode())
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    state = {"shift": False, "symbols": False, "for": None, "hid": None}
    todo = queue.Queue()             # one at a time, so letters arrive in the order they were clicked
    ticks = threading.Event()        # the pointer is on another key: the phone buzzes
    grid = Gtk.Grid(row_spacing=round(7 * px), column_spacing=round(7 * px), column_homogeneous=True)
    grid.set_name("keys")
    win.add(grid)

    def draw():
        for c in grid.get_children():
            grid.remove(c)
        for y, line in enumerate(rows(state["shift"], state["symbols"])):
            x = 0
            for name, act in line:
                b = Gtk.Button(label=name)
                b.set_can_focus(False)
                cls, span = b.get_style_context(), WIDE.get(name, 1)
                if len(name) > 1 or act[0] != "text":
                    cls.add_class("next" if name == "Next" else "other")
                if name == "Shift" and state["shift"]:
                    cls.add_class("on")
                b.connect("clicked", press, act)
                b.connect("enter-notify-event", lambda *_: ticks.set())
                grid.attach(b, x, y, span, 1)
                x += span
        grid.show_all()

    def press(_, act):
        kind, what = act
        if kind != "do":
            todo.put({kind: what})
            if not (kind == "text" and state["shift"] and what.isalpha()):
                return
            state["shift"] = False           # one capital, like on a phone
        elif what == "hide":
            state["hid"] = state["for"]
            win.hide()
            return
        else:
            state[what] = not state[what]
        GLib.idle_add(draw)                  # not while the clicked key is still busy

    def typist():
        while True:
            try:
                ask("/api/tvkey", todo.get())
            except (OSError, ValueError) as e:
                print("keys: a key didn't reach the page:", type(e).__name__, file=sys.stderr)

    def ticker():
        while ticks.wait():
            ticks.clear()
            try:
                ask("/api/keys", {"over": True})
            except (OSError, ValueError):
                pass                         # only a buzz

    def show_for(what):
        if what != state["for"]:             # another box to type in
            state.update({"for": what, "hid": None, "shift": False, "symbols": False})
            draw()
        if what and what != state["hid"]:
            win.show_all()
        else:
            win.hide()

    def watch():
        heard = time.monotonic()
        while True:
            try:
                r = ask("/api/keys", {})
                if r.get("over"):
                    break
                heard = time.monotonic()
                GLib.idle_add(show_for, r.get("for"))
            except (OSError, ValueError):
                if time.monotonic() - heard > GONE_S:
                    break
            time.sleep(0.4)
        GLib.idle_add(Gtk.main_quit)

    for f in (typist, ticker, watch):
        threading.Thread(target=f, daemon=True).start()
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:2]))
