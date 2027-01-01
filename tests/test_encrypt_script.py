import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "src" / "hetzner_arch_luks" / "resources" / "setup" / "encrypt_root.sh"
RECORD = ROOT / "tests" / "stubs" / "record"
LIMIT = "/proc/sys/dev/raid/speed_limit_max"
COMMANDS = (
    "vgscan vgchange mount umount mkdir cp vgremove cat cryptsetup "
    "pvcreate vgcreate lvcreate mkfs.btrfs mkswap chroot"
).split()


class EncryptScriptTest(unittest.TestCase):
    def run_script(self, answer):
        with tempfile.TemporaryDirectory() as folder:
            calls = Path(folder) / "calls"
            calls.touch()
            for command in COMMANDS:
                (Path(folder) / command).symlink_to(RECORD)
            script = Path(folder) / "encrypt_root.sh"
            script.write_text(SCRIPT.read_text().replace(LIMIT, str(Path(folder) / "limit")))
            env = {"PATH": f"{folder}:{os.environ['PATH']}", "CALLS": str(calls)}
            done = subprocess.run(["bash", str(script)], input=answer, env=env, capture_output=True, text=True, check=False)
            return done, calls.read_text().splitlines()

    def test_nothing_is_removed_without_a_yes(self):
        done, calls = self.run_script("no\n")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("umount /mnt", calls)
        self.assertEqual([call for call in calls if call.startswith(("vgremove", "cryptsetup"))], [])


if __name__ == "__main__":
    unittest.main()
