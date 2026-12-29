#!/usr/bin/env python3
"""Bygg ett Debian 13-paket med Debian-versionerna av adb och fastboot."""

import argparse
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import quote


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "rm-partition-reset"
VERSION = "1.5.0"
MAINTAINER = "Northsw-spec <140842892+Northsw-spec@users.noreply.github.com>"
TOOLS = ("adb", "fastboot", "mke2fs", "make_f2fs")
# Alternativa binärnamn vissa paket använder; verktyget packas ändå under
# sitt RM-namn så fastboot hittar det. t.ex. ger f2fs-tools mkfs.f2fs.
TOOL_ALIASES = {"make_f2fs": ("mkfs.f2fs",)}
# fastboot (fs.cpp) sätter MKE2FS_CONFIG till mke2fs.conf bredvid sin egen
# executable när en partition formateras med ext4. Debians e2fsprogs
# installerar /etc/mke2fs.conf; om det saknas packas en minimal standard.
MKE2FS_CONF = Path("/etc/mke2fs.conf")
MKE2FS_CONF_FALLBACK = """[defaults]
block_size = 4096
"""


def command(args, *, cwd=None):
    return subprocess.run(
        args, cwd=cwd, check=True, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ).stdout.strip()


def parse_dependencies(output):
    lines = [line for line in output.splitlines() if line.startswith("shlibs:Depends=")]
    if len(lines) != 1 or not lines[0].partition("=")[2].strip():
        raise ValueError("dpkg-shlibdeps returnerade inga biblioteksberoenden.")
    return lines[0].partition("=")[2].strip()


def write_file(path, content, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)


def tool_metadata(name):
    """Hitta verktygsbinär och paketinformation i byggmiljön.

    adb och fastboot är egna binarpaket, men mke2fs och make_f2fs ligger
    ofta direkt i android-platform-tools utan eget binarpaket. Därför söks
    binären i vanliga platser först och paketägsaren avgörs sedan via dpkg.
    """
    binary = None
    for cand in (name,) + TOOL_ALIASES.get(name, ()):
        for directory in (Path("/usr/bin"), Path("/usr/sbin")):
            path = directory / cand
            if path.is_file() and os.access(path, os.X_OK):
                binary = path
                break
        if binary is not None:
            break
        found = shutil.which(cand)
        if found:
            binary = Path(found)
            break
    if binary is None:
        raise ValueError(f"{name} saknas i byggmiljön.")
    owner = command(["dpkg-query", "-S", str(binary)]).split(":", 1)[0].strip()
    version = command(["dpkg-query", "-W", "-f=${Version}", owner]).strip()
    source_pkg = command(["dpkg-query", "-W", "-f=${source:Package}", owner]).strip() or owner
    copyright_file = Path("/usr/share/doc") / owner / "copyright"
    if not copyright_file.is_file():
        copyright_file = Path("/usr/share/doc") / name / "copyright"
    if not copyright_file.is_file():
        raise ValueError(f"{name} eller dess licensinformation saknas.")
    return binary, copyright_file, version, source_pkg


def build(output_dir):
    release = platform.freedesktop_os_release()
    if release.get("ID") != "debian" or release.get("VERSION_ID") != "13":
        raise ValueError("Bygget kräver Debian 13.")
    arch = command(["dpkg", "--print-architecture"])
    multiarch = command(["dpkg-architecture", "-qDEB_HOST_MULTIARCH"])
    tools = {name: tool_metadata(name) for name in TOOLS}
    output_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="rm-deb-") as directory:
        temp = Path(directory)
        source = temp / "source"
        stage = temp / "package"
        write_file(source / "debian/control", f"""Source: {PACKAGE}
Section: utils
Priority: optional
Maintainer: {MAINTAINER}
Standards-Version: 4.7.2

Package: {PACKAGE}
Architecture: any
Description: Debian app for Android partition reset
""")
        # Beräkna beroenden från exakt de ELF-filer som kopieras in.
        dependencies = parse_dependencies(command([
            "dpkg-shlibdeps", "-O", f"-l/usr/lib/{multiarch}/android",
            *[f"-e{tools[name][0]}" for name in TOOLS],
        ], cwd=source))

        app_dir = stage / "usr/lib" / PACKAGE
        platform_dir = app_dir / "platform-tools"
        platform_dir.mkdir(parents=True)
        shutil.copy2(ROOT / "redmi_partition_reset.py", app_dir / "redmi_partition_reset.py")
        doc_dir = stage / "usr/share/doc" / PACKAGE
        doc_dir.mkdir(parents=True)
        source_lines = []
        for name, (binary, notice, version, source_pkg) in tools.items():
            shutil.copyfile(binary, platform_dir / name)
            (platform_dir / name).chmod(0o755)
            shutil.copyfile(notice, doc_dir / f"copyright-{name}")
            deb_version = quote(version.split(":", 1)[-1], safe="+~.-")
            source_lines.append(
                f"{name}: {source_pkg} {version}\n"
                f"https://sources.debian.org/src/{source_pkg}/{deb_version}/\n"
            )
        apache = Path("/usr/share/common-licenses/Apache-2.0")
        if apache.is_file():
            shutil.copyfile(apache, doc_dir / "Apache-2.0")
        write_file(doc_dir / "platform-tools-sources", "\n".join(source_lines))
        if MKE2FS_CONF.is_file():
            shutil.copyfile(MKE2FS_CONF, platform_dir / "mke2fs.conf")
        else:
            write_file(platform_dir / "mke2fs.conf", MKE2FS_CONF_FALLBACK)
        write_file(stage / "usr/bin" / PACKAGE, f"""#!/bin/sh
exec /usr/bin/python3 /usr/lib/{PACKAGE}/redmi_partition_reset.py "$@"
""", 0o755)
        write_file(stage / "usr/share/applications" / f"{PACKAGE}.desktop", f"""[Desktop Entry]
Type=Application
Name=RM Partitionsåterställning
Comment=Radera userdata och metadata via fastboot
Exec={PACKAGE}
Terminal=false
Categories=Utility;
""")
        write_file(stage / "DEBIAN/control", f"""Package: {PACKAGE}
Version: {VERSION}
Section: utils
Priority: optional
Architecture: {arch}
Maintainer: {MAINTAINER}
Depends: python3 (>= 3.10), python3-tk, android-udev-rules, e2fsprogs, f2fs-tools, {dependencies}
Description: Grafiskt verktyg för Android-partitioner
 Raderar userdata och metadata efter kontroll och bekräftelse.
 Begär standardupplåsning med reservkommando för låsta bootloaders.
 Black hat-avlåsning via ADB: ta bort lås, fabriksåterställ, EDL.
 Automatisk reservåterställning via recovery/EDL när fastboot nekas.
 Innehåller Debians adb, fastboot, mke2fs och make_f2fs
 samt mke2fs.conf så fastboot format fungerar direkt.
""")
        # dpkg-deb kräver katalogrättigheter från 0755 oberoende av umask.
        for directory in [stage, *stage.rglob("*")]:
            if directory.is_dir():
                directory.chmod(0o755)
        target = output_dir / f"{PACKAGE}_{VERSION}_{arch}.deb"
        subprocess.run(
            ["dpkg-deb", "--root-owner-group", "--build", str(stage), str(target)],
            check=True,
        )
        return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    try:
        print(build(args.output_dir.resolve()))
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Bygget misslyckades. {exc}", file=sys.stderr)
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            print(exc.stderr, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
