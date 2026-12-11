"""OTA制御フローの退行を検出する軽量な静的テスト．"""
from pathlib import Path
import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parent


class OtaScriptTests(unittest.TestCase):
    def test_update_process_has_an_exclusive_lock(self):
        script = (ROOT / 'update_check.sh').read_text(encoding='utf-8')
        self.assertIn('flock', script)

    def test_urgent_marker_is_written_only_after_successful_update(self):
        script = (ROOT / 'check_urgent.sh').read_text(encoding='utf-8')
        update_pos = script.index('"$DIR/update_check.sh"')
        seen_pos = script.index('> "$SEEN_FILE"')
        self.assertLess(update_pos, seen_pos)

    def test_ota_applies_systemd_changes(self):
        script = (ROOT / 'update_check.sh').read_text(encoding='utf-8')
        self.assertIn('systemctl daemon-reload', script)
        self.assertIn('systemd/', script)

    def test_kiosk_restarts_wait_for_ota_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            state = folder / "update_state"
            state.mkdir()
            commands = {
                "flock": f"""#!/bin/sh
exec "{sys.executable}" -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)'
""",
                "systemctl": "#!/bin/sh\nexit 0\n",
                "xdotool": "#!/bin/sh\nprintf '%s\\n' 'about:blank'\n",
                "sudo": "#!/bin/sh\ntouch \"$RESTART_MARKER\"\n",
            }
            for name, script in commands.items():
                executable = folder / name
                executable.write_text(script)
                executable.chmod(0o755)
            marker = folder / "restarted"
            env = {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "HOME": tmp,
                   "RESTART_MARKER": str(marker)}
            for name in ("kiosk_watchdog.sh", "kiosk_daily_reload.sh"):
                script = shutil.copy(ROOT / name, folder)
                with (state / "update.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    subprocess.run(["bash", script], env=env, check=True, timeout=10, capture_output=True)
                    self.assertFalse(marker.exists(), name)
                subprocess.run(["bash", script], env=env, check=True, timeout=10, capture_output=True)
                self.assertTrue(marker.exists(), name)
                marker.unlink()

    def test_health_check_reports_kiosk_timeout_after_map_and_decoder_succeed(self):
        script = (ROOT / "update_check.sh").read_text()
        start = script.index("health_check() {")
        end = script.index("\ninstall_node_dependencies()", start)
        result = subprocess.run(["bash", "-c", script[start:end] + """
HTTP_PORT=8080
REQUIRE_KIOSK_WINDOW=1
REQUIRE_FRESH_RECEPTION=1
curl() { return 0; }
systemctl() { echo 'now'; return 0; }
journalctl() { echo '$QZQSM,56,frame'; }
xdotool() { echo 'about:blank'; }
sleep() { SECONDS=$((SECONDS + 30)); }
log() { echo "$*"; }
sudo() { echo "sudo $*"; }
health_check
"""], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertIn("未確認項目: キオスクのQZSS画面", result.stdout)
        self.assertEqual(result.stdout.count("sudo systemctl restart"), 1)

    def test_health_check_recovers_after_one_kiosk_restart(self):
        script = (ROOT / "update_check.sh").read_text()
        start = script.index("health_check() {")
        end = script.index("\ninstall_node_dependencies()", start)
        result = subprocess.run(["bash", "-c", script[start:end] + """
HTTP_PORT=8080
REQUIRE_KIOSK_WINDOW=1
REQUIRE_FRESH_RECEPTION=0
title=about:blank
marker=$(mktemp -u)
curl() { return 0; }
systemctl() { echo 'now'; return 0; }
xdotool() { if [ -e "$marker" ]; then echo 'QZSS map'; else echo 'about:blank'; fi; }
sleep() { SECONDS=$((SECONDS + 30)); }
log() { echo "$*"; }
sudo() { touch "$marker"; }
health_check; result=$?; rm -f "$marker"; exit $result
"""], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("キオスクを再起動します", result.stdout)


if __name__ == '__main__':
    unittest.main()
