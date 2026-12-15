"""what the tv shows of skipper itself: the pairing code, a "now" bar, and short notes. nothing else, ever.

  python -m adswap.tvui [--port 8080]

a transparent, click-through wayland layer-shell overlay (like cover.py) above everything, empty and unmapped
most of the time. about twice a second it asks the phone remote (loopback only: GET /api/tvui) what to draw:

  card   the qr code + short address + four-letter word, bottom right: while the ad cover is up and no phone has
         paired yet, or when someone asked (a phone's "show the code on my tv", Up on the tv remote)
  bar    a slim bar along the bottom for 4 s (Up / Info on the tv remote): channel, show, skipper's status
  toast  one short line top left for 3 s ("ESPN, from Sam's iPhone", "Phone connected")

needs the same apt packages as cover.py (gir1.2-gtklayershell-0.1, python3-gi) and segno (pip) for the qr code;
without segno the card still shows the address and the word.
"""
import argparse
import json
import logging
import math
import sys
import urllib.request

log = logging.getLogger("adswap.tvui")
POLL_MS = 500


def fetch(port, timeout=1.0):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/tvui",
                                 headers={"X-Adswap": "1", "Host": f"localhost:{port}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        v = json.loads(r.read())
    return {k: v.get(k) for k in ("bar", "card", "toast")}


def qr_matrix(text):
    """rows of booleans (True = dark), or None without segno."""
    try:
        import segno
    except ImportError:
        return None
    q = segno.make(text, error="m")
    return [[bool(c) for c in row] for row in q.matrix]


def layout(w, h, ui):
    """pure: the rectangles to draw on a w x h screen (sizes scale with the screen height)."""
    u = h / 1080.0
    out = {}
    if ui.get("toast"):
        out["toast"] = (round(40 * u), round(36 * u), round(min(w * 0.5, (len(ui["toast"]) * 15 + 56) * u)), round(64 * u))
    if ui.get("bar"):
        out["bar"] = (0, h - round(190 * u), w, round(190 * u))
    if ui.get("card"):
        cw, ch = round(680 * u), round(230 * u)
        out["card"] = (w - cw - round(48 * u), h - ch - round(48 * u), cw, ch)
    return out


def rounded(cr, x, y, w, h, r):
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def text(cr, x, y, s, size, rgba=(1, 1, 1, 0.95), bold=False):
    import cairo
    cr.select_font_face("Inter", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
    cr.set_font_size(size)
    cr.set_source_rgba(*rgba)
    cr.move_to(x, y)
    cr.show_text(s)


def paint(cr, w, h, ui, st):
    """draw ui on a w x h cairo context (transparent everywhere else). st caches the qr matrix."""
    import cairo
    cr.set_operator(cairo.OPERATOR_SOURCE)
    cr.set_source_rgba(0, 0, 0, 0)
    cr.paint()
    cr.set_operator(cairo.OPERATOR_OVER)
    u = h / 1080.0
    box = layout(w, h, ui)
    if "bar" in box:
        x, y, bw, bh = box["bar"]
        g = cairo.LinearGradient(0, y, 0, y + bh)
        g.add_color_stop_rgba(0, 0, 0, 0, 0)
        g.add_color_stop_rgba(0.45, 0, 0, 0, 0.82)
        g.add_color_stop_rgba(1, 0, 0, 0, 0.9)
        cr.rectangle(x, y, bw, bh)
        cr.set_source(g)
        cr.fill()
        b = ui["bar"]
        line = " · ".join(p for p in (b.get("channel"), b.get("title")) if p)
        text(cr, 56 * u, h - 82 * u, line[:70], 44 * u, bold=True)
        cr.set_source_rgba(0.30, 0.76, 0.54, 1)
        cr.arc(64 * u, h - 44 * u, 8 * u, 0, 2 * math.pi)
        cr.fill()
        text(cr, 84 * u, h - 34 * u, b.get("status") or "", 26 * u, (0.85, 0.83, 0.78, 1))
    if "card" in box:
        x, y, cw, chh = box["card"]
        c = ui["card"]
        rounded(cr, x, y, cw, chh, 24 * u)
        cr.set_source_rgba(0.055, 0.05, 0.043, 0.84)
        cr.fill()
        url = c.get("url") or ""
        if st["qr"][0] != url:
            st["qr"] = (url, qr_matrix(url))
        m = st["qr"][1]
        q = chh - 40 * u
        qx, qy = x + cw - q - 20 * u, y + 20 * u
        rounded(cr, qx, qy, q, q, 10 * u)
        cr.set_source_rgba(1, 1, 1, 1)
        cr.fill()
        if m:
            n = len(m) + 4   # quiet zone of 2 modules each side
            s = q / n
            cr.set_source_rgba(0.07, 0.07, 0.07, 1)
            for r, row in enumerate(m):
                for k, dark in enumerate(row):
                    if dark:
                        cr.rectangle(qx + (k + 2) * s, qy + (r + 2) * s, s + 0.5, s + 0.5)
            cr.fill()
        tx = x + 30 * u
        title = "Control Skipper from your phone" if c.get("first") else "Add a phone"
        words = title.split()
        text(cr, tx, y + 62 * u, " ".join(words[:3]), 30 * u, bold=True)
        if len(words) > 3:
            text(cr, tx, y + 98 * u, " ".join(words[3:]), 30 * u, bold=True)
        text(cr, tx, y + 150 * u, "Point your phone camera here.", 21 * u, (0.79, 0.77, 0.72, 1))
        text(cr, tx, y + 190 * u, f"or open {c.get('name')}.local, code {c.get('word')}", 19 * u, (0.79, 0.77, 0.72, 1))
    if "toast" in box:
        x, y, tw, th = box["toast"]
        rounded(cr, x, y, tw, th, 14 * u)
        cr.set_source_rgba(0.055, 0.05, 0.043, 0.82)
        cr.fill()
        text(cr, x + 26 * u, y + 42 * u, ui["toast"], 26 * u, bold=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=8080, help="the phone remote's port")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", stream=sys.stdout)

    import cairo
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("GtkLayerShell", "0.1")
    from gi.repository import GLib, Gtk, GtkLayerShell

    st = {"ui": {"bar": None, "card": None, "toast": None}, "qr": (None, None), "shown": False}

    win = Gtk.Window()
    GtkLayerShell.init_for_window(win)
    GtkLayerShell.set_layer(win, GtkLayerShell.Layer.OVERLAY)
    GtkLayerShell.set_exclusive_zone(win, -1)
    GtkLayerShell.set_keyboard_mode(win, GtkLayerShell.KeyboardMode.NONE)
    for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM, GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
        GtkLayerShell.set_anchor(win, edge, True)
    visual = win.get_screen().get_rgba_visual()
    if visual is not None:
        win.set_visual(visual)
    win.set_app_paintable(True)
    area = Gtk.DrawingArea()
    win.add(area)

    def draw(widget, cr):
        paint(cr, widget.get_allocated_width(), widget.get_allocated_height(), st["ui"], st)
        return False

    area.connect("draw", draw)
    win.realize()
    win.input_shape_combine_region(cairo.Region())   # click-through: the tv and its mouse never notice us

    def poll():
        try:
            ui = fetch(a.port)
        except Exception as e:   # the remote is restarting: draw nothing
            log.debug("tvui fetch: %s", e)
            ui = {"bar": None, "card": None, "toast": None}
        want = any(ui.values())
        if want and st["shown"] and (ui.get("card") and not st["ui"].get("card")):
            win.hide()          # re-map so we sit above a cover that went up after us
            st["shown"] = False
        if want and not st["shown"]:
            win.show_all()   # mapped now = on top of the cover, which is already up
            win.input_shape_combine_region(cairo.Region())
            st["shown"] = True
        elif not want and st["shown"]:
            win.hide()
            st["shown"] = False
        if ui != st["ui"]:
            st["ui"] = ui
            area.queue_draw()
        return GLib.SOURCE_CONTINUE

    GLib.timeout_add(POLL_MS, poll)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, 15, lambda *_: (Gtk.main_quit(), GLib.SOURCE_REMOVE)[1])
    log.info("tv overlay ready (remote on port %d)", a.port)
    Gtk.main()


if __name__ == "__main__":
    main()
