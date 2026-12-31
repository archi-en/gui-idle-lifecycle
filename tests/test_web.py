import json
import tempfile
import unittest
from pathlib import Path

try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    HAVE_FASTAPI = True
except Exception:  # pragma: no cover - optional dependency
    HAVE_FASTAPI = False

from idle_lifecycle import platforms
from idle_lifecycle.core import write_config, validate_config


@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class WebTests(unittest.TestCase):
    def setUp(self):
        from idle_lifecycle import web
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)
        self.controller = web.IdleLifecycleController(
            state_dir=self.state_dir,
            config_path=self.state_dir / "config.json",
            log_path=self.state_dir / "idle.log",
        )
        cfg = platforms.default_config()
        cfg["idle_source"] = "none"
        cfg["update"]["enabled"] = False
        cfg["apps"] = []
        write_config(self.controller.config_path, cfg)
        app = FastAPI()
        app.include_router(web.create_router(controller=self.controller))
        self.client = TestClient(app)

    def tearDown(self):
        self.tmp.cleanup()

    def test_status_and_actions(self):
        r = self.client.get("/api/admin/idle-lifecycle/status")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data["installed"])
        self.assertEqual(data["idle_source"], "none")
        self.assertEqual(data["enabled"], True)

        r = self.client.post("/api/admin/idle-lifecycle/actions/wake")
        self.assertEqual(r.status_code, 200)
        self.assertTrue((self.state_dir / "request.json").exists())
        self.assertEqual(json.loads((self.state_dir / "request.json").read_text())["action"], "wake")
        self.assertEqual(self.client.post("/api/admin/idle-lifecycle/actions/bogus").status_code, 400)

        r = self.client.post("/api/admin/idle-lifecycle/enabled", json={"enabled": False})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["enabled"])

    def test_config_validation_via_put(self):
        cfg = self.client.get("/api/admin/idle-lifecycle/config").json()
        cfg["idle_timeout_seconds"] = 1
        r = self.client.put("/api/admin/idle-lifecycle/config", json=cfg)
        self.assertEqual(r.status_code, 400)
        cfg["idle_timeout_seconds"] = 1200
        cfg["idle_timeout_seconds"] = 900
        cfg["active_threshold_seconds"] = 10
        cfg["poll_seconds"] = 5
        cfg = validate_config(cfg)
        r = self.client.put("/api/admin/idle-lifecycle/config", json=cfg)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["idle_timeout_seconds"], 900)


if __name__ == "__main__":
    unittest.main()
