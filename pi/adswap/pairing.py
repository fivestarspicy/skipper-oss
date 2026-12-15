"""phone pairing for the remote: "if you can see the tv, you're allowed".

the tv shows a qr code for http://<box>:<port>/p/<code>. a phone that opens it gets a long-lived random cookie and
is a paired phone from then on. nothing else on the home wifi can do anything but ask the tv to show the code.

  code     8 random base32 chars, single use, good for CODE_TTL_S. the moment a phone uses it a fresh one is drawn,
           so the next guest can scan right away. only the box itself (loopback: the tv overlay) can read it.
  word     4 letters shown under the qr, for phones that can't scan: typed on the page, same rules as the code.
  phone    {id, sha256 of its secret, name, created, seen} in <state dir>/phones.json. the cookie is "<id>.<secret>";
           the file holds only the hash, so reading it does not let anyone in. a phone not seen for EXPIRE_S is
           dropped (guests age out on their own). forget_all() signs every phone out.

stdlib only. every method takes `now` so tests need no clock.
"""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path

CODE_TTL_S = 300.0
EXPIRE_S = 30 * 86400.0
SEEN_WRITE_S = 3600.0            # write "seen" at most this often per phone (no disk churn on every poll)
MAX_PHONES = 32
HANDOFF_S = 60.0
COOKIE = "skipper_phone"
B32 = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I
# 4-letter words, easy to read across a room and to type; no look-alikes
WORDS = ("PINE", "LAKE", "BEAR", "MOSS", "FERN", "HAWK", "WOLF", "DUNE", "REEF", "TIDE", "SNOW", "RAIN", "STAR",
         "MOON", "SAGE", "PEAK", "COVE", "MINT", "PLUM", "KITE", "BOLT", "DOVE", "FROG", "GOLD", "JADE", "LIME",
         "NEST", "OWLS", "ROCK", "SEAL", "TUNA", "VINE", "WAVE", "YAKS", "ZINC", "CLAY", "DEER", "ELMS", "FOAM",
         "HILL")


def _h(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def phone_name(user_agent):
    """a friendly default name from the browser's user agent ("iPhone", "Pixel 8", "Android phone")."""
    ua = user_agent or ""
    for key, name in (("iPhone", "iPhone"), ("iPad", "iPad")):
        if key in ua:
            return name
    if "Android" in ua:
        # "Linux; Android 14; Pixel 8 Build/..." or "...; Pixel 8)": the model sits after the version
        try:
            part = ua.split("Android", 1)[1].split(")", 1)[0]
            bits = [b.strip() for b in part.split(";")]
            model = bits[1].split(" Build")[0].strip() if len(bits) > 1 else ""
            if model and model != "K" and len(model) <= 24:
                return model
        except IndexError:
            pass
        return "Android phone"
    if "Macintosh" in ua:
        return "Mac"
    if "Windows" in ua:
        return "Windows PC"
    return "Phone"


class Pairing:
    def __init__(self, path, clock=time.time, rand=secrets):
        self.path, self.clock, self.rand = Path(path), clock, rand
        self.lock = threading.Lock()
        self.phones = self._load()
        self.code, self.word, self.code_at = None, None, 0.0
        self.paired_at = None        # last time a phone paired (the tv says "phone joined" and hides the code)
        self.show_until = 0.0        # someone asked the tv to show the code (a phone's button, or the tv remote)
        self.handoffs = {}           # one-time code -> (phone id, issued): a paired phone moving to the .local name
        self._new_code(self.clock())

    # ----- storage -----

    def _load(self):
        try:
            v = json.loads(self.path.read_text())
            ph = v.get("phones") if isinstance(v, dict) else None
            return {k: p for k, p in (ph or {}).items() if isinstance(p, dict) and isinstance(p.get("h"), str)}
        except (OSError, ValueError):
            return {}

    def _save(self):
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"phones": self.phones}))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def _expire(self, now):
        gone = [k for k, p in self.phones.items() if now - p.get("seen", p.get("created", 0)) > EXPIRE_S]
        for k in gone:
            del self.phones[k]
        return bool(gone)

    # ----- codes -----

    def _new_code(self, now):
        self.code = "".join(self.rand.choice(B32) for _ in range(8))
        word = self.rand.choice(WORDS)
        while word == self.word:
            word = self.rand.choice(WORDS)
        self.word, self.code_at = word, now

    def current(self, now=None):
        """the code + word the tv shows now (a fresh pair once the old one is used or expired)."""
        now = self.clock() if now is None else now
        with self.lock:
            if now - self.code_at > CODE_TTL_S:
                self._new_code(now)
            return {"code": self.code, "word": self.word, "expires_in": round(CODE_TTL_S - (now - self.code_at))}

    def ask_to_show(self, secs=60.0, now=None):
        now = self.clock() if now is None else now
        self.show_until = now + secs

    def showing(self, now=None):
        now = self.clock() if now is None else now
        return now < self.show_until

    # ----- pairing -----

    def handoff(self, pid, now=None):
        """a one-time code (good for HANDOFF_S) that moves this paired phone to another address of the same box."""
        now = self.clock() if now is None else now
        with self.lock:
            self.handoffs = {k: v for k, v in self.handoffs.items() if now - v[1] <= HANDOFF_S}
            code = "H" + "".join(self.rand.choice(B32) for _ in range(15))
            self.handoffs[code] = (pid, now)
            return code

    def redeem(self, code=None, word=None, user_agent="", now=None):
        """a phone presents the code (from the qr) or the word (typed). returns its cookie value, or None."""
        now = self.clock() if now is None else now
        with self.lock:
            moving = self.handoffs.pop(code, None) if isinstance(code, str) else None
            if moving is not None:
                old, at = moving
                if now - at > HANDOFF_S or old not in self.phones:
                    return None
                name = self.phones.pop(old)["name"]
                pid, secret = self.rand.token_hex(6), self.rand.token_urlsafe(24)
                self.phones[pid] = {"h": _h(secret), "name": name, "created": now, "seen": now}
                self._save()
                return f"{pid}.{secret}"
            if now - self.code_at > CODE_TTL_S:
                return None
            ok = (isinstance(code, str) and hmac.compare_digest(code.upper(), self.code)) or \
                 (isinstance(word, str) and hmac.compare_digest(word.strip().upper(), self.word))
            if not ok:
                return None
            self._new_code(now)        # single use: the next phone gets a fresh one
            self._expire(now)
            if len(self.phones) >= MAX_PHONES:   # drop the least recently seen
                oldest = min(self.phones, key=lambda k: self.phones[k].get("seen", 0))
                del self.phones[oldest]
            pid, secret = self.rand.token_hex(6), self.rand.token_urlsafe(24)
            self.phones[pid] = {"h": _h(secret), "name": phone_name(user_agent), "created": now, "seen": now}
            self._save()
            self.paired_at, self.show_until = now, 0.0
            return f"{pid}.{secret}"

    def check(self, cookie, now=None):
        """the phone id for a valid cookie value, else None. touches its "seen" (written at most hourly)."""
        if not isinstance(cookie, str) or "." not in cookie:
            return None
        now = self.clock() if now is None else now
        pid, secret = cookie.split(".", 1)
        with self.lock:
            p = self.phones.get(pid)
            if p is None or not hmac.compare_digest(p["h"], _h(secret)):
                return None
            if now - p.get("seen", 0) > EXPIRE_S:
                del self.phones[pid]
                self._save()
                return None
            if now - p.get("seen", 0) > SEEN_WRITE_S:
                p["seen"] = now
                self._save()
            return pid

    def name_of(self, pid):
        p = self.phones.get(pid)
        return p["name"] if p else None

    def rename(self, pid, name):
        name = " ".join(str(name or "").split())[:24]
        if not name:
            return False
        with self.lock:
            if pid not in self.phones:
                return False
            self.phones[pid]["name"] = name
            self._save()
            return True

    def forget(self, pid):
        with self.lock:
            if self.phones.pop(pid, None) is None:
                return False
            self._save()
            return True

    def forget_all(self):
        with self.lock:
            n = len(self.phones)
            self.phones = {}
            self._save()
            self._new_code(self.clock())
            return n

    def count(self, now=None):
        now = self.clock() if now is None else now
        with self.lock:
            if self._expire(now):
                self._save()
            return len(self.phones)

    def listing(self, me=None):
        return sorted(({"id": k, "name": p["name"], "seen": p.get("seen"), "me": k == me}
                       for k, p in self.phones.items()), key=lambda x: -(x["seen"] or 0))
