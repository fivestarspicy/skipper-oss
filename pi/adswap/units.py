"""put skipper's systemd user units in place without losing what someone changed in theirs. install.sh runs it.

  python3 -m adswap.units --box ~/adswap-box --before DIR adswap-live.service ...

people are told to edit these files (another tv mode, their own channels), and a release may change them too. so this is
a three-way merge: what was shipped last time, what the file says now, what is shipped this time. a flag, setting or
line someone added, changed or took out stays that way; everything else follows the release. delete a unit file and run
install.sh again to go back to the shipped one.

what was shipped last time is kept in <box>/systemd/.installed. stdlib only: it runs without the venv.
"""
import argparse
import os
import re
import shutil
import sys
from pathlib import Path

TOKEN = re.compile(r"""(?:[^\s"']|"[^"]*"|'[^']*')+""")


def parse(text):
    """[(section, key, value)], comments and empty lines left out, "\\" line ends joined."""
    out, section = [], ""
    for line in re.sub(r"\\\n\s*", " ", text).splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line
        elif "=" in line and line[0] not in "#;":
            k, v = line.split("=", 1)
            out.append((section, k.strip(), v.strip()))
    return out


def split_flags(cmd):
    """'python -m x --a 1 --b' -> (['python', '-m', 'x'], {'--a': ['--a', '1'], '--b': ['--b']}), quotes kept."""
    head, flags, cur = [], {}, None
    for t in TOKEN.findall(cmd):
        if t.startswith("--"):
            cur = flags[t.split("=", 1)[0]] = [t]
        else:
            (head if cur is None else cur).append(t)
    return head, flags


def _same(a, b):
    """'--a=1' and '--a "1"' are the same thing."""
    return a == b or [re.sub("[\"']", "", x) for x in " ".join(a).replace("=", " ").split()] == \
        [re.sub("[\"']", "", x) for x in " ".join(b).replace("=", " ").split()]


def merge_command(base, mine, new):
    """(command, [flags kept as they were changed])."""
    (bh, bf), (mh, mf), (nh, nf) = map(split_flags, (base, mine, new))
    out, kept = dict(nf), []
    for f in [*mf, *(f for f in bf if f not in mf)]:
        if f in mf and f in bf and _same(mf[f], bf[f]):
            continue
        if f in mf:
            if f in nf and _same(mf[f], nf[f]):
                continue
            out[f] = mf[f]
        elif out.pop(f, None) is None:
            continue
        kept.append(f)
    head = nh
    if mh != bh and mh != nh:
        head = mh
        kept.append("the command")
    return " ".join([*head, *(t for ts in out.values() for t in ts)]), kept


def _id(d):
    """which setting a line is: its key, and for Environment= the variable."""
    return (d[0], d[1], d[2].strip("\"'").split("=", 1)[0] if d[1] == "Environment" else "")


def merge(base, mine, new):
    """(unit text, [what was kept]). names only, never values: a value may be a secret, and this gets logged."""
    b, m, n = parse(base), parse(mine), parse(new)
    lines, kept = new.splitlines(), []
    one = lambda ds: [d for d in ds if d[1] == "ExecStart"]   # noqa: E731
    merged_cmd = len(one(b)) == len(one(m)) == len(one(n)) == 1
    if merged_cmd:
        cmd, kept = merge_command(one(b)[0][2], one(m)[0][2], one(n)[0][2])
        if kept:
            lines = _replace(lines, one(n)[0], [(*one(n)[0][:2], cmd)])
        b, m = ([d for d in ds if d[1] != "ExecStart"] for ds in (b, m))
    removed, added = list(b), []
    for d in m:
        removed.remove(d) if d in removed else added.append(d)
    for d in added:
        was = next((r for r in removed if _id(r) == _id(d)), None)
        if was:
            removed.remove(was)
        if d in n:
            continue
        same = [x for x in n if _id(x) == _id(d)]
        spot = was if was in n else same[0] if was and len(same) == 1 else None
        lines = _replace(lines, spot, [d]) if spot else _append(lines, d)
        kept.append(_id(d)[2] or d[1])
    for d in removed:
        if d in n:
            lines = _replace(lines, d, [])
            kept.append(_id(d)[2] or d[1])
    return "\n".join(lines) + "\n", kept


def _find(lines, d):
    section = ""
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s
        elif parse(f"{section}\n{s}") == [d]:
            return i
    return None


def _replace(lines, d, new):
    i = _find(lines, d)
    return lines if i is None else [*lines[:i], *(f"{k}={v}" for _, k, v in new), *lines[i + 1:]]


def _append(lines, d):
    """at the end of its section."""
    section, k, v = d
    if section not in (x.strip() for x in lines):
        return [*lines, "", section, f"{k}={v}"]
    i = [x.strip() for x in lines].index(section) + 1
    end = i
    while i < len(lines) and not lines[i].startswith("["):
        if lines[i].strip():
            end = i + 1
        i += 1
    return [*lines[:end], f"{k}={v}", *lines[end:]]


def put(name, box, unit_dir, uid=1000):
    """install one unit. returns what was kept from the one that was there."""
    shipped = Path(box) / "systemd" / name
    installed = Path(box) / "systemd/.installed" / name
    target = Path(unit_dir) / name
    new, kept = shipped.read_text(), []
    out = new
    if target.exists():
        base = installed if installed.is_file() else shipped
        mine = target.read_text().replace(f"/run/user/{uid}/", "/run/user/1000/")
        mine = re.sub(rf"/run/user/{uid}$", "/run/user/1000", mine, flags=re.M)
        out, kept = merge(base.read_text(), mine, new)
    tmp = target.with_name(f".{name}.tmp")
    tmp.touch(mode=0o600)
    tmp.write_text(out.replace("/run/user/1000", f"/run/user/{uid}"))
    shutil.copymode(target if target.exists() else shipped, tmp)
    os.replace(tmp, target)
    installed.parent.mkdir(exist_ok=True)
    shutil.copyfile(shipped, installed)
    return kept


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--box", required=True)
    ap.add_argument("--unit-dir", default=str(Path.home() / ".config/systemd/user"))
    ap.add_argument("--uid", type=int, default=os.getuid())
    ap.add_argument("--present", action="store_true", help="only units this box already has")
    ap.add_argument("units", nargs="*", help="unit file names (default: every one the box ships)")
    a = ap.parse_args(argv)
    names = a.units or sorted(p.name for p in (Path(a.box) / "systemd").glob("adswap-*") if p.suffix in (".service", ".timer"))
    Path(a.unit_dir).mkdir(parents=True, exist_ok=True)
    for name in names:
        if a.present and not (Path(a.unit_dir) / name).is_file():
            continue
        kept = put(name, a.box, a.unit_dir, a.uid)
        if kept:
            print(f"  ok   kept your changes in {name}: {', '.join(kept)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
