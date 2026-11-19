import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop import launcher


class LauncherTests(unittest.TestCase):
    def test_running_service_is_reused(self):
        with tempfile.TemporaryDirectory() as td, patch.object(launcher, "ROOT", Path(td)), \
                patch.object(launcher, "probe", return_value=True), patch.object(launcher.subprocess, "Popen") as spawn:
            self.assertEqual(launcher.ensure_server(), {"url": launcher.URL, "started": False})
            spawn.assert_not_called()

    def test_other_service_on_port_is_not_replaced(self):
        with tempfile.TemporaryDirectory() as td, patch.object(launcher, "ROOT", Path(td)), \
                patch.object(launcher, "probe", return_value=False), patch.object(launcher, "port_busy", return_value=True), \
                patch.object(launcher.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(RuntimeError, "端口"):
                launcher.ensure_server()
            spawn.assert_not_called()

    def test_cold_start_uses_detached_process_and_waits_for_health(self):
        with tempfile.TemporaryDirectory() as td, patch.object(launcher, "ROOT", Path(td)), \
                patch.object(launcher, "probe", side_effect=[False, True]), patch.object(launcher, "port_busy", return_value=False), \
                patch.object(launcher.subprocess, "Popen") as spawn:
            self.assertTrue(launcher.ensure_server()["started"])
            self.assertTrue(spawn.call_args.kwargs["start_new_session"])
            self.assertEqual(spawn.call_args.args[0][-2:], ["--port", "8765"])

    def test_failed_start_reports_log_path(self):
        with tempfile.TemporaryDirectory() as td, patch.object(launcher, "ROOT", Path(td)), \
                patch.object(launcher, "probe", return_value=False), patch.object(launcher, "port_busy", return_value=False), \
                patch.object(launcher.subprocess, "Popen") as spawn:
            spawn.return_value.poll.return_value = 1
            with self.assertRaisesRegex(RuntimeError, "desktop-server.log"):
                launcher.ensure_server()


if __name__ == "__main__":
    unittest.main()
