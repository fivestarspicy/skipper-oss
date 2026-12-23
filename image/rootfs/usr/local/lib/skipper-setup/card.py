#!/usr/bin/env python3
"""the small card in the corner of the tv: a qr code and a few words (skipper-card.service, in the desktop session).

skipper_setup.py decides what it says and when, writes it to /run/skipper/card.json ({"title", "lines", "url"}, no url = no code) and
starts or stops this. it sits above the full-screen browser, in the bottom-right corner, and takes no keyboard focus.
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

    css = Gtk.CssProvider()
    css.load_from_data(("""
        window { background: #ffffff; }
        label { color: #3c3b37; font-family: Inter, sans-serif; font-size: %dpx; }
        label.title { color: #151515; font-weight: bold; font-size: %dpx; }
        """ % (H * 0.022, H * 0.032)).encode())
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=int(H * 0.006))
    text.set_valign(Gtk.Align.CENTER)
    for i, line in enumerate([card["title"], *card["lines"]]):
        label = Gtk.Label(label=line, xalign=0)
        if i == 0:
            label.get_style_context().add_class("title")
            label.set_margin_bottom(int(H * 0.008))
        text.pack_start(label, False, False, 0)

    row = Gtk.Box(spacing=int(H * 0.03))
    row.set_border_width(int(H * 0.028))      # also the white edge a qr code needs around it
    if m:
        # whole pixels per square, or phones have a harder time with it
        cell = max(3, int(H * 0.2) // len(m))
        side = cell * len(m)
        rgb = b"".join(b"".join((b"\0" if on else b"\xff") * (3 * cell) for on in line) * cell for line in m)
        code = Gtk.Image.new_from_pixbuf(GdkPixbuf.Pixbuf.new_from_bytes(
            GLib.Bytes.new(rgb), GdkPixbuf.Colorspace.RGB, False, 8, side, side, side * 3))   # no pycairo needed
        code.set_valign(Gtk.Align.CENTER)
        row.pack_start(code, False, False, 0)
    row.pack_start(text, False, False, 0)
    win.add(row)
    win.show_all()
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, Gtk.main_quit)
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:2]))
