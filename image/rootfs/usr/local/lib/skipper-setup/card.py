#!/usr/bin/env python3
"""the small card in the corner of the tv: a few words, sometimes a qr code (skipper-card.service, in the desktop session).

skipper_setup.py decides what it says and when, writes it to /run/skipper/card.json ({"title", "lines", "url"}, no url = no
code; "step": which of the four setup steps this is, if it is one) and starts or stops this. it sits above the full-screen browser, in the bottom-right corner, and takes no keyboard focus.
  python3 card.py [FILE]
"""
import json
import signal
import sys


def main(path="/run/skipper/card.json"):
    try:
        with open(path) as f:
            card = json.load(f)
    except FileNotFoundError:
        return 0                     # taken down again before we got here

    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkPixbuf", "2.0")
    gi.require_version("GtkLayerShell", "0.1")
    import qrcode
    from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, GtkLayerShell

    display = Gdk.Display.get_default()
    if display is None or display.get_n_monitors() == 0:
        print("card: no screen yet", file=sys.stderr)
        return 1                     # systemd tries again
    mon = display.get_monitor(0)
    H = mon.get_geometry().height

    m = []
    if card["url"]:
        q = qrcode.QRCode(border=0)
        q.add_data(card["url"])
        m = q.get_matrix()

    win = Gtk.Window()
    GtkLayerShell.init_for_window(win)
    GtkLayerShell.set_layer(win, GtkLayerShell.Layer.OVERLAY)
    GtkLayerShell.set_monitor(win, mon)
    for edge in (GtkLayerShell.Edge.BOTTOM, GtkLayerShell.Edge.RIGHT):
        GtkLayerShell.set_anchor(win, edge, True)
        GtkLayerShell.set_margin(win, edge, int(H * 0.045))

    # the look of the setup screens and the remote: near black, one orange. the window itself is see-through, for the
    # round corners and the fade
    win.set_app_paintable(True)
    rgba = win.get_screen().get_rgba_visual()
    if rgba:
        win.set_visual(rgba)
    px = H / 1080
    css = Gtk.CssProvider()
    css.load_from_data(("""
        window { background: transparent; }
        #card { background: #161614; border: %(line)dpx solid #34332f; border-radius: %(round)dpx; }
        #code { background: #ffffff; border-radius: %(inner)dpx; }
        label { color: #b5b3aa; font-family: Inter, sans-serif; font-size: %(text)dpx; }
        label.title { color: #f6f4ee; font-weight: 600; font-size: %(title)dpx; }
        label.step { color: #ff7a33; font-weight: 600; font-size: %(step)dpx; }
        """ % {k: max(1, round(v * px)) for k, v in
               {"line": 1, "round": 22, "inner": 12, "text": 24, "title": 29, "step": 22}.items()}).encode())
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=round(5 * px))
    text.set_valign(Gtk.Align.CENTER)

    def add(line, cls=None):
        label = Gtk.Label(label=line, xalign=0)
        if cls:
            label.get_style_context().add_class(cls)
        text.pack_start(label, False, False, 0)
    if card.get("step"):
        add(f"Step {card['step']} of 4", "step")
    add(card["title"], "title")
    for line in card["lines"]:
        add(line)

    row = Gtk.Box(spacing=round(24 * px))
    row.set_name("card")
    text.set_property("margin", round(18 * px))
    text.set_margin_start(round((0 if m else 24) * px))
    text.set_margin_end(round(28 * px))
    if m:
        # whole pixels per square, or phones have a harder time with it. as big as the old card's: it's read from a couch
        cell = max(3, int(H * 0.2) // len(m))
        side = cell * len(m)
        rgb = b"".join(b"".join((b"\0" if on else b"\xff") * (3 * cell) for on in line) * cell for line in m)
        code = Gtk.Image.new_from_pixbuf(GdkPixbuf.Pixbuf.new_from_bytes(
            GLib.Bytes.new(rgb), GdkPixbuf.Colorspace.RGB, False, 8, side, side, side * 3))   # no pycairo needed
        code.set_property("margin", 4 * cell)          # the white edge a code needs around it on a dark card
        tile = Gtk.EventBox()
        tile.set_name("code")
        tile.add(code)
        tile.set_valign(Gtk.Align.CENTER)
        tile.set_property("margin", round(12 * px))
        tile.set_margin_end(0)
        row.pack_start(tile, False, False, 0)
    row.pack_start(text, False, False, 0)
    win.add(row)
    row.set_opacity(0)
    win.show_all()

    def fade(to, then=None, ms=350):
        t0, start = GLib.get_monotonic_time(), row.get_opacity()

        def step():
            x = min(1.0, (GLib.get_monotonic_time() - t0) / 1000 / ms)
            row.set_opacity(start + (to - start) * x)
            if x == 1.0 and then:
                then()
            return x < 1.0
        GLib.timeout_add(33, step)
    fade(1.0)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, lambda: fade(0.0, Gtk.main_quit))
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:2]))
