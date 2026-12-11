"""a small translucent fantasy score in the top-left corner over the game, read from the adswap.fantasy poller.

  python -m adswap.fantasy_overlay [--lines $XDG_RUNTIME_DIR/adswap-fantasy-overlay.txt] [--state-dir ~/.local/state/adswap]

shows up to 3 lines of the poller's overlay file (adswap.fantasy --overlay-out) while it is fresh (< 3 min old):
one score line per owner, then a fainter "on now" / "+6.0 J. Allen" line. hides itself while the ad cover is up
(status.json covered, from a running live.py): the cover shows its own score lines (cover.py --ticker). it never
takes input (empty input region, no keyboard), so taps and the tv picture are untouched. needs gtk-layer-shell.
"""
import argparse
import os
import sys
import time

from adswap import control, fantasy



def styles(lines):
    """(font sizes, alphas): score lines big and bright, the extra 'on now' / '+6.0' line smaller and fainter."""
    sizes, alphas = [], []
    for ln in lines:
        extra = ln.startswith(("on now:", "+"))
        sizes.append(19 if extra else 24)
        alphas.append(0.7 if extra else 0.88)
    return sizes, alphas


def lines_to_show(path, state_dir, now=None):
    """what the overlay draws right now: [] while a live cover is up, else the fresh file's first 3 lines."""
    now = time.time() if now is None else now
    if state_dir is not None:
        s = control.read_status(state_dir, now=now)
        if s.get("alive") and s.get("covered") is True:
            return []
    return fantasy.read_lines(path, now=now, max_lines=3)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="adswap.fantasy_overlay", description=__doc__.split("\n")[0])
    ap.add_argument("--lines", default=os.path.join(fantasy.default_dir(), "adswap-fantasy-overlay.txt"))
    ap.add_argument("--state-dir", default=None, help="live.py's --state-dir, to hide under the ad cover")
    ap.add_argument("--top", type=int, default=36)
    ap.add_argument("--left", type=int, default=48)
    a = ap.parse_args(argv)
    sd = control.state_dir(a.state_dir)

    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("GtkLayerShell", "0.1")
    from gi.repository import GLib, Gtk, GtkLayerShell
    import cairo

    if Gtk.Window().get_screen() is None:
        sys.exit("no wayland display (set WAYLAND_DISPLAY and XDG_RUNTIME_DIR)")
    st = {"lines": []}

    def refresh():
        new = lines_to_show(a.lines, sd)
        if new != st["lines"]:
            st["lines"] = new
            da.queue_draw()
        return GLib.SOURCE_CONTINUE

    def draw(_w, cr):
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        if not st["lines"]:
            return
        cr.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        wmax = 0
        for ln, s in zip(st["lines"], styles(st["lines"])[0]):
            cr.set_font_size(s)
            wmax = max(wmax, cr.text_extents(ln).x_advance)
        W, H, r = wmax + 28, 24 + 28 * len(st["lines"]), 10
        cr.new_sub_path()
        cr.arc(W - r, r, r, -1.5708, 0)
        cr.arc(W - r, H - r, r, 0, 1.5708)
        cr.arc(r, H - r, r, 1.5708, 3.1416)
        cr.arc(r, r, r, 3.1416, 4.7124)
        cr.close_path()
        cr.set_source_rgba(0, 0, 0, 0.35)
        cr.fill()
        y = 36
        for ln, s, al in zip(st["lines"], *styles(st["lines"])):
            cr.set_font_size(s)
            cr.set_source_rgba(1, 1, 1, al)
            cr.move_to(14, y)
            cr.show_text(ln)
            y += 28

    win = Gtk.Window()
    vis = win.get_screen().get_rgba_visual()
    if vis:
        win.set_visual(vis)
    win.set_app_paintable(True)
    GtkLayerShell.init_for_window(win)
    # OVERLAY so it sits above fullscreen chromium; it hides itself under the cover (see lines_to_show)
    GtkLayerShell.set_layer(win, GtkLayerShell.Layer.OVERLAY)
    GtkLayerShell.set_anchor(win, GtkLayerShell.Edge.TOP, True)
    GtkLayerShell.set_anchor(win, GtkLayerShell.Edge.LEFT, True)
    GtkLayerShell.set_margin(win, GtkLayerShell.Edge.TOP, a.top)
    GtkLayerShell.set_margin(win, GtkLayerShell.Edge.LEFT, a.left)
    GtkLayerShell.set_exclusive_zone(win, -1)
    GtkLayerShell.set_keyboard_interactivity(win, False)
    win.set_size_request(760, 90)
    da = Gtk.DrawingArea()
    da.connect("draw", draw)
    win.add(da)
    win.connect("realize", lambda w: w.input_shape_combine_region(cairo.Region()))
    win.show_all()
    refresh()
    GLib.timeout_add(1000, refresh)
    Gtk.main()


if __name__ == "__main__":
    main()
