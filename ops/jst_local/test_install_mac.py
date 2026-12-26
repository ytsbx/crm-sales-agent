"""Temporary home only. All launchctl calls are mocked."""
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import install_mac as installer


class InstallMacTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.base = self.home / installer.PACKAGE
        self.base.mkdir(parents=True, mode=0o700)
        for name in ("client.py", "collect.py", "browser.cjs", "quiet.cjs", "edge.json"):
            (self.base / name).touch(mode=0o600)
        self.path = self.home / "Library/LaunchAgents" / f"{installer.LABEL}.plist"
        mock = patch.object(installer.subprocess, "run")
        self.run = mock.start()
        self.addCleanup(mock.stop)

    def test_schedule_and_absolute_arguments_no_launch(self):
        self.assertEqual(installer.install(self.home), self.path)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        spec = plistlib.loads(self.path.read_bytes())
        self.assertEqual(spec["Label"], "cn.mandla.crm-jst-local")
        self.assertEqual(spec["ProgramArguments"], [
            "/usr/bin/python3", "-B", str(self.home / "Library/Application Support/CRM-JST-Local/client.py")])
        self.assertFalse(spec["RunAtLoad"] or spec["KeepAlive"])
        self.assertNotIn("StartInterval", spec)
        self.assertEqual(spec["ProcessType"], "Background")
        self.assertEqual(spec["Umask"], 0o077)
        times = spec["StartCalendarInterval"]
        self.assertEqual(len(times), 228)
        self.assertEqual([(v["Weekday"], v["Hour"], v["Minute"]) for v in times],
                         [(d, h, m) for d in range(1, 7) for h in range(9, 19)
                          for m in (0, 15, 30, 45) if h < 18 or m < 30])
        for key in ("StandardOutPath", "StandardErrorPath"):
            self.assertEqual(Path(spec[key]).parent, self.base)
        directories = spec["EnvironmentVariables"]["PATH"].split(":")
        self.assertIn(str(self.home / ".local/bin"), directories)
        self.assertIn("/opt/homebrew/bin", directories)
        self.run.assert_not_called()

    def test_existing_config_stays_put_and_log_is_not_truncated(self):
        log = self.base / "worker.log"
        log.touch(mode=0o600)
        log.write_text("previous")
        installer.install(self.home)
        before = self.path.stat()
        installer.install(self.home)
        self.assertEqual(self.path.stat().st_ino, before.st_ino)
        self.assertEqual(self.path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(log.read_text(), "previous")
        self.path.chmod(0o644)
        installer.install(self.home)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.run.assert_not_called()

    def test_registrar_only_runs_on_explicit_request_and_skips_loaded_job(self):
        self.run.return_value = subprocess.CompletedProcess([], 113, "", "Could not find service")
        installer.install(self.home, load=True)
        domain = f"gui/{os.getuid()}"
        self.assertEqual([call.args[0] for call in self.run.call_args_list], [
            ["/bin/launchctl", "print", f"{domain}/{installer.LABEL}"],
            ["/bin/launchctl", "bootstrap", domain, str(self.path)]])
        self.run.reset_mock()
        fingerprint = installer.agent(self.home)["EnvironmentVariables"]["CRM_JST_SCHEDULE"]
        self.run.return_value = subprocess.CompletedProcess([], 0, f"path = {self.path}\n\t{fingerprint}", "")
        installer.install(self.home, load=True)
        self.assertEqual(self.run.call_count, 1)

    def test_different_agent_or_running_worker_never_stopped(self):
        for info in ("path = /elsewhere", f"path = {self.path}\npid = 42",
                     f"path = {self.path}\nstate = running"):
            self.run.reset_mock()
            self.run.return_value = subprocess.CompletedProcess([], 0, info, "")
            with self.assertRaises(RuntimeError):
                installer.install(self.home, load=True)
            self.assertEqual(self.run.call_count, 1)

    def test_stale_idle_config_reloaded_only_for_our_label(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, f"path = {self.path}\nstate = not running", "")
        installer.install(self.home, load=True)
        self.assertEqual([call.args[0][1] for call in self.run.call_args_list], ["print","bootout","bootstrap"])
        self.assertEqual(self.run.call_args_list[1].args[0][-1], f"gui/{os.getuid()}/{installer.LABEL}")

    def test_symlinks_untrusted_modes_and_unrelated_configs_are_refused(self):
        self.path.parent.mkdir()
        sentinel = self.home / "unrelated"
        sentinel.write_bytes(b"original")
        for path in (self.path, self.base / "worker.log", self.base / "worker.err.log"):
            path.symlink_to(sentinel)
            with self.assertRaises(PermissionError):
                installer.install(self.home, load=True)
            path.unlink()
        self.assertEqual(sentinel.read_bytes(), b"original")
        self.base.chmod(0o755)
        with self.assertRaises(PermissionError):
            installer.install(self.home)
        self.base.chmod(0o700)
        self.path.write_bytes(plistlib.dumps({"Label":"unrelated"}))
        self.path.chmod(0o600)
        with self.assertRaises(ValueError):
            installer.install(self.home, load=True)
        self.run.assert_not_called()

    def test_failed_replacement_keeps_previous_schedule(self):
        original = plistlib.dumps({"Label": installer.LABEL})
        self.path.parent.mkdir()
        self.path.write_bytes(original)
        self.path.chmod(0o600)
        with patch.object(installer.os, "replace", side_effect=OSError), self.assertRaises(OSError):
            installer.install(self.home, load=True)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
