import os
import shutil
import time
import unittest
from unittest.mock import patch

try:
    import tkinter as tk
    from tkinter import ttk
except ImportError:
    tk = None

from redmi_partition_reset import run_gui
from virtual_phone import SERIAL, simulated_phone


@unittest.skipUnless(tk is not None and os.environ.get("DISPLAY"), "Grafisk X11-miljö saknas")
class GuiTests(unittest.TestCase):
    def test_graphical_diagnosis_scan_confirmation_and_erase(self):
        with simulated_phone(shutil.which("fastboot")) as (shim, storage):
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
                root.destroy()

            def callback_error(exc_type, exc_value, traceback):
                errors.append(f"{exc_type.__name__}: {exc_value}")
                root.destroy()

            def drive():
                nonlocal phase
                try:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"Gränssnittstestet fastnade i steg {phase}")
                    log = next(item for item in widgets(root) if isinstance(item, tk.Text))
                    text = log.get("1.0", "end")
                    erase = widget_with_text(ttk.Button, "Radera båda partitionerna")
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
                        root.destroy()
                        return
                    root.after(30, drive)
                except Exception as exc:
                    errors.append(repr(exc))
                    root.destroy()

            root.report_callback_exception = callback_error
            root.after(30, drive)
            with patch("tkinter.Tk", return_value=root), patch(
                "tkinter.messagebox.askyesno", return_value=True
            ) as confirm, patch("tkinter.messagebox.showerror", side_effect=fail_dialog):
                self.assertEqual(run_gui(str(shim)), 0)
            self.assertEqual(errors, [])
            self.assertEqual(phase, 4)
            confirm.assert_called_once()
            self.assertEqual((storage / "erases.log").read_text().splitlines(), ["userdata", "metadata"])
            self.assertEqual((storage / "boot.img").read_bytes(), b"\x03" * 4096)
