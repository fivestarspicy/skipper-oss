"""full-screen nature image that sits above every window (wayland layer-shell overlay), for "pi as player" mode.

runs as its own small process so the overlay appears instantly (no window to launch at break time):
  python3 -m adswap.cover assets/nature.jpg      starts hidden; SIGUSR1 = show, SIGUSR2 = hide
live.py starts and signals it (see player.Cover). needs labwc (or any wlroots compositor) and
`sudo apt install gir1.2-gtklayershell-0.1` (python3-gi and gtk3 ship with raspberry pi os desktop).

the browser keeps playing (and rendering) underneath, so the detector, which reads the tab over the
chromium devtools port and not the screen, keeps seeing the game and notices when it comes back.
"""
import signal
import sys

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("GtkLayerShell", "0.1")
from gi.repository import GdkPixbuf, GLib, Gdk, Gtk, GtkLayerShell  # noqa: E402


def overlay(monitor, image_path):
    win = Gtk.Window()
    GtkLayerShell.init_for_window(win)
    GtkLayerShell.set_layer(win, GtkLayerShell.Layer.OVERLAY)
    GtkLayerShell.set_monitor(win, monitor)
    GtkLayerShell.set_exclusive_zone(win, -1)  # cover panels too
    for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM, GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
        GtkLayerShell.set_anchor(win, edge, True)
    geo = monitor.get_geometry()
    pix = GdkPixbuf.Pixbuf.new_from_file(image_path)
    scale = max(geo.width / pix.get_width(), geo.height / pix.get_height())  # fill, crop the excess
    w, h = int(pix.get_width() * scale + 0.5), int(pix.get_height() * scale + 0.5)
    pix = pix.scale_simple(w, h, GdkPixbuf.InterpType.BILINEAR)
    pix = pix.new_subpixbuf((w - geo.width) // 2, (h - geo.height) // 2, geo.width, geo.height)
    win.add(Gtk.Image.new_from_pixbuf(pix))
    return win


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    display = Gdk.Display.get_default()
    if display is None:
        sys.exit("no wayland display (set WAYLAND_DISPLAY and XDG_RUNTIME_DIR)")
    wins = [overlay(display.get_monitor(i), sys.argv[1]) for i in range(display.get_n_monitors())]

    def later(fn):  # mapping a layer surface from inside the signal dispatch hangs gtk; do it from the idle loop
        def handler(*_):
            GLib.idle_add(fn)
            return GLib.SOURCE_CONTINUE
        return handler

    def show():
        for w in wins:
            w.show_all()
        return GLib.SOURCE_REMOVE

    def hide():
        for w in wins:
            w.hide()
        return GLib.SOURCE_REMOVE

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, later(show))
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR2, later(hide))
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, later(Gtk.main_quit))
    print("cover ready", flush=True)
    Gtk.main()


if __name__ == "__main__":
    main()
