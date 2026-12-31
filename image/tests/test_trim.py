"""image/trim.sh against a fake apt and dpkg: it removes what is on its list, and nothing at all if apt wants more."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

TRIM = Path(__file__).resolve().parents[1] / "trim.sh"


class Trim(unittest.TestCase):
    def run_trim(self, installed, also="", apt_fails=False):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            fakes = {
                "dpkg-query": 'for p; do :; done; case " %s " in *" $p "*) printf "ii ";; *) exit 1;; esac' % " ".join(installed),
                "apt-get": """[ "$1" = -s ] || { echo "$@" >> %s/log; exit 0; }
                              %s
                              shift 2; for p in "$@" %s; do echo "Purg $p [1.0]"; done""" % (d, "exit 100" if apt_fails else "", also),
            }
            for name, body in fakes.items():
                (d / name).write_text("#!/bin/bash\n" + body + "\n")
                (d / name).chmod(0o755)
            r = subprocess.run(["bash", str(TRIM)], env={**os.environ, "PATH": f"{d}:{os.environ['PATH']}"},
                               capture_output=True, text=True)
            log = (d / "log").read_text().split() if (d / "log").exists() else []
            return r, log

    def test_removes_only_what_is_installed(self):
        r, log = self.run_trim(["vlc", "thonny", "labwc"])
        self.assertEqual((r.returncode, log), (0, ["purge", "-y", "vlc", "thonny"]))

    def test_keeps_everything_if_apt_would_take_more(self):
        r, log = self.run_trim(["vlc", "labwc"], also="labwc:arm64")
        self.assertEqual((r.returncode, log), (0, []))
        self.assertIn("labwc", r.stderr)

    def test_a_missing_list_or_a_broken_apt_does_not_stop_the_build(self):
        self.assertEqual(self.run_trim(["labwc"])[1], [])
        r, log = self.run_trim(["vlc"], apt_fails=True)
        self.assertEqual((r.returncode, log), (0, []))


if __name__ == "__main__":
    unittest.main()
