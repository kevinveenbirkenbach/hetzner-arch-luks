import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "src" / "hetzner_arch_luks" / "resources" / "fix" / "kernel.sh"
STUBS = ROOT / "tests" / "stubs"
PACKAGE = "https://archive.archlinux.org/packages/l/linux/linux-6.1.arch1-1-x86_64.pkg.tar.zst"


class KernelScriptTest(unittest.TestCase):
    def run_script(self, **settings):
        with tempfile.TemporaryDirectory() as folder:
            calls = Path(folder) / "calls"
            calls.touch()
            boot = Path(folder) / "boot"
            boot.mkdir()
            script = Path(folder) / "kernel.sh"
            script.write_text(SCRIPT.read_text().replace("/var/cache/pacman/pkg/", f"{folder}/cache/").replace("/boot", str(boot)))
            env = {"PATH": f"{STUBS}:{os.environ['PATH']}", "CALLS": str(calls), **settings}
            done = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, check=False)
            return done, calls.read_text().splitlines()

    def test_pacman_loads_a_package_that_is_not_in_the_cache_itself(self):
        done, calls = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([call for call in calls if call.startswith("curl")], [])
        self.assertIn(f"pacman -U --noconfirm --disable-sandbox {PACKAGE}", calls)
        self.assertIn("mkinitcpio -P", calls)

    def test_a_package_that_pacman_refuses_ends_the_run(self):
        done, calls = self.run_script(PACMAN_REFUSES="1")
        self.assertEqual(done.returncode, 1)
        self.assertIn("pacman could not install", done.stderr)
        self.assertNotIn("mkinitcpio -P", calls)


if __name__ == "__main__":
    unittest.main()
