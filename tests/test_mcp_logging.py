import asyncio
import logging
import unittest
from unittest.mock import patch

from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from pymongo.errors import AutoReconnect

from mcp_server import ToolLoggingMiddleware, _worker_lifespan, setup_mcp_logging
from mcp_tools.reminders import _run_stream


class McpLoggingTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_logging_excludes_arguments_results_and_errors(self):
        server = FastMCP("test", middleware=[ToolLoggingMiddleware()], mask_error_details=True)

        @server.tool
        def example(value: str) -> str:
            if value == "private_failure":
                raise ValueError("private_exception")
            if value == "private_expected":
                raise ToolError("private_expected_error")
            return "private_result"

        framework_logger = logging.getLogger("fastmcp.server.server")
        with patch.object(framework_logger, "disabled", True):
            with self.assertLogs("mcp_app", level="INFO") as captured:
                async with Client(server) as client:
                    await client.call_tool("example", {"value": "private_argument"})
                    with self.assertRaises(ToolError):
                        await client.call_tool("example", {"value": "private_failure"})
                    with self.assertRaises(ToolError):
                        await client.call_tool("example", {"value": "private_expected"})
        output = "\n".join(captured.output)
        self.assertIn("outcome=success", output)
        self.assertIn("outcome=error category=ValueError", output)
        self.assertIn("outcome=expected_error category=ToolError", output)
        self.assertIn("correlation_id=", output)
        self.assertNotIn("private_", output)

    async def test_worker_failure_is_reported_before_shutdown(self):
        def fail(*args, **kwargs):
            raise RuntimeError("private_worker_error")

        with patch("mcp_server.run_worker", fail), self.assertLogs("mcp_app", level="ERROR") as captured:
            async with _worker_lifespan(None, None)(None):
                for _ in range(100):
                    if captured.output:
                        break
                    await asyncio.sleep(0.01)
        self.assertIn("category=RuntimeError", captured.output[0])
        self.assertNotIn("private_worker_error", captured.output[0])

    def test_worker_database_failure_logs_type_not_message(self):
        def fail():
            raise AutoReconnect("private_database_error")

        with self.assertLogs("mcp_tools.reminders", level="WARNING") as captured:
            self.assertTrue(_run_stream(True, None, fail, "Reminder database unavailable"))
        self.assertIn("category=AutoReconnect", captured.output[0])
        self.assertNotIn("private_database_error", captured.output[0])

    def test_logging_setup_suppresses_fastmcp_diagnostics(self):
        framework_logger = logging.getLogger("fastmcp")
        app_logger = logging.getLogger("mcp_app")
        tools_logger = logging.getLogger("mcp_tools")
        with patch.object(framework_logger, "handlers", framework_logger.handlers[:]), \
                patch.object(framework_logger, "propagate", framework_logger.propagate), \
                patch.object(app_logger, "handlers", app_logger.handlers[:]), \
                patch.object(app_logger, "level", app_logger.level), \
                patch.object(app_logger, "propagate", app_logger.propagate), \
                patch.object(tools_logger, "handlers", tools_logger.handlers[:]), \
                patch.object(tools_logger, "level", tools_logger.level), \
                patch.object(tools_logger, "propagate", tools_logger.propagate):
            setup_mcp_logging()
            self.assertEqual(len(framework_logger.handlers), 1)
            self.assertIsInstance(framework_logger.handlers[0], logging.NullHandler)
            self.assertFalse(framework_logger.propagate)
