"""the docs match the code (tools/check_docs.py), and the check notices when they stop matching."""
import importlib.util
import shutil
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TOOL = REPO / "tools/check_docs.py"


def load():
    spec = importlib.util.spec_from_file_location("check_docs", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# a release tarball has no site/, image/ or .github/, so links into them can't be checked there
@unittest.skipUnless(TOOL.exists() and (REPO / ".github").exists() and (REPO / "image").exists(), "needs the full repo")
class TestDocs(unittest.TestCase):
    def test_docs_match_the_code(self):
        self.assertEqual(load().check(REPO), [])

    def broken(self, name, old, new):
        """the check's findings after one edit to a copy of the repo."""
        with tempfile.TemporaryDirectory() as t:
            root = Path(t) / "repo"
            shutil.copytree(REPO, root, ignore=shutil.ignore_patterns(".git", ".venv", "node_modules", "*.onnx", "*.woff2"))
            f = root / name
            text = f.read_text(encoding="utf-8")
            self.assertIn(old, text)
            f.write_text(text.replace(old, new), encoding="utf-8")
            return "\n".join(load().check(root))

    def test_a_changed_setting_is_noticed(self):
        out = self.broken("pi/systemd/adswap-live.service", "--max-cover-s 540", "--max-cover-s 300")
        self.assertIn('should say "for more than 5 minutes"', out)

    def test_a_new_command_must_be_described(self):
        out = self.broken("pi/skipper", "#   skipper version", "#   skipper dance   new\n#   skipper version")
        self.assertIn("`skipper dance` exists but isn't described", out)

    def test_a_removed_command_is_noticed(self):
        out = self.broken("pi/skipper", "#   skipper demo ", "#   (gone) ")
        self.assertIn("`skipper demo` is not a command", out)

    def test_a_renamed_button_is_noticed(self):
        out = self.broken("pi/adswap/remote.html", "Cover this ad", "Hide it")
        self.assertIn('tap "Cover this ad"', out)

    def test_dead_links_paths_and_options_are_noticed(self):
        out = self.broken("docs/everyday.md", "# Everyday use",
                          "# Everyday use\n[a](nope.md) [b](removing.md#nope) `pi/nope.py` `./install.sh --nope`")
        for s in ("link to nope.md", "link to removing.md#nope", "pi/nope.py doesn't exist", "option --nope"):
            self.assertIn(s, out)


if __name__ == "__main__":
    unittest.main()
