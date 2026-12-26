#!/usr/bin/env python3
"""Grafiskt fastboot-verktyg för Debian 13 med inbyggda Android-verktyg."""

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading


PARTITIONS = ("userdata", "metadata")
FAILURE = re.compile(r"\bFAILED\b|fastboot:\s*error:", re.IGNORECASE)
UNSUPPORTED = re.compile(
    r"variable.*not found|unknown (?:variable|command)|not supported|"
    r"unsupported|not implemented|invalid variable",
    re.IGNORECASE,
)


class AppError(Exception):
    """Ett fel som kan visas för användaren."""


@dataclass(frozen=True)
class DeviceInfo:
    serial: str
    product: str
    sizes: tuple[tuple[str, int], ...]
    warnings: tuple[str, ...]


def resolve_tool(name: str, override: str = "") -> str:
    """Använd paketets verktyg om ingen sökväg uttryckligen angivits."""
    if name not in ("adb", "fastboot"):
        raise AppError("Okänt Android-verktyg.")
    path = (
        Path(override.strip()).expanduser() if override.strip()
        else Path(__file__).resolve().parent / "platform-tools" / name
    ).resolve()
    if not path.is_file():
        raise AppError(f"{name} saknas. Installera RM-paketet för Debian 13.")
    if not os.access(path, os.X_OK):
        raise AppError(f"{name} är inte körbar.")
    return str(path)


def resolve_fastboot(value: str = "") -> str:
    return resolve_tool("fastboot", value)


def check_tools(fastboot_override: str = "") -> int:
    """Kontrollera verktygens versioner utan att kontakta en telefon."""
    try:
        for name, argument in (("adb", "version"), ("fastboot", "--version")):
            path = resolve_tool(name, fastboot_override if name == "fastboot" else "")
            try:
                result = subprocess.run(
                    [path, argument], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=10, check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise AppError(f"{name} kunde inte startas. {exc}") from exc
            if result.returncode:
                raise AppError(f"{name} rapporterade ett fel. {result.stderr.strip()}")
            print((result.stdout or result.stderr).strip())
        return 0
    except AppError as exc:
        print(str(exc), file=sys.stderr)
        return 1


class Fastboot:
    def __init__(self, executable: str):
        self.executable = executable

    def run(self, args: list[str], timeout: int = 15) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                [self.executable, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AppError(
                "Fastboot svarade inte i tid. Om ett raderingskommando skickades "
                "kan det ändå ha påbörjats. Kontrollera telefonen innan du försöker igen."
            ) from exc
        except OSError as exc:
            raise AppError(f"Fastboot kunde inte startas. {exc}") from exc

    @staticmethod
    def output(result: subprocess.CompletedProcess) -> str:
        return (result.stdout + "\n" + result.stderr).strip()

    @staticmethod
    def error_detail(output: str) -> str:
        return output[-1200:] or "Inget svar från fastboot."

    def one_device(self) -> str:
        result = self.run(["devices"])
        output = self.output(result)
        if result.returncode or FAILURE.search(output) or "no permissions" in output.lower():
            raise AppError("Enhetslistan kunde inte läsas. " + self.error_detail(output))
        serials = re.findall(r"^(\S+)[ \t]+fastboot(?:[ \t].*)?$", output, re.MULTILINE)
        if len(serials) != 1:
            raise AppError("Anslut exakt en telefon i fastboot-läge och sök igen.")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", serials[0]):
            raise AppError("Enhetens serienummer har ett format som verktyget inte stöder.")
        return serials[0]

    def getvar(self, serial: str, name: str, optional: bool = False) -> str | None:
        result = self.run(["-s", serial, "getvar", name])
        output = self.output(result)
        failed = result.returncode != 0 or bool(FAILURE.search(output))
        if failed:
            if optional and UNSUPPORTED.search(output):
                return None
            raise AppError(f"Kan inte läsa {name}. " + self.error_detail(output))
        pattern = rf"^[ \t]*(?:\(bootloader\)[ \t]*)?{re.escape(name)}:[ \t]*(.*?)[ \t\r]*$"
        match = re.search(pattern, output, re.MULTILINE | re.IGNORECASE)
        value = match.group(1).strip() if match else ""
        if not value:
            if optional:
                return None
            raise AppError(f"Telefonen rapporterade inget värde för {name}.")
        return value

    def inspect(self, targets: tuple[str, ...] = PARTITIONS) -> DeviceInfo:
        if not targets or any(name not in PARTITIONS for name in targets):
            raise AppError("Ogiltig partitionslista.")
        serial = self.one_device()
        product = self.getvar(serial, "product")
        if not product or not re.fullmatch(r"[A-Za-z0-9._-]+", product):
            raise AppError("Telefonens produktnamn kunde inte verifieras.")

        warnings = []
        unlocked = self.getvar(serial, "unlocked", optional=True)
        if unlocked is None:
            warnings.append("Bootloaderns låsstatus kunde inte läsas. Telefonen kan neka radering.")
        elif unlocked.lower() in ("no", "false", "0"):
            raise AppError("Bootloadern rapporterar att den är låst. Radering avbryts.")
        elif unlocked.lower() not in ("yes", "true", "1"):
            raise AppError("Bootloaderns låsstatus har ett okänt värde.")

        snapshot = self.getvar(serial, "snapshot-update-status", optional=True)
        if snapshot is None:
            warnings.append("Status för pågående systemuppdatering kunde inte läsas.")
        elif snapshot.lower() != "none":
            raise AppError(
                "Telefonen rapporterar en aktiv eller okänd uppdateringsstatus "
                f"({snapshot}). Slutför uppdateringen innan du försöker igen."
            )

        sizes = []
        for name in targets:
            slot = self.getvar(serial, f"has-slot:{name}", optional=True)
            if slot is None:
                warnings.append(f"Det gick inte att läsa om {name} använder platser.")
            elif slot.lower() not in ("no", "false", "0"):
                raise AppError(f"{name} är platsindelad eller har okänd platsstatus.")
            raw_size = self.getvar(serial, f"partition-size:{name}")
            try:
                size = int(raw_size, 16 if raw_size.lower().startswith("0x") else 10)
            except (TypeError, ValueError) as exc:
                raise AppError(f"Ogiltig rapporterad storlek för {name}.") from exc
            if size <= 0:
                raise AppError(f"Partitionen {name} kunde inte verifieras.")
            sizes.append((name, size))
        return DeviceInfo(serial, product, tuple(sizes), tuple(warnings))

    def erase(self, expected: DeviceInfo, notify) -> None:
        if tuple(name for name, _ in expected.sizes) != PARTITIONS:
            raise AppError("En fullständig kontroll av båda partitionerna krävs.")
        completed = []
        for index, name in enumerate(PARTITIONS):
            try:
                current = self.inspect(PARTITIONS[index:])
                expected_sizes = dict(expected.sizes)
                if (
                    current.serial != expected.serial
                    or current.product != expected.product
                    or any(expected_sizes[n] != size for n, size in current.sizes)
                    or any(w not in expected.warnings for w in current.warnings)
                ):
                    raise AppError("Enheten eller dess rapporterade status har ändrats.")
            except AppError as exc:
                done = ", ".join(completed) or "inga"
                raise AppError(f"Kontrollen avbröts. Bekräftat raderade partitioner: {done}. {exc}") from exc

            notify(f"Skickar raderingskommando för {name} …")
            try:
                result = self.run(["-s", expected.serial, "erase", name], timeout=300)
                output = self.output(result)
                success = re.search(
                    rf"Erasing\s+['\"]{re.escape(name)}['\"]\s+OKAY\b",
                    output,
                    re.IGNORECASE,
                )
                if result.returncode or FAILURE.search(output) or not success:
                    raise AppError(self.error_detail(output))
            except AppError as exc:
                done = ", ".join(completed) or "inga"
                raise AppError(
                    f"Raderingen av {name} kunde inte bekräftas. "
                    f"Tidigare bekräftat raderade partitioner: {done}. "
                    f"{name} kan ha påverkats. Kontrollera telefonen innan nytt försök. {exc}"
                ) from exc
            completed.append(name)
            notify(f"Fastboot bekräftade radering av {name}.")


def describe(info: DeviceInfo) -> str:
    lines = [f"Produkt: {info.product}", f"Serienummer: {info.serial}"]
    for name, size in info.sizes:
        lines.append(f"{name} – {size / (1024 ** 3):.3f} GiB")
    lines.extend(f"Varning: {warning}" for warning in info.warnings)
    return "\n".join(lines)


def run_cli(args: argparse.Namespace) -> int:
    try:
        tool = Fastboot(resolve_fastboot(args.fastboot))
        info = tool.inspect()
        print(describe(info))
        if args.scan:
            print("Endast kontroll utförd. Inga data raderades.")
            return 0
        if not sys.stdin.isatty():
            raise AppError("Radering kräver en interaktiv terminal.")
        print("Alla data i de två partitionerna kan gå förlorade permanent.")
        phrase = f"RADERA {info.serial}"
        if input(f"Skriv exakt {phrase} för att fortsätta. ") != phrase:
            print("Avbrutet. Inga raderingskommandon skickades.")
            return 1
        tool.erase(info, print)
        print("Klart. Omstart sker manuellt.")
        return 0
    except (AppError, EOFError, KeyboardInterrupt) as exc:
        print(f"Avbrutet. {exc}", file=sys.stderr)
        return 1


def run_gui(initial_path: str) -> int:
    try:
        import tkinter as tk
        from tkinter import messagebox, ttk
    except ImportError:
        print("Tkinter saknas. Använd --scan eller --erase i en terminal.", file=sys.stderr)
        return 1
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"Det grafiska gränssnittet kunde inte startas. {exc}", file=sys.stderr)
        return 1
    root.title("RM – radera Redmi-partitioner")
    root.minsize(630, 510)
    frame = ttk.Frame(root, padding=18)
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(8, weight=1)
    ttk.Label(frame, text="Radera userdata och metadata", font=("TkDefaultFont", 16, "bold")).grid(
        row=0, column=0, sticky="w"
    )
    ttk.Label(
        frame,
        text="Anslut en telefon i fastboot-läge. Raderingen kan inte ångras.",
        wraplength=570,
    ).grid(row=1, column=0, sticky="w", pady=(5, 15))

    ttk.Label(
        frame,
        text="Inbyggd fastboot används automatiskt." if not initial_path else "Egen fastboot-sökväg används.",
    ).grid(row=2, column=0, sticky="w")

    events = queue.Queue()
    state = {"busy": False, "info": None, "tool": None}
    confirmation = tk.StringVar()
    status = tk.StringVar(value="Ingen enhet kontrollerad.")

    scan_button = ttk.Button(frame, text="Kontrollera telefon", command=lambda: scan())
    scan_button.grid(row=3, column=0, sticky="w", pady=12)
    ttk.Label(frame, textvariable=status, justify="left", wraplength=570).grid(
        row=4, column=0, sticky="w"
    )
    ttk.Label(frame, text="Skriv bekräftelsetexten som visas efter kontrollen.").grid(
        row=5, column=0, sticky="w", pady=(12, 4)
    )
    confirm_entry = ttk.Entry(frame, textvariable=confirmation)
    confirm_entry.grid(row=6, column=0, sticky="ew")
    erase_button = ttk.Button(frame, text="Radera båda partitionerna", command=lambda: erase())
    erase_button.grid(row=7, column=0, sticky="w", pady=10)
    log = tk.Text(frame, height=8, wrap="word", state="disabled")
    log.grid(row=8, column=0, sticky="nsew")

    def log_line(message):
        log.configure(state="normal")
        log.insert("end", message + "\n")
        log.see("end")
        log.configure(state="disabled")

    def update_controls():
        busy = state["busy"]
        scan_button.configure(state="disabled" if busy else "normal")
        info = state["info"]
        confirm_entry.configure(state="normal" if info and not busy else "disabled")
        can_erase = info and not busy and confirmation.get() == f"RADERA {info.serial}"
        erase_button.configure(state="normal" if can_erase else "disabled")

    def invalidate(*_):
        state["info"] = None
        state["tool"] = None
        confirmation.set("")
        status.set("Ingen enhet kontrollerad.")
        update_controls()

    def scan():
        if state["busy"]:
            return
        invalidate()
        try:
            tool = Fastboot(resolve_fastboot(initial_path))
        except AppError as exc:
            status.set(str(exc))
            return
        state["busy"] = True
        status.set("Kontrollerar telefonen …")
        update_controls()

        def worker():
            try:
                events.put(("scan_ok", (tool, tool.inspect())))
            except Exception as exc:
                events.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def erase():
        info, tool = state["info"], state["tool"]
        if state["busy"] or not info or confirmation.get() != f"RADERA {info.serial}":
            return
        if not messagebox.askyesno(
            "Bekräfta permanent radering",
            f"Radera userdata och metadata på {info.product} ({info.serial})?\n"
            "Alla data i partitionerna kan gå förlorade permanent.",
            icon="warning",
        ):
            return
        state["busy"] = True
        status.set("Radering pågår. Koppla inte från telefonen.")
        update_controls()

        def worker():
            try:
                tool.erase(info, lambda line: events.put(("log", line)))
                events.put(("erase_ok", "Raderingen bekräftades. Starta om telefonen manuellt."))
            except Exception as exc:
                events.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def poll():
        try:
            while True:
                kind, value = events.get_nowait()
                if kind == "log":
                    log_line(value)
                    continue
                state["busy"] = False
                if kind == "scan_ok":
                    state["tool"], state["info"] = value
                    info = state["info"]
                    status.set(describe(info) + f"\nSkriv RADERA {info.serial}")
                    log_line("Telefonen kontrollerades. Inga data ändrades.")
                elif kind == "erase_ok":
                    invalidate()
                    status.set(value)
                    log_line(value)
                else:
                    invalidate()
                    status.set(value)
                    log_line(value)
                    messagebox.showerror("Åtgärden avbröts", value)
                update_controls()
        except queue.Empty:
            pass
        root.after(100, poll)

    def close():
        if state["busy"]:
            messagebox.showinfo("Arbete pågår", "Vänta tills fastboot har svarat.")
        else:
            root.destroy()

    confirmation.trace_add("write", lambda *_: update_controls())
    root.protocol("WM_DELETE_WINDOW", close)
    update_controls()
    root.after(100, poll)
    root.mainloop()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Kontrollera eller radera userdata och metadata via Android fastboot."
    )
    parser.add_argument("--fastboot", default="", help="Valfri alternativ fastboot-sökväg för utveckling.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--scan", action="store_true", help="Kontrollera utan att radera.")
    mode.add_argument("--erase", action="store_true", help="Radera med bekräftelse i terminalen.")
    mode.add_argument("--check-tools", action="store_true", help="Kontrollera inbyggda verktyg utan telefon.")
    args = parser.parse_args()
    if args.check_tools:
        return check_tools(args.fastboot)
    if args.scan or args.erase:
        return run_cli(args)
    return run_gui(args.fastboot)


if __name__ == "__main__":
    sys.exit(main())
