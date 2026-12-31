"""is the browser's window on the tv, or minimized? asks the compositor, and has it bring the window back.

why not over devtools: on wayland a program can minimize its own window, but can't undo that. only the compositor can.
chromium takes "go full screen" without an error, and nothing changes on the tv (labwc 0.20 + chromium 156). and when
something else minimized it, chromium doesn't even know: it says "fullscreen" while the tv shows the desktop.

labwc offers this to taskbars (zwlr_foreign_toplevel_manager_v1). it is a handful of messages, so this speaks the
wayland wire format itself, like park_pointer.py: stdlib only, no root, nothing to install.

  python -m adswap.toplevel          what the compositor says about every window
"""
import os
import signal
import socket
import struct
import subprocess
from pathlib import Path

MANAGER, SEAT = "zwlr_foreign_toplevel_manager_v1", "wl_seat"
MINIMIZED, FULLSCREEN = 1, 3                                     # zwlr_foreign_toplevel_handle_v1.state
UNSET_MINIMIZED, ACTIVATE, SET_FULLSCREEN = 3, 4, 8              # its requests


def _u(*v):
    return struct.pack("<%dI" % len(v), *v)


def _text(p):
    n = struct.unpack("<I", p[:4])[0]
    return p[4:4 + max(0, n - 1)].decode("utf-8", "replace")


def _string(t):
    b = t.encode() + b"\0"
    return _u(len(b)) + b + b"\0" * (-len(b) % 4)


class Windows:
    """one short connection to the compositor. `list` = [{id, app, title, minimized, fullscreen}]. raises OSError when
    there is no compositor, LookupError when it doesn't offer this."""

    def __init__(self, env=None, timeout=2.0):
        env = os.environ if env is None else env
        path = os.path.join(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}", env.get("WAYLAND_DISPLAY") or "wayland-0")
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.buf, self.next_id, self.wins, self.seat = b"", 2, {}, None
        try:
            self.sock.connect(path)
            self._start()
        except Exception:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def close(self):
        self.sock.close()

    def _start(self):
        self.registry, found = self._new(), {}
        self._send(1, 1, _u(self.registry))                      # wl_display.get_registry

        def on(obj, op, p):
            if obj == self.registry and op == 0:
                name = struct.unpack("<I", p[:4])[0]
                iface = _text(p[4:])
                found.setdefault(iface, (name, struct.unpack("<I", p[-4:])[0]))
        self._sync(on)
        if MANAGER not in found:
            raise LookupError(f"the desktop has no {MANAGER}")
        if SEAT in found:
            self.seat = self._bind(found[SEAT][0], SEAT, 1)
        self.manager = self._bind(found[MANAGER][0], MANAGER, min(3, found[MANAGER][1]))
        self._sync()         # the windows are announced ...
        self._sync()         # ... and described

    def _new(self):
        self.next_id += 1
        return self.next_id - 1

    def _bind(self, name, iface, version):
        i = self._new()
        self._send(self.registry, 0, _u(name) + _string(iface) + _u(version, i))
        return i

    def _send(self, obj, op, payload=b""):
        self.sock.sendall(_u(obj, ((8 + len(payload)) << 16) | op) + payload)

    def _sync(self, on=None):
        """handle everything the compositor has to say up to now."""
        done = self._new()
        self._send(1, 0, _u(done))
        while True:
            while len(self.buf) >= 8:
                obj, head = struct.unpack("<II", self.buf[:8])
                size, op = head >> 16, head & 0xffff
                if size < 8:
                    raise OSError("the compositor sent nonsense")
                if len(self.buf) < size:
                    break
                p, self.buf = self.buf[8:size], self.buf[size:]
                if obj == done:
                    return
                if obj == 1 and op == 0:
                    raise OSError(f"wayland error: {_text(p[8:])[:200]}")
                self._event(obj, op, p)
                if on:
                    on(obj, op, p)
            data = self.sock.recv(65536)
            if not data:
                raise OSError("the compositor closed the connection")
            self.buf += data

    def _event(self, obj, op, p):
        if obj == getattr(self, "manager", None) and op == 0:
            self.wins[struct.unpack("<I", p[:4])[0]] = {"app": "", "title": "", "minimized": False, "fullscreen": False}
        elif obj in self.wins:
            w = self.wins[obj]
            if op == 0:
                w["title"] = _text(p)
            elif op == 1:
                w["app"] = _text(p)
            elif op == 4:
                st = struct.unpack("<%dI" % ((len(p) - 4) // 4), p[4:])
                w["minimized"], w["fullscreen"] = MINIMIZED in st, FULLSCREEN in st
            elif op == 6:
                del self.wins[obj]

    @property
    def list(self):
        return [{"id": i, **w} for i, w in self.wins.items()]

    def show(self, win):
        """out of the taskbar, on top, full screen. True if the compositor says it isn't minimized any more."""
        self._send(win["id"], UNSET_MINIMIZED)
        if self.seat:
            self._send(win["id"], ACTIVATE, _u(self.seat))
        self._send(win["id"], SET_FULLSCREEN, _u(0))
        self._sync()
        self._sync()
        return win["id"] in self.wins and not self.wins[win["id"]]["minimized"]


def pick(wins, title=None):
    """skipper's chromium among the windows, or None when it isn't clear which one that is (someone's own chromium has
    the same name): then the one whose title starts with the tab's."""
    c = [w for w in wins if "chrom" in w["app"].lower()]
    if len(c) > 1:
        c = [w for w in c if title and w["title"].startswith(title)]
    return c[0] if len(c) == 1 else None


def look(title=None, env=None, fix=False):
    """"shown" | "minimized" | "restored" (it was minimized, fix=True got it back) | None (can't tell)."""
    with Windows(env) as w:
        win = pick(w.list, title)
        if win is None:
            return None
        if not win["minimized"]:
            return "shown"
        return "restored" if fix and w.show(win) else "minimized"


def close_menus(proc="/proc", kill=os.kill):
    """a desktop menu someone's click left open stays on top of a window that comes back. labwc closes it when told to
    read its settings again."""
    n = 0
    for p in Path(proc).glob("[0-9]*"):
        try:
            if (p / "comm").read_text().strip() == "labwc" and p.stat().st_uid == os.getuid():
                kill(int(p.name), signal.SIGHUP)
                n += 1
        except OSError:
            continue
    return n


def restart_chromium(run=subprocess.run):
    r = run(["systemctl", "--user", "restart", "adswap-chromium.service"], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"systemctl restart adswap-chromium exit {r.returncode}: {(r.stderr or '').strip()[:200]}")


if __name__ == "__main__":
    from adswap.player import session_env
    with Windows(session_env()) as w:
        for x in w.list:
            print(("minimized " if x["minimized"] else "full screen " if x["fullscreen"] else "window ") + f"{x['app']}: {x['title']}")
