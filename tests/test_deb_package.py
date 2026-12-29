import importlib.util
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("build_deb", ROOT / "packaging/build_deb.py")
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


class PackageTests(unittest.TestCase):
    def test_dependency_parser(self):
        self.assertEqual(
            builder.parse_dependencies("shlibs:Depends=libc6 (>= 2.38), libusb-1.0-0\n"),
            "libc6 (>= 2.38), libusb-1.0-0",
        )
        with self.assertRaises(ValueError):
            builder.parse_dependencies("shlibs:Depends=\n")

    def test_build_rejects_other_distributions(self):
        with patch.object(builder.platform, "freedesktop_os_release", return_value={"ID": "ubuntu"}):
            with self.assertRaisesRegex(ValueError, "Debian 13"):
                builder.build(Path("/unused"))

    @unittest.skipUnless(shutil.which("dpkg-deb"), "dpkg-deb saknas")
    def test_package_contains_tools_launcher_and_dependencies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            notice = root / "copyright"
            notice.write_text("Testlicens\n")
            for name in builder.TOOLS:
                tool = root / name
                tool.write_text(f"#!/bin/sh\nprintf '%s\\n' '{name} test'\n")
                tool.chmod(0o755)

            def fake_command(args, **_):
                if args == ["dpkg", "--print-architecture"]:
                    return "amd64"
                if args == ["dpkg-architecture", "-qDEB_HOST_MULTIARCH"]:
                    return "x86_64-linux-gnu"
                if args[0] == "dpkg-shlibdeps":
                    return "shlibs:Depends=libc6 (>= 2.38)"
                if args == ["dpkg-query", "-W", "-f=${source:Package}", "e2fsprogs"]:
                    return "e2fsprogs"
                raise AssertionError(args)

            def fake_metadata(name):
                source = {
                    "adb": "android-platform-tools",
                    "fastboot": "android-platform-tools",
                    "mke2fs": "e2fsprogs",
                    "make_f2fs": "f2fs-tools",
                }[name]
                return root / name, notice, "1:34.0.5-12", source

            with (
                patch.object(builder.platform, "freedesktop_os_release", return_value={"ID": "debian", "VERSION_ID": "13"}),
                patch.object(builder, "command", side_effect=fake_command),
                patch.object(builder, "tool_metadata", side_effect=fake_metadata),
            ):
                package = builder.build(root / "dist")
            self.assertTrue(package.is_file())
            extracted = root / "extracted"
            subprocess.run(["dpkg-deb", "-x", str(package), str(extracted)], check=True)
            control = subprocess.check_output(["dpkg-deb", "-f", str(package)], text=True)
            self.assertIn("android-udev-rules", control)
            self.assertIn("python3-tk", control)
            self.assertIn("libc6 (>= 2.38)", control)
            app = extracted / "usr/lib/rm-partition-reset/redmi_partition_reset.py"
            result = subprocess.run(
                ["python3", str(app), "--check-tools"], capture_output=True, text=True, check=True
            )
            self.assertIn("adb test", result.stdout)
            self.assertIn("fastboot test", result.stdout)
            self.assertTrue((extracted / "usr/bin/rm-partition-reset").is_file())
            self.assertTrue((extracted / "usr/share/applications/rm-partition-reset.desktop").is_file())


if __name__ == "__main__":
    unittest.main()
