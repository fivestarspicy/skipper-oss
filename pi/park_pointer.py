"""park the mouse pointer off-screen on the adswap pi.

moves the wayland pointer to the last pixel of the screen (bottom-right) through labwc's
zwlr_virtual_pointer_manager_v1 protocol, speaking the wayland wire format directly: no dependencies, no root,
no compositor restart. the pointer stays there until a real mouse moves it.

adswap-chromium.service runs it 25 s after chromium starts (ExecStartPost). without that unit, add to
~/.config/labwc/autostart:
    (sleep 30; python3 $HOME/adswap-box/park_pointer.py) &   # adswap: park the mouse pointer off-screen
or by hand: WAYLAND_DISPLAY=wayland-0 XDG_RUNTIME_DIR=/run/user/1000 python3 park_pointer.py [width height]
"""
import os, socket, struct, sys, time
W, H = int(sys.argv[1]) if len(sys.argv) > 1 else 1920, int(sys.argv[2]) if len(sys.argv) > 2 else 1080
path = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000"), os.environ.get("WAYLAND_DISPLAY", "wayland-0"))
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.connect(path)
def msg(obj, op, payload=b""): s.sendall(struct.pack("<II", obj, ((8 + len(payload)) << 16) | op) + payload)
def u(*v): return struct.pack("<" + "I" * len(v), *v)
def string(t):
    b = t.encode() + b"\0"; return u(len(b)) + b + b"\0" * (-len(b) % 4)
buf = b""
def read_events(until_cb):
    global buf
    events = []
    while True:
        while len(buf) >= 8:
            obj, so = struct.unpack("<II", buf[:8]); size, op = so >> 16, so & 0xffff
            if len(buf) < size: break
            events.append((obj, op, buf[8:size])); buf = buf[size:]
            if obj == until_cb and op == 0: return events
        d = s.recv(65536)
        if not d: raise SystemExit("compositor closed the connection")
        buf += d
msg(1, 1, u(2))            # wl_display.get_registry -> 2
msg(1, 0, u(3))            # wl_display.sync -> 3
name = None
for obj, op, p in read_events(3):
    if obj == 2 and op == 0:
        n, ln = struct.unpack("<II", p[:8]); iface = p[8:8 + ln - 1].decode()
        if iface == "zwlr_virtual_pointer_manager_v1": name = n
    if obj == 1 and op == 0: raise SystemExit(f"wayland error: {p!r}")
if name is None: raise SystemExit("no zwlr_virtual_pointer_manager_v1")
msg(2, 0, u(name) + string("zwlr_virtual_pointer_manager_v1") + u(1, 4))   # bind -> 4
msg(4, 0, u(0, 5))                                                          # create_virtual_pointer(seat=null) -> 5
t = int(time.monotonic() * 1000) & 0xffffffff
msg(5, 1, u(t, W - 1, H - 1, W, H))   # motion_absolute to the last pixel
msg(5, 4)                             # frame
msg(5, 8)                             # destroy
msg(1, 0, u(6)); read_events(6)
print(f"pointer parked at {W-1},{H-1}")
