import asyncio
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from bambu_studio_mcp.operations import TOOLS
from tests.test_objects import write_cube

RUN = Path(__file__).resolve().parents[1] / "run.py"
MODERN_VERSION = "2026-07-28"
LEGACY_VERSION = "2025-06-18"
PROTOCOL_VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CLIENT_INFO = {"name": "protocol-tests", "version": "1"}


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        projects = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_cube(projects / "model.3mf")
        with zipfile.ZipFile(projects / "Fixture.3mf", "w") as archive:
            archive.writestr("[Content_Types].xml", "<Types/>")
            archive.writestr("_rels/.rels", "<Relationships/>")
            archive.writestr("3D/3dmodel.model", "<model/>")
        self.server = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            str(RUN),
            cwd=projects,
            env={**os.environ, "BAMBU_PROJECTS": str(projects)},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self.addAsyncCleanup(self.stop_server)
        self.request_id = 0

    async def stop_server(self):
        self.server.stdin.close()
        try:
            stdout, stderr = await asyncio.wait_for(self.server.communicate(), 10)
        except TimeoutError:
            self.server.kill()
            await self.server.communicate()
            self.fail("MCP server did not exit after stdin closed")
        self.assertEqual(self.server.returncode, 0, stderr.decode("utf-8", errors="replace"))
        self.assertEqual(stdout, b"")
        self.assertNotIn(b"UnexpectedToolError", stderr)

    async def send(self, message):
        self.server.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode("utf-8") + b"\n")
        await self.server.stdin.drain()

    async def request(self, method, params):
        self.request_id += 1
        await self.send({"id": self.request_id, "method": method, "params": params})
        response = await asyncio.wait_for(self.server.stdout.readline(), 10)
        self.assertTrue(response, f"No response to {method}")
        reply = json.loads(response)
        self.assertEqual(reply["id"], self.request_id)
        self.assertIn("result", reply, reply)
        return reply["result"]

    async def test_modern_discovery_and_tool_calls_without_initialization(self):
        metadata = {
            PROTOCOL_VERSION_KEY: MODERN_VERSION,
            "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        discover = await self.request("server/discover", {"_meta": metadata})
        self.assertIn(MODERN_VERSION, discover["supportedVersions"])
        self.assertIn("tools", discover["capabilities"])
        self.assertEqual(
            discover["_meta"]["io.modelcontextprotocol/serverInfo"]["name"], "Bambu Studio MCP"
        )
        await self.assert_tool_interface({"_meta": metadata})
        self.assertEqual(await self.request("server/discover", {"_meta": metadata}), discover)

    async def test_legacy_initialization_and_tool_calls(self):
        initialize = await self.request(
            "initialize",
            {
                "protocolVersion": LEGACY_VERSION,
                "clientInfo": CLIENT_INFO,
                "capabilities": {},
            },
        )
        self.assertEqual(initialize["protocolVersion"], LEGACY_VERSION)
        self.assertEqual(initialize["serverInfo"]["name"], "Bambu Studio MCP")
        self.assertIn("tools", initialize["capabilities"])
        await self.send({"method": "notifications/initialized"})
        await self.assert_tool_interface({})

    async def assert_tool_interface(self, params):
        listed = await self.request("tools/list", params)
        tools = {tool["name"]: tool for tool in listed["tools"]}
        self.assertEqual(set(tools), set(TOOLS))
        self.assertTrue(
            {
                "studio_windows",
                "inspect_device",
                "select_process_mode",
                "list_parts",
                "edit_placements",
                "inspect_objects",
                "edit_objects",
                "search_presets",
                "read_project",
                "update_process",
                "assign_filament",
                "list_dialogs",
                "review_preset",
                "acknowledge_warning",
                "cancel_dialog",
                "wait_for_event",
            }.issubset(tools)
        )
        self.assertTrue(tools["read_project"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools["inspect_objects"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools["edit_objects"]["annotations"]["destructiveHint"])
        self.assertFalse(tools["edit_objects"]["annotations"]["readOnlyHint"])
        self.assertIn("revision", tools["inspect_objects"]["outputSchema"]["required"])
        self.assertIn("revision", tools["edit_objects"]["inputSchema"]["required"])
        self.assertIn("Paint", tools["edit_objects"]["inputSchema"]["$defs"])
        inspection = await self.request(
            "tools/call",
            {
                **params,
                "name": "inspect_objects",
                "arguments": {"source": "model.3mf", "instance": 0},
            },
        )
        result = inspection["structuredContent"]
        self.assertEqual(json.loads(inspection["content"][0]["text"]), result)
        self.assertNotIn("world_transform", result["parts"][0])
        request = {
            "source": "model.3mf",
            "revision": result["revision"],
            "edits": [
                {"op": "set", "instance": 0, "name": "Lid"},
                {"op": "transform", "instance": 0, "offset": [0, 1, 2]},
            ],
        }
        preview = await self.request(
            "tools/call", {**params, "name": "edit_objects", "arguments": request}
        )
        self.assertTrue(preview["structuredContent"]["preview"])
        self.assertEqual(preview["structuredContent"]["results"][1]["origin"], [10, 21, 2])
        request["edits"].append({"op": "delete", "instance": 20})
        rejected = await self.request(
            "tools/call", {**params, "name": "edit_objects", "arguments": request}
        )
        self.assertTrue(rejected["isError"])
        self.assertIn("Edit 2 (delete)", rejected["content"][0]["text"])
        self.assertTrue(tools["list_parts"]["annotations"]["readOnlyHint"])
        self.assertIn("revision", tools["edit_placements"]["inputSchema"]["required"])
        self.assertFalse(tools["inspect_device"]["annotations"]["openWorldHint"])
        self.assertTrue(tools["review_preset"]["annotations"]["readOnlyHint"])
        self.assertFalse(
            tools["acknowledge_warning"]["inputSchema"]["properties"]["confirmed"]["default"]
        )
        self.assertTrue(tools["cancel_dialog"]["annotations"]["destructiveHint"])
        self.assertFalse(tools["slice_plate"]["annotations"]["openWorldHint"])
        self.assertTrue(tools["assign_filament"]["annotations"]["openWorldHint"])
        self.assertTrue(tools["update_process"]["inputSchema"]["properties"]["preview"]["default"])
        self.assertIn("revision", tools["update_process"]["inputSchema"]["required"])
        project = await self.request(
            "tools/call",
            {
                **params,
                "name": "read_project",
                "arguments": {"filename": "Fixture.3mf"},
            },
        )
        self.assertFalse(project.get("isError", False), project)
        self.assertRegex(project["structuredContent"].pop("revision"), r"^[a-f0-9]{64}$")
        self.assertEqual(project["structuredContent"], {"settings": {}, "sliced_plates": 0})
        invalid = await self.request(
            "tools/call",
            {
                **params,
                "name": "update_process",
                "arguments": {"pid": 1, "revision": "example", "changes": {}, "preview": "false"},
            },
        )
        self.assertTrue(invalid["isError"], invalid)
        self.assertIn("preview", invalid["content"][0]["text"])
        rejected_project = await self.request(
            "tools/call",
            {
                **params,
                "name": "read_project",
                "arguments": {"filename": "../Fixture.3mf"},
            },
        )
        self.assertTrue(rejected_project["isError"], rejected_project)
        self.assertEqual(
            rejected_project["content"],
            [
                {
                    "type": "text",
                    "text": "Provide a single .3mf filename.",
                }
            ],
        )
