import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from idle_lifecycle import platforms, updater
from idle_lifecycle.core import ConfigError, Lifecycle, load_config, validate_config, write_config


def make_cfg(**overrides):
    cfg = {
        "enabled": True,
        "poll_seconds": 5,
        "active_threshold_seconds": 15,
        "idle_timeout_seconds": 1200,
        "idle_source": "auto",
        "idle_command": None,
        "update": {"enabled": False, "interval_seconds": 600, "branch": "main", "remote": "origin", "repo_url": ""},
        "apps": [{"name": "App1", "match": ["app1"]}, {"name": "App2", "match": ["app2"]}],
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

    def _patches(self, running, quit_calls=None, launch_calls=None, guard=set()):
        quit_calls = quit_calls if quit_calls is not None else []
        launch_calls = launch_calls if launch_calls is not None else []

        def launch(app):
            launch_calls.append(app["name"])
            running[app["name"]] = True
            return True, "ok"

        def quit_app(app):
            quit_calls.append(app["name"])
            running[app["name"]] = False
            return True, "ok"

        return [
            mock.patch.object(platforms, "is_running", side_effect=lambda a: running[a["name"]]),
            mock.patch.object(platforms, "launch", side_effect=launch),
            mock.patch.object(platforms, "quit_app", side_effect=quit_app),
            mock.patch.object(platforms, "guard_owners", return_value=guard),
            mock.patch.object(platforms, "clear_process_cache"),
            mock.patch("idle_lifecycle.core.time.sleep"),
        ]

    def test_wake_on_input_and_quit_after_timeout(self):
        running = {"App1": False, "App2": False}
        patches = self._patches(running)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            with mock.patch.object(platforms, "idle_seconds", return_value=2.0):
                life = Lifecycle(make_cfg(), self.state, self.log)
                self.assertEqual(life.tick(), "woke")
            self.assertTrue(running["App1"] and running["App2"])
            self.assertEqual(json.loads(self.state.read_text())["mode"], "warm")

            with mock.patch.object(platforms, "idle_seconds", return_value=5.0):
                life = Lifecycle(make_cfg(), self.state, self.log)
                self.assertEqual(life.tick(), "warm")

            with mock.patch.object(platforms, "idle_seconds", return_value=1300.0):
                life = Lifecycle(make_cfg(), self.state, self.log)
                self.assertEqual(life.tick(), "quit")
            self.assertFalse(running["App1"] or running["App2"])
            self.assertEqual(json.loads(self.state.read_text())["mode"], "cold")

            with mock.patch.object(platforms, "idle_seconds", return_value=2000.0):
                life = Lifecycle(make_cfg(), self.state, self.log)
                self.assertEqual(life.tick(), "cold")

    def test_fresh_state_expired_quits_once(self):
        running = {"App1": True, "App2": False}
        quit_calls = []
        patches = self._patches(running, quit_calls=quit_calls)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            with mock.patch.object(platforms, "idle_seconds", return_value=99999.0):
                life = Lifecycle(make_cfg(), self.state, self.log)
                self.assertEqual(life.tick(), "quit")
            self.assertEqual(quit_calls, ["App1"])
            with mock.patch.object(platforms, "idle_seconds", return_value=99999.0):
                life = Lifecycle(make_cfg(), self.state, self.log)
                self.assertEqual(life.tick(), "cold")
            self.assertEqual(quit_calls, ["App1"])

    def test_fresh_state_recent_idle_does_not_launch(self):
        running = {"App1": False, "App2": False}
        launch_calls = []
        patches = self._patches(running, launch_calls=launch_calls)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            with mock.patch.object(platforms, "idle_seconds", return_value=600.0):
                life = Lifecycle(make_cfg(), self.state, self.log)
                self.assertEqual(life.tick(), "warm")
                self.assertEqual(launch_calls, [])
                self.assertEqual(json.loads(self.state.read_text())["mode"], "warm")

    def test_no_idle_source_does_nothing(self):
        with mock.patch.object(platforms, "idle_seconds", return_value=None):
            life = Lifecycle(make_cfg(), self.state, self.log)
            self.assertEqual(life.tick(), "no-idle-source")
        self.assertFalse(self.state.exists())

    def test_guarded_app_retried_after_guard_clears(self):
        running = {"App1": True, "App2": False}
        quit_calls = []
        patches = self._patches(running, quit_calls=quit_calls, guard={"coreaudiod"})
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            with mock.patch.object(platforms, "idle_seconds", return_value=2000.0):
                life = Lifecycle(make_cfg(), self.state, self.log)
                # seed warm state
                self.state.write_text(json.dumps({"mode": "warm"}))
                with mock.patch.object(platforms, "guarded", return_value=True):
                    self.assertEqual(life.tick(), "guarded")
                st = json.loads(self.state.read_text())
                self.assertEqual(st["mode"], "warm")
                self.assertIn("guard_retry_at", st)
                # retry throttled immediately
                self.assertEqual(life.tick(), "guarded-wait")
                # after throttle and guard cleared -> quit
                st["guard_retry_at"] = time.time() - 1
                self.state.write_text(json.dumps(st))
                with mock.patch.object(platforms, "guarded", return_value=False):
                    self.assertEqual(life.tick(), "quit")
            self.assertEqual(quit_calls, ["App1"])
            self.assertEqual(json.loads(self.state.read_text())["mode"], "cold")

    def test_guard_unknown_fails_closed(self):
        running = {"App1": True, "App2": False}
        quit_calls = []
        patches = self._patches(running, quit_calls=quit_calls)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            with mock.patch.object(platforms, "guard_owners", return_value=None):
                life = Lifecycle(make_cfg(), self.state, self.log)
                res = life.sleep_quit()
            self.assertEqual(quit_calls, [])
            self.assertEqual(res["guarded"], ["App1"])

    def test_corrupt_state_quarantined(self):
        self.state.write_text("[]")
        running = {"App1": False, "App2": False}
        patches = self._patches(running)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            with mock.patch.object(platforms, "idle_seconds", return_value=2.0):
                life = Lifecycle(make_cfg(), self.state, self.log)
                self.assertEqual(life.tick(), "woke")
        self.assertTrue((self.state.parent / "state.json.corrupt").exists())

    def test_manual_request_file(self):
        running = {"App1": False, "App2": False}
        patches = self._patches(running)
        req = self.state.parent / "request.json"
        req.write_text(json.dumps({"action": "wake"}))
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            life = Lifecycle(make_cfg(enabled=False), self.state, self.log)
            self.assertEqual(life.tick(), "manual-wake")
            self.assertFalse(req.exists())
        req.write_text(json.dumps({"action": "quit"}))
        running["App1"] = True
        patches = self._patches(running)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            life = Lifecycle(make_cfg(enabled=False), self.state, self.log)
            self.assertEqual(life.tick(), "manual-quit")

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

    def test_validation_rejects_bad_values(self):
        for bad in (
            {"update": None},
            {"poll_seconds": 100, "active_threshold_seconds": 15},
            {"idle_timeout_seconds": 10, "active_threshold_seconds": 15},
            {"idle_timeout_seconds": 0},
            {"idle_source": "command"},
            {"idle_source": "bogus"},
            {"update": {"branch": "--upload-pack=x"}},
            {"apps": [{"name": "x", "launch": "rm -rf"}]},
        ):
            with self.assertRaises(ConfigError, msg=repr(bad)):
                validate_config(bad)

    def test_fallback_on_broken_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.json"
            p.write_text("{broken")
            fallback = validate_config(make_cfg())
            self.assertEqual(load_config(p, fallback=fallback)["poll_seconds"], 5)

    def test_write_config_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.json"
            write_config(p, validate_config(make_cfg()))
            if not platforms.IS_WIN:
                self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(p.read_text())["poll_seconds"], 5)

    def test_default_config_has_apps_key(self):
        cfg = platforms.default_config()
        self.assertIn("apps", cfg)
        self.assertIn("update", cfg)
        self.assertEqual(cfg["idle_source"], "auto")
        self.assertTrue(cfg["enabled"])


class WindowsDefaultAppsTests(unittest.TestCase):
    def test_win_apps_detects_common_gui_apps(self):
        resolved = {
            r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe": r"C:\Edge\msedge.exe",
            r"%ProgramFiles%\Google\Chrome\Application\chrome.exe": r"C:\Chrome\chrome.exe",
            r"%ProgramFiles%\Mozilla Firefox\firefox.exe": r"C:\Firefox\firefox.exe",
            r"%LOCALAPPDATA%\Discord\Update.exe": r"C:\Discord\Update.exe",
            r"%ProgramFiles(x86)%\Kakao\KakaoTalk\KakaoTalk.exe": r"C:\Kakao\KakaoTalk.exe",
            r"%LOCALAPPDATA%\Programs\Notion\Notion.exe": r"C:\Notion\Notion.exe",
            r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe": r"C:\VSCode\Code.exe",
            r"%ProgramFiles(x86)%\Steam\steam.exe": r"C:\Steam\steam.exe",
        }

        def fake_find(*candidates):
            return next((resolved[c] for c in candidates if c in resolved), None)

        with mock.patch.object(platforms, "_win_find", side_effect=fake_find):
            apps = platforms._win_apps()

        by_name = {app["name"]: app for app in apps}
        self.assertEqual(set(by_name), {
            "Microsoft Edge", "Google Chrome", "Firefox", "Discord", "KakaoTalk",
            "Notion", "Visual Studio Code", "Steam",
        })
        self.assertEqual(by_name["Google Chrome"]["match"], ["chrome.exe"])
        self.assertEqual(by_name["Google Chrome"]["launch"], [r"C:\Chrome\chrome.exe"])
        self.assertIn("'chrome'", by_name["Google Chrome"]["quit"][-1])
        self.assertIn("CloseMainWindow", by_name["Google Chrome"]["quit"][-1])
        self.assertEqual(by_name["Discord"]["launch"], [r"C:\Discord\Update.exe", "--processStart", "Discord.exe"])
        self.assertEqual(by_name["KakaoTalk"]["match"], ["KakaoTalk.exe"])
        self.assertEqual(by_name["Notion"]["match"], ["Notion.exe"])
        self.assertEqual(by_name["Visual Studio Code"]["match"], ["Code.exe"])
        self.assertEqual(by_name["Steam"]["launch"], [r"C:\Steam\steam.exe"])


class UpdaterTests(unittest.TestCase):
    def _git(self, cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)

    def _setup(self, tmp: Path):
        remote = tmp / "remote.git"
        seed = tmp / "seed"
        mirror = tmp / "state" / "app"
        state = tmp / "state"
        subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(remote)], check=True, capture_output=True)
        subprocess.run(["git", "clone", "--quiet", str(remote), str(seed)], check=True, capture_output=True)
        self._git(seed, "config", "user.email", "t@example.com")
        self._git(seed, "config", "user.name", "t")
        for name in ("run_idle_lifecycle.py",):
            (seed / name).write_text(
                "#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\n"
                "sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
                "from idle_lifecycle import __version__\n"
                "if '--version' in sys.argv: print(__version__)\n"
            )
        pkg = seed / "idle_lifecycle"
        pkg.mkdir()
        (pkg / "__init__.py").write_text('__version__ = "0.0.1"\n')
        (pkg / "cli.py").write_text("def main(argv=None):\n    print('ok')\n    return 0\n")
        self._git(seed, "add", ".")
        self._git(seed, "commit", "-q", "-m", "v1")
        self._git(seed, "push", "-q", "origin", "main")
        state.mkdir()
        subprocess.run(["git", "clone", "--quiet", str(remote), str(mirror)], check=True, capture_output=True)
        logs = []
        return remote, seed, mirror, state, logs

    def test_initial_deploy_then_update_and_rollback_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            remote, seed, mirror, state, logs = self._setup(Path(tmp))
            self.assertTrue(updater.initial_deploy(state, mirror, logs.append, python=sys.executable))
            first = updater.read_current_commit(state)
            self.assertTrue((state / "bootstrap.py").exists())
            self.assertTrue((state / updater.read_current(state)["release"] / "idle_lifecycle").is_dir())
            cfg = {"remote": "origin", "branch": "main", "repo_url": ""}

            # no change -> False
            self.assertFalse(updater.check_and_update(mirror, cfg, logs.append, state_dir=state, python=sys.executable))

            # new valid commit -> fast-forward update
            (seed / "idle_lifecycle" / "__init__.py").write_text('__version__ = "0.0.2"\n')
            self._git(seed, "commit", "-q", "-am", "v2")
            self._git(seed, "push", "-q", "origin", "main")
            self.assertTrue(updater.check_and_update(mirror, cfg, logs.append, state_dir=state, python=sys.executable))
            second = updater.read_current_commit(state)
            self.assertNotEqual(first, second)
            self.assertEqual(len([p for p in (state / "releases").iterdir() if p.is_dir()]), 2)

            # broken commit fails validation and keeps current release
            (seed / "run_idle_lifecycle.py").write_text("raise SystemExit(3)\n")
            self._git(seed, "commit", "-q", "-am", "broken")
            self._git(seed, "push", "-q", "origin", "main")
            self.assertFalse(updater.check_and_update(mirror, cfg, logs.append, state_dir=state, python=sys.executable))
            self.assertEqual(updater.read_current_commit(state), second)

    def test_rejects_non_fast_forward_and_wrong_repo_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            remote, seed, mirror, state, logs = self._setup(Path(tmp))
            self.assertTrue(updater.initial_deploy(state, mirror, logs.append, python=sys.executable))
            first = updater.read_current_commit(state)
            # force-push a rewritten history (amend changes the commit hash)
            self._git(seed, "commit", "-q", "--amend", "-am", "rewritten")
            self._git(seed, "push", "-q", "--force", "origin", "main")
            cfg = {"remote": "origin", "branch": "main", "repo_url": "https://github.com/someone/else.git"}
            self.assertFalse(updater.check_and_update(mirror, cfg, logs.append, state_dir=state, python=sys.executable))
            cfg["repo_url"] = ""
            self.assertFalse(updater.check_and_update(mirror, cfg, logs.append, state_dir=state, python=sys.executable))
            self.assertEqual(updater.read_current_commit(state), first)

    def test_invalid_ref_names_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            remote, seed, mirror, state, logs = self._setup(Path(tmp))
            self.assertTrue(updater.initial_deploy(state, mirror, logs.append, python=sys.executable))
            cfg = {"remote": "origin", "branch": "--upload-pack=x", "repo_url": ""}
            self.assertFalse(updater.check_and_update(mirror, cfg, logs.append, state_dir=state, python=sys.executable))


if __name__ == "__main__":
    unittest.main()
