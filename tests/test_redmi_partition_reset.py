import subprocess
import unittest

from redmi_partition_reset import (
    AppError, Fastboot, PARTITIONS, parse_partition_size,
)
from pathlib import Path


class SimulatedFastboot(Fastboot):
    """Simulerar endast de fastboot-kommandon som appen använder."""

    def __init__(self):
        super().__init__("simulated")
        self.serials = ["TEST123"]
        self.variables = {
            "product": "redmi_test",
            "unlocked": "yes",
            "snapshot-update-status": "none",
            "has-slot:userdata": "no",
            "has-slot:metadata": "no",
            "partition-size:userdata": "0x100000000",
            "partition-size:metadata": "0x1000000",
        }
        self.calls = []
        self.erase_results = {}
        self.flash_results = {}
        self.flashes = []
        self.after_erase = None
        self.reported_ability = None
        self.oem_unlock = True
        self.unlock_commands = []
        self.reboot_recovery_ok = True
        self.oem_edl_ok = True
        self.fallback_calls = []

    def run(self, args, timeout=15):
        self.calls.append(tuple(args))
        if args == ["devices"]:
            stdout = "".join(f"{serial}\tfastboot\n" for serial in self.serials)
            return subprocess.CompletedProcess(args, 0, stdout, "")
        if args[:2] != ["-s", "TEST123"]:
            raise AssertionError(f"Fel enhet i kommando {args}")
        if args[2] == "getvar":
            name = args[3]
            value = self.variables.get(name)
            if value is None:
                return subprocess.CompletedProcess(
                    args, 1, "", "FAILED (remote: 'GetVar Variable Not found')"
                )
            return subprocess.CompletedProcess(
                args, 0, "", f"(bootloader) {name}: {value}\nFinished. Total time: 0.1s"
            )
        if args[2] in ("erase", "format", "format:ext4", "format:f2fs") and args[3] in PARTITIONS:
            name = args[3]
            if self.after_erase:
                self.after_erase(name)
            default_output = (
                f"Erasing '{name}' OKAY [ 0.1s]" if args[2] == "erase"
                else f"Formatting '{name}' OKAY [ 0.1s]"
            )
            return self.erase_results.get(
                (args[2], name),
                self.erase_results.get(
                    name, subprocess.CompletedProcess(args, 0, default_output, "")
                ),
            )
        if args[2:] == ["flashing", "get_unlock_ability"]:
            if self.reported_ability is None:
                return subprocess.CompletedProcess(
                    args, 1, "", "FAILED (remote: 'unknown command')"
                )
            return subprocess.CompletedProcess(
                args, 0, "", f"(bootloader) get_unlock_ability: {self.reported_ability}\n"
            )
        if args[2:] in (
            ["flashing", "unlock"], ["oem", "unlock"], ["oem", "unlock-go"],
            ["flashing", "unlock_critical"],
        ):
            return self.unlock_result(args, args[-2])
        if args[2] == "flash" and args[3] in PARTITIONS:
            name = args[3]
            path = Path(args[4])
            self.flashes.append((name, path.stat().st_size if path.exists() else -1))
            expected_size = parse_partition_size(self.variables.get(f"partition-size:{name}", "0"))
            if not path.exists() or path.stat().st_size != expected_size:
                return subprocess.CompletedProcess(
                    args, 1, "", "FAILED (remote: 'image size mismatch')"
                )
            if self.flash_results.get(name):
                return self.flash_results[name]
            return subprocess.CompletedProcess(
                args, 0, f"Flashing '{name}' OKAY [ 0.1s]", ""
            )
        if args[2:] == ["reboot", "recovery"]:
            self.fallback_calls.append("reboot recovery")
            if not self.reboot_recovery_ok:
                return subprocess.CompletedProcess(
                    args, 1, "", "FAILED (remote: 'not allowed in locked state')"
                )
            return subprocess.CompletedProcess(
                args, 0, "", "(bootloader) rebooting to recovery\nFinished. Total time: 0.1s"
            )
        if args[2:] == ["oem", "edl"]:
            self.fallback_calls.append("oem edl")
            if not self.oem_edl_ok:
                return subprocess.CompletedProcess(
                    args, 1, "", "FAILED (remote: 'unknown command')"
                )
            return subprocess.CompletedProcess(
                args, 0, "", "(bootloader) entering EDL mode\nFinished. Total time: 0.1s"
            )
        raise AssertionError(f"Oväntat kommando {args}")

    def unlock_result(self, args, variant):
        """Simulerar telefonens svar på ett upplåsningskommando."""
        self.unlock_commands.append(variant)
        if self.variables.get("unlocked") != "no":
            return subprocess.CompletedProcess(
                args, 1, "", "FAILED (remote: 'already unlocked')"
            )
        if variant == "flashing" and self.reported_ability != 1:
            return subprocess.CompletedProcess(
                args, 1, "", "FAILED (remote: 'unlock not allowed')"
            )
        if variant == "oem" and not self.oem_unlock:
            return subprocess.CompletedProcess(
                args, 1, "", "FAILED (remote: 'unlock not allowed')"
            )
        self.variables["unlocked"] = "yes"
        return subprocess.CompletedProcess(args, 0, "", "OKAY")

    @property
    def erases(self):
        return [call for call in self.calls if len(call) >= 3 and call[2] == "erase"]


class ResetTests(unittest.TestCase):
    def setUp(self):
        self.tool = SimulatedFastboot()
        self.messages = []

    def test_scan_never_erases(self):
        info = self.tool.inspect()
        self.assertEqual(info.serial, "TEST123")
        self.assertEqual(tuple(name for name, _ in info.sizes), PARTITIONS)
        self.assertEqual(self.tool.erases, [])

    def test_only_requested_partitions_are_erased_in_order(self):
        self.tool.erase(self.tool.inspect(), self.messages.append)
        self.assertEqual(
            self.tool.erases,
            [("-s", "TEST123", "erase", name) for name in PARTITIONS],
        )
        self.assertEqual(sum("bekräftade" in line for line in self.messages), 2)

    def test_erase_falls_back_to_format_for_f2fs(self):
        # När erase nekas (t.ex. f2fs/locked state) är format reservkommandot.
        self.tool.erase_results[("erase", "userdata")] = subprocess.CompletedProcess(
            [], 1, "", "FAILED (remote: 'not allowed in locked state')"
        )
        info = self.tool.inspect()
        self.tool.erase(info, self.messages.append)
        commands = [
            (call[2], call[3]) for call in self.tool.calls
            if len(call) >= 3 and call[2] in ("erase", "format")
        ]
        # userdata: erase sedan format; metadata: erase lyckas direkt.
        self.assertEqual(
            commands,
            [("erase", "userdata"), ("format", "userdata"), ("erase", "metadata")],
        )

    def test_format_falls_back_to_explicit_filesystem_types(self):
        # När erase och format (auto) fallerar (t.ex. make_f2fs-status 1) är
        # format:ext4 nästa reserv så att auto-detekt inte är en flaskhals.
        self.tool.erase_results[("erase", "userdata")] = subprocess.CompletedProcess(
            [], 1, "", "FAILED (remote: 'not allowed in locked state')"
        )
        self.tool.erase_results[("format", "userdata")] = subprocess.CompletedProcess(
            [], 1, "", "fastboot: error: Cannot generate image for userdata"
        )
        info = self.tool.inspect()
        self.tool.erase(info, self.messages.append)
        commands = [
            (call[2], call[3]) for call in self.tool.calls
            if len(call) >= 3 and call[2] in ("erase", "format", "format:ext4", "format:f2fs")
        ]
        # userdata: erase, format, format:ext4 (lyckas); metadata: erase lyckas direkt.
        self.assertEqual(
            commands,
            [
                ("erase", "userdata"), ("format", "userdata"), ("format:ext4", "userdata"),
                ("erase", "metadata"),
            ],
        )

    def test_locked_bootloader_forces_erase_via_zero_image(self):
        # Låst bootloader nekar erase/format; då tvings raderingen fram med
        # en nollfylld avbild som flashas över partitionen.
        self.tool.variables["unlocked"] = "no"
        self.tool.variables["partition-size:userdata"] = "0x800000"
        self.tool.variables["partition-size:metadata"] = "0x400000"
        for name in PARTITIONS:
            self.tool.erase_results[("erase", name)] = subprocess.CompletedProcess(
                [], 1, "", "FAILED (remote: 'not allowed in locked state')"
            )
            self.tool.erase_results[("format", name)] = subprocess.CompletedProcess(
                [], 1, "", "fastboot: error: Cannot generate image"
            )
            self.tool.erase_results[("format:ext4", name)] = subprocess.CompletedProcess(
                [], 1, "", "fastboot: error: Cannot generate image"
            )
            self.tool.erase_results[("format:f2fs", name)] = subprocess.CompletedProcess(
                [], 1, "", "fastboot: error: Cannot generate image"
            )
        info = self.tool.inspect()
        self.assertEqual(info.lock_state, "låst")
        self.tool.erase(info, self.messages.append)
        self.assertEqual(
            self.tool.flashes,
            [("userdata", 0x800000), ("metadata", 0x400000)],
        )
        self.assertTrue(any(f"skrev över userdata med en nollbild" in line for line in self.messages))

    def test_zero_image_is_not_reused_when_size_is_unknown(self):
        # Utan känd partitionsstorlek kan ingen nollbild skrivas.
        self.tool.variables["unlocked"] = "no"
        self.tool.variables["partition-size:userdata"] = "okänt format?"
        for command in ("erase", "format", "format:ext4", "format:f2fs"):
            self.tool.erase_results[(command, "userdata")] = subprocess.CompletedProcess(
                [], 1, "", "FAILED (remote: 'not allowed in locked state')"
            )
        info = self.tool.inspect()
        with self.assertRaises(AppError):
            self.tool.erase(info, self.messages.append)
        self.assertEqual(self.tool.flashes, [])

    def test_zero_image_rejection_reports_device_answer(self):
        self.tool.variables["unlocked"] = "no"
        self.tool.variables["partition-size:userdata"] = "0x800000"
        for command in ("erase", "format", "format:ext4", "format:f2fs"):
            self.tool.erase_results[(command, "userdata")] = subprocess.CompletedProcess(
                [], 1, "", "FAILED (remote: 'not allowed in locked state')"
            )
        self.tool.flash_results["userdata"] = subprocess.CompletedProcess(
            [], 1, "", "FAILED (remote: 'partition not allowed')"
        )
        info = self.tool.inspect()
        with self.assertRaises(AppError) as caught:
            self.tool.erase(info, self.messages.append)
        self.assertIn("partition not allowed", str(caught.exception))

    def test_unlocked_device_never_flashes_zero_image(self):
        info = self.tool.inspect()
        self.tool.erase(info, self.messages.append)
        self.assertEqual(self.tool.flashes, [])

    def test_requires_exactly_one_device(self):
        for serials in ([], ["TEST123", "OTHER"]):
            with self.subTest(serials=serials):
                self.tool.serials = serials
                with self.assertRaises(AppError):
                    self.tool.inspect()
                self.assertEqual(self.tool.erases, [])

    def test_locked_bootloader_can_attempt_standard_erase(self):
        self.tool.variables["unlocked"] = "no"
        info = self.tool.inspect()
        self.assertEqual(info.lock_state, "låst")
        self.assertTrue(any("låst" in warning for warning in info.warnings))
        self.tool.erase(info, self.messages.append)
        self.assertEqual([call[3] for call in self.tool.erases], list(PARTITIONS))

    def test_locked_bootloader_denial_is_reported_without_forcing(self):
        # Nytt beteende: erase nekas på låst bootloader, men nollbilden nekas
        # också; då rapporteras nekandet utan att tvinga fram radering.
        self.tool.variables["unlocked"] = "no"
        self.tool.variables["partition-size:userdata"] = "0x800000"
        for command in ("erase", "format", "format:ext4", "format:f2fs"):
            self.tool.erase_results[(command, "userdata")] = subprocess.CompletedProcess(
                [], 1, "", "FAILED (remote: 'Erase is not allowed in lock state')"
            )
        self.tool.flash_results["userdata"] = subprocess.CompletedProcess(
            [], 1, "", "FAILED (remote: 'partition not allowed')"
        )
        with self.assertRaisesRegex(AppError, "låst bootloader"):
            self.tool.erase(self.tool.inspect(), self.messages.append)
        self.assertEqual(len(self.tool.erases), 1)
        self.assertEqual(len(self.tool.flashes), 1)

    def test_lock_state_change_stops_before_erase(self):
        self.tool.variables["unlocked"] = "no"
        info = self.tool.inspect()
        self.tool.variables["unlocked"] = "yes"
        with self.assertRaisesRegex(AppError, "ändrats"):
            self.tool.erase(info, self.messages.append)
        self.assertEqual(self.tool.erases, [])

    def test_locked_device_may_hide_partition_size(self):
        self.tool.variables["unlocked"] = "no"
        del self.tool.variables["partition-size:metadata"]
        info = self.tool.inspect()
        self.assertIn(("metadata", None), info.sizes)
        self.assertTrue(any("storleken för metadata" in warning for warning in info.warnings))
        self.tool.erase(info, self.messages.append)
        self.assertEqual([call[3] for call in self.tool.erases], list(PARTITIONS))

    def test_active_update_is_rejected(self):
        for status in ("merging", "snapshotted", "unexpected"):
            with self.subTest(status=status):
                self.tool.variables["snapshot-update-status"] = status
                with self.assertRaisesRegex(AppError, "uppdateringsstatus"):
                    self.tool.inspect()

    def test_missing_optional_variables_are_shown_as_warnings(self):
        del self.tool.variables["unlocked"]
        del self.tool.variables["snapshot-update-status"]
        del self.tool.variables["has-slot:metadata"]
        self.assertEqual(len(self.tool.inspect().warnings), 3)

    def test_missing_or_zero_partition_is_rejected(self):
        # Saklad storlek (upplåst enhet) och nollstorlek avvisas fortfarande.
        for value in (None, "0x0"):
            with self.subTest(value=value):
                if value is None:
                    self.tool.variables.pop("partition-size:metadata", None)
                else:
                    self.tool.variables["partition-size:metadata"] = value
                with self.assertRaises(AppError):
                    self.tool.inspect()
                self.assertEqual(self.tool.erases, [])

    def test_implicit_hex_partition_size_is_parsed(self):
        # Redmi/Qualcomm rapporterar ofta hex utan 0x-prefix (implicit hex).
        # Värden a-f skiljer sig från decimal; rena siffror tolkas decimalt.
        self.tool.variables["partition-size:userdata"] = "4723FBE00"
        self.tool.variables["partition-size:metadata"] = "1A00000"
        info = self.tool.inspect()
        sizes = dict(info.sizes)
        self.assertEqual(sizes["userdata"], 0x4723FBE00)
        self.assertEqual(sizes["metadata"], 0x1A00000)

    def test_unparseable_partition_size_is_unknown_not_fatal(self):
        # Obekräftad storlek behandlas som okänd (varning) i stället för att avbryta.
        self.tool.variables["partition-size:userdata"] = "not-a-number"
        info = self.tool.inspect()
        self.assertIsNone(dict(info.sizes)["userdata"])
        self.assertTrue(any("kunde inte tolkas" in w for w in info.warnings))

    def test_slotted_partition_is_rejected(self):
        self.tool.variables["has-slot:metadata"] = "yes"
        with self.assertRaisesRegex(AppError, "platsindelad"):
            self.tool.inspect()

    def test_changed_device_or_size_stops_before_first_erase(self):
        info = self.tool.inspect()
        self.tool.variables["partition-size:metadata"] = "0x2000000"
        with self.assertRaisesRegex(AppError, "ändrats"):
            self.tool.erase(info, self.messages.append)
        self.assertEqual(self.tool.erases, [])

        self.tool.variables["partition-size:metadata"] = "0x1000000"
        self.tool.serials = ["OTHER"]
        original_run = self.tool.run

        def changed_device(args, timeout=15):
            if args[:2] == ["-s", "OTHER"]:
                args = ["-s", "TEST123", *args[2:]]
            return original_run(args, timeout)

        self.tool.run = changed_device
        with self.assertRaisesRegex(AppError, "ändrats"):
            self.tool.erase(info, self.messages.append)
        self.assertEqual(self.tool.erases, [])

    def test_failure_after_first_erase_reports_partial_result(self):
        info = self.tool.inspect()
        self.tool.erase_results["metadata"] = subprocess.CompletedProcess(
            [], 1, "", "FAILED (remote: 'not allowed')"
        )
        with self.assertRaisesRegex(AppError, "Tidigare bekräftat raderade partitioner: userdata"):
            self.tool.erase(info, self.messages.append)
        self.assertEqual(len(self.tool.erases), 2)

    def test_zero_exit_without_confirmation_stops_sequence(self):
        info = self.tool.inspect()
        self.tool.erase_results["userdata"] = subprocess.CompletedProcess([], 0, "Finished.", "")
        with self.assertRaisesRegex(AppError, "kunde inte bekräftas"):
            self.tool.erase(info, self.messages.append)
        self.assertEqual(len(self.tool.erases), 1)

    def test_remote_failure_even_with_zero_exit_is_not_success(self):
        info = self.tool.inspect()
        self.tool.erase_results["userdata"] = subprocess.CompletedProcess(
            [], 0, "Erasing 'userdata' OKAY", "FAILED (remote: 'error')"
        )
        with self.assertRaises(AppError):
            self.tool.erase(info, self.messages.append)
        self.assertEqual(len(self.tool.erases), 1)

    def test_new_warning_after_confirmation_stops_erase(self):
        info = self.tool.inspect()
        del self.tool.variables["unlocked"]
        with self.assertRaisesRegex(AppError, "ändrats"):
            self.tool.erase(info, self.messages.append)
        self.assertEqual(self.tool.erases, [])

    def test_update_starting_between_erases_stops_second(self):
        info = self.tool.inspect()

        def start_update(_):
            self.tool.variables["snapshot-update-status"] = "merging"

        self.tool.after_erase = start_update
        with self.assertRaisesRegex(AppError, "Bekräftat raderade partitioner: userdata"):
            self.tool.erase(info, self.messages.append)
        self.assertEqual(len(self.tool.erases), 1)

    def test_recovery_fallback_prefers_recovery(self):
        info = self.tool.inspect()
        method = self.tool.recovery_fallback(info.serial, self.messages.append)
        self.assertEqual(method, "recovery")
        self.assertEqual(self.tool.fallback_calls, ["reboot recovery"])
        self.assertTrue(any("recovery" in line for line in self.messages))

    def test_recovery_fallback_falls_back_to_edl(self):
        self.tool.reboot_recovery_ok = False
        info = self.tool.inspect()
        method = self.tool.recovery_fallback(info.serial, self.messages.append)
        self.assertEqual(method, "edl")
        self.assertEqual(self.tool.fallback_calls, ["reboot recovery", "oem edl"])

    def test_recovery_fallback_raises_when_both_denied(self):
        self.tool.reboot_recovery_ok = False
        self.tool.oem_edl_ok = False
        with self.assertRaisesRegex(AppError, "recovery eller EDL"):
            self.tool.recovery_fallback("TEST123", self.messages.append)

    def test_erase_denial_then_recovery_fallback(self):
        # Speglar GUI/CLI-flödet: när erase och nollbilden nekas erbjuds reservåterställning.
        self.tool.variables["unlocked"] = "no"
        self.tool.variables["partition-size:userdata"] = "0x800000"
        for command in ("erase", "format", "format:ext4", "format:f2fs"):
            self.tool.erase_results[(command, "userdata")] = subprocess.CompletedProcess(
                [], 1, "", "FAILED (remote: 'Erase is not allowed in lock state')"
            )
        self.tool.flash_results["userdata"] = subprocess.CompletedProcess(
            [], 1, "", "FAILED (remote: 'partition not allowed')"
        )
        info = self.tool.inspect()
        with self.assertRaises(AppError):
            self.tool.erase(info, self.messages.append)
        method = self.tool.recovery_fallback(info.serial, self.messages.append)
        self.assertEqual(method, "recovery")
        self.assertIn(("reboot", "recovery"), [call[2:] for call in self.tool.calls])


if __name__ == "__main__":
    unittest.main()
