import argparse
import contextlib
import io
import subprocess
import threading
import unittest
from unittest.mock import patch

from redmi_partition_reset import (
    AppError, CommandTimeout, EraseProgress, accept_resume, run_cli,
)
from test_redmi_partition_reset import SimulatedFastboot


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tool = SimulatedFastboot()
        self.tool.variables["is-userspace"] = "no"
        self.messages = []

    @staticmethod
    def failure(args, message):
        return subprocess.CompletedProcess(args, 1, "", f"FAILED (remote: '{message}')")

    @staticmethod
    def is_erase(args, name):
        return args == ["-s", "TEST123", "erase", name]

    def test_busy_retries_with_fresh_checks(self):
        original = self.tool.run
        busy = 2
        calls = []

        def run(args, timeout=15):
            nonlocal busy
            calls.append(tuple(args))
            if self.is_erase(args, "userdata") and busy:
                busy -= 1
                return self.failure(args, "device busy")
            return original(args, timeout)

        with patch.object(self.tool, "run", side_effect=run), patch(
            "redmi_partition_reset.time.sleep"
        ) as sleep:
            info = self.tool.inspect()
            progress = EraseProgress(info)
            self.tool.erase(info, self.messages.append, progress)
        self.assertEqual(progress.completed, ["userdata", "metadata"])
        self.assertIsNone(progress.uncertain)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 3])
        writes = [i for i, call in enumerate(calls) if len(call) > 2 and call[2] == "erase"]
        self.assertEqual(len(writes), 4)
        for before, after in zip(writes, writes[1:]):
            self.assertIn(("-s", "TEST123", "getvar", "product"), calls[before + 1:after])

    def test_timeout_is_not_automatically_repeated(self):
        original = self.tool.run
        writes = []

        def run(args, timeout=15):
            if self.is_erase(args, "userdata"):
                writes.append(args)
                raise CommandTimeout("Tidsgräns")
            return original(args, timeout)

        progress = EraseProgress(self.tool.inspect())
        with patch.object(self.tool, "run", side_effect=run), patch("redmi_partition_reset.time.sleep"):
            with self.assertRaisesRegex(AppError, "kunde inte bekräftas"):
                self.tool.erase(progress.expected, self.messages.append, progress)
        self.assertEqual(len(writes), 1)
        self.assertEqual(progress.uncertain, "userdata")
        with self.assertRaisesRegex(AppError, "Ny bekräftelse"):
            self.tool.erase(progress.expected, self.messages.append, progress)

    def test_busy_retries_are_bounded(self):
        original = self.tool.run
        writes = []

        def run(args, timeout=15):
            if self.is_erase(args, "userdata"):
                writes.append(args)
                return self.failure(args, "busy")
            return original(args, timeout)

        progress = EraseProgress(self.tool.inspect())
        with patch.object(self.tool, "run", side_effect=run), patch(
            "redmi_partition_reset.time.sleep"
        ) as sleep:
            with self.assertRaisesRegex(AppError, "kunde inte bekräftas"):
                self.tool.erase(progress.expected, self.messages.append, progress)
        self.assertEqual(len(writes), 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(progress.uncertain, "userdata")

    def test_conflicting_success_and_failure_is_not_retried(self):
        original = self.tool.run
        writes = []

        def run(args, timeout=15):
            if self.is_erase(args, "userdata"):
                writes.append(args)
                return subprocess.CompletedProcess(
                    args, 1, "Erasing 'userdata' OKAY",
                    "FAILED (remote: 'device busy')",
                )
            return original(args, timeout)

        progress = EraseProgress(self.tool.inspect())
        with patch.object(self.tool, "run", side_effect=run), patch("redmi_partition_reset.time.sleep"):
            with self.assertRaises(AppError):
                self.tool.erase(progress.expected, self.messages.append, progress)
        self.assertEqual(len(writes), 1)
        self.assertEqual(progress.uncertain, "userdata")

    def test_resume_after_mode_change_does_not_repeat_completed_partition(self):
        original = self.tool.run
        writes = []
        meta_fails = {"n": 4}

        def run(args, timeout=15):
            if len(args) > 2 and args[2] in ("erase", "format", "format:ext4", "format:f2fs"):
                writes.append(args[3])
                if args[3] == "metadata" and meta_fails["n"] > 0:
                    meta_fails["n"] -= 1
                    return self.failure(args, "not allowed")
            return original(args, timeout)

        progress = EraseProgress(self.tool.inspect())
        with patch.object(self.tool, "run", side_effect=run):
            with self.assertRaisesRegex(AppError, "userdata"):
                self.tool.erase(progress.expected, self.messages.append, progress)
            self.assertEqual(progress.completed, ["userdata"])
            self.assertEqual(progress.uncertain, "metadata")
            self.tool.variables["is-userspace"] = "yes"
            current = self.tool.inspect_resume(progress)
            self.assertEqual(current.mode, "fastbootd")
            accept_resume(progress, current)
            self.tool.erase(progress.expected, self.messages.append, progress, retry_uncertain=True)
        self.assertEqual(
            writes,
            ["userdata", "metadata", "metadata", "metadata", "metadata", "metadata"],
        )
        self.assertEqual(progress.completed, ["userdata", "metadata"])

    def test_no_retry_if_device_changes_after_busy(self):
        original = self.tool.run
        writes = []

        def run(args, timeout=15):
            if self.is_erase(args, "userdata"):
                writes.append(args)
                self.tool.variables["partition-size:userdata"] = "0x200000000"
                return self.failure(args, "device busy")
            return original(args, timeout)

        progress = EraseProgress(self.tool.inspect())
        with patch.object(self.tool, "run", side_effect=run), patch("redmi_partition_reset.time.sleep"):
            with self.assertRaisesRegex(AppError, "ändrats"):
                self.tool.erase(progress.expected, self.messages.append, progress)
        self.assertEqual(len(writes), 1)

    def test_resume_rejects_different_device_or_size(self):
        progress = EraseProgress(self.tool.inspect(), completed=["userdata"], uncertain="metadata")
        self.tool.variables["partition-size:metadata"] = "0x2000000"
        with self.assertRaisesRegex(AppError, "ändrats"):
            self.tool.inspect_resume(progress)
        self.tool.variables["partition-size:metadata"] = "0x1000000"
        self.tool.variables["product"] = "other_phone"
        with self.assertRaisesRegex(AppError, "ändrats"):
            self.tool.inspect_resume(progress)
        self.assertEqual(self.tool.erases, [])

    def test_terminal_resume_preserves_completed_partition(self):
        original = self.tool.run
        writes = []
        meta_fails = {"n": 4}

        def run(args, timeout=15):
            if len(args) > 2 and args[2] in ("erase", "format", "format:ext4", "format:f2fs"):
                writes.append(args[3])
                if args[3] == "metadata" and meta_fails["n"] > 0:
                    meta_fails["n"] -= 1
                    return self.failure(args, "not allowed")
            return original(args, timeout)

        with patch.object(self.tool, "run", side_effect=run), patch(
            "redmi_partition_reset.Fastboot", return_value=self.tool
        ), patch("redmi_partition_reset.resolve_fastboot", return_value="simulated"), patch(
            "sys.stdin.isatty", return_value=True
        ), patch("builtins.input", side_effect=["RADERA TEST123", "", "FORTSÄTT TEST123"]), (
            contextlib.redirect_stdout(io.StringIO())
        ), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run_cli(argparse.Namespace(fastboot="", scan=False)), 0)
        self.assertEqual(
            writes,
            ["userdata", "metadata", "metadata", "metadata", "metadata", "metadata"],
        )

    def test_terminal_erase_denial_triggers_recovery_fallback(self):
        # När erase nekas ska CLI automatiskt försöka reservåterställning (recovery/EDL).
        original = self.tool.run

        def run(args, timeout=15):
            if len(args) > 2 and args[2] in ("erase", "format", "format:ext4", "format:f2fs"):
                return self.failure(args, "not allowed in locked state")
            return original(args, timeout)

        with patch.object(self.tool, "run", side_effect=run), patch(
            "redmi_partition_reset.Fastboot", return_value=self.tool
        ), patch("redmi_partition_reset.resolve_fastboot", return_value="simulated"), patch(
            "sys.stdin.isatty", return_value=True
        ), patch("builtins.input", side_effect=["RADERA TEST123", "AVSLUTA"]), (
            contextlib.redirect_stdout(io.StringIO())
        ), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run_cli(argparse.Namespace(fastboot="", scan=False)), 1)
        self.assertEqual(self.tool.fallback_calls, ["reboot recovery"])
        self.tool.variables["is-logical:metadata"] = "yes"
        with self.assertRaisesRegex(AppError, "fastbootd manuellt"):
            self.tool.inspect()
        self.tool.variables["is-userspace"] = "yes"
        self.assertEqual(self.tool.inspect().mode, "fastbootd")

    def test_getvar_all_fallback_for_required_size(self):
        original = self.tool.run

        def run(args, timeout=15):
            if args == ["-s", "TEST123", "getvar", "partition-size:metadata"]:
                return self.failure(args, "unknown variable")
            if args == ["-s", "TEST123", "getvar", "all"]:
                return subprocess.CompletedProcess(
                    args, 0, "", "(bootloader) partition-size:metadata: 0x1000000\n"
                )
            return original(args, timeout)

        with patch.object(self.tool, "run", side_effect=run):
            self.assertIn(("metadata", 0x1000000), self.tool.inspect().sizes)

    def test_read_only_transport_timeout_is_retried(self):
        result = subprocess.CompletedProcess(["devices"], 0, "TEST123\tfastboot\n", "")
        with patch.object(self.tool, "run", side_effect=[CommandTimeout("timeout"), result]), patch(
            "redmi_partition_reset.time.sleep"
        ) as sleep:
            self.assertEqual(self.tool.one_device(), "TEST123")
        sleep.assert_called_once_with(1)

    def test_wait_rechecks_without_writing_until_phone_is_ready(self):
        info = self.tool.inspect()
        cancel = threading.Event()
        with patch.object(self.tool, "inspect", side_effect=[AppError("Ingen telefon"), info]), patch.object(
            cancel, "wait", return_value=False
        ) as wait:
            found = self.tool.wait_for_device(None, cancel, self.messages.append)
        self.assertEqual(found, info)
        self.assertEqual(self.messages, ["Ingen telefon"])
        wait.assert_called_once_with(2)
        self.assertEqual(self.tool.erases, [])

    def test_wait_can_be_cancelled(self):
        cancel = threading.Event()
        cancel.set()
        with patch.object(self.tool, "inspect") as inspect:
            self.assertIsNone(self.tool.wait_for_device(None, cancel, self.messages.append))
        inspect.assert_not_called()
        self.assertEqual(self.tool.erases, [])

    def test_invalid_progress_is_rejected(self):
        progress = EraseProgress(self.tool.inspect(), completed=["metadata"])
        with self.assertRaisesRegex(AppError, "Ogiltig"):
            self.tool.erase(progress.expected, self.messages.append, progress)
        self.assertEqual(self.tool.erases, [])
