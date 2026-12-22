"""full-screen nature image that sits above every window (wayland layer-shell overlay), for "pi as player" mode.

runs as its own small process so the overlay appears instantly (no window to launch at break time):
  python3 -m adswap.cover assets/nature.jpg [--tally DIR]     starts hidden; SIGUSR1 = show, SIGUSR2 = hide
      --tally (also with --fx): the ad count from DIR, bottom left (adswap/tally.py). set once per break, never moves
  python3 -m adswap.cover --fx IMG_OR_DIR [--peek JPG] [--state-dir DIR]
      opt-in (live.py --fancy-cover): fades in/out, one image per break from a folder, an "ad break 1:23" clock,
      and when control.json says train, a small live peek of the tv (live.py --peek) in the top-right corner.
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


def tally_line(folder):
    """the ad count to show for this break, "" for none. never raises: the picture matters, the line does not."""
    if not folder:
        return ""
    try:
        from adswap import tally
        return tally.line(folder) or ""
    except Exception as e:
        print("cover: no ad count:", e, file=sys.stderr, flush=True)
        return ""


def _quiet_label(height):
    """small, see-through text for the bottom-left corner, sized to the screen."""
    label = Gtk.Label()
    label.set_halign(Gtk.Align.START)
    label.set_valign(Gtk.Align.END)
    label.set_margin_start(int(height * 0.05))
    label.set_margin_bottom(int(height * 0.045))
    css = Gtk.CssProvider()
    css.load_from_data(("label { font-family: sans-serif; font-size: %dpx; color: rgba(255,255,255,0.72); "
                        "text-shadow: 0 1px 4px rgba(0,0,0,0.55); }" % max(12, int(height * 0.024))).encode())
    label.get_style_context().add_provider(css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    return label


def picture(pix, height):
    """(widget, label): the image with the (empty) ad-count label over it; the image alone if the label fails."""
    img = Gtk.Image.new_from_pixbuf(pix)
    try:
        label = _quiet_label(height)
        box = Gtk.Overlay()
        box.add(img)
        box.add_overlay(label)
        return box, label
    except Exception as e:
        print("cover: no ad count:", e, file=sys.stderr, flush=True)
        return Gtk.Image.new_from_pixbuf(pix), None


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
    widget, win.tally = picture(pix, geo.height)
    win.add(widget)
    return win


def watch_screen(display, rebuild, settle_ms=500):
    """call rebuild() (once, settle_ms after the last change) when a monitor is added, removed or changes size.

    the tv re-sending its EDID can move the pi's hdmi between 1080p and 4k, or drop and re-add the output: an
    overlay sized at startup then fills a quarter of the screen, or sits on an output that no longer exists."""
    pending = {"id": None}

    def fire():
        pending["id"] = None
        rebuild()
        return GLib.SOURCE_REMOVE

    def changed(*_):
        if pending["id"] is not None:
            GLib.source_remove(pending["id"])
        pending["id"] = GLib.timeout_add(settle_ms, fire)

    def hook(mon):
        mon.connect("notify::geometry", changed)

    for i in range(display.get_n_monitors()):
        hook(display.get_monitor(i))
    display.connect("monitor-added", lambda _d, mon: (hook(mon), changed()))
    display.connect("monitor-removed", changed)


def main():
    if "--fx" in sys.argv[1:]:
        return main_fx(sys.argv[1:])
    args, folder = sys.argv[1:], None
    if len(args) == 3 and args[1] == "--tally":
        args, folder = args[:1], args[2]
    if len(args) != 1:
        sys.exit(__doc__)
    display = Gdk.Display.get_default()
    if display is None:
        sys.exit("no wayland display (set WAYLAND_DISPLAY and XDG_RUNTIME_DIR)")
    wins, st = [], {"shown": False, "line": ""}

    def write_line():
        for w in wins:
            if w.tally is not None:
                w.tally.set_text(st["line"])

    def build():   # one overlay per monitor, sized to it now; again whenever the screen changes
        for w in wins:
            w.destroy()
        wins[:] = [overlay(display.get_monitor(i), args[0]) for i in range(display.get_n_monitors())]
        write_line()
        if st["shown"]:
            for w in wins:
                w.show_all()
        return GLib.SOURCE_REMOVE

    build()
    watch_screen(display, build)

    def later(fn):  # mapping a layer surface from inside the signal dispatch hangs gtk; do it from the idle loop
        def handler(*_):
            GLib.idle_add(fn)
            return GLib.SOURCE_CONTINUE
        return handler

    def show():
        if not st["shown"]:
            st["line"] = tally_line(folder)
            write_line()
        st["shown"] = True
        for w in wins:
            w.show_all()
        return GLib.SOURCE_REMOVE

    def hide():
        st["shown"] = False
        for w in wins:
            w.hide()
        return GLib.SOURCE_REMOVE

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, later(show))
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR2, later(hide))
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGHUP, later(build))   # live.py: the screen changed
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, later(Gtk.main_quit))
    print("cover ready", flush=True)
    Gtk.main()


# ---------------- --fx ----------------

def _read_json(path):
    import json
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


def _scaled(path, w, h):
    """fill w x h, crop the excess (same as overlay())."""
    pix = GdkPixbuf.Pixbuf.new_from_file(path)
    scale = max(w / pix.get_width(), h / pix.get_height())
    sw, sh = int(pix.get_width() * scale + 0.5), int(pix.get_height() * scale + 0.5)
    pix = pix.scale_simple(sw, sh, GdkPixbuf.InterpType.BILINEAR)
    return pix.new_subpixbuf((sw - w) // 2, (sh - h) // 2, w, h)


def _rounded(cr, x, y, w, h, r):
    import math
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def _text(cr, x, y, text, size, alpha):
    cr.set_font_size(size)
    cr.set_source_rgba(0, 0, 0, 0.55 * alpha)
    cr.move_to(x + 2, y + 2)
    cr.show_text(text)
    cr.set_source_rgba(1, 1, 1, 0.92 * alpha)
    cr.move_to(x, y)
    cr.show_text(text)


def main_fx(argv):
    import argparse
    import os
    import time

    import cairo
    from adswap import coverfx as fx

    ap = argparse.ArgumentParser(prog="adswap.cover --fx")
    ap.add_argument("image")
    ap.add_argument("--fx", action="store_true")
    ap.add_argument("--peek")
    ap.add_argument("--state-dir")
    ap.add_argument("--ticker")   # opt-in: a text file; its lines show top-left while fresh (< 3 min old)
    ap.add_argument("--tally")
    a = ap.parse_args(argv)
    images = fx.list_images(a.image)
    if not images:
        sys.exit(f"no images at {a.image}")
    display = Gdk.Display.get_default()
    if display is None:
        sys.exit("no wayland display (set WAYLAND_DISPLAY and XDG_RUNTIME_DIR)")

    cycle, fader = fx.ImageCycle(images), fx.Fader()
    st = {"img": cycle.next(), "pix": {}, "shown_at": 0.0, "peek": None, "peek_mtime": None, "train": False,
          "status": None, "anim": None, "tick": None, "ticker": [], "line": ""}
    wins = []

    def prepare():   # scale the next break's image now, not at break time
        st["pix"] = {}
        for w in wins:
            geo = w.monitor.get_geometry()
            try:
                st["pix"][id(w)] = _scaled(st["img"], geo.width, geo.height)
            except Exception as e:   # a broken file in the folder: skip it next time, never crash the overlay
                print("cover: bad image", st["img"], e, file=sys.stderr, flush=True)
        return GLib.SOURCE_REMOVE

    def refresh_side():   # control/status/peek, about once a second while shown
        if a.state_dir:
            c = _read_json(os.path.join(a.state_dir, "control.json")) or {}
            st["train"] = c.get("train") is True
            st["status"] = _read_json(os.path.join(a.state_dir, "status.json"))
        st["ticker"] = []
        if a.ticker:
            try:
                if time.time() - os.path.getmtime(a.ticker) < 180:
                    with open(a.ticker) as f:
                        st["ticker"] = [ln.rstrip() for ln in f.read().splitlines() if ln.strip()][:3]
            except Exception:
                pass
        st["peek"] = None
        if st["train"] and a.peek:
            try:
                m = os.path.getmtime(a.peek)
                if fx.peek_fresh(m, time.time()):
                    st["peek"], st["peek_mtime"] = GdkPixbuf.Pixbuf.new_from_file(a.peek), m
            except Exception:
                pass

    def draw(widget, cr, win):
        alpha = fader.value(time.monotonic())
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        geo = win.monitor.get_geometry()
        W, H = geo.width, geo.height
        pix = st["pix"].get(id(win))
        if pix is not None:
            Gdk.cairo_set_source_pixbuf(cr, pix, 0, 0)
        else:
            cr.set_source_rgb(0.05, 0.08, 0.06)
        cr.paint_with_alpha(alpha)
        # soft shade along the bottom so the clock reads on any image
        g = cairo.LinearGradient(0, H * 0.78, 0, H)
        g.add_color_stop_rgba(0, 0, 0, 0, 0)
        g.add_color_stop_rgba(1, 0, 0, 0, 0.45 * alpha)
        cr.set_source(g)
        cr.rectangle(0, H * 0.78, W, H * 0.22)
        cr.fill()
        cr.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        _text(cr, H * 0.05, H * 0.94, fx.caption(time.monotonic() - st["shown_at"], st["line"]), H * 0.03, alpha)
        for i, line in enumerate(st["ticker"]):
            _text(cr, H * 0.05, H * (0.09 + 0.055 * i), line, H * (0.04 if i == 0 else 0.03), alpha)
        if st["train"]:
            x, y, pw, ph = fx.peek_rect(W, H)
            r = H * 0.012
            cr.save()
            _rounded(cr, x, y, pw, ph, r)
            cr.clip()
            if st["peek"] is not None:
                key = (st["peek_mtime"], pw, ph)
                if st.get("peek_key") != key:   # scale once per new frame, not per animation frame
                    st["peek_scaled"], st["peek_key"] = st["peek"].scale_simple(pw, ph, GdkPixbuf.InterpType.BILINEAR), key
                Gdk.cairo_set_source_pixbuf(cr, st["peek_scaled"], x, y)
                cr.paint_with_alpha(alpha)
            else:
                cr.set_source_rgba(0, 0, 0, 0.6 * alpha)
                cr.paint()
            cr.restore()
            _rounded(cr, x, y, pw, ph, r)
            cr.set_source_rgba(1, 1, 1, 0.75 * alpha)
            cr.set_line_width(max(2, H * 0.002))
            cr.stroke()
            p = (st["status"] or {}).get("p_ad")
            if isinstance(p, (int, float)):   # thin confidence bar, ticks at the uncover / cover lines
                by, bh = y + ph + H * 0.01, max(3, H * 0.005)
                cr.set_source_rgba(1, 1, 1, 0.18 * alpha)
                cr.rectangle(x, by, pw, bh)
                cr.fill()
                warm = fx.unsure(st["status"])
                cr.set_source_rgba(0.82, 0.6, 0.13, alpha) if warm else cr.set_source_rgba(0.3, 0.61, 1.0, alpha)
                cr.rectangle(x, by, pw * min(1.0, max(0.0, p)), bh)
                cr.fill()
                cr.set_source_rgba(1, 1, 1, 0.8 * alpha)
                for v in fx.thresholds(st["status"]):
                    cr.rectangle(x + pw * v - 1, by - bh, 2, bh * 3)
                cr.fill()
            _rounded(cr, x, y + ph + H * 0.022, pw, H * 0.04, H * 0.01)   # dark pill: readable on bright images
            cr.set_source_rgba(0, 0, 0, 0.4 * alpha)
            cr.fill()
            cr.set_source_rgba(0.97, 0.32, 0.29, alpha)   # red "rec" dot: this is train mode
            cr.arc(x + H * 0.02, y + ph + H * 0.042, H * 0.008, 0, 6.3)
            cr.fill()
            line = fx.train_line(st["status"]) if st["peek"] is not None else "train  ·  waiting for a picture (live.py --peek)"
            _text(cr, x + H * 0.036, y + ph + H * 0.05, line, H * 0.022, alpha)
        return False

    def redraw():
        for w in wins:
            w.queue_draw()

    def animate():
        now = time.monotonic()
        redraw()
        if fader.done(now):
            st["anim"] = None
            if not fader.target:
                for w in wins:
                    w.hide()
                st["img"] = cycle.next()
                GLib.idle_add(prepare)
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def start_anim():
        if st["anim"] is None:
            st["anim"] = GLib.timeout_add(16, animate)

    def tick():   # the clock and the peek, while shown
        if not fader.target:
            st["tick"] = None
            return GLib.SOURCE_REMOVE
        refresh_side()
        redraw()
        return GLib.SOURCE_CONTINUE

    def show():
        if not fader.target:
            refresh_side()
            st["line"] = tally_line(a.tally)
            st["shown_at"] = time.monotonic()
            fader.set(True, time.monotonic())
            for w in wins:
                w.show_all()
            start_anim()
            if st["tick"] is None:
                st["tick"] = GLib.timeout_add(1000, tick)
        return GLib.SOURCE_REMOVE

    def hide():
        if fader.target:
            fader.set(False, time.monotonic())
            start_anim()
        return GLib.SOURCE_REMOVE

    def later(fn):
        def handler(*_):
            GLib.idle_add(fn)
            return GLib.SOURCE_CONTINUE
        return handler

    def make_win(mon):
        win = Gtk.Window()
        win.monitor = mon
        GtkLayerShell.init_for_window(win)
        GtkLayerShell.set_layer(win, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_monitor(win, mon)
        GtkLayerShell.set_exclusive_zone(win, -1)
        for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM, GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
            GtkLayerShell.set_anchor(win, edge, True)
        visual = win.get_screen().get_rgba_visual()
        if visual is not None:
            win.set_visual(visual)
        win.set_app_paintable(True)
        area = Gtk.DrawingArea()
        area.connect("draw", draw, win)
        win.add(area)
        return win

    def build():   # one overlay per monitor, sized to it now; again whenever the screen changes
        for w in wins:
            w.destroy()
        wins[:] = [make_win(display.get_monitor(i)) for i in range(display.get_n_monitors())]
        prepare()
        if fader.target:
            for w in wins:
                w.show_all()
        return GLib.SOURCE_REMOVE

    build()
    watch_screen(display, build)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGHUP, later(build))   # live.py: the screen changed

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, later(show))
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR2, later(hide))
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, later(Gtk.main_quit))
    print("cover ready", flush=True)
    Gtk.main()


if __name__ == "__main__":
    main()
