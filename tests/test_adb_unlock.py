import argparse
import contextlib
import io
import subprocess
import unittest
from unittest.mock import patch

from redmi_partition_reset import (
    ADB_LOCK_FILES,
    AUTO_PASSWORD,
    Adb,
    detect_edl,
    parse_partition_size,
    run_adb_unlock,
)


class SimulatedAdb(Adb):
    """Simulerar ADB-kommandon och spelar in anropen."""

    def __init__(self):
        super().__init__("simulated-adb")
        self.serials = [("TESTADB123", "device")]
        self.calls = []
        self.removed_locks = []
        self.rebooted_to = []
        self.set_pins = []
        self.sqlite_calls = []
        self.testharness_supported = True

    def run(self, args, timeout=30):
        self.calls.append(tuple(args))
        if args == ["devices"]:
            stdout = "List of devices attached\n" + "".join(
                f"{serial}\t{state}\n" for serial, state in self.serials
            )
            return subprocess.CompletedProcess(args, 0, stdout, "")
        if args[:2] != ["-s", "TESTADB123"]:
            raise AssertionError(f"Fel enhet i kommando {args}")
        cmd = args[2:]
        if cmd[0] == "shell":
            shell = cmd[1:]
            if shell[0] == "rm":
                self.removed_locks.append(shell[-1])
                return subprocess.CompletedProcess(args, 0, "", "")
            if shell[0] == "locksettings":
                self.set_pins.append(shell[-1])
                return subprocess.CompletedProcess(args, 0, "", "")
            if shell[0] == "sqlite3":
                self.sqlite_calls.append(shell[1:])
                return subprocess.CompletedProcess(args, 0, "", "")
            if shell[:3] == ["cmd", "testharness", "enable"]:
                if self.testharness_supported:
                    return subprocess.CompletedProcess(args, 0, "", "")
                return subprocess.CompletedProcess(args, 1, "", "Error: not supported")
            if shell[0] == "reboot":
                self.rebooted_to.append(shell[-1])
                return subprocess.CompletedProcess(args, 0, "", "")
        if cmd[0] == "reboot":
            self.rebooted_to.append(cmd[1])
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 1, "", "FAILED")


class AdbUnlockTests(unittest.TestCase):
    def setUp(self):
        self.adb = SimulatedAdb()
        self.messages = []

    def test_devices_parses_serials_and_states(self):
        self.adb.serials = [("AAA", "device"), ("BBB", "unauthorized"), ("CCC", "offline")]
        self.assertEqual(
            self.adb.devices(),
            [("AAA", "device"), ("BBB", "unauthorized"), ("CCC", "offline")],
        )

    def test_one_device_requires_exactly_one_authorized(self):
        self.adb.serials = [("AAA", "device"), ("BBB", "unauthorized")]
        self.assertEqual(self.adb.one_device(), "AAA")
        self.adb.serials = [("AAA", "unauthorized"), ("BBB", "offline")]
        with self.assertRaisesRegex(Exception, "Ingen auktoriserad"):
            self.adb.one_device()
        self.adb.serials = [("AAA", "device"), ("BBB", "device")]
        with self.assertRaisesRegex(Exception, "exakt en"):
            self.adb.one_device()

    def test_remove_locks_deletes_every_lock_file(self):
        removed = self.adb.remove_locks("TESTADB123", self.messages.append)
        self.assertEqual(removed, list(ADB_LOCK_FILES))
        self.assertEqual(self.adb.removed_locks, list(ADB_LOCK_FILES))
        for path in ADB_LOCK_FILES:
            self.assertIn(path, self.adb.removed_locks)

    def test_reboot_recovery_and_edl(self):
        self.adb.reboot_recovery("TESTADB123")
        self.adb.reboot_edl("TESTADB123")
        self.assertIn("recovery", self.adb.rebooted_to)
        self.assertIn("edl", self.adb.rebooted_to)

    def test_factory_reset_prefers_testharness(self):
        method = self.adb.factory_reset("TESTADB123", self.messages.append)
        self.assertEqual(method, "testharness")
        self.assertNotIn("recovery", self.adb.rebooted_to)

    def test_factory_reset_falls_back_to_recovery(self):
        self.adb.testharness_supported = False
        method = self.adb.factory_reset("TESTADB123", self.messages.append)
        self.assertEqual(method, "recovery")
        self.assertIn("recovery", self.adb.rebooted_to)

    def test_detect_edl_finds_qualcomm(self):
        lsusb_output = (
            "Bus 001 Device 001: ID 1d6b:0002 Linux Foundation 2.0 root hub\n"
            "Bus 001 Device 002: ID 05c6:9008 Qualcomm HS-USB QDLoader 9008\n"
            "Bus 002 Device 001: ID 2717:ff48 Xiaomi Inc.\n"
        )
        result = subprocess.CompletedProcess(["lsusb"], 0, lsusb_output, "")
        with patch("redmi_partition_reset.subprocess.run", return_value=result):
            found = detect_edl()
        self.assertEqual(len(found), 1)
        self.assertIn("05c6:9008", found[0])

    def test_detect_edl_empty_when_no_qualcomm(self):
        lsusb_output = "Bus 001 Device 001: ID 1d6b:0002 Linux Foundation 2.0 root hub\n"
        result = subprocess.CompletedProcess(["lsusb"], 0, lsusb_output, "")
        with patch("redmi_partition_reset.subprocess.run", return_value=result):
            self.assertEqual(detect_edl(), [])

    def test_run_adb_unlock_full_flow(self):
        self.adb.testharness_supported = False
        with patch("redmi_partition_reset.Adb", return_value=self.adb), patch(
            "redmi_partition_reset.resolve_adb", return_value="simulated-adb"
        ), patch("sys.stdin.isatty", return_value=True), patch(
            "builtins.input", return_value="RADERA TESTADB123"
        ), patch("redmi_partition_reset.detect_edl", return_value=[]), contextlib.redirect_stdout(
            io.StringIO()
        ) as out:
            args = argparse.Namespace(fastboot="", adb="", adb_unlock=True)
            self.assertEqual(run_adb_unlock(args), 0)
        text = out.getvalue()
        self.assertIn("TESTADB123", text)
        self.assertEqual(self.adb.removed_locks, list(ADB_LOCK_FILES))
        self.assertIn(AUTO_PASSWORD, self.adb.set_pins)
        self.assertEqual(self.adb.rebooted_to[-1], "recovery")

    def test_run_adb_unlock_abort_on_wrong_confirmation(self):
        with patch("redmi_partition_reset.Adb", return_value=self.adb), patch(
            "redmi_partition_reset.resolve_adb", return_value="simulated-adb"
        ), patch("sys.stdin.isatty", return_value=True), patch(
            "builtins.input", return_value="avbryt"
        ), contextlib.redirect_stdout(io.StringIO()):
            args = argparse.Namespace(fastboot="", adb="", adb_unlock=True)
            self.assertEqual(run_adb_unlock(args), 1)
        # Låsen har fortfarande tagits bort innan fabriksåterställningsbekräftelsen.
        self.assertEqual(self.adb.removed_locks, list(ADB_LOCK_FILES))
        self.assertEqual(self.adb.rebooted_to, [])

    def test_parse_partition_size_handles_implicit_hex(self):
        # Redmi/Qualcomm rapporterar ofta hex UTAN 0x-prefix (implicit hex).
        self.assertEqual(parse_partition_size("0x4723FBE00"), 0x4723FBE00)
        self.assertEqual(parse_partition_size("4723FBE00"), 0x4723FBE00)
        self.assertEqual(parse_partition_size("3321fa800"), 0x3321fa800)
        # Decimalt och med tusentalsavgränsare/enhetssuffix.
        self.assertEqual(parse_partition_size("25804648448"), 25804648448)
        self.assertEqual(parse_partition_size("1,024 B"), 1024)
        # Obekant format -> None (okänd storlek, avbryter inte).
        self.assertIsNone(parse_partition_size("not-a-size"))
        self.assertIsNone(parse_partition_size(""))

    def test_adb_devices_filters_daemon_lines(self):
        daemon_output = (
            "* daemon started successfully\n"
            "List of devices attached\n"
            "62414ba27d91\tdevice\n"
            "* (daemon)\n"
        )
        with patch.object(self.adb, "run", return_value=subprocess.CompletedProcess(
            ["devices"], 0, daemon_output, ""
        )):
            devices = self.adb.devices()
        # Daemon-rader ska filtreras bort; bara riktiga enheter återstår.
        self.assertEqual(devices, [("62414ba27d91", "device")])

    def test_clear_lock_settings_uses_sqlite3(self):
        result = self.adb.clear_lock_settings("TESTADB123", self.messages.append)
        self.assertTrue(result)
        self.assertEqual(len(self.adb.sqlite_calls), 1)
        self.assertIn("settings.db", self.adb.sqlite_calls[0][0])


if __name__ == "__main__":
    unittest.main()
