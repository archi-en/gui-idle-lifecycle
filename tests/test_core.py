import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from idle_lifecycle import platforms, updater
from idle_lifecycle.core import Lifecycle, load_config


def make_cfg(**overrides):
    cfg = {
        "poll_seconds": 5,
        "active_threshold_seconds": 15,
        "idle_timeout_seconds": 1200,
        "idle_source": "auto",
        "idle_command": None,
        "update": {"enabled": False, "interval_seconds": 600, "branch": "main", "remote": "origin"},
        "apps": [{"name": "App1"}, {"name": "App2"}],
    }
    cfg.update(overrides)
    return cfg


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def log(self, msg):
        self.logs.append(msg)

    def test_wake_on_input_and_quit_after_timeout(self):
        running = {"App1": False, "App2": False}
        with mock.patch.object(platforms, "is_running", side_effect=lambda a: running[a["name"]]), \
             mock.patch.object(platforms, "launch", side_effect=lambda a: (running.__setitem__(a["name"], True) or (True, "ok"))), \
             mock.patch.object(platforms, "quit_app", side_effect=lambda a: (running.__setitem__(a["name"], False) or (True, "ok"))), \
             mock.patch.object(platforms, "guard_owners", return_value=set()), \
             mock.patch.object(platforms, "clear_process_cache"), \
             mock.patch("idle_lifecycle.core.time.sleep"):
            # fresh state and user just typed -> wake
            with mock.patch.object(platforms, "idle_seconds", return_value=2.0):
                life = Lifecycle(make_cfg(), self.state, self.log)
                self.assertEqual(life.tick(), "woke")
            self.assertTrue(running["App1"] and running["App2"])
            self.assertEqual(json.loads(self.state.read_text())["mode"], "warm")

            # still active -> stays warm, no changes
            with mock.patch.object(platforms, "idle_seconds", return_value=5.0):
                life = Lifecycle(make_cfg(), self.state, self.log)
                self.assertEqual(life.tick(), "warm")

            # idle timeout -> quit
            with mock.patch.object(platforms, "idle_seconds", return_value=1300.0):
                life = Lifecycle(make_cfg(), self.state, self.log)
                self.assertEqual(life.tick(), "quit")
            self.assertFalse(running["App1"] or running["App2"])
            self.assertEqual(json.loads(self.state.read_text())["mode"], "cold")

            # long idle in cold state -> no repeated quit
            with mock.patch.object(platforms, "idle_seconds", return_value=2000.0):
                life = Lifecycle(make_cfg(), self.state, self.log)
                self.assertEqual(life.tick(), "cold")

    def test_fresh_state_expired_quits_once(self):
        running = {"App1": True, "App2": False}
        calls = []
        with mock.patch.object(platforms, "is_running", side_effect=lambda a: running[a["name"]]), \
             mock.patch.object(platforms, "quit_app", side_effect=lambda a: (calls.append(a["name"]) or (running.__setitem__(a["name"], False) or (True, "ok")))), \
             mock.patch.object(platforms, "guard_owners", return_value=set()), \
             mock.patch.object(platforms, "clear_process_cache"), \
             mock.patch("idle_lifecycle.core.time.sleep"):
            with mock.patch.object(platforms, "idle_seconds", return_value=99999.0):
                life = Lifecycle(make_cfg(), self.state, self.log)
                self.assertEqual(life.tick(), "quit")
            self.assertEqual(calls, ["App1"])
            # second tick should not quit again
            with mock.patch.object(platforms, "idle_seconds", return_value=99999.0):
                life = Lifecycle(make_cfg(), self.state, self.log)
                self.assertEqual(life.tick(), "cold")
            self.assertEqual(calls, ["App1"])

    def test_no_idle_source_does_nothing(self):
        with mock.patch.object(platforms, "idle_seconds", return_value=None):
            life = Lifecycle(make_cfg(), self.state, self.log)
            self.assertEqual(life.tick(), "no-idle-source")
        self.assertFalse(self.state.exists())

    def test_guarded_app_skipped(self):
        running = {"App1": True, "App2": False}
        quit_calls = []
        with mock.patch.object(platforms, "is_running", side_effect=lambda a: running[a["name"]]), \
             mock.patch.object(platforms, "guard_owners", return_value={"coreaudiod"}), \
             mock.patch.object(platforms, "guarded", side_effect=lambda app, owners: False), \
             mock.patch.object(platforms, "quit_app", side_effect=lambda a: (quit_calls.append(a["name"]) or (True, "ok"))), \
             mock.patch.object(platforms, "clear_process_cache"), \
             mock.patch("idle_lifecycle.core.time.sleep"):
            life = Lifecycle(make_cfg(), self.state, self.log)
            life.sleep_quit()
        self.assertEqual(quit_calls, ["App1"])

    def test_dry_run_does_not_save_state(self):
        with mock.patch.object(platforms, "idle_seconds", return_value=2.0), \
             mock.patch.object(platforms, "is_running", return_value=False), \
             mock.patch.object(platforms, "launch", return_value=(True, "ok")):
            life = Lifecycle(make_cfg(), self.state, self.log, dry_run=True)
            self.assertEqual(life.tick(), "woke")
        self.assertFalse(self.state.exists())


class ConfigTests(unittest.TestCase):
    def test_load_config_fills_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.json"
            p.write_text(json.dumps({"poll_seconds": 3, "apps": [], "update": {"branch": "dev"}}))
            cfg = load_config(p)
            self.assertEqual(cfg["poll_seconds"], 3)
            self.assertEqual(cfg["idle_timeout_seconds"], 1200)
            self.assertEqual(cfg["update"]["branch"], "dev")
            self.assertEqual(cfg["update"]["remote"], "origin")
            self.assertEqual(cfg["update"]["interval_seconds"], 600)

    def test_default_config_has_apps_key(self):
        cfg = platforms.default_config()
        self.assertIn("apps", cfg)
        self.assertIn("update", cfg)
        self.assertEqual(cfg["idle_source"], "auto")


class UpdaterTests(unittest.TestCase):
    def test_fast_forward_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            remote = tmp / "remote.git"
            seed = tmp / "seed"
            managed = tmp / "managed"

            def git(cwd, *args):
                return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)

            subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "clone", "--quiet", str(remote), str(seed)], check=True, capture_output=True)
            git(seed, "config", "user.email", "t@example.com")
            git(seed, "config", "user.name", "t")
            (seed / "a.txt").write_text("v1\n")
            git(seed, "add", "a.txt")
            git(seed, "commit", "-q", "-m", "v1")
            git(seed, "push", "-q", "origin", "main")

            subprocess.run(["git", "clone", "--quiet", str(remote), str(managed)], check=True, capture_output=True)
            logs = []
            cfg = {"remote": "origin", "branch": "main"}
            self.assertFalse(updater.check_and_update(managed, cfg, logs.append))

            (seed / "a.txt").write_text("v2\n")
            git(seed, "commit", "-q", "-am", "v2")
            git(seed, "push", "-q", "origin", "main")

            self.assertTrue(updater.check_and_update(managed, cfg, logs.append))
            self.assertEqual((managed / "a.txt").read_text(), "v2\n")
            self.assertFalse(updater.check_and_update(managed, cfg, logs.append))

    def test_non_git_directory_returns_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(updater.check_and_update(Path(tmp), {}, lambda m: None))


if __name__ == "__main__":
    unittest.main()
