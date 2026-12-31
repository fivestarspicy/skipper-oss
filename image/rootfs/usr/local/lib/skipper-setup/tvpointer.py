"""the mouse pointer on the tv, moved by a phone (skipper_setup.py, /api/pad).

a virtual mouse through labwc's zwlr_virtual_pointer_manager_v1, spoken as plain wayland bytes like pi/park_pointer.py:
no dependencies. because it is a real pointer to the desktop, it reaches what devtools can't: the browser's own windows,
such as "allow location?" and the code for signing in with a phone's passkey.
"""
import select
import socket
import struct
import threading
import time

W, H = 1920, 1080          # the space the phone moves in. labwc stretches it over the screen, whatever its size
BTN_LEFT = 272


def u32(*v):
    return struct.pack("<" + "I" * len(v), *(x & 0xffffffff for x in v))


def text(t):
    b = t.encode() + b"\0"
    return u32(len(b)) + b + b"\0" * (-len(b) % 4)


class Pointer:
    """keeps where the pointer is, and sends that, not steps: if something else moves it (park_pointer.py does, 25 s
    after the browser starts), the next touch brings it back to where the person left it."""

    def __init__(self, path="/run/user/1000/wayland-0", connect=None):
        self.path, self.connect = path, connect or self._connect
        self.lock = threading.Lock()
        self.sock = None
        self.x, self.y = W / 2, H / 2

    def _connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(3)
        s.connect(self.path)
        return s

    def _msg(self, obj, op, payload=b""):
        self.sock.sendall(struct.pack("<II", obj, ((8 + len(payload)) << 16) | op) + payload)

    def _open(self):
        self.sock = self.connect()
        self._msg(1, 1, u32(2))            # wl_display.get_registry -> 2
        self._msg(1, 0, u32(3))            # wl_display.sync -> 3
        buf, name, done = b"", None, False
        while not done:
            d = self.sock.recv(65536)
            if not d:
                raise OSError("the desktop closed the connection")
            buf += d
            while len(buf) >= 8:
                obj, so = struct.unpack("<II", buf[:8])
                size, op = so >> 16, so & 0xffff
                if size < 8 or len(buf) < size:
                    break
                p, buf = buf[8:size], buf[size:]
                if obj == 2 and op == 0:
                    n, ln = struct.unpack("<II", p[:8])
                    if p[8:8 + ln - 1] == b"zwlr_virtual_pointer_manager_v1":
                        name = n
                elif obj == 3:
                    done = True
        if name is None:
            raise OSError("this desktop has no virtual pointer")
        self._msg(2, 0, u32(name) + text("zwlr_virtual_pointer_manager_v1") + u32(1, 4))     # bind -> 4
        self._msg(4, 0, u32(0, 5))                                                          # create_virtual_pointer -> 5

    def _drain(self):
        """throw away what the desktop says, and notice when it's gone."""
        while select.select([self.sock], [], [], 0)[0]:
            if not self.sock.recv(65536):
                raise OSError("the desktop closed the connection")

    def _close(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def _send(self, dx, dy, scroll, click):
        if self.sock is None:
            self._open()
        self._drain()
        t = int(time.monotonic() * 1000)
        self._msg(5, 1, u32(t, round(self.x), round(self.y), W, H))     # motion_absolute
        self._msg(5, 4)                                                  # frame
        if scroll:
            self._msg(5, 5, u32(1))                                      # axis_source: finger
            self._msg(5, 3, u32(t, 0, int(scroll * 256)))                # axis: vertical, 24.8 fixed point
            self._msg(5, 4)
        if click:
            for down in (1, 0):
                self._msg(5, 2, u32(t + 1 - down, BTN_LEFT, down))
                self._msg(5, 4)

    def move(self, dx=0.0, dy=0.0, scroll=0.0, click=False):
        with self.lock:
            self.x = max(0.0, min(W - 1.0, self.x + dx))
            self.y = max(0.0, min(H - 1.0, self.y + dy))
            fresh = self.sock is None
            try:
                self._send(dx, dy, scroll, click)
            except OSError:
                self._close()
                if fresh:
                    raise
                try:                               # the desktop restarted since the last touch: once more
                    self._send(dx, dy, scroll, click)
                except OSError:
                    self._close()
                    raise
            return self.x / W, self.y / H

    def park(self):
        """out of sight, in the last pixel, once they're done. the next sign-in starts in the middle again."""
        with self.lock:
            if self.sock is None:
                return
            self.x, self.y = W - 1, H - 1
            try:
                self._send(0, 0, 0, False)
            except OSError:
                pass
            self._close()
            self.x, self.y = W / 2, H / 2
