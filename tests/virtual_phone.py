"""Filbaserad testtelefon. Alla ändringar begränsas till en tillfällig katalog."""

from contextlib import contextmanager
import os
from pathlib import Path
import socketserver
import struct
import sys
import tempfile
import threading
from unittest.mock import patch


SERIAL = "SIMULATED123"
PARTITIONS = ("userdata", "metadata", "boot")
MARKER = ".rm-test-phone"


def create_phone(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / MARKER).write_text("Endast testdata\n")
    for index, name in enumerate(PARTITIONS, start=1):
        (root / f"{name}.img").write_bytes(bytes([index]) * 4096)
    return root


class VirtualPhone:
    def __init__(self, root, allow_locked_erase=False, unlock_ability=None, oem_unlock=True):
        self.root = Path(root).resolve()
        self.allow_locked_erase = allow_locked_erase
        self.unlock_ability = unlock_ability
        self.oem_unlock = oem_unlock
        if not (self.root / MARKER).is_file():
            raise ValueError("Testtelefonens markör saknas.")
        self.lock = threading.Lock()

    @property
    def locked(self):
        return (self.root / ".locked").exists()

    def command(self, command):
        with self.lock:
            if command == "flashing get_unlock_ability":
                if self.unlock_ability is None:
                    return b"FAILunknown command"
                return f"INFOget_unlock_ability: {self.unlock_ability}".encode()
            if command in ("flashing unlock", "flashing unlock_critical"):
                if not self.locked or self.unlock_ability != 1:
                    return b"FAILunlock not allowed"
                (self.root / ".locked").unlink()
                (self.root / "unlock.log").write_text("unlock\n")
                return b"OKAY"
            if command == "oem unlock":
                if not self.locked:
                    return b"FAILalready unlocked"
                if not self.oem_unlock:
                    return b"FAILunlock not allowed"
                (self.root / ".locked").unlink()
                (self.root / "unlock.log").write_text("oem unlock\n")
                return b"OKAY"
            if command.startswith("getvar:"):
                name = command.removeprefix("getvar:")
                values = {
                    "product": "redmi_test",
                    "serialno": SERIAL,
                    "version": "0.4",
                    "unlocked": "no" if self.locked else "yes",
                    "snapshot-update-status": "none",
                    "is-userspace": "no",
                    "erase-block-size": "0x1000",
                    "logical-block-size": "0x1000",
                }
                for partition in PARTITIONS:
                    values[f"has-slot:{partition}"] = "no"
                    values[f"partition-type:{partition}"] = "ext4"
                    values[f"partition-size:{partition}"] = hex(
                        (self.root / f"{partition}.img").stat().st_size
                    )
                return ("OKAY" + values[name]).encode() if name in values else b"FAILunknown variable"
            if command.startswith("erase:") or command.startswith("format:"):
                # namnet är sista segmentet: "erase:userdata", "format:userdata",
                # "format:ext4:userdata" eller "format:f2fs:userdata".
                name = command.split(":")[-1]
                if name not in ("userdata", "metadata"):
                    return b"FAILpartition not allowed in test"
                with (self.root / "attempts.log").open("a") as log:
                    log.write(name + "\n")
                if self.locked and not self.allow_locked_erase:
                    return b"FAILerase is not allowed in lock state"
                path = self.root / f"{name}.img"
                path.write_bytes(b"\xff" * path.stat().st_size)
                with (self.root / "erases.log").open("a") as log:
                    log.write(name + "\n")
                return b"OKAY"
            if command in ("reboot:recovery", "reboot recovery", "reboot-recovery"):
                with (self.root / "fallback.log").open("a") as log:
                    log.write("reboot recovery\n")
                return b"OKAY"
            if command in ("oem edl", "oem:edl"):
                with (self.root / "fallback.log").open("a") as log:
                    log.write("oem edl\n")
                return b"OKAY"
            return b"FAILunsupported command"


def read_exact(connection, count):
    chunks = bytearray()
    while len(chunks) < count:
        part = connection.recv(count - len(chunks))
        if not part:
            raise EOFError
        chunks.extend(part)
    return bytes(chunks)


class FastbootHandler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        try:
            self.request.sendall(b"FB01")
            if read_exact(self.request, 4) != b"FB01":
                return
            while True:
                size = struct.unpack(">Q", read_exact(self.request, 8))[0]
                if size > 4096:
                    return
                command = read_exact(self.request, size).decode("ascii")
                response = self.server.phone.command(command)
                if response.startswith(b"INFO"):
                    self.request.sendall(struct.pack(">Q", len(response)) + response)
                    response = b"OKAY"
                self.request.sendall(struct.pack(">Q", len(response)) + response)
        except (EOFError, OSError, UnicodeError):
            return


class FastbootServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, phone):
        self.phone = phone
        super().__init__(("127.0.0.1", 0), FastbootHandler)


def shim_main():
    """Simulera USB-upptäckt och använd vid behov riktig fastboot över loopback."""
    args = sys.argv[1:]
    if args in (["devices"], ["devices", "-l"]):
        print(f"{SERIAL}\tfastboot")
        return 0
    if len(args) < 3 or args[:2] != ["-s", SERIAL]:
        print("FAILED (invalid test command)", file=sys.stderr)
        return 1
    real = os.environ.get("RM_TEST_REAL_FASTBOOT")
    port = os.environ.get("RM_TEST_PORT")
    if real and port:
        os.execv(real, [real, "-s", f"tcp:127.0.0.1:{port}", *args[2:]])
    response = VirtualPhone(
        os.environ["RM_TEST_PHONE_DIR"],
        allow_locked_erase=os.environ.get("RM_TEST_ALLOW_LOCKED_ERASE") == "1",
        unlock_ability=int(os.environ["RM_TEST_UNLOCK_ABILITY"])
        if os.environ.get("RM_TEST_UNLOCK_ABILITY") else None,
        oem_unlock=os.environ.get("RM_TEST_OEM_UNLOCK", "1") == "1",
    ).command(" ".join(args[2:]) if args[2] in ("flashing", "oem") else ":".join(args[2:]))
    if response.startswith(b"FAIL"):
        print(f"FAILED (remote: '{response[4:].decode()}')", file=sys.stderr)
        return 1
    if args[2] == "getvar":
        print(f"{args[3]}: {response[4:].decode()}", file=sys.stderr)
    elif args[2] == "erase":
        print(f"Erasing '{args[3]}' OKAY [ 0.1s]", file=sys.stderr)
    elif args[2].startswith("format"):
        print(f"Formatting '{args[3]}' OKAY [ 0.1s]", file=sys.stderr)
    elif args[2] == "flashing":
        if response.startswith(b"INFO"):
            print("(bootloader) " + response[4:].decode(), file=sys.stderr)
    elif args[2] == "oem":
        print(response.decode(), file=sys.stderr)
    elif args[2] == "reboot":
        print(f"Rebooting to {args[3]} OKAY [ 0.1s]", file=sys.stderr)
    else:
        return 1
    return 0


@contextmanager
def simulated_phone(
    real_fastboot=None, *, locked=False, allow_locked_erase=False,
    unlock_ability=None, oem_unlock=True,
):
    """Skapa en isolerad telefon och en temporär fastboot-ersättare."""
    with tempfile.TemporaryDirectory(prefix="rm-test-phone-") as directory:
        root = Path(directory)
        storage = create_phone(root / "storage")
        if locked:
            (storage / ".locked").touch()
        shim = root / "fastboot"
        shim.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            f"sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})\n"
            "from virtual_phone import shim_main\n"
            "sys.exit(shim_main())\n"
        )
        shim.chmod(0o755)
        server = FastbootServer(
            VirtualPhone(storage, allow_locked_erase, unlock_ability, oem_unlock)
        ) if real_fastboot else None
        thread = None
        if server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
        env = {
            "RM_TEST_PHONE_DIR": str(storage),
            "RM_TEST_REAL_FASTBOOT": real_fastboot or "",
            "RM_TEST_PORT": str(server.server_address[1]) if server else "",
            "RM_TEST_ALLOW_LOCKED_ERASE": "1" if allow_locked_erase else "0",
            "RM_TEST_UNLOCK_ABILITY": str(unlock_ability) if unlock_ability is not None else "",
            "RM_TEST_OEM_UNLOCK": "1" if oem_unlock else "0",
        }
        try:
            with patch.dict(os.environ, env):
                yield shim, storage
        finally:
            if server:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
