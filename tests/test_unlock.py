import argparse
import contextlib
from dataclasses import replace
import io
import shutil
import subprocess
import threading
import unittest
from unittest.mock import patch

from redmi_partition_reset import AppError, CommandTimeout, Fastboot, run_cli
from test_redmi_partition_reset import SimulatedFastboot
from virtual_phone import SERIAL, simulated_phone


class UnlockTests(unittest.TestCase):
    def test_ability_requires_an_unambiguous_report(self):
        tool = SimulatedFastboot()
        tool.variables["unlocked"] = "no"
        info = tool.inspect()
        for output, expected in (
            ("(bootloader) get_unlock_ability: 1\nFinished.", 1),
            ("(bootloader) get_unlock_ability: 0\nFinished.", 0),
            ("1\n0\n", None),
            ("Finished. Total time: 1s", None),
        ):
            with self.subTest(output=output), patch.object(
                tool, "run", return_value=subprocess.CompletedProcess([], 0, "", output)
            ):
                self.assertEqual(tool.unlock_ability(info), expected)

    def test_denied_ability_never_unlocks(self):
        tool = SimulatedFastboot()
        tool.variables["unlocked"] = "no"
        info = tool.inspect()
        with patch.object(tool, "unlock_ability", return_value=0), patch.object(tool, "run", wraps=tool.run) as run:
            with self.assertRaisesRegex(AppError, "inte är tillåten"):
                tool.unlock(info, lambda _: None)
            self.assertFalse(any(call.args[0][-2:] == ["flashing", "unlock"] for call in run.call_args_list))

    def test_unknown_ability_can_request_standard_unlock(self):
        tool = SimulatedFastboot()
        tool.variables["unlocked"] = "no"
        info = tool.inspect()
        original = tool.run
        writes = []

        def run(args, timeout=15):
            if args[-2:] == ["flashing", "unlock"]:
                writes.append(args)
                return subprocess.CompletedProcess(args, 0, "", "OKAY")
            return original(args, timeout)

        with patch.object(tool, "unlock_ability", return_value=None), patch.object(tool, "run", side_effect=run):
            tool.unlock(info, lambda _: None)
        self.assertEqual(len(writes), 1)

    def test_unlock_timeout_is_not_retried(self):
        tool = SimulatedFastboot()
        tool.variables["unlocked"] = "no"
        info = tool.inspect()
        original = tool.run
        writes = []

        def run(args, timeout=15):
            if args[-2:] == ["flashing", "unlock"]:
                writes.append(args)
                raise CommandTimeout("timeout")
            return original(args, timeout)

        with patch.object(tool, "run", side_effect=run), patch.object(tool, "unlock_ability", return_value=1):
            with self.assertRaisesRegex(AppError, "kan ha påbörjats"):
                tool.unlock(info, lambda _: None)
        self.assertEqual(len(writes), 1)

    def test_unlocked_transition_checks_identity_and_sizes(self):
        tool = SimulatedFastboot()
        tool.variables["unlocked"] = "no"
        locked = tool.inspect()
        tool.variables["unlocked"] = "yes"
        unlocked = tool.inspect()
        tool.check_unlocked_device(locked, unlocked)
        for changed in (
            replace(unlocked, serial="OTHER"),
            replace(unlocked, product="other"),
            replace(unlocked, lock_state="låst"),
            replace(unlocked, sizes=(("userdata", 1), ("metadata", 2))),
        ):
            with self.subTest(changed=changed), self.assertRaises(AppError):
                tool.check_unlocked_device(locked, changed)

    def exercise_unlock(self, real_fastboot=None):
        with simulated_phone(real_fastboot, locked=True, unlock_ability=1) as (shim, storage):
            tool = Fastboot(str(shim))
            info = tool.inspect()
            self.assertEqual(tool.unlock_ability(info), 1)
            tool.unlock(info, lambda _: None)
            self.assertTrue((storage / "unlock.log").is_file())
            self.assertFalse((storage / "erases.log").exists())
            current = tool.wait_for_unlocked(info, threading.Event(), lambda _: None)
            self.assertEqual(current.lock_state, "upplåst")
            tool.erase(current, lambda _: None)
            self.assertEqual((storage / "erases.log").read_text().splitlines(), ["userdata", "metadata"])
            self.assertEqual((storage / "boot.img").read_bytes(), b"\x03" * 4096)

    def test_supported_unlock_then_erase(self):
        self.exercise_unlock()

    @unittest.skipUnless(shutil.which("fastboot"), "Debians fastboot saknas")
    def test_native_fastboot_unlock_then_erase(self):
        self.exercise_unlock(shutil.which("fastboot"))

    def test_terminal_requires_both_confirmations(self):
        with simulated_phone(locked=True, unlock_ability=1) as (shim, storage), patch(
            "redmi_partition_reset.resolve_fastboot", return_value=str(shim)
        ), patch("sys.stdin.isatty", return_value=True), patch(
            "builtins.input", side_effect=[f"LÅS UPP OCH RADERA {SERIAL}", "avbryt"]
        ), contextlib.redirect_stdout(io.StringIO()):
            args = argparse.Namespace(fastboot="", scan=False, unlock_then_erase=True)
            self.assertEqual(run_cli(args), 1)
            self.assertTrue((storage / "unlock.log").is_file())
            self.assertFalse((storage / "erases.log").exists())
