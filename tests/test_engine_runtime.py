"""引擎可用性与停机结果必须分别核对。"""

import unittest
from unittest.mock import patch

import httpx

from libs.integrations import engine_runtime as runtime
from models.engine import EngineOpTypeEnum
from view_models.engine import _dispatch_op, _display_url

SERVICE = "https://engine.invalid"


class EngineRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = self.enterContext(patch.object(httpx, "Client")).return_value.__enter__.return_value

    def test_probe(self) -> None:
        for code, data, expected in [
            (200, {"ok": True}, True),
            (200, {"status": "healthy"}, True),
            (500, {"ok": True}, False),
            (403, {}, False),
            (202, {"ok": True}, False),
            (200, {}, False),
            (200, {"status": "down"}, False),
            (200, {"ok": True, "status": "stopped"}, False),
        ]:
            self.client.get.return_value = httpx.Response(code, json=data)
            monitor = runtime.fetch_runtime_snapshot("freqtrade", SERVICE)
            self.assertEqual(monitor.connected, expected)
            self.assertIsNone(monitor.queue_depth)
            self.client.get.assert_called_with(SERVICE + "/health")
        self.assertEqual(runtime.fetch_runtime_snapshot("freqtrade").runtime_status, "unknown")

    def test_stop_checks_state(self) -> None:
        self.client.post.return_value = httpx.Response(200, json={"status": "stopping"})
        for state in ("running", "stopped"):
            self.client.get.return_value = httpx.Response(200, json={"state": state})
            result = runtime.emergency_stop_engine("freqtrade", SERVICE)
            self.assertEqual(result.ok, state == "stopped")
        self.client.get.side_effect = httpx.ReadTimeout("failed")
        self.assertFalse(runtime.emergency_stop_engine("freqtrade", SERVICE).ok)

    def test_accepted_is_not_completed(self) -> None:
        for code, data in ((202, {"state": "stopped"}), (200, {}), (200, {"ok": False, "state": "stopped"})):
            self.client.post.return_value = httpx.Response(code, json=data)
            self.assertFalse(runtime.emergency_stop_engine("freqtrade", SERVICE, path="/stop").ok)

    def test_orchestrator_is_not_a_bot(self) -> None:
        result = _dispatch_op(EngineOpTypeEnum.EMERGENCY_STOP, "freqtrade", {"orchestratorUrl": SERVICE})
        self.client.post.assert_not_called()
        self.assertFalse(result.ok)
        self.assertEqual(_display_url(SERVICE + "/private?filter=test"), SERVICE)
