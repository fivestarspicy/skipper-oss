"""tiny chromium devtools client. usage:
  cdp.py nav <url>          navigate the first page tab
  cdp.py eval <js>          evaluate js, print result
  cdp.py shot <out.png>     screenshot of the tab's own surface
CDP_TAB=<substring> picks the tab whose url contains it (default: the first page tab)."""
import base64, itertools, json, os, sys, urllib.request
import websocket

tabs = [t for t in json.load(urllib.request.urlopen("http://localhost:9222/json/list")) if t["type"] == "page"]
pick = os.environ.get("CDP_TAB")
tab = next((t for t in tabs if pick in t["url"]), None) if pick else tabs[0]
if tab is None:
    sys.exit(f"no tab matching {pick!r}")
ws = websocket.create_connection(tab["webSocketDebuggerUrl"], timeout=30, suppress_origin=True)
ids = itertools.count(1)


def call(method, **params):
    i = next(ids)
    ws.send(json.dumps({"id": i, "method": method, "params": params}))
    while True:
        m = json.loads(ws.recv())
        if m.get("id") == i:
            return m.get("result", m)


cmd, arg = sys.argv[1], sys.argv[2]
if cmd == "nav":
    print(call("Page.navigate", url=arg))
elif cmd == "eval":
    r = call("Runtime.evaluate", expression=arg, returnByValue=True, awaitPromise=True)
    print(json.dumps(r.get("result", r).get("value", r)))
elif cmd == "shot":
    r = call("Page.captureScreenshot", format="png")
    open(arg, "wb").write(base64.b64decode(r["data"]))
    print("wrote", arg)
