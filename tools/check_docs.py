#!/usr/bin/env python3
"""do the docs still match the code? exits 1 and lists every mismatch. standard library only, takes a second.

    python3 tools/check_docs.py

what it compares, in every .md file of the repo:
  links      relative links and #headings lead somewhere
  files      `pi/...`, `tools/...`, `docs/...`, `image/...` paths in backticks exist
  commands   every `skipper xyz` is a real command, and docs/everyday.md covers every real command
  options    --options on lines about skipper, install.sh or adswap exist in the code
  services   adswap-*.service / .timer names exist in pi/systemd
  buttons    "tap **Name**" is a button the phone remote really has
  facts      the numbers in FACTS below, read from the code
  results    docs/how-it-works.md has the same test results as the README

to protect a new number: put the sentence in FACTS with {} where the number goes, and say where the code keeps it.
it can't tell whether an explanation is still a good one. that takes a reader.
"""
import html
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", ".venv", "node_modules", ".pytest_cache"}
UNIT = "pi/systemd/adswap-live.service"
NUMBER_WORDS = {3: "three"}


def num(x):
    return f"{float(x):g}"


# (doc, sentence with {}, code file, regex whose group 1 is the value, value -> text in the doc)
FACTS = [
    ("docs/everyday.md", ":{}` on your phone", "pi/systemd/adswap-remote.service", r"--port (\d+)", str),
    ("docs/everyday.md", ":{}/nerd`", "pi/systemd/adswap-remote.service", r"--port (\d+)", str),
    ("docs/everyday.md", "between {} and 5 am", "pi/systemd/adswap-update.timer", r"OnCalendar=\*-\*-\* 0?(\d+):00", str),
    ("docs/how-it-works.md", "for more than {} minutes", UNIT, r"--max-cover-s (\d+)", lambda s: num(int(s) / 60)),
    ("docs/troubleshooting.md", "for more than {} minutes", UNIT, r"--max-cover-s (\d+)", lambda s: num(int(s) / 60)),
    ("docs/how-it-works.md", "at least {}% sure", UNIT, r"--enter ([\d.]+)", lambda s: num(float(s) * 100)),
    ("docs/how-it-works.md", "drops below {}%", UNIT, r"--leave ([\d.]+)", lambda s: num(float(s) * 100)),
    ("docs/how-it-works.md", "stops coming for {} seconds", "pi/adswap/live.py",
     r'"--cover-timeout", type=float, default=([\d.]+)', num),
    ("docs/how-it-works.md", "runs the TV at {}p, 60 times", UNIT, r"--pin-output \d+x(\d+)@60", str),
    ("docs/make-it-yours.md", "more than {} minutes old", "pi/adswap/cover.py",
     r"getmtime\(a\.ticker\) < (\d+)", lambda s: num(int(s) / 60)),
    ("docs/make-it-yours.md", "up to {} lines", "pi/adswap/cover.py", r"if ln\.strip\(\)\]\[:(\d+)\]",
     lambda s: NUMBER_WORDS.get(int(s), s)),
    ("docs/what-to-buy.md", "**Raspberry Pi 5**, {} GB or more", "pi/adswap/preflight.py",
     r'needs a Pi with (\d+) GB of RAM', str),
    ("docs/removing.md", "`~/{}`", "pi/uninstall.sh", r'"\$HOME/(skipper-picture\.jpg)"', str),
]

# test results have no source in the code, so the README is the one place to change them. (sentence with {}, regex for
# the README). skipped while the README doesn't have the sentence
RESULTS = [
    ("**{} of ad time**", r"\*\*([\d.]+%) of ad time\*\*"),
    ("**{} of the game**", r"\*\*([\d.]+%) of the game\*\*"),
]


def md_files(root):
    return sorted(p for p in root.rglob("*.md") if not SKIP_DIRS & set(p.relative_to(root).parts))


def read(root, name):
    p = root / name
    return p.read_text(encoding="utf-8") if p.is_file() else ""


def slugs(text):
    """the #anchors github makes for a file's headings."""
    out, seen = set(), {}
    for line in re.sub(r"^```.*?^```", "", text, flags=re.S | re.M).splitlines():
        m = re.match(r"#{1,6}\s+(.+?)\s*#*$", line)
        if not m:
            continue
        s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", m[1])
        s = re.sub(r"[^\w\- ]", "", s.lower()).replace(" ", "-")
        n = seen.get(s, 0)
        seen[s] = n + 1
        out.add(f"{s}-{n}" if n else s)
    return out


def code_text(root):
    """everything an --option can be defined in: the scripts, python and units (not the docs, not the tests)."""
    files = [root / "get.sh", root / "install.sh", root / "release.sh", root / "pi/skipper"]
    for d in ("pi", "tools", "image"):
        files += [p for p in (root / d).rglob("*") if p.suffix in (".py", ".sh", ".service") and "tests" not in p.parts]
    return "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in files if p.is_file()
                     and p.name != Path(__file__).name)


def cli_commands(root):
    """the commands `skipper help` lists. the help is the comment block at the top of pi/skipper."""
    out = set()
    for line in read(root, "pi/skipper").splitlines():
        if line.startswith("set "):
            break
        m = re.match(r"#   skipper ([a-z][a-z |]*)", line)
        if m:
            names = re.split(r"\s{2,}", m[1])[0]
            out |= {w.split()[0] for w in names.split("|") if w.split()}
    return out


def remote_text(root):
    page = read(root, "pi/adswap/remote.html")
    labels = re.findall(r">([^<>{}]+)<", page) + re.findall(r"""["'`]([^"'`\n]+)["'`]""", page)
    return {" ".join(html.unescape(s).split()) for s in labels}


def code_spans(text):
    """(line number, code) for each fenced line and each `inline` span."""
    fenced = False
    for i, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif fenced:
            yield i, line.strip()
        else:
            for m in re.findall(r"`([^`]+)`", line):
                yield i, m


def check(root=ROOT):
    root = Path(root)
    bad = []
    code, commands, buttons = code_text(root), cli_commands(root), remote_text(root)
    options = set(re.findall(r"(?<![\w-])--[a-z][a-z0-9-]+", code))
    units = {p.name.removesuffix(".example") for p in (root / "pi/systemd").glob("adswap-*")}
    if not commands:
        bad.append("pi/skipper: found no commands in its help text")
    for path in md_files(root):
        text, name = path.read_text(encoding="utf-8"), path.relative_to(root).as_posix()

        prose = re.sub(r"^```.*?^```", lambda m: "\n" * m[0].count("\n"), text, flags=re.S | re.M)
        for i, line in enumerate(prose.splitlines(), 1):
            plain = re.sub(r"`[^`]*`", "", line)
            for link in re.findall(r"\]\(([^)\s]+)\)", plain) + re.findall(r'(?:src|href)="([^"]+)"', plain):
                if re.match(r"[a-z]+:|//", link):
                    continue
                target, _, anchor = link.partition("#")
                dest = (path.parent / target).resolve() if target else path
                if not dest.exists():
                    bad.append(f"{name}:{i}: link to {link}, but there's no such file")
                elif anchor and dest.suffix == ".md" and anchor not in slugs(dest.read_text(encoding="utf-8")):
                    bad.append(f"{name}:{i}: link to {link}, but that page has no such heading")
            for label in re.findall(r"\b[Tt]ap \*\*([^*]+)\*\*", line):
                if label not in buttons:
                    bad.append(f'{name}:{i}: says to tap "{label}", but the phone remote has no such button')

        for i, span in code_spans(text):
            for word in re.findall(r"(?:^|[;&|(]\s*)skipper ([a-z][a-z-]*)", span):
                if word not in commands | {"help"}:
                    bad.append(f"{name}:{i}: `skipper {word}` is not a command")
            for f in re.findall(r"^(?:pi|tools|docs|image)/[\w./-]+$", span):
                if not (root / f).exists():
                    bad.append(f"{name}:{i}: {f} doesn't exist")
            if re.search(r"\bskipper\b|install\.sh|adswap\.", span) and not re.match(r"npx |gh ", span):
                for opt in re.findall(r"(?<![\w-])--[a-z][a-z0-9-]+", span):
                    if opt not in options:
                        bad.append(f"{name}:{i}: option {opt} isn't in the code")
            for u in re.findall(r"\badswap-[a-z-]+\.(?:service|timer)\b", span):
                if u not in units:
                    bad.append(f"{name}:{i}: there's no {u} in pi/systemd")

    documented = {w for _, s in code_spans(read(root, "docs/everyday.md")) for w in re.findall(r"^skipper ([a-z]+)", s)}
    for c in sorted(commands - documented - {"doctor"}):
        bad.append(f"docs/everyday.md: `skipper {c}` exists but isn't described")

    for doc, sentence, src, pattern, show in FACTS:
        m = re.search(pattern, read(root, src))
        if not m:
            bad.append(f"tools/check_docs.py: can't find {pattern!r} in {src} any more. update FACTS")
            continue
        want = sentence.replace("{}", show(m[1]))
        if want not in " ".join(read(root, doc).split()):
            bad.append(f'{doc}: should say "{want}", because {src} has {m[0]}')
    for sentence, pattern in RESULTS:
        m = re.search(pattern, read(root, "README.md"))
        if m and sentence.replace("{}", m[1]) not in read(root, "docs/how-it-works.md"):
            bad.append(f'docs/how-it-works.md: should say "{sentence.replace("{}", m[1])}", as the README does')
    return bad


def main():
    bad = check()
    for b in bad:
        print(b)
    print(f"{len(bad)} thing{'s' if len(bad) != 1 else ''} in the docs to fix" if bad else "the docs match the code")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
