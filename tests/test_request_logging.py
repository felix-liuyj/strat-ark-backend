"""日志只记录路由模板和运行指标。"""

import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from libs.audit.context import AuditContext
from libs.middlewares import ApiRequestLogRecordMiddleware
from main import app


class RequestLoggingTests(unittest.TestCase):
    def test_request_values_are_not_logged(self) -> None:
        api = FastAPI()
        api.add_middleware(ApiRequestLogRecordMiddleware)

        @api.post("/items/{item}")
        async def submit(item: str, data: dict) -> dict:
            return data

        with patch("libs.middlewares.api_request_logger.info") as log:
            result = TestClient(api).post(
                "/items/hidden?code=hidden", headers={"Authorization": "hidden"}, json={"value": "hidden"}
            )
            self.assertEqual(result.json(), {"value": "hidden"})
            record = log.call_args.args[0]
            self.assertEqual(result.headers["X-Request-ID"], record["request_id"])
            self.assertEqual(record["path"], "/items/{item}")
            self.assertNotIn("hidden", str(record))

    def test_static_logs_are_not_published(self) -> None:
        self.assertFalse(any(getattr(route, "name", None) == "statics" for route in app.routes))

    def test_audit_changes_and_metadata(self) -> None:
        context = AuditContext()
        context.set_changes({"list": [{"oldPassword": "hidden", "active": False}]})
        context.add_metadata("nested", {"api_secret": "hidden"})
        self.assertEqual(context.changes, {"list": [{"oldPassword": "***", "active": False}]})
        self.assertEqual(context.metadata, {"nested": {"api_secret": "***"}})
