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


if __name__ == "__main__":
    unittest.main()
