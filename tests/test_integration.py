import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from redmi_partition_reset import Fastboot
from virtual_phone import SERIAL, simulated_phone


APP = Path(__file__).resolve().parents[1] / "redmi_partition_reset.py"


class IntegrationTests(unittest.TestCase):
    def exercise_phone(self, real_fastboot=None):
        with simulated_phone(real_fastboot) as (shim, storage):
            scan = subprocess.run(
                [sys.executable, str(APP), "--fastboot", str(shim), "--scan"],
                capture_output=True, text=True, timeout=60, check=False,
            )
            self.assertEqual(scan.returncode, 0, scan.stderr)
            self.assertIn(SERIAL, scan.stdout)
            self.assertFalse((storage / "erases.log").exists())
            tool = Fastboot(str(shim))
            messages = []
            tool.erase(tool.inspect(), messages.append)
            self.assertEqual((storage / "erases.log").read_text().splitlines(), ["userdata", "metadata"])
            for name in ("userdata", "metadata"):
                self.assertEqual((storage / f"{name}.img").read_bytes(), b"\xff" * 4096)
            self.assertEqual((storage / "boot.img").read_bytes(), b"\x03" * 4096)
            self.assertEqual(sum("bekräftade" in message for message in messages), 2)

    def test_file_backed_phone(self):
        self.exercise_phone()

    @unittest.skipUnless(shutil.which("fastboot"), "Debians fastboot saknas")
    def test_native_fastboot_over_loopback(self):
        self.exercise_phone(shutil.which("fastboot"))
