import io
import unittest
from unittest import mock

import provider_dashboard


class ProviderAutoDetectTest(unittest.TestCase):
    def _make_session(self, default_blender=None, ml_py=None, ml_data=None, docker_bl=False):
        with mock.patch.object(provider_dashboard, "find_blender", return_value=default_blender), \
             mock.patch.object(provider_dashboard.ProviderSession, "poll_gpu"), \
             mock.patch.object(provider_dashboard.ProviderSession, "probe_runtimes"):
            session = provider_dashboard.ProviderSession(default_blender)
        session.ml_python = ml_py
        session.ml_dataset = ml_data
        session.docker_blender = docker_bl
        return session

    def test_detected_services_combines_available_runtimes(self):
        with mock.patch.object(provider_dashboard, "find_blender", return_value="/usr/bin/blender"):
            s = self._make_session(default_blender="/usr/bin/blender", ml_py="/venv/bin/python", ml_data="/data/mnist")
            caps = s.detected_services()
        self.assertTrue(caps["mlReady"])
        self.assertEqual(caps["blender"], "/usr/bin/blender")
        self.assertEqual(caps["services"], ["training", "training-upload", "blender"])

    def test_start_auto_selects_flags_without_mode(self):
        launched = []

        class FakeProc:
            stdout = io.StringIO("")
            def poll(self): return None
            def wait(self): return 0

        def fake_popen(cmd, **kwargs):
            launched.append((cmd, kwargs.get("env", {})))
            return FakeProc()

        s = self._make_session(ml_py="/venv/bin/python", ml_data="/data/mnist")
        with mock.patch.object(provider_dashboard, "find_blender", return_value="/usr/bin/blender"), \
             mock.patch.object(provider_dashboard.subprocess, "Popen", side_effect=fake_popen):
            s.start({"url": "https://example.trycloudflare.com", "token": "tok-123", "blender": ""})

        cmd, env = launched[0]
        self.assertIn("--native", cmd)
        self.assertIn("--blender", cmd)
        self.assertNotIn("--render-only", cmd)
        self.assertNotIn("--training-only", cmd)
        self.assertEqual(env["INTERCOMPUTE_PYTHON"], "/venv/bin/python")
        self.assertEqual(env["INTERCOMPUTE_DATASET"], "/data/mnist")

    def test_start_raises_when_no_runtime_found(self):
        s = self._make_session()
        with mock.patch.object(provider_dashboard, "find_blender", return_value=None):
            with self.assertRaises(ValueError):
                s.start({"url": "https://example.trycloudflare.com", "token": "tok-123", "blender": ""})

    def test_detected_services_includes_docker_blender_with_ml(self):
        with mock.patch.object(provider_dashboard, "find_blender", return_value="/usr/bin/blender"):
            s = self._make_session(
                default_blender="/usr/bin/blender",
                ml_py="/venv/bin/python",
                ml_data="/data/mnist",
                docker_bl=True,
            )
            caps = s.detected_services()
        self.assertIn("training", caps["services"])
        self.assertIn("blender-upload", caps["services"])

    def test_start_uses_docker_blender_when_requested_alongside_ml(self):
        launched = []

        class FakeProc:
            stdout = io.StringIO("")
            def poll(self): return None
            def wait(self): return 0

        def fake_popen(cmd, **kwargs):
            launched.append(cmd)
            return FakeProc()

        s = self._make_session(ml_py="/venv/bin/python", ml_data="/data/mnist", docker_bl=True)
        with mock.patch.object(provider_dashboard, "find_blender", return_value="/usr/bin/blender"), \
             mock.patch.object(provider_dashboard.subprocess, "Popen", side_effect=fake_popen):
            s.start({
                "url": "https://example.trycloudflare.com",
                "token": "tok-123",
                "blender": "",
                "useDockerBlender": True,
            })

        cmd = launched[0]
        self.assertIn("--blender-image", cmd)
        self.assertIn("--allow-scene-uploads", cmd)
        self.assertNotIn("--native", cmd)

    def test_collect_updates_session_telemetry_stats(self):
        s = self._make_session(ml_py="/venv/bin/python", ml_data="/data/mnist")
        s.started_at = 100.0

        class FakeProc:
            stdout = io.StringIO(
                "Worker online · RTX 4060 · native · training, blender\n"
                "Running task 7 · learning rate 0.001 · J=4.25\n"
                "Checkpoint uploaded · epoch 1/2\n"
                "Task 7 · finish\n"
                "Result uploaded in 6.50 s · validation accuracy 97.10% · uplink 42.3 Mbps\n"
            )
            def wait(self): return 0

        s.collect(FakeProc(), "tok-123")
        snap = s.snapshot()
        self.assertEqual(snap["completed"], 1)
        self.assertEqual(snap["stats"]["claims"], 1)
        self.assertEqual(snap["stats"]["checkpoints"], 1)
        self.assertEqual(snap["stats"]["totalComputeSeconds"], 6.5)
        self.assertEqual(snap["stats"]["avgTaskSeconds"], 6.5)
        self.assertEqual(snap["stats"]["lastUplinkMbps"], 42.3)
        self.assertEqual(snap["stats"]["lastPlacementCost"], 4.25)
        self.assertEqual(snap["stats"]["mode"], "native")


if __name__ == "__main__":
    unittest.main()
