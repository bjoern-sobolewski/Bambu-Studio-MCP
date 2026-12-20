"""Measure stdio reuse in the bundled Codex app server with isolated, ephemeral threads."""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from win32com.client import GetObject

ROOT = Path(__file__).resolve().parents[1]
SERVER = "bambu-studio"


def configure(home):
    settings = {
        "command": str(ROOT / ".venv" / "Scripts" / "python.exe"),
        "args": ["-I", "-B", "-u", "-X", "utf8", str(ROOT / "run.py")],
        "cwd": str(ROOT),
        "required": False,
        "env_vars": ["APPDATA", "LOCALAPPDATA", "ProgramFiles", "SystemRoot", "USERPROFILE"],
    }
    config = [f"[mcp_servers.{SERVER}]"]
    config.extend(f"{key} = {json.dumps(value)}" for key, value in settings.items())
    config.extend([f"[mcp_servers.{SERVER}.env]", f"BAMBU_PROJECTS = {json.dumps(str(home))}"])
    (home / "config.toml").write_text("\n".join(config), encoding="utf-8")


class Probe:
    def __init__(self, process):
        self.process = process
        self.request_id = 0

    def send(self, method, params, **fields):
        request = {"method": method, "params": params, **fields}
        self.process.stdin.write(json.dumps(request).encode() + b"\n")

    async def request(self, method, **params):
        self.request_id += 1
        self.send(method, params, id=self.request_id)
        async with asyncio.timeout(35):
            while line := await self.process.stdout.readline():
                response = json.loads(line)
                if response.get("id") != self.request_id:
                    continue
                if "error" in response:
                    raise RuntimeError(response["error"])
                return response["result"]
        raise RuntimeError(f"App server exited during {method}.")

    async def observe(self, stage):
        await asyncio.sleep(1)
        service = GetObject(r"winmgmts:\\.\root\cimv2")
        rows = service.ExecQuery(
            "SELECT ProcessId, CommandLine FROM Win32_Process WHERE Name='python.exe' "
            f"AND ParentProcessId={self.process.pid}"
        )
        processes = [
            row.ProcessId for row in rows if str(ROOT / "run.py") in (row.CommandLine or "")
        ]
        print(stage, processes, flush=True)

    async def start_thread(self):
        response = await self.request("thread/start", ephemeral=True, cwd=str(ROOT))
        return response["thread"]["id"]

    async def inspect(self, thread_id):
        response = await self.request(
            "mcpServer/tool/call",
            threadId=thread_id,
            server=SERVER,
            tool="studio_windows",
            arguments={},
        )
        if response.get("isError") or not response.get("content"):
            raise RuntimeError("Studio window read failed.")

    async def run(self):
        await self.request(
            "initialize",
            clientInfo={"name": "studio_probe", "version": "1"},
            capabilities={"experimentalApi": True},
        )
        self.send("initialized", {})
        first = await self.start_thread()
        await self.observe("after thread start")
        await self.request(
            "mcpServerStatus/list", threadId=first, serverName=SERVER, detail="toolsAndAuthOnly"
        )
        await self.observe("after catalog lookup")
        await self.inspect(first)
        await self.observe("after first call")
        second = await self.start_thread()
        await self.observe("after second thread start")
        await self.inspect(second)
        await self.observe("after second thread call")
        await self.request("thread/unsubscribe", threadId=first)
        await self.inspect(second)
        await self.observe("after first unsubscribe")
        await self.request("thread/unsubscribe", threadId=second)
        await self.observe("after last unsubscribe")


async def measure(executable, home, *flags):
    process = await asyncio.create_subprocess_exec(
        executable,
        "app-server",
        "--stdio",
        *flags,
        env={**os.environ, "CODEX_HOME": str(home)},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=4 * 1024 * 1024,
    )
    probe = Probe(process)
    try:
        await probe.run()
    finally:
        process.stdin.close()
        await asyncio.wait_for(process.communicate(), 15)
        await probe.observe("after app server exit")


async def main():
    with tempfile.TemporaryDirectory() as location:
        home = Path(location)
        configure(home)
        print("Default settings")
        await measure(sys.argv[1], home)
        print("Lazy startup with connection sharing disabled for comparison")
        await measure(sys.argv[1], home, "--disable", "mcp_connection_sharing")


if __name__ == "__main__":
    asyncio.run(main())
