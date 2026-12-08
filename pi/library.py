"""list youtube tv recordings for a library tile (e.g. "NBA", "Seattle Seahawks"), in a tab that is NOT playing.

usage: python library.py "<tile name>"      -> lines: watch_url | title | network/when | duration
opens (or reuses) a second tab on tv.youtube.com/library, clicks the tile, and reads the RECENT list.
"""
import json
import sys
import time
import urllib.request

import websocket

PORT = 9222
_ROWS_JS = r"""(() => {
  const out = [];
  for (const a of document.querySelectorAll('a[href*="watch/"]')) {
    let row = a;
    for (let i = 0; i < 6 && row; i++) { if (row.innerText && row.innerText.split('\n').length >= 3) break; row = row.parentElement; }
    if (!row) continue;
    const lines = row.innerText.split('\n').map(s => s.trim()).filter(Boolean);
    if (lines.length > 8) continue;
    out.push({href: a.getAttribute('href'), lines});
  }
  const seen = new Set();
  return out.filter(r => { const k = r.href.split('?')[0]; if (seen.has(k)) return false; seen.add(k); return true; });
})()"""


def tabs():
    return json.load(urllib.request.urlopen(f"http://localhost:{PORT}/json/list"))


def main():
    name = sys.argv[1]
    t = next((t for t in tabs() if t["type"] == "page" and "/watch/" not in t["url"]), None)
    if t is None:
        req = urllib.request.Request(f"http://localhost:{PORT}/json/new?https://tv.youtube.com/library", method="PUT")
        t = json.load(urllib.request.urlopen(req))
        time.sleep(8)
    ws = websocket.create_connection(t["webSocketDebuggerUrl"], timeout=30, suppress_origin=True)
    n = [0]

    def ev(js):
        n[0] += 1
        ws.send(json.dumps({"id": n[0], "method": "Runtime.evaluate",
                            "params": {"expression": js, "returnByValue": True}}))
        while True:
            m = json.loads(ws.recv())
            if m.get("id") == n[0]:
                return m.get("result", {}).get("result", {}).get("value")

    ev("location.href = 'https://tv.youtube.com/library'")
    time.sleep(8)
    ok = ev(f"""(() => {{ const e = [...document.querySelectorAll('*')].find(x => x.childElementCount == 0 &&
        x.textContent.trim() == {json.dumps(name)}); if (!e) return false; let a = e;
        while (a && a.tagName != 'A') a = a.parentElement; (a || e).click(); return true; }})()""")
    if not ok:
        sys.exit(f"no tile named {name!r}")
    time.sleep(6)
    for r in ev(_ROWS_JS) or []:
        print("https://tv.youtube.com/" + r["href"], "|", " | ".join(r["lines"][:5]))
    ws.close()
    # close the browse tab: the collector attaches to the first youtube tv tab it finds
    urllib.request.urlopen(f"http://localhost:{PORT}/json/close/{t['id']}")


if __name__ == "__main__":
    main()
