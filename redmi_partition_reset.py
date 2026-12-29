#!/usr/bin/env python3
"""Grafiskt fastboot-verktyg för Debian 13 med inbyggda Android-verktyg."""

import argparse
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import queue
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time


PARTITIONS = ("userdata", "metadata")
FAILURE = re.compile(r"\bFAILED\b|fastboot:\s*error:", re.IGNORECASE)
UNSUPPORTED = re.compile(
    r"variable.*not found|unknown (?:variable|command)|not supported|"
    r"unsupported|not implemented|invalid variable",
    re.IGNORECASE,
)
REMOTE_BUSY = re.compile(
    r"FAILED\s*\(remote:\s*['\"](?:device |partition )?busy['\"]\s*\)",
    re.IGNORECASE,
)
READ_TRANSIENT = re.compile(
    r"no devices? (?:found|connected)|device (?:disconnected|not found|offline)|"
    r"transport (?:error|closed)|resource temporarily unavailable",
    re.IGNORECASE,
)
RETRY_DELAYS = (1, 3)
UNLOCK_COMMANDS = (
    ("flashing", "unlock"),
    ("oem", "unlock"),
    ("oem", "unlock-go"),
    ("flashing", "unlock_critical"),
)
# Mångaenheter (t.ex. Redmi med f2fs-userdata) vill ha "format" inte "erase".
# erase försöker först; format är reservkommandot när erase nekas. Explicita
# filsystemstyper undviker att auto-detekt (make_f2fs/mke2fs) fallerar lokalt.
ERASE_COMMANDS = ("erase", "format", "format:ext4", "format:f2fs")
FACTORY_RESET_NOTE = (
    "Raderingen motsvarar en fabriksåterställning: ritmönster, PIN och andra "
    "inloggningslösenord som lagras i userdata tas bort, och telefonen kan "
    "starta som ny utan lösenord."
)
# Black hat-låsfilер som raderas via ADB så att grafiskt lösenord/mönster/PIN förbigås.
ADB_LOCK_FILES = (
    "/data/system/gesture.key",
    "/data/system/password.key",
    "/data/system/access_control.key",
    "/data/system/gatekeeper.password.key",
    "/data/system/gatekeeper.pattern.key",
    "/data/system/locksettings.db",
    "/data/system/locksettings.db-shm",
    "/data/system/locksettings.db-wal",
    "/data/system/users/0/settings_fingerprint.xml",
    "/data/system/users/0/fpdata/user.db",
)
# Gilliga tillstånd för rader i "adb devices"-utdata.
ADB_DEVICE_STATES = {
    "device", "unauthorized", "offline", "recovery",
    "sideload", "bootloader", "fastboot",
}
# Qualcomm EDL (Emergency Download) använder vendor-ID 05c6; 9008 är firehose.
EDL_QUALCOMM_VENDOR = "05c6"
EDL_QUALCOMM_FIREHOSE = "9008"
# Det automatiska lösenord som appen hanterar åt användaren.
AUTO_PASSWORD = "0000"
# Verktyg som paketets platform-tools-katalog innehåller. fastboot (fs.cpp)
# söker efter mke2fs, make_f2fs och mke2fs.conf bredvid sin egen executable
# när en partition ska formateras, så de packs med i paketet.
BUNDLED_TOOLS = ("adb", "fastboot", "mke2fs", "make_f2fs")
# Versionsargument som --check-tools använder för varje verktyg.
TOOL_VERSION_ARGS = {
    "adb": "version",
    "fastboot": "--version",
    "mke2fs": "-V",
    "make_f2fs": "-V",
}


def parse_partition_size(raw: str) -> int | None:
    """Tolka en fastboot-rapporterad partitionsstorlek (hex eller decimal).

    Många Redmi/Qualcomm-enheter rapporterar ``partition-size:<name>`` som
    hexadecimalt UTAN ``0x``-prefix (implicit hex, t.ex. ``4723FBE00`` eller
    ``3321fa800``). Vissa rapporterar decimalt eller med ``0x``. Funktionen
    hanterar alla varianter samt ev. tusentalsavgränsare och enhetssuffix.
    Returnerar None när värdet inte kan tolkas, så att anroparen kan behandla
    det som okänd storlek i stället för att avbryta.
    """
    text = raw.strip().replace(",", "").replace("_", "")
    text = re.sub(r"[Bb]$", "", text).strip()  # ev. "B"-suffix för bytes
    if not text:
        return None
    if text.lower().startswith("0x"):
        text = text[2:]
        base = 16
    elif re.search(r"[a-fA-F]", text):
        base = 16  # implicit hex (innehåller a-f)
    else:
        base = 10  # ren decimal
    if not re.fullmatch(r"[0-9a-fA-F]+", text):
        return None
    try:
        return int(text, base)
    except ValueError:
        return None


def write_zero_image(path: Path, size: int, notify=lambda text: None) -> None:
    """Skapa en nollfylld fil med exakt angiven storlek.

    Används som reserv för partitioner som fastboot nekar erase/format till
    på låst bootloader: att skriva nollor över userdata och metadata är
    equivalent med en fabriksåterställning och fungerar även när telefonen
    nekar andra ändringskommandon (Xiaomi/Redmi tillåter flash även låst).

    Foten görs som ett glemsparfile (sparse): filen reserveras direkt utan
    att fyllas på disket och lämnas läsas av fastboot som rena nollor. Det
    gör att stora userdata-partitioner (100+ GB) inte tvingar lång disk-
    skrivning före flashningen; istället flödar nollorna över USB.
    """
    try:
        with open(path, "w+b") as handle:
            handle.truncate(size)
    except OSError as exc:
        # Fallback: skriv nollor blockvis om filsystemet inte stödjer sparse.
        path.unlink(missing_ok=True)
        with open(path, "wb") as handle:
            written = 0
            chunk = 1 << 20
            while written < size:
                block = min(chunk, size - written)
                notify(f"Nollfyllning: {written / 1048576} av {size / 1048576} MiB skrivna …")
                handle.write(b"\x00" * block)
                written += block


class AppError(Exception):
    """Ett fel som kan visas för användaren."""


class CommandTimeout(AppError):
    """Fastboot-processen svarade inte i tid."""


@dataclass(frozen=True)
class DeviceInfo:
    serial: str
    product: str
    sizes: tuple[tuple[str, int | None], ...]
    warnings: tuple[str, ...]
    mode: str = "okänt"
    lock_state: str = "okänt"


@dataclass
class EraseProgress:
    expected: DeviceInfo
    completed: list[str] = field(default_factory=list)
    uncertain: str | None = None

    def remaining(self) -> tuple[str, ...]:
        if self.completed != list(PARTITIONS[:len(self.completed)]):
            raise AppError("Ogiltig raderingsstatus.")
        remaining = PARTITIONS[len(self.completed):]
        if self.uncertain and (not remaining or self.uncertain != remaining[0]):
            raise AppError("Ogiltig status för obekräftad radering.")
        return remaining


@dataclass(frozen=True)
class UsbCandidate:
    usb_id: str
    node: str
    writable: bool | None


def probe_usb(
    sysfs: Path = Path("/sys/bus/usb/devices"),
    devfs: Path = Path("/dev/bus/usb"),
) -> list[UsbCandidate] | None:
    """Läs möjliga fastboot-gränssnitt från Linux sysfs utan att ändra enheter."""
    if not sysfs.is_dir():
        return None
    candidates = []
    for interface in sorted(sysfs.glob("*:*")):
        try:
            codes = tuple(
                (interface / field).read_text().strip().lower()
                for field in ("bInterfaceClass", "bInterfaceSubClass", "bInterfaceProtocol")
            )
            if codes != ("ff", "42", "03"):
                continue
            device = sysfs / interface.name.split(":", 1)[0]
            vendor = (device / "idVendor").read_text().strip().lower()
            product = (device / "idProduct").read_text().strip().lower()
            bus = int((device / "busnum").read_text().strip())
            number = int((device / "devnum").read_text().strip())
            node = devfs / f"{bus:03d}" / f"{number:03d}"
            writable = os.access(node, os.R_OK | os.W_OK) if node.exists() else None
            candidates.append(UsbCandidate(f"{vendor}:{product}", str(node), writable))
        except (OSError, ValueError):
            # USB-enheten kan ha kopplats ur medan sysfs lästes.
            continue
    return candidates


def resolve_tool(name: str, override: str = "") -> str:
    """Använd paketets verktyg om ingen sökväg uttryckligen angivits."""
    if name not in BUNDLED_TOOLS:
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
        for name, argument in TOOL_VERSION_ARGS.items():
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
        self._wait_cancel = None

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
            if args[-2:] in (["flashing", "unlock"], ["oem", "unlock"]):
                raise CommandTimeout(
                    "Upplåsningen svarade inte i tid och kan ha påbörjats. "
                    "Kontrollera låsstatus innan något nytt försök."
                ) from exc
            if "erase" not in args:
                raise CommandTimeout("Fastboot svarade inte i tid vid läsning.") from exc
            raise CommandTimeout(
                "Fastboot svarade inte i tid. Om ett raderingskommando skickades "
                "kan det ändå ha påbörjats. Kontrollera telefonen innan du försöker igen."
            ) from exc
        except OSError as exc:
            raise AppError(f"Fastboot kunde inte startas. {exc}") from exc

    def read(self, args: list[str]) -> subprocess.CompletedProcess:
        """Försök läsa igen vid tillfälliga transportfel. Skickar inga skrivkommandon."""
        for attempt in range(len(RETRY_DELAYS) + 1):
            if self._wait_cancel and self._wait_cancel.is_set():
                raise AppError("Väntan avbröts.")
            try:
                result = self.run(args)
            except CommandTimeout:
                if attempt == len(RETRY_DELAYS):
                    raise
            else:
                if (
                    not READ_TRANSIENT.search(self.output(result))
                    or attempt == len(RETRY_DELAYS)
                ):
                    return result
            if self._wait_cancel:
                if self._wait_cancel.wait(RETRY_DELAYS[attempt]):
                    raise AppError("Väntan avbröts.")
            else:
                time.sleep(RETRY_DELAYS[attempt])
        raise AssertionError("Läsförsöken kunde inte slutföras.")

    @staticmethod
    def output(result: subprocess.CompletedProcess) -> str:
        return (result.stdout + "\n" + result.stderr).strip()

    @staticmethod
    def error_detail(output: str) -> str:
        return output[-1200:] or "Inget svar från fastboot."

    def one_device(self) -> str:
        result = self.read(["devices"])
        output = self.output(result)
        if result.returncode or FAILURE.search(output) or "no permissions" in output.lower():
            raise AppError("Enhetslistan kunde inte läsas. " + self.error_detail(output))
        serials = re.findall(r"^(\S+)[ \t]+fastboot(?:[ \t].*)?$", output, re.MULTILINE)
        if len(serials) != 1:
            raise AppError("Anslut exakt en telefon i fastboot-läge och sök igen.")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", serials[0]):
            raise AppError("Enhetens serienummer har ett format som verktyget inte stöder.")
        return serials[0]

    def diagnose_usb(self) -> str:
        """Läs fastboots enhetslista och Linux USB-status utan radering."""
        result = self.run(["devices", "-l"])
        output = self.output(result)
        lines = [
            line for line in result.stdout.splitlines()
            if re.match(r"^\S+[ \t]+fastboot(?:[ \t]|$)", line)
        ]
        report = ["USB-diagnos", f"Fastboot hittade {len(lines)} enhet(er)."]
        report.extend(lines)
        candidates = probe_usb()
        if candidates is None:
            report.append("Linux USB-information är inte tillgänglig i denna miljö.")
        elif not candidates:
            report.append("Inga USB-gränssnitt med standardkoden för fastboot hittades.")
        else:
            for candidate in candidates:
                access = {
                    True: "läsning och skrivning tillåtna",
                    False: "saknar läs- eller skrivrättighet",
                    None: "USB-enhetsfilen saknas",
                }[candidate.writable]
                report.append(f"USB {candidate.usb_id}, {candidate.node} – {access}.")
        edl = detect_edl()
        if edl:
            report.append(
                f"Qualcomm EDL-enhet(er) upptäckta ({EDL_QUALCOMM_FIREHOSE}) – "
                "bootloadern kan förbigås."
            )
            report.extend(edl)
        else:
            report.append(
                "Ingen Qualcomm EDL-enhet (9008) hittades. Starta om till EDL med "
                "'adb shell reboot edl' eller 'fastboot oem edl' för att förbigå bootloadern."
            )
        if result.returncode or FAILURE.search(output) or "no permissions" in output.lower():
            report.append("Fastboot rapporterade ett fel. " + self.error_detail(output))
        if len(lines) != 1 or any(c.writable is False for c in candidates or []):
            report.append(
                "Kontrollera fastboot-läge, USB-datakabel och USB-port. "
                "Kontrollera att android-udev-rules är installerat och anslut sedan kabeln igen. "
                "I en virtuell maskin måste USB-enheten vara ansluten till gästen."
            )
        report.append("Diagnosen ändrar inga telefonpartitioner.")
        return "\n".join(report)

    @staticmethod
    def variable_value(output: str, name: str) -> str | None:
        pattern = rf"^[ \t]*(?:\(bootloader\)[ \t]*)?{re.escape(name)}:[ \t]*(.*?)[ \t\r]*$"
        match = re.search(pattern, output, re.MULTILINE | re.IGNORECASE)
        return (match.group(1).strip() or None) if match else None

    def getvar(
        self, serial: str, name: str, optional: bool = False, cache: dict | None = None,
    ) -> str | None:
        result = self.read(["-s", serial, "getvar", name])
        output = self.output(result)
        failed = result.returncode != 0 or bool(FAILURE.search(output))
        if failed and not UNSUPPORTED.search(output):
            raise AppError(f"Kan inte läsa {name}. " + self.error_detail(output))
        value = None if failed else self.variable_value(output, name)
        if not value and cache is not None:
            if "all" not in cache:
                # Vissa enheter svarar bara med getvar all.
                try:
                    all_result = self.read(["-s", serial, "getvar", "all"])
                    all_output = self.output(all_result)
                    cache["all"] = (
                        all_output if not all_result.returncode and not FAILURE.search(all_output) else ""
                    )
                except AppError:
                    cache["all"] = ""
            value = self.variable_value(cache["all"], name)
        if not value:
            if optional:
                return None
            if failed:
                raise AppError(f"Kan inte läsa {name}. " + self.error_detail(output))
            raise AppError(f"Telefonen rapporterade inget värde för {name}.")
        return value

    def inspect(self, targets: tuple[str, ...] = PARTITIONS) -> DeviceInfo:
        if not targets or any(name not in PARTITIONS for name in targets):
            raise AppError("Ogiltig partitionslista.")
        serial = self.one_device()
        cache = {}
        product = self.getvar(serial, "product", cache=cache)
        if not product or not re.fullmatch(r"[A-Za-z0-9._-]+", product):
            raise AppError("Telefonens produktnamn kunde inte verifieras.")

        warnings = []
        unlocked = self.getvar(serial, "unlocked", optional=True, cache=cache)
        lock_state = "okänt"
        if unlocked is None:
            warnings.append("Bootloaderns låsstatus kunde inte läsas. Telefonen kan neka radering.")
        elif unlocked.lower() in ("no", "false", "0"):
            lock_state = "låst"
            warnings.append(
                "Bootloadern är låst. RM kan begära radering efter bekräftelse, "
                "men telefonen kan neka kommandot."
            )
        elif unlocked.lower() in ("yes", "true", "1"):
            lock_state = "upplåst"
        else:
            raise AppError("Bootloaderns låsstatus har ett okänt värde.")

        snapshot = self.getvar(serial, "snapshot-update-status", optional=True, cache=cache)
        if snapshot is None:
            warnings.append("Status för pågående systemuppdatering kunde inte läsas.")
        elif snapshot.lower() != "none":
            raise AppError(
                "Telefonen rapporterar en aktiv eller okänd uppdateringsstatus "
                f"({snapshot}). Slutför uppdateringen innan du försöker igen."
            )

        userspace = self.getvar(serial, "is-userspace", optional=True, cache=cache)
        mode = {"yes": "fastbootd", "no": "bootloader"}.get(
            (userspace or "").lower(), "okänt"
        )
        sizes = []
        for name in targets:
            slot = self.getvar(serial, f"has-slot:{name}", optional=True, cache=cache)
            if slot is None:
                warnings.append(f"Det gick inte att läsa om {name} använder platser.")
            elif slot.lower() not in ("no", "false", "0"):
                raise AppError(f"{name} är platsindelad eller har okänd platsstatus.")
            logical = self.getvar(serial, f"is-logical:{name}", optional=True, cache=cache)
            if logical and logical.lower() in ("yes", "true", "1") and mode != "fastbootd":
                raise AppError(
                    f"{name} är en logisk partition. Starta fastbootd manuellt om telefonen "
                    f"stöder det och kontrollera sedan telefonen igen.\n{self.mode_command(serial, 'fastboot')}"
                )
            raw_size = self.getvar(
                serial, f"partition-size:{name}", optional=lock_state == "låst", cache=cache
            )
            if raw_size is None:
                warnings.append(
                    f"Telefonen visar inte storleken för {name}. "
                    "Fastboot får avgöra om partitionen kan raderas."
                )
                sizes.append((name, None))
                continue
            size = parse_partition_size(raw_size)
            if size is None:
                warnings.append(
                    f"Storleken för {name} ({raw_size}) kunde inte tolkas. "
                    "Fastboot får avgöra om partitionen kan raderas."
                )
                sizes.append((name, None))
                continue
            if size <= 0:
                raise AppError(f"Partitionen {name} kunde inte verifieras.")
            sizes.append((name, size))
        return DeviceInfo(serial, product, tuple(sizes), tuple(warnings), mode, lock_state)

    @staticmethod
    def check_device(expected: DeviceInfo, current: DeviceInfo, allow_mode_change=False) -> None:
        expected_sizes = dict(expected.sizes)
        if (
            current.serial != expected.serial
            or current.product != expected.product
            or current.lock_state != expected.lock_state
            or any(expected_sizes.get(name) != size for name, size in current.sizes)
            or (not allow_mode_change and (
                current.mode != expected.mode
                or any(w not in expected.warnings for w in current.warnings)
            ))
        ):
            raise AppError("Enheten eller dess rapporterade status har ändrats.")

    def inspect_resume(self, progress: EraseProgress) -> DeviceInfo:
        remaining = progress.remaining()
        if not remaining:
            raise AppError("Alla partitioner har redan bekräftats.")
        current = self.inspect(remaining)
        # Läget och varningarna visas för ny bekräftelse före fortsatt radering.
        self.check_device(progress.expected, current, allow_mode_change=True)
        return current

    def unlock_ability(self, info: DeviceInfo) -> int | None:
        """Läs Androids upplåsningsbesked. Ingen upplåsning görs här."""
        if info.lock_state != "låst" or info.mode == "fastbootd":
            raise AppError("Upplåsning kräver låst bootloader i bootloaderns fastboot-läge.")
        result = self.read(["-s", info.serial, "flashing", "get_unlock_ability"])
        output = self.output(result)
        if result.returncode or FAILURE.search(output):
            if UNSUPPORTED.search(output):
                return None
            raise AppError("Telefonens upplåsningsbesked kunde inte läsas. " + self.error_detail(output))
        values = set(re.findall(
            r"^[ \t]*(?:\(bootloader\)[ \t]*)?(?:get_unlock_ability:[ \t]*)?([01])[ \t\r]*$",
            output, re.MULTILINE | re.IGNORECASE,
        ))
        return int(values.pop()) if len(values) == 1 else None

    def unlock(self, expected: DeviceInfo, notify) -> bool:
        """Anropas efter separat bekräftelse av upplåsning och dess följder.

        Försöker de dokumenterade upplåsningskommandona i ordning och redovisar
        telefonens faktiska svar. Ingen extern autentisering krävs av användaren.
        Returnerar True när ett kommando svarade utan fel. Vid oklart svar
        avbryts kedjan och en ny kontroll krävs innan något nytt försök.
        """
        if expected.lock_state != "låst":
            raise AppError("Telefonen har ingen verifierad låst bootloader.")
        current = self.inspect()
        self.check_device(expected, current)
        try:
            ability = self.unlock_ability(current)
        except AppError as exc:
            notify(f"Upplåsningsbeskedet kunde inte läsas. Kedjan fortsätter ändå. {exc}")
            ability = None
        if ability == 0:
            notify(
                "Telefonen rapporterar att standardupplåsning inte är tillåten. "
                "RM försöker ändå de dokumenterade upplåsningskommandona."
            )
        elif ability is None:
            notify("Telefonen visar inget entydigt upplåsningsbesked och kan neka begäran.")
        for command in UNLOCK_COMMANDS:
            notify(
                f"Skickar upplåsningsbegäran ({' '.join(command)}). "
                "Bekräfta på telefonen om den frågar. RM kräver ingen kontoinloggning."
            )
            try:
                result = self.run(["-s", expected.serial, *command], timeout=300)
            except AppError as exc:
                raise AppError(
                    "Upplåsningen kunde inte bekräftas. Den kan ha påbörjats. "
                    f"Kontrollera låsstatus innan ett nytt försök. {exc}"
                ) from exc
            output = self.output(result)
            if not result.returncode and not FAILURE.search(output):
                notify("Upplåsningskommandot svarade. Kontrollerar telefonens nya låsstatus.")
                return True
            notify(
                f"Telefonen nekade upplåsningskommandot {' '.join(command)}: "
                f"{self.error_detail(output)}"
            )
        return False

    @staticmethod
    def check_unlocked_device(expected: DeviceInfo, current: DeviceInfo) -> None:
        sizes = dict(current.sizes)
        if (
            current.serial != expected.serial or current.product != expected.product
            or current.lock_state != "upplåst"
            or any(size is not None and sizes.get(name) != size for name, size in expected.sizes)
        ):
            raise AppError("Samma telefon har ännu inte verifierats som upplåst.")

    def wait_for_unlocked(self, expected: DeviceInfo, cancel, notify) -> DeviceInfo | None:
        """Vänta på verifierad upplåsning utan att skicka fler ändringskommandon."""
        self._wait_cancel = cancel
        previous = None
        try:
            while not cancel.is_set():
                try:
                    current = self.inspect()
                    self.check_unlocked_device(expected, current)
                    return None if cancel.is_set() else current
                except AppError as exc:
                    message = str(exc)
                    if message != previous:
                        notify(message)
                        previous = message
                cancel.wait(2)
            return None
        finally:
            self._wait_cancel = None

    def wait_for_device(self, progress: EraseProgress | None, cancel, notify) -> DeviceInfo | None:
        """Vänta med enbart läsningar tills rätt telefon kan kontrolleras eller väntan avbryts."""
        self._wait_cancel = cancel
        previous = None
        try:
            while not cancel.is_set():
                try:
                    info = self.inspect_resume(progress) if progress else self.inspect()
                    return None if cancel.is_set() else info
                except AppError as exc:
                    message = str(exc)
                    if message != previous:
                        notify(message)
                        previous = message
                cancel.wait(2)
            return None
        finally:
            self._wait_cancel = None

    def mode_command(self, serial: str, target: str) -> str:
        if target not in ("fastboot", "bootloader"):
            raise AppError("Ogiltigt fastboot-läge.")
        return shlex.join([self.executable, "-s", serial, "reboot", target])

    def recovery_hint(self, mode: str, serial: str) -> str:
        alternative = "bootloaderns fastboot-läge" if mode == "fastbootd" else "fastbootd"
        target = "bootloader" if mode == "fastbootd" else "fastboot"
        return (
            f"Om telefonen stöder det kan du själv byta till {alternative} och "
            "kontrollera telefonen igen. Följande kommando startar om telefonen om du kör det själv.\n"
            + self.mode_command(serial, target)
        )

    def erase(
        self, expected: DeviceInfo, notify, progress: EraseProgress | None = None,
        retry_uncertain: bool = False,
    ) -> None:
        if tuple(name for name, _ in expected.sizes) != PARTITIONS:
            raise AppError("En fullständig kontroll av båda partitionerna krävs.")
        if progress is None:
            progress = EraseProgress(expected)
        if progress.expected != expected:
            raise AppError("Raderingsstatusen tillhör en annan kontroll.")
        remaining = progress.remaining()
        if progress.uncertain and not retry_uncertain:
            raise AppError("Tidigare radering är obekräftad. Ny bekräftelse krävs.")

        for index, name in enumerate(remaining):
            targets = remaining[index:]
            for attempt in range(len(RETRY_DELAYS) + 1):
                done = ", ".join(progress.completed) or "inga"
                try:
                    current = self.inspect(targets)
                    self.check_device(expected, current)
                except AppError as exc:
                    raise AppError(
                        f"Kontrollen avbröts. Bekräftat raderade partitioner: {done}. {exc}"
                    ) from exc

                notify(f"Skickar raderingskommando för {name} …")
                # Ett avbrutet kommando kan ha hunnit påverka telefonen.
                progress.uncertain = name
                result = None
                output = ""
                success = None
                for command in ERASE_COMMANDS:
                    try:
                        result = self.run(
                            ["-s", expected.serial, command, name], timeout=300
                        )
                        output = self.output(result)
                    except AppError as exc:
                        raise AppError(
                            f"Raderingen av {name} kunde inte bekräftas. "
                            f"Tidigare bekräftat raderade partitioner: {done}. "
                            f"{name} kan ha påverkats. Kontrollera telefonen innan nytt försök. {exc}"
                        ) from exc
                    success = re.search(
                        rf"(?:Erasing|Formatting)\s+['\"]{re.escape(name)}['\"].*?\bOKAY\b",
                        output,
                        re.IGNORECASE | re.DOTALL,
                    )
                    if not result.returncode and not FAILURE.search(output) and success:
                        break
                    # Vid upptagenhet försök inte format; erase upprepas istället.
                    if (
                        command == "erase"
                        and result.returncode
                        and len(FAILURE.findall(output)) == 1
                        and REMOTE_BUSY.search(output)
                    ):
                        break
                if (
                    result is not None
                    and not result.returncode
                    and not FAILURE.search(output)
                    and success
                ):
                    progress.completed.append(name)
                    progress.uncertain = None
                    notify(f"Fastboot bekräftade radering av {name}.")
                    break

                # Tvinga radering på låst bootloader: Xiaomi/Redmi tillåter flash
                # även när bootloadern är låst, så skriv en nollfylld avbild
                # över partitionen. Det motsvarar en fabriksåterställning och
                # telefonen bygger ett nytt filsystem vid uppstart.
                if current.lock_state == "låst" and not success:
                    size = dict(expected.sizes).get(name)
                    if size:
                        notify(
                            f"Telefonen nekar radering på låst bootloader. "
                            f"Försöker tvinga raderingen genom att skriva över "
                            f"{name} med en nollfylld avbild ({size} byte)."
                        )
                        descriptor, image_name = tempfile.mkstemp(prefix=f"rm-{name}-", suffix=".img")
                        os.close(descriptor)
                        image_path = Path(image_name)
                        try:
                            write_zero_image(image_path, size, notify)
                            result = self.run(
                                ["-s", expected.serial, "flash", name, str(image_path)],
                                timeout=3600,
                            )
                            output = self.output(result)
                            success = re.search(
                                rf"Flashing\s+['\"]{re.escape(name)}['\"].*?\bOKAY\b",
                                output,
                                re.IGNORECASE | re.DOTALL,
                            )
                        finally:
                            image_path.unlink(missing_ok=True)
                        if not result.returncode and not FAILURE.search(output) and success:
                            progress.completed.append(name)
                            progress.uncertain = None
                            notify(f"Fastboot skrev över {name} med en nollbild.")
                            break
                        notify(
                            f"Nollbilden av {name} nekades: {self.error_detail(output)}"
                        )
                    else:
                        notify(
                            f"Telefonens storlek för {name} är okänd, "
                            "så nollbilden kunde inte användas."
                        )

                # Bara ett uttryckligt tillfälligt svar från enheten får automatiskt
                # upprepas. Identitet och status kontrolleras på nytt före varje försök.
                if (
                    not success and result is not None and result.returncode
                    and len(FAILURE.findall(output)) == 1
                    and REMOTE_BUSY.search(output)
                    and attempt < len(RETRY_DELAYS)
                ):
                    notify(f"Telefonen svarade tillfälligt upptagen. Nytt försök med {name}.")
                    time.sleep(RETRY_DELAYS[attempt])
                    continue
                hint = (
                    "Telefonen rapporterar låst bootloader och nekade även erase, "
                    "format och nollbilden. Försök avlås först (flashing/oem unlock) "
                    "eller starta om till EDL/recovery."
                    if current.lock_state == "låst"
                    else self.recovery_hint(current.mode, expected.serial)
                )
                raise AppError(
                    f"Raderingen av {name} kunde inte bekräftas. "
                    f"Tidigare bekräftat raderade partitioner: {done}. "
                    f"{name} kan ha påverkats. Kontrollera telefonen innan nytt försök. "
                    f"{self.error_detail(output)}\n{hint}"
                )

    def recovery_fallback(self, serial: str, notify) -> str:
        """Automatisk reservåterställning när fastboot-metoder nekas.

        Startar om telefonen till recovery (fabriksåterställ WIPE_DATA) eller,
        om det nekas, EDL-läge (förbigår bootloadern). Returnerar vilken metod
        som accepterades. Kräver att RM får skicka omstartskommandon som reserv.
        """
        notify("Reservåterställning: startar om till recovery (fabriksåterställ) …")
        result = self.run(["-s", serial, "reboot", "recovery"], timeout=60)
        output = self.output(result)
        if not result.returncode and not FAILURE.search(output):
            notify(
                "Telefonen startar om till recovery. Välj 'Wipe data/factory reset' "
                "på telefonens skärm. Saknas det (t.ex. med Family Link) kan RM ändå "
                "radera via fastboot erase/format eller ADB-avlåsning."
            )
            return "recovery"
        notify("Recovery nekades. Startar om till EDL-läge (förbigår bootloadern) …")
        result = self.run(["-s", serial, "oem", "edl"], timeout=60)
        output = self.output(result)
        if not result.returncode and not FAILURE.search(output):
            notify(
                "Telefonen startar om till EDL-läge (Qualcomm 9008). "
                "Enheten kan nu flashas via qdl/firehose."
            )
            return "edl"
        raise AppError(
            "Kunde inte starta om till recovery eller EDL. " + self.error_detail(output)
        )


class Adb:
    """ADB-gränssnitt för black hat-avlåsning utan fastboot.

    Använder Android Debug Bridge för att ta bort låsningsfiler, starta om
    till recovery/EDL och trigga fabriksåterställning. Kräver att USB-
    felsökning är aktiverad och enheten auktoriserad.
    """

    def __init__(self, executable: str):
        self.executable = executable

    def run(self, args: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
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
            raise AppError(f"ADB svarade inte i tid. {exc}") from exc
        except OSError as exc:
            raise AppError(f"ADB kunde inte startas. {exc}") from exc

    @staticmethod
    def output(result: subprocess.CompletedProcess) -> str:
        return (result.stdout + "\n" + result.stderr).strip()

    def devices(self) -> list[tuple[str, str]]:
        """Returnera (serienummer, tillstånd) för anslutna ADB-enheter.

        Filtrerar bort daemon- och statusrader (t.ex. "* daemon started")
        så att bara riktiga enhetsrader med ett giltigt ADB-tillstånd räknas.
        """
        result = self.run(["devices"])
        output = self.output(result)
        if result.returncode:
            raise AppError("ADB enhetslistan kunde inte läsas. " + output)
        devices = []
        for line in output.splitlines():
            line = line.strip()
            if not line or line.startswith(("List of devices", "*", "#", ":")):
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[1].lower() in ADB_DEVICE_STATES:
                devices.append((parts[0], parts[1].lower()))
        return devices

    def one_device(self) -> str:
        """Hitta exakt en auktoriserad ADB-enhet."""
        devices = self.devices()
        authorized = [serial for serial, state in devices if state == "device"]
        if not authorized:
            states = ", ".join(f"{s} ({st})" for s, st in devices) or "inga"
            hint = (
                "Aktivera USB-felsökning på telefonen (Inställningar > Utvecklaralternativ) "
                "och godkänn RSA-prompten, eller använd fastboot-läget i stället."
            )
            raise AppError(
                "Ingen auktoriserad ADB-enhet. " + hint + f" Fann: {states}."
            )
        if len(authorized) > 1:
            raise AppError("Anslut exakt en telefon via ADB. Fler enheter upptäcktes.")
        return authorized[0]

    def remove_locks(self, serial: str, notify) -> list[str]:
        """Black hat: ta bort låsningsfiler så att lösenord förbigås.

        Returnerar de sökvägar som telefonen accepterade att radera.
        """
        removed = []
        for path in ADB_LOCK_FILES:
            notify(f"Tar bort låsfil: {path}")
            result = self.run(["-s", serial, "shell", "rm", "-f", path])
            if not result.returncode:
                removed.append(path)
            else:
                notify(f"Kunde inte ta bort {path}: {self.error_detail(result)}")
        return removed

    def clear_lock_settings(self, serial: str, notify) -> bool:
        """Black hat: nollställ pattern-lock-inställningar via sqlite3.

        Inaktiverar ``lock_pattern_autolock`` och
        ``lockscreen.lockedoutpermanently`` så att mönsterlåset inte låser
        igen. Best effort: returnerar False om sqlite3 inte kunde köras.
        """
        sql = (
            "update system set value=0 where name='lock_pattern_autolock'; "
            "update system set value=0 where name='lockscreen.lockedoutpermanently';"
        )
        result = self.run([
            "-s", serial, "shell", "sqlite3",
            "/data/data/com.android.providers.settings/databases/settings.db",
            sql,
        ])
        if result.returncode:
            notify(f"Kunde inte uppdatera lock settings: {self.error_detail(result)}")
            return False
        notify("Lock Pattern Autolock och Lockedoutpermanently nollställda.")
        return True

    def reboot_recovery(self, serial: str) -> None:
        """Starta om till recovery för fabriksåterställning (WIPE_DATA)."""
        result = self.run(["-s", serial, "reboot", "recovery"])
        if result.returncode:
            raise AppError("Kunde inte starta om till recovery. " + self.error_detail(result))

    def reboot_edl(self, serial: str) -> None:
        """Starta om till Qualcomm EDL-läge (9008) för att förbigå bootloadern."""
        result = self.run(["-s", serial, "shell", "reboot", "edl"])
        if result.returncode:
            raise AppError("Kunde inte starta om till EDL. " + self.error_detail(result))

    def factory_reset(self, serial: str, notify) -> str:
        """Fabriksåterställ via testharness (Android 10+) eller recovery.

        Returnerar vilken metod som användes.
        """
        result = self.run(["-s", serial, "shell", "cmd", "testharness", "enable"])
        if not result.returncode:
            notify("Fabriksåterställning via testharness begärdes.")
            return "testharness"
        notify("Testharness stöds inte. Startar om till recovery för WIPE_DATA.")
        self.reboot_recovery(serial)
        return "recovery"

    @staticmethod
    def error_detail(result: subprocess.CompletedProcess) -> str:
        output = Adb.output(result)
        return output[-800:] or "Inget svar från ADB."


def detect_edl() -> list[str]:
    """Hitta Qualcomm EDL-enheter (Sahara/Firehose) via USB.

    EDL förbigår bootloadern och fungerar även med låst bootloader.
    Returnerar rader som beskrevs av lsusb för Qualcomm-enheter.
    """
    try:
        result = subprocess.run(
            ["lsusb"], capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode:
        return []
    edl = []
    for line in result.stdout.splitlines():
        match = re.search(r"ID ([0-9a-f]{4}):([0-9a-f]{4})", line, re.IGNORECASE)
        if match and match.group(1).lower() == EDL_QUALCOMM_VENDOR:
            edl.append(line.strip())
    return edl


def resolve_adb(value: str = "") -> str:
    return resolve_tool("adb", value)


def describe(info: DeviceInfo) -> str:
    lines = [
        f"Produkt: {info.product}", f"Serienummer: {info.serial}",
        f"Läge: {info.mode}", f"Bootloader: {info.lock_state}",
    ]
    for name, size in info.sizes:
        lines.append(f"{name} – {size / (1024 ** 3):.3f} GiB" if size is not None
                     else f"{name} – storlek okänd")
    lines.extend(f"Varning: {warning}" for warning in info.warnings)
    return "\n".join(lines)


def describe_progress(progress: EraseProgress) -> str:
    completed = ", ".join(progress.completed) or "inga"
    text = f"Bekräftat raderade partitioner: {completed}."
    if progress.uncertain:
        text += f" Raderingen av {progress.uncertain} är obekräftad och kan ha påbörjats."
    return text


def accept_resume(progress: EraseProgress, current: DeviceInfo) -> None:
    """Anropas först efter att användaren bekräftat den nya kontrollen."""
    Fastboot.check_device(progress.expected, current, allow_mode_change=True)
    progress.expected = replace(progress.expected, mode=current.mode, warnings=current.warnings)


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
        if getattr(args, "unlock_then_erase", False) and info.lock_state != "upplåst":
            ability = tool.unlock_ability(info)
            if ability == 0:
                print(
                    "Telefonen rapporterar att standardupplåsning inte är tillåten. "
                    "RM försöker ändå de dokumenterade upplåsningskommandona."
                )
            elif ability is None:
                print("Telefonen visar inget entydigt upplåsningsbesked. Den kan neka begäran.")
            print(
                "Upplåsning kan återställa hela telefonen, starta om den och lämna "
                "bootloadern upplåst. Säkerhetskopiera först."
            )
            phrase = f"LÅS UPP OCH RADERA {info.serial}"
            if input(f"Skriv exakt {phrase} för att begära upplåsning. ") != phrase:
                print("Avbrutet. Ingen upplåsning begärdes.")
                return 1
            unlock_started = True
            if tool.unlock(info, print):
                print("Väntar på samma telefon med verifierad upplåsning. Avbryt med Ctrl+C.")
                info = tool.wait_for_unlocked(info, threading.Event(), print)
                if info is None:
                    return 1
                print(describe(info))
            else:
                print(
                    "Inget upplåsningskommando accepterades. Bootloadern kan förbli låst. "
                    "RM kan ändå begära fabriksåterställning genom att radera båda "
                    "partitionerna."
                )
        print("Alla data i de två partitionerna kan gå förlorade permanent.")
        phrase = f"RADERA {info.serial}"
        if input(f"Skriv exakt {phrase} för att fortsätta. ") != phrase:
            print("Avbrutet. Inga raderingskommandon skickades.")
            return 1
        progress = EraseProgress(info)
        retry_uncertain = False
        while True:
            try:
                tool.erase(progress.expected, print, progress, retry_uncertain=retry_uncertain)
                print("Klart. Omstart sker manuellt.")
                print(FACTORY_RESET_NOTE)
                return 0
            except AppError as exc:
                print(f"Åtgärden avbröts. {exc}\n{describe_progress(progress)}", file=sys.stderr)
                # Automatisk reservåterställning när fastboot-metoderna nekades.
                try:
                    method = tool.recovery_fallback(info.serial, print)
                    print(f"Reservåterställning: {method} accepterades.")
                except AppError as fallback_exc:
                    print(f"Reservfallback misslyckades: {fallback_exc}", file=sys.stderr)
            print(
                "Kontrollera telefonen. Du kan ansluta den igen eller manuellt byta "
                "mellan bootloaderns fastboot och fastbootd om telefonen stöder det."
            )
            while True:
                choice = input("Retur kontrollerar en gång, VÄNTA upprepar, AVSLUTA avslutar. ").strip()
                if choice == "AVSLUTA":
                    return 1
                try:
                    if choice == "VÄNTA":
                        current = tool.wait_for_device(progress, threading.Event(), print)
                    else:
                        current = tool.inspect_resume(progress)
                except AppError as exc:
                    print(f"Kontrollen misslyckades. {exc}", file=sys.stderr)
                    continue
                if current is None:
                    return 1
                print(describe(current))
                print(describe_progress(progress))
                if input(f"Skriv exakt FORTSÄTT {info.serial} för att fortsätta, eller AVSLUTA. ") != (
                    f"FORTSÄTT {info.serial}"
                ):
                    return 1
                accept_resume(progress, current)
                retry_uncertain = True
                break
    except (AppError, EOFError, KeyboardInterrupt) as exc:
        print(f"Avbrutet. {exc}", file=sys.stderr)
        if "progress" in locals():
            print(describe_progress(progress), file=sys.stderr)
        if "unlock_started" in locals():
            print("Upplåsningen kan ha påbörjats. Kontrollera telefonens låsstatus.", file=sys.stderr)
        return 1


def run_adb_unlock(args: argparse.Namespace) -> int:
    """Black hat-avlåsning via ADB: ta bort lås, fabriksåterställ, erbjuda EDL."""
    try:
        adb = Adb(resolve_adb(getattr(args, "adb", "")))
        serial = adb.one_device()
        print(f"ADB-enhet: {serial}")
        print("Steg 1: tar bort låsningsfiler (grafiskt lösenord/mönster/PIN).")
        removed = adb.remove_locks(serial, print)
        adb.clear_lock_settings(serial, print)
        print(f"Borttagna låsfiler: {len(removed)} av {len(ADB_LOCK_FILES)}.")
        print(f"Steg 2: satt automatiskt lösenord {AUTO_PASSWORD} (best effort).")
        adb.run(["-s", serial, "shell", "locksettings", "set-pin", AUTO_PASSWORD])
        if not sys.stdin.isatty():
            raise AppError("Fabriksåterställning kräver en interaktiv terminal.")
        print(
            "Steg 3: fabriksåterställning (WIPE_DATA) reformaterar userdata och cache.\n"
            "Detta raderar alla data på enheten."
        )
        if input(f"Skriv RADERA {serial} för fabriksåterställning. ") != f"RADERA {serial}":
            print("Avbrutet. Ingen fabriksåterställning begärdes.")
            return 1
        method = adb.factory_reset(serial, print)
        print(f"Fabriksåterställning begärd via {method}.")
        edl = detect_edl()
        if edl:
            print("Qualcomm EDL-enhet (9008) upptäckts – bootloadern kan förbigås.")
        else:
            print(
                "Ingen EDL-enhet ännu. För att förbigå bootloadern, starta om till EDL:\n"
                f"  {adb.executable} -s {serial} shell reboot edl\n"
                "eller i fastboot: fastboot oem edl"
            )
        print(FACTORY_RESET_NOTE)
        return 0
    except (AppError, EOFError, KeyboardInterrupt) as exc:
        print(f"Avbrutet. {exc}", file=sys.stderr)
        return 1


def run_gui(initial_path: str) -> int:
    try:
        import tkinter as tk
        from tkinter import messagebox, simpledialog, ttk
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
    state = {"busy": False, "waiting": False, "info": None, "tool": None, "progress": None}
    wait_cancel = threading.Event()
    confirmation = tk.StringVar()
    status = tk.StringVar(value="Ingen enhet kontrollerad.")

    action_row = ttk.Frame(frame)
    action_row.grid(row=3, column=0, sticky="w", pady=12)
    scan_button = ttk.Button(action_row, text="Kontrollera telefon", command=lambda: scan())
    scan_button.pack(side="left")
    diagnostic_button = ttk.Button(action_row, text="USB-diagnos", command=lambda: diagnose())
    diagnostic_button.pack(side="left", padx=(8, 0))
    wait_button = ttk.Button(action_row, text="Vänta på telefon", command=lambda: wait_for_phone())
    wait_button.pack(side="left", padx=(8, 0))
    reset_button = ttk.Button(action_row, text="Avsluta försök", command=lambda: discard())
    reset_button.pack(side="left", padx=(8, 0))
    ttk.Label(frame, textvariable=status, justify="left", wraplength=570).grid(
        row=4, column=0, sticky="w"
    )
    ttk.Label(frame, text="Skriv bekräftelsetexten som visas efter kontrollen.").grid(
        row=5, column=0, sticky="w", pady=(12, 4)
    )
    confirm_entry = ttk.Entry(frame, textvariable=confirmation)
    confirm_entry.grid(row=6, column=0, sticky="ew")
    erase_row = ttk.Frame(frame)
    erase_row.grid(row=7, column=0, sticky="w", pady=10)
    erase_button = ttk.Button(erase_row, text="Radera båda partitionerna", command=lambda: erase())
    erase_button.pack(side="left")
    unlock_button = ttk.Button(erase_row, text="Lås upp och radera", command=lambda: request_unlock())
    unlock_button.pack(side="left", padx=(8, 0))
    adb_unlock_button = ttk.Button(erase_row, text="ADB-avlåsning", command=lambda: adb_unlock())
    adb_unlock_button.pack(side="left", padx=(8, 0))
    log_frame = ttk.Frame(frame)
    log_frame.grid(row=8, column=0, sticky="nsew")
    log_frame.columnconfigure(0, weight=1)
    log_frame.rowconfigure(0, weight=1)
    log = tk.Text(log_frame, height=8, wrap="word", state="disabled")
    log.grid(row=0, column=0, sticky="nsew")
    log_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=log.yview)
    log_scroll.grid(row=0, column=1, sticky="ns")
    log.configure(yscrollcommand=log_scroll.set)

    def log_line(message):
        log.configure(state="normal")
        log.insert("end", message + "\n")
        log.see("end")
        log.configure(state="disabled")

    def update_controls():
        busy = state["busy"]
        scan_button.configure(state="disabled" if busy else "normal")
        diagnostic_button.configure(state="disabled" if busy else "normal")
        wait_button.configure(
            text="Avbryt väntan" if state["waiting"] else "Vänta på telefon",
            state="normal" if state["waiting"] or not busy else "disabled",
        )
        reset_button.configure(state="normal" if state["progress"] and not busy else "disabled")
        info = state["info"]
        confirm_entry.configure(state="normal" if info and not busy else "disabled")
        verb = "FORTSÄTT" if state["progress"] else "RADERA"
        can_erase = info and not busy and confirmation.get() == f"{verb} {info.serial}"
        erase_button.configure(text="Fortsätt radering" if state["progress"] else "Radera båda partitionerna")
        erase_button.configure(state="normal" if can_erase else "disabled")
        unlock_button.configure(
            state="normal" if info and info.lock_state == "låst" and not busy and not state["progress"]
            else "disabled"
        )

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
        progress = state["progress"]

        def worker():
            try:
                info = tool.inspect_resume(progress) if progress else tool.inspect()
                events.put(("scan_ok", (tool, info)))
            except Exception as exc:
                events.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def wait_for_phone():
        if state["waiting"]:
            wait_cancel.set()
            status.set("Avbryter väntan …")
            return
        if state["busy"]:
            return
        invalidate()
        try:
            tool = Fastboot(resolve_fastboot(initial_path))
        except AppError as exc:
            status.set(str(exc))
            return
        wait_cancel.clear()
        state["busy"] = True
        state["waiting"] = True
        status.set("Väntar på telefonen. Endast läsning utförs.")
        update_controls()
        progress = state["progress"]

        def worker():
            try:
                info = tool.wait_for_device(
                    progress, wait_cancel, lambda line: events.put(("wait_status", line))
                )
                events.put(("wait_ok", (tool, info)) if info else ("wait_cancelled", None))
            except Exception as exc:
                events.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def diagnose():
        if state["busy"]:
            return
        invalidate()
        try:
            tool = Fastboot(resolve_fastboot(initial_path))
        except AppError as exc:
            status.set(str(exc))
            return
        state["busy"] = True
        status.set("Kontrollerar USB …")
        update_controls()

        def worker():
            try:
                events.put(("diagnose_ok", tool.diagnose_usb()))
            except Exception as exc:
                events.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def erase():
        info, tool = state["info"], state["tool"]
        progress = state["progress"]
        verb = "FORTSÄTT" if progress else "RADERA"
        if state["busy"] or not info or confirmation.get() != f"{verb} {info.serial}":
            return
        detail = (
            f"{describe_progress(progress)}\nÅterstående partitioner: {', '.join(progress.remaining())}."
            if progress else "Alla data i partitionerna kan gå förlorade permanent."
        )
        if info.lock_state == "låst":
            detail += "\nBootloadern är låst. Telefonen kan neka raderingen."
        if not messagebox.askyesno(
            "Bekräfta permanent radering",
            f"Radera på {info.product} ({info.serial})?\n{detail}",
            icon="warning",
        ):
            return
        resuming = progress is not None
        if progress:
            accept_resume(progress, info)
        else:
            progress = EraseProgress(info)
            state["progress"] = progress
        state["busy"] = True
        status.set("Radering pågår. Koppla inte från telefonen.")
        update_controls()

        def worker():
            try:
                tool.erase(
                    progress.expected, lambda line: events.put(("log", line)),
                    progress, retry_uncertain=resuming,
                )
                events.put((
                    "erase_ok",
                    "Raderingen bekräftades. " + FACTORY_RESET_NOTE +
                    " Starta om telefonen manuellt.",
                ))
            except AppError as exc:
                # Automatisk reservåterställning när fastboot-metoderna nekades.
                try:
                    method = tool.recovery_fallback(
                        progress.expected.serial,
                        lambda line: events.put(("log", line)),
                    )
                    events.put(("erase_fallback", (str(exc), method)))
                except Exception as fallback_exc:
                    events.put((
                        "erase_error",
                        f"{exc}\nReservfallback misslyckades: {fallback_exc}",
                    ))

        threading.Thread(target=worker, daemon=True).start()

    def request_unlock():
        info, tool = state["info"], state["tool"]
        if state["busy"] or state["progress"] or not info or info.lock_state != "låst":
            return
        state["busy"] = True
        status.set("Kontrollerar telefonens upplåsningsbesked …")
        update_controls()

        def worker():
            try:
                events.put(("unlock_check", (tool, info, tool.unlock_ability(info))))
            except Exception as exc:
                events.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def start_unlock(tool, info):
        wait_cancel.clear()
        state["busy"] = True
        status.set("Upplåsning begärs. Kontrollera telefonens skärm.")
        update_controls()

        def worker():
            try:
                accepted = tool.unlock(info, lambda line: events.put(("log", line)))
                if not accepted:
                    events.put(("unlock_denied", None))
                    return
                events.put(("unlock_wait", None))
                current = tool.wait_for_unlocked(
                    info, wait_cancel, lambda line: events.put(("wait_status", line))
                )
                events.put(("unlock_ready", (tool, current)) if current else ("unlock_cancelled", None))
            except Exception as exc:
                events.put(("unlock_error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def adb_unlock():
        if state["busy"]:
            return
        if not messagebox.askyesno(
            "ADB-avlåsning",
            "Ta bort låsfiler, använda automatiskt lösenord och fabriksåterställ via ADB?\n"
            "Detta raderar alla data på enheten.",
            icon="warning",
        ):
            return
        state["busy"] = True
        status.set("ADB-avlåsning pågår …")
        update_controls()

        def worker():
            try:
                adb = Adb(resolve_adb())
                serial = adb.one_device()
                removed = adb.remove_locks(
                    serial, lambda line: events.put(("log", line))
                )
                adb.clear_lock_settings(
                    serial, lambda line: events.put(("log", line))
                )
                adb.run(["-s", serial, "shell", "locksettings", "set-pin", AUTO_PASSWORD])
                method = adb.factory_reset(
                    serial, lambda line: events.put(("log", line))
                )
                edl = detect_edl()
                events.put(("adb_unlock_ok", (serial, removed, method, edl)))
            except Exception as exc:
                events.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def discard():
        progress = state["progress"]
        if state["busy"] or not progress:
            return
        if messagebox.askyesno(
            "Avsluta försök",
            f"{describe_progress(progress)}\nAvsluta försöket och glöm dess status? "
            "En ny kontroll kan följas av en ny radering.",
            icon="warning",
        ):
            state["progress"] = None
            invalidate()
            log_line("Försöket avslutades av användaren.")

    poll_id = None

    def poll():
        nonlocal poll_id
        try:
            while True:
                kind, value = events.get_nowait()
                if kind == "log":
                    log_line(value)
                    continue
                if kind == "wait_status":
                    status.set("Väntar på rätt telefon. " + value)
                    continue
                if kind == "unlock_wait":
                    state["waiting"] = True
                    status.set("Väntar på samma telefon med verifierad upplåsning.")
                    update_controls()
                    continue
                state["busy"] = False
                state["waiting"] = False
                if kind in ("scan_ok", "wait_ok"):
                    state["tool"], state["info"] = value
                    info = state["info"]
                    progress = state["progress"]
                    if progress:
                        status.set(
                            describe(info) + f"\n{describe_progress(progress)}"
                            f"\nSkriv FORTSÄTT {info.serial}"
                        )
                    else:
                        status.set(describe(info) + f"\nSkriv RADERA {info.serial}")
                    log_line("Telefonen kontrollerades. Inga data ändrades.")
                elif kind == "wait_cancelled":
                    invalidate()
                    status.set("Väntan avbröts. Inga raderingskommandon skickades under väntan.")
                elif kind == "unlock_check":
                    tool, info, ability = value
                    phrase = f"LÅS UPP OCH RADERA {info.serial}"
                    ability_note = {
                        0: "Telefonen rapporterar att standardupplåsning inte är tillåten. "
                           "RM försöker ändå de dokumenterade kommandona.\n\n",
                        None: "Telefonen visar inget entydigt upplåsningsbesked och kan "
                              "neka begäran.\n\n",
                    }.get(ability, "")
                    answer = simpledialog.askstring(
                        "Bekräfta upplåsning",
                        ability_note + "Upplåsning kan radera hela telefonen, starta om den och lämna "
                        "bootloadern upplåst. Säkerhetskopiera först. Telefonen kan kräva "
                        "fysisk bekräftelse. RM kräver ingen kontoinloggning.\n\n"
                        f"Skriv exakt {phrase} för att fortsätta.",
                        parent=root,
                    )
                    if answer == phrase:
                        start_unlock(tool, info)
                    else:
                        status.set("Upplåsningen avbröts. Inget upplåsningskommando skickades.")
                elif kind == "unlock_denied":
                    info = state["info"]
                    status.set(
                        "Upplåsningen nekades av telefonen; bootloadern kan förbli låst. "
                        f"Skriv RADERA {info.serial} för att ändå radera båda partitionerna."
                    )
                    log_line(
                        "Inget upplåsningskommando accepterades. Telefonen avgör om "
                        "direkt radering tillåts."
                    )
                elif kind == "unlock_ready":
                    state["tool"], state["info"] = value
                    info = state["info"]
                    status.set(describe(info) + f"\nSkriv RADERA {info.serial}")
                    log_line("Upplåsningen verifierades. Bekräfta separat före partitionsradering.")
                elif kind in ("unlock_error", "unlock_cancelled"):
                    invalidate()
                    status.set("Upplåsningen är inte verifierad. Kontrollera telefonens låsstatus.")
                    detail = value if kind == "unlock_error" else "Upplåsningen kan ha påbörjats."
                    log_line(detail)
                    messagebox.showwarning("Kontrollera låsstatus", detail)
                elif kind == "diagnose_ok":
                    invalidate()
                    status.set("USB-diagnosen är klar. Se loggen för detaljer.")
                    log_line(value)
                elif kind == "erase_ok":
                    state["progress"] = None
                    invalidate()
                    status.set(value)
                    log_line(value)
                elif kind == "erase_error":
                    progress = state["progress"]
                    invalidate()
                    status.set("Raderingen avbröts. Kontrollera telefonen igen för att fortsätta.")
                    detail = value + "\n" + describe_progress(progress)
                    log_line(detail)
                    messagebox.showerror("Raderingen avbröts", detail)
                elif kind == "erase_fallback":
                    detail, method = value
                    note = (
                        "Telefonen startar om till recovery. Välj 'Wipe data/factory "
                        "reset' på telefonens skärm för att slutföra fabriksåterställningen."
                        if method == "recovery" else
                        "Telefonen startar om till EDL-läge (Qualcomm 9008). "
                        "Enheten kan nu flashas via qdl/firehose."
                    )
                    status.set("Raderingen nekades. Reservåterställning igång.")
                    log_line(detail + "\nReservmetod: " + method + ". " + note)
                    messagebox.showinfo("Reservåterställning", detail + "\n\n" + note)
                elif kind == "adb_unlock_ok":
                    serial, removed, method, edl = value
                    invalidate()
                    edl_note = (
                        "Qualcomm EDL-enhet upptäckt – bootloadern kan förbigås."
                        if edl else
                        "Starta om till EDL för att förbigå bootloadern: adb shell reboot edl"
                    )
                    status.set(
                        f"ADB-avlåsning klar för {serial}.\n"
                        f"Låsfiler borttagna: {len(removed)} av {len(ADB_LOCK_FILES)}.\n"
                        f"Automatiskt lösenord: {AUTO_PASSWORD}.\n"
                        f"Fabriksåterställning via {method}.\n"
                        + edl_note
                    )
                    log_line(
                        f"ADB-avlåsning: {len(removed)} låsfiler borttagna, "
                        f"fabriksåterställning via {method}, lösenord {AUTO_PASSWORD}."
                    )
                else:
                    invalidate()
                    status.set("Åtgärden avbröts. Se loggen för detaljer.")
                    log_line(value)
                    messagebox.showerror("Åtgärden avbröts", value)
                update_controls()
        except queue.Empty:
            pass
        poll_id = root.after(100, poll)

    def close():
        if state["busy"]:
            messagebox.showinfo("Arbete pågår", "Vänta tills fastboot har svarat.")
        else:
            if poll_id is not None:
                root.after_cancel(poll_id)
            root.destroy()

    confirmation.trace_add("write", lambda *_: update_controls())
    root.protocol("WM_DELETE_WINDOW", close)
    update_controls()
    poll_id = root.after(100, poll)
    root.mainloop()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Kontrollera eller radera userdata och metadata via Android fastboot."
    )
    parser.add_argument("--fastboot", default="", help="Valfri alternativ fastboot-sökväg för utveckling.")
    parser.add_argument("--adb", default="", help="Valfri alternativ ADB-sökväg för utveckling.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--scan", action="store_true", help="Kontrollera utan att radera.")
    mode.add_argument("--erase", action="store_true", help="Radera med bekräftelse i terminalen.")
    mode.add_argument(
        "--unlock-then-erase", action="store_true",
        help=(
            "Begär standardupplåsning med reservkommando efter bekräftelse; "
            "vid nekande erbjuds direkt radering efter ny bekräftelse."
        ),
    )
    mode.add_argument(
        "--adb-unlock", action="store_true",
        help="Black hat-avlåsning via ADB: ta bort lås, fabriksåterställ, erbjuda EDL.",
    )
    mode.add_argument("--check-tools", action="store_true", help="Kontrollera inbyggda verktyg utan telefon.")
    mode.add_argument("--diagnose-usb", action="store_true", help="Läs USB- och fastboot-status utan radering.")
    args = parser.parse_args()
    if args.check_tools:
        return check_tools(args.fastboot)
    if args.diagnose_usb:
        try:
            print(Fastboot(resolve_fastboot(args.fastboot)).diagnose_usb())
            return 0
        except AppError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if args.adb_unlock:
        return run_adb_unlock(args)
    if args.scan or args.erase or args.unlock_then_erase:
        return run_cli(args)
    return run_gui(args.fastboot)


if __name__ == "__main__":
    sys.exit(main())
