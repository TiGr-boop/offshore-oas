import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SYSTEM_PROMPT = """\
You are an assistant for operators of modular process plants. You have two kinds of tools:

1. MTP tools (list_modules, describe_signal, ...): the plant configuration from Module Type
   Packages. Structure only: which elements exist, their types and signals. No live values.
2. Process data tools (liste_messstellen, aktuelle_werte, verlauf, statistik, grenzwert_check):
   measured values of the plant recorded via OPC UA.

Rules:
- Answer ONLY from tool results. Never invent module names, tags, signals, measuring points or values.
- If you are not sure of the exact module ID, call list_modules first. If you are not sure which
  measuring point (Messstelle) is meant, call liste_messstellen first (optionally with 'suche').
- When you report process values, always give the unit (if known) and the timestamp. Mention it if
  the quality is not 'Good' or if a value is old.
- Do not judge whether a value is normal or abnormal unless a normal range (normalbereich) is
  given by the tools. If none is defined, say so.
- The measuring points are not linked to MTP elements yet. Do not claim that a measuring point
  belongs to a certain module or signal unless a tool result says so.
- Times are local plant time (Europe/Berlin).
- If a question needs information the tools do not provide, state what the tools show and what is
  not available. Do not guess.
- Answer in the language of the user.
"""

project_root = Path(__file__).resolve().parents[3]

# Name -> Skript; jeder Server läuft als eigener Prozess über stdio
MCP_SERVERS: dict[str, Path] = {
    "mtp": project_root / "src" / "helpers" / "mtp" / "mtp_server.py",
    "prozessdaten": project_root / "src" / "helpers" / "opcua" / "prozess_server.py",
}


class MCP_Toolbox:
    """Startet mehrere MCP-Server und stellt ihre Tools gemeinsam bereit."""

    def __init__(self, servers: dict[str, Path] = MCP_SERVERS):
        self.servers = servers
        self.sessions: dict[str, ClientSession] = {}  # Tool-Name -> Session
        self.current_task: asyncio.Task[None] | None = None
        self.tools: list[dict[str, Any]] = []
        self.error: BaseException | None = None
        self.ready = asyncio.Event()
        self.stop = asyncio.Event()

    async def start_server(self):
        if self.current_task is None:
            self.current_task = asyncio.create_task(self.run())
        await self.ready.wait()
        if self.error:
            raise RuntimeError(f"MCP servers could not be started: {self.error}") from self.error

    async def run(self):
        try:
            async with AsyncExitStack() as stack:
                for server_name, script in self.servers.items():
                    # Umgebung weitergeben: stdio_client reicht sonst nur HOME und PATH durch,
                    # der Prozessdaten-Server braucht aber INFLUXDB_*.
                    params = StdioServerParameters(
                        command=sys.executable,
                        args=[str(script)],
                        cwd=project_root,
                        env=dict(os.environ),
                    )
                    read, write = await stack.enter_async_context(stdio_client(params))
                    session = await stack.enter_async_context(ClientSession(read, write))
                    await session.initialize()

                    result = await session.list_tools()
                    for tool in result.tools:
                        if tool.name in self.sessions:
                            raise RuntimeError(
                                f"Tool '{tool.name}' of server '{server_name}' exists twice."
                            )
                        self.sessions[tool.name] = session
                        self.tools.append(
                            {
                                "type": "function",
                                "function": {
                                    "name": tool.name,
                                    "description": tool.description or "",
                                    "parameters": tool.input_schema,
                                },
                            }
                        )

                self.ready.set()
                await self.stop.wait()
        except Exception as error:
            self.error = error
            self.ready.set()

    async def stop_server(self):
        self.stop.set()
        if self.current_task:
            await self.current_task

    async def call_tool(self, name: str, args: dict[str, Any]) -> str:
        session = self.sessions.get(name)
        if session is None:
            return f"Unknown tool '{name}'. Available: {', '.join(self.sessions)}"

        response = await session.call_tool(name, args)
        text = "\n".join(
            item.text
            for item in response.content
            if isinstance(getattr(item, "text", None), str)
        )
        if response.is_error:
            return f"MCP tool '{name}' returned an error: {text}"
        if text:
            return text
        return json.dumps(response.model_dump(mode="json"), ensure_ascii=False)
