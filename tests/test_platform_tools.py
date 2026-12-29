import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import redmi_partition_reset as app


class BundledToolsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.tools = self.root / "platform-tools"
        self.tools.mkdir()
        for name in ("adb", "fastboot", "mke2fs", "make_f2fs"):
            path = self.tools / name
            path.write_text(f"#!/bin/sh\nprintf '%s\\n' '{name} test version'\n")
            path.chmod(0o755)
        self.module_path = patch.object(app, "__file__", str(self.root / "app.py"))
        self.module_path.start()
        self.addCleanup(self.module_path.stop)

    def test_default_uses_bundled_tools(self):
        self.assertEqual(app.resolve_fastboot(), str(self.tools / "fastboot"))
        self.assertEqual(app.resolve_tool("adb"), str(self.tools / "adb"))

    def test_missing_tool_does_not_fall_back_to_path(self):
        (self.tools / "fastboot").unlink()
        with self.assertRaisesRegex(app.AppError, "saknas"):
            app.resolve_fastboot()

    def test_non_executable_tool_is_rejected(self):
        (self.tools / "fastboot").chmod(0o644)
        with self.assertRaisesRegex(app.AppError, "inte körbar"):
            app.resolve_fastboot()

    def test_explicit_development_override(self):
        self.assertEqual(app.resolve_fastboot(f" {self.tools / 'adb'} "), str(self.tools / "adb"))
        with self.assertRaisesRegex(app.AppError, "Okänt"):
            app.resolve_tool("../other")

    def test_version_check_executes_all_bundled_tools_without_a_device(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(app.check_tools(), 0)
        for name in ("adb", "fastboot", "mke2fs", "make_f2fs"):
            self.assertIn(f"{name} test version", output.getvalue())

    def test_version_check_fails_if_a_tool_is_missing(self):
        (self.tools / "adb").unlink()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(app.check_tools(), 1)


if __name__ == "__main__":
    unittest.main()
