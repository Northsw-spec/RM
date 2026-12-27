import os
import shutil
import subprocess
import time
import unittest
from unittest.mock import patch

try:
    import tkinter as tk
    from tkinter import ttk
except ImportError:
    tk = None

from redmi_partition_reset import ADB_LOCK_FILES, AUTO_PASSWORD, Fastboot, run_gui
from virtual_phone import SERIAL, simulated_phone


def destroy_test_root(root):
    for timer in root.tk.splitlist(root.tk.call("after", "info")):
        root.after_cancel(timer)
    root.destroy()


@unittest.skipUnless(tk is not None and os.environ.get("DISPLAY"), "Grafisk X11-miljö saknas")
class GuiTests(unittest.TestCase):
    def test_graphical_supported_unlock_then_separate_erase(self):
        with simulated_phone(
            shutil.which("fastboot"), locked=True, unlock_ability=1
        ) as (shim, storage):
            root = tk.Tk()
            errors = []
            phase = 0
            deadline = time.monotonic() + 120

            def widgets(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from widgets(child)

            def button(label):
                return next(
                    item for item in widgets(root)
                    if isinstance(item, ttk.Button) and str(item.cget("text")) == label
                )

            def fail_dialog(title, message):
                errors.append(f"{title}: {message}")
                destroy_test_root(root)

            def drive():
                nonlocal phase
                try:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"Upplåsningstestet fastnade i steg {phase}")
                    entry = next(item for item in widgets(root) if isinstance(item, ttk.Entry))
                    log = next(item for item in widgets(root) if isinstance(item, tk.Text))
                    text = log.get("1.0", "end")
                    if phase == 0:
                        button("Kontrollera telefon").invoke()
                        phase = 1
                    elif phase == 1 and button("Lås upp och radera").instate(["!disabled"]):
                        button("Lås upp och radera").invoke()
                        phase = 2
                    elif phase == 2 and "Upplåsningen verifierades" in text:
                        self.assertTrue((storage / "unlock.log").is_file())
                        self.assertFalse((storage / "erases.log").exists())
                        self.assertTrue(entry.instate(["!disabled"]))
                        entry.insert(0, f"RADERA {SERIAL}")
                        button("Radera båda partitionerna").invoke()
                        phase = 3
                    elif phase == 3 and "Raderingen bekräftades" in text:
                        phase = 4
                        destroy_test_root(root)
                        return
                    root.after(30, drive)
                except Exception as exc:
                    errors.append(repr(exc))
                    destroy_test_root(root)

            root.after(30, drive)
            with patch("tkinter.Tk", return_value=root), patch(
                "tkinter.simpledialog.askstring", return_value=f"LÅS UPP OCH RADERA {SERIAL}"
            ) as unlock_confirm, patch("tkinter.messagebox.askyesno", return_value=True) as erase_confirm, patch(
                "tkinter.messagebox.showerror", side_effect=fail_dialog
            ), patch("tkinter.messagebox.showwarning", side_effect=fail_dialog):
                self.assertEqual(run_gui(str(shim)), 0)
            self.assertEqual(errors, [])
            self.assertEqual(phase, 4)
            unlock_confirm.assert_called_once()
            erase_confirm.assert_called_once()
            self.assertEqual((storage / "erases.log").read_text().splitlines(), ["userdata", "metadata"])
            self.assertEqual((storage / "boot.img").read_bytes(), b"\x03" * 4096)

    def test_graphical_unlock_fallback_to_oem(self):
        with simulated_phone(shutil.which("fastboot"), locked=True) as (shim, storage):
            root = tk.Tk()
            errors = []
            phase = 0
            deadline = time.monotonic() + 120

            def widgets(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from widgets(child)

            def button(label):
                return next(
                    item for item in widgets(root)
                    if isinstance(item, ttk.Button) and str(item.cget("text")) == label
                )

            def fail_dialog(title, message):
                errors.append(f"{title}: {message}")
                destroy_test_root(root)

            def drive():
                nonlocal phase
                try:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"Reservkedjetestet fastnade i steg {phase}")
                    entry = next(item for item in widgets(root) if isinstance(item, ttk.Entry))
                    log = next(item for item in widgets(root) if isinstance(item, tk.Text))
                    text = log.get("1.0", "end")
                    if phase == 0:
                        button("Kontrollera telefon").invoke()
                        phase = 1
                    elif phase == 1 and button("Lås upp och radera").instate(["!disabled"]):
                        button("Lås upp och radera").invoke()
                        phase = 2
                    elif phase == 2 and "Upplåsningen verifierades" in text:
                        self.assertTrue(entry.instate(["!disabled"]))
                        self.assertEqual((storage / "unlock.log").read_text(), "oem unlock\n")
                        self.assertFalse((storage / "erases.log").exists())
                        entry.insert(0, f"RADERA {SERIAL}")
                        button("Radera båda partitionerna").invoke()
                        phase = 3
                    elif phase == 3 and "Raderingen bekräftades" in text:
                        phase = 4
                        destroy_test_root(root)
                        return
                    root.after(30, drive)
                except Exception as exc:
                    errors.append(repr(exc))
                    destroy_test_root(root)

            root.after(30, drive)
            with patch("tkinter.Tk", return_value=root), patch(
                "tkinter.simpledialog.askstring", return_value=f"LÅS UPP OCH RADERA {SERIAL}"
            ) as unlock_confirm, patch("tkinter.messagebox.askyesno", return_value=True) as erase_confirm, patch(
                "tkinter.messagebox.showerror", side_effect=fail_dialog
            ), patch("tkinter.messagebox.showwarning", side_effect=fail_dialog):
                self.assertEqual(run_gui(str(shim)), 0)
            self.assertEqual(errors, [])
            self.assertEqual(phase, 4)
            unlock_confirm.assert_called_once()
            erase_confirm.assert_called_once()
            self.assertEqual((storage / "erases.log").read_text().splitlines(), ["userdata", "metadata"])
            self.assertEqual((storage / "boot.img").read_bytes(), b"\x03" * 4096)

    def test_graphical_unlock_denied_falls_back_to_direct_erase(self):
        with simulated_phone(
            shutil.which("fastboot"), locked=True, unlock_ability=0, oem_unlock=False,
            allow_locked_erase=True,
        ) as (shim, storage):
            root = tk.Tk()
            errors = []
            phase = 0
            deadline = time.monotonic() + 120

            def widgets(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from widgets(child)

            def button(label):
                return next(
                    item for item in widgets(root)
                    if isinstance(item, ttk.Button) and str(item.cget("text")) == label
                )

            def fail_dialog(title, message):
                errors.append(f"{title}: {message}")
                destroy_test_root(root)

            def drive():
                nonlocal phase
                try:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"Nekandetestet fastnade i steg {phase}")
                    entry = next(item for item in widgets(root) if isinstance(item, ttk.Entry))
                    log = next(item for item in widgets(root) if isinstance(item, tk.Text))
                    text = log.get("1.0", "end")
                    if phase == 0:
                        button("Kontrollera telefon").invoke()
                        phase = 1
                    elif phase == 1 and button("Lås upp och radera").instate(["!disabled"]):
                        button("Lås upp och radera").invoke()
                        phase = 2
                    elif phase == 2 and "Inget upplåsningskommando accepterades" in text:
                        self.assertTrue(entry.instate(["!disabled"]))
                        self.assertFalse((storage / "unlock.log").exists())
                        entry.insert(0, f"RADERA {SERIAL}")
                        button("Radera båda partitionerna").invoke()
                        phase = 3
                    elif phase == 3 and "Raderingen bekräftades" in text:
                        phase = 4
                        destroy_test_root(root)
                        return
                    root.after(30, drive)
                except Exception as exc:
                    errors.append(repr(exc))
                    destroy_test_root(root)

            root.after(30, drive)
            with patch("tkinter.Tk", return_value=root), patch(
                "tkinter.simpledialog.askstring", return_value=f"LÅS UPP OCH RADERA {SERIAL}"
            ), patch("tkinter.messagebox.askyesno", return_value=True) as erase_confirm, patch(
                "tkinter.messagebox.showerror", side_effect=fail_dialog
            ), patch("tkinter.messagebox.showwarning", side_effect=fail_dialog):
                self.assertEqual(run_gui(str(shim)), 0)
            self.assertEqual(errors, [])
            self.assertEqual(phase, 4)
            erase_confirm.assert_called_once()
            self.assertIn("låst", erase_confirm.call_args.args[1])
            self.assertEqual((storage / "erases.log").read_text().splitlines(), ["userdata", "metadata"])
            self.assertEqual((storage / "boot.img").read_bytes(), b"\x03" * 4096)

    def test_graphical_locked_phone_diagnosis_confirmation_and_erase(self):
        with simulated_phone(
            shutil.which("fastboot"), locked=True, allow_locked_erase=True
        ) as (shim, storage):
            root = tk.Tk()
            errors = []
            phase = 0
            deadline = time.monotonic() + 120

            def widgets(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from widgets(child)

            def widget_with_text(kind, label):
                return next(
                    item for item in widgets(root)
                    if isinstance(item, kind) and str(item.cget("text")) == label
                )

            def fail_dialog(title, message):
                errors.append(f"{title}: {message}")
                destroy_test_root(root)

            def callback_error(exc_type, exc_value, traceback):
                errors.append(f"{exc_type.__name__}: {exc_value}")
                destroy_test_root(root)

            def drive():
                nonlocal phase
                try:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"Gränssnittstestet fastnade i steg {phase}")
                    log = next(item for item in widgets(root) if isinstance(item, tk.Text))
                    text = log.get("1.0", "end")
                    erase = next(
                        item for item in widgets(root) if isinstance(item, ttk.Button)
                        and str(item.cget("text")) in ("Radera båda partitionerna", "Fortsätt radering")
                    )
                    if phase == 0:
                        self.assertTrue(erase.instate(["disabled"]))
                        widget_with_text(ttk.Button, "USB-diagnos").invoke()
                        phase = 1
                    elif phase == 1 and "USB-diagnos" in text:
                        widget_with_text(ttk.Button, "Kontrollera telefon").invoke()
                        phase = 2
                    elif phase == 2:
                        entry = next(item for item in widgets(root) if isinstance(item, ttk.Entry))
                        if entry.instate(["!disabled"]):
                            entry.insert(0, "fel text")
                            self.assertTrue(erase.instate(["disabled"]))
                            entry.delete(0, "end")
                            entry.insert(0, f"RADERA {SERIAL}")
                            self.assertTrue(erase.instate(["!disabled"]))
                            erase.invoke()
                            phase = 3
                    elif phase == 3 and "Raderingen bekräftades" in text:
                        phase = 4
                        destroy_test_root(root)
                        return
                    root.after(30, drive)
                except Exception as exc:
                    errors.append(repr(exc))
                    destroy_test_root(root)

            root.report_callback_exception = callback_error
            root.after(30, drive)
            with patch("tkinter.Tk", return_value=root), patch(
                "tkinter.messagebox.askyesno", return_value=True
            ) as confirm, patch("tkinter.messagebox.showerror", side_effect=fail_dialog):
                self.assertEqual(run_gui(str(shim)), 0)
            self.assertEqual(errors, [])
            self.assertEqual(phase, 4)
            confirm.assert_called_once()
            self.assertIn("låst", confirm.call_args.args[1])
            self.assertEqual((storage / "erases.log").read_text().splitlines(), ["userdata", "metadata"])
            self.assertEqual((storage / "boot.img").read_bytes(), b"\x03" * 4096)

    def test_graphical_resume_after_partial_failure(self):
        with simulated_phone(shutil.which("fastboot")) as (shim, storage):
            root = tk.Tk()
            dialogs = []
            errors = []
            phase = 0
            original_run = Fastboot.run
            deadline = time.monotonic() + 120
            meta_attempts = {"count": 0}

            def run(tool, args, timeout=15):
                # Låt metadata misslyckas med både erase och format första
                # gången så att ett återupptagande (resume) krävs.
                if len(args) >= 4 and args[2] in ("erase", "format") and args[3] == "metadata":
                    if meta_attempts["count"] < 2:
                        meta_attempts["count"] += 1
                        return subprocess.CompletedProcess(args, 1, "", "FAILED (remote: 'not allowed')")
                return original_run(tool, args, timeout)

            def widgets(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from widgets(child)

            def button(label):
                return next(
                    item for item in widgets(root)
                    if isinstance(item, ttk.Button) and str(item.cget("text")) == label
                )

            def drive():
                nonlocal phase
                try:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"Återupptagningstestet fastnade i steg {phase}")
                    entry = next(item for item in widgets(root) if isinstance(item, ttk.Entry))
                    log = next(item for item in widgets(root) if isinstance(item, tk.Text))
                    if phase == 0:
                        button("Kontrollera telefon").invoke()
                        phase = 1
                    elif phase == 1 and entry.instate(["!disabled"]):
                        entry.insert(0, f"RADERA {SERIAL}")
                        button("Radera båda partitionerna").invoke()
                        phase = 2
                    elif phase == 2 and dialogs:
                        self.assertIn("userdata", dialogs[0])
                        button("Vänta på telefon").invoke()
                        phase = 3
                    elif phase == 3 and entry.instate(["!disabled"]):
                        self.assertTrue(button("Fortsätt radering").instate(["disabled"]))
                        entry.insert(0, f"FORTSÄTT {SERIAL}")
                        button("Fortsätt radering").invoke()
                        phase = 4
                    elif phase == 4 and "Raderingen bekräftades" in log.get("1.0", "end"):
                        phase = 5
                        destroy_test_root(root)
                        return
                    root.after(30, drive)
                except Exception as exc:
                    errors.append(repr(exc))
                    destroy_test_root(root)

            root.after(30, drive)
            with patch("tkinter.Tk", return_value=root), patch.object(Fastboot, "run", run), patch(
                "tkinter.messagebox.askyesno", return_value=True
            ) as confirm, patch(
                "tkinter.messagebox.showinfo", side_effect=lambda title, message: dialogs.append(message)
            ), patch(
                "tkinter.messagebox.showerror", side_effect=lambda title, message: dialogs.append(message)
            ):
                self.assertEqual(run_gui(str(shim)), 0)
            self.assertEqual(errors, [])
            self.assertEqual(phase, 5)
            self.assertEqual(confirm.call_count, 2)
            self.assertEqual((storage / "erases.log").read_text().splitlines(), ["userdata", "metadata"])

    def test_graphical_adb_unlock(self):
        from test_adb_unlock import SimulatedAdb

        adb = SimulatedAdb()
        adb.testharness_supported = False
        root = tk.Tk()
        errors = []
        phase = 0
        deadline = time.monotonic() + 60

        def widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from widgets(child)

        def button(label):
            return next(
                item for item in widgets(root)
                if isinstance(item, ttk.Button) and str(item.cget("text")) == label
            )

        def fail_dialog(title, message):
            errors.append(f"{title}: {message}")
            destroy_test_root(root)

        def drive():
            nonlocal phase
            try:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"ADB-avlåsningstestet fastnade i steg {phase}")
                log = next(item for item in widgets(root) if isinstance(item, tk.Text))
                text = log.get("1.0", "end")
                if phase == 0:
                    button("ADB-avlåsning").invoke()
                    phase = 1
                elif phase == 1 and "ADB-avlåsning:" in text:
                    self.assertEqual(adb.removed_locks, list(ADB_LOCK_FILES))
                    self.assertIn(AUTO_PASSWORD, adb.set_pins)
                    self.assertIn("recovery", adb.rebooted_to)
                    phase = 2
                    destroy_test_root(root)
                    return
                root.after(30, drive)
            except Exception as exc:
                errors.append(repr(exc))
                destroy_test_root(root)

        root.after(30, drive)
        with patch("tkinter.Tk", return_value=root), patch(
            "tkinter.messagebox.askyesno", return_value=True
        ) as confirm, patch("tkinter.messagebox.showerror", side_effect=fail_dialog), patch(
            "tkinter.messagebox.showwarning", side_effect=fail_dialog
        ), patch("redmi_partition_reset.Adb", return_value=adb), patch(
            "redmi_partition_reset.resolve_adb", return_value="simulated-adb"
        ), patch("redmi_partition_reset.detect_edl", return_value=[]):
            self.assertEqual(run_gui("använd-en-fastboot-sökväg"), 0)
        self.assertEqual(errors, [])
        self.assertEqual(phase, 2)
        confirm.assert_called_once()
