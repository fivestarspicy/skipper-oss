"""find recordings on youtube tv by search, in a hidden scratch tab (the tv tab is never touched). read-only: it only
loads tv.youtube.com/search?q=... and reads the links; it never clicks anything.

  python3 -m adswap.ytsearch survivor [--match REGEX] [--have DIR] [--wait 12]

prints one json line per result: {"watch_id", "text"}; --have DIR drops ids that already have DIR/<id>.json (a skip
map). used by tools/survivor_nightly.sh. based on the hand-run ~/adswap-stage-20261116/ytsearch.py of 11-21, but
through remote.scratch_tab (a background tab, closed afterwards) instead of /json/new.
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote

from adswap.recorder import watch_id

SEARCH_URL = "https://tv.youtube.com/search?q="
# every watch link on the results page + the text of its tile. a hidden tab has no innerText: textContent
RESULTS_JS = """JSON.stringify([...document.querySelectorAll('a[href*="watch/"]')].slice(0, 80).map(a => [
  a.getAttribute('href'),
  ((a.closest('ytu-tile,ytu-grid-tile,[class*=tile]') || a.parentElement.parentElement || a).textContent || '')
    .replace(/\\s+/g, ' ').trim().slice(0, 200)]))"""


def pick(rows, match=None, have=()):
    """pure: [[href, text], ...] -> [{"watch_id", "text"}] in page order, one per watch id, text matching `match`
    (a regex, case-insensitive; None = all), ids in `have` dropped."""
    pat = re.compile(match, re.I) if match else None
    out, seen = [], set(have)
    for r in rows or []:
        if not isinstance(r, (list, tuple)) or len(r) != 2:
            continue
        href, text = r
        if not isinstance(href, str):
            continue
        wid = watch_id(href if href.startswith("http") else "https://tv.youtube.com/" + href.lstrip("/"))
        text = text if isinstance(text, str) else ""
        if not wid or wid in seen or (pat is not None and not pat.search(text)):
            continue
        seen.add(wid)
        out.append({"watch_id": wid, "text": text})
    return out


def search(query, wait=12.0, sleep=time.sleep):
    """the raw [[href, text], ...] of the search page, read in a hidden scratch tab."""
    from adswap import remote
    cdp = remote.open_cdp()
    try:
        # the #adswap-scratch tag keeps player.pick_tab (live.py, collect) off this tab, as with the remote's guide tab
        with remote.scratch_tab(cdp, set(), url=SEARCH_URL + quote(query) + remote.SCRATCH_TAG) as tab:
            sleep(wait)
            raw = tab.eval(RESULTS_JS)
    finally:
        cdp.close()
    return json.loads(raw) if raw else []


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("query")
    ap.add_argument("--match", help="keep results whose tile text matches this regex (default: the query)")
    ap.add_argument("--have", help="folder of <watch_id>.json skip maps: those ids are dropped")
    ap.add_argument("--wait", type=float, default=12.0, help="seconds for the results page to render")
    a = ap.parse_args(argv)
    have = {p.stem for p in Path(a.have).expanduser().glob("*.json")} if a.have else set()
    for r in pick(search(a.query, a.wait), a.match or re.escape(a.query), have):
        print(json.dumps(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
