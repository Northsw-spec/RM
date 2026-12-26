import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from redmi_partition_reset import Fastboot, UsbCandidate, probe_usb


class UsbDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.sysfs = root / "sys"
        self.devfs = root / "dev"
        self.sysfs.mkdir()
        device = self.sysfs / "1-2"
        device.mkdir()
        for field, value in {
            "idVendor": "2717", "idProduct": "ff48", "busnum": "1", "devnum": "4",
        }.items():
            (device / field).write_text(value)
        self.interface = self.sysfs / "1-2:1.0"
        self.interface.mkdir()
        for field, value in {
            "bInterfaceClass": "ff", "bInterfaceSubClass": "42", "bInterfaceProtocol": "03",
        }.items():
            (self.interface / field).write_text(value)
        self.node = self.devfs / "001" / "004"
        self.node.parent.mkdir(parents=True)
        self.node.touch()

    def test_detects_fastboot_and_access(self):
        with patch("redmi_partition_reset.os.access", return_value=True):
            self.assertEqual(
                probe_usb(self.sysfs, self.devfs),
                [UsbCandidate("2717:ff48", str(self.node), True)],
            )
        with patch("redmi_partition_reset.os.access", return_value=False):
            self.assertFalse(probe_usb(self.sysfs, self.devfs)[0].writable)

    def test_ignores_adb_and_disconnected_devices(self):
        (self.interface / "bInterfaceProtocol").write_text("01")
        self.assertEqual(probe_usb(self.sysfs, self.devfs), [])
        (self.interface / "bInterfaceProtocol").write_text("03")
        (self.sysfs / "1-2" / "idVendor").unlink()
        self.assertEqual(probe_usb(self.sysfs, self.devfs), [])
        self.assertIsNone(probe_usb(self.sysfs / "missing", self.devfs))

    def test_missing_device_node_is_reported(self):
        self.node.unlink()
        self.assertIsNone(probe_usb(self.sysfs, self.devfs)[0].writable)

    def test_diagnosis_is_read_only_and_explains_permissions(self):
        tool = Fastboot("unused")
        result = subprocess.CompletedProcess(["devices", "-l"], 0, "", "no permissions")
        with patch.object(tool, "run", return_value=result) as run, patch(
            "redmi_partition_reset.probe_usb",
            return_value=[UsbCandidate("2717:ff48", "/dev/bus/usb/001/004", False)],
        ):
            report = tool.diagnose_usb()
        run.assert_called_once_with(["devices", "-l"])
        self.assertIn("saknar läs- eller skrivrättighet", report)
        self.assertIn("android-udev-rules", report)
        self.assertIn("ändrar inga telefonpartitioner", report)
