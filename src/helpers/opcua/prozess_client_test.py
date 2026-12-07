import asyncio
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).parent


async def main() -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(HERE / "prozess_server.py")],
        env=dict(os.environ),  # INFLUXDB_* an den Server weitergeben
    )
    async with (
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()

        tools = await session.list_tools()
        print("Tools:", [t.name for t in tools.tools], "\n")

        async def call(name: str, **args):
            res = await session.call_tool(name, args)
            text = "\n".join(c.text for c in res.content if hasattr(c, "text"))
            print(f"--- {name}({args}){' [FEHLER]' if res.is_error else ''}\n{text[:1500]}\n")

        await call("liste_messstellen")
        await call("aktuelle_werte", messstellen=[])
        test_ms = "1.13637.3.687865857.0.0"
        await call("verlauf", messstelle=test_ms, von="-15min", raster="1min")
        await call("statistik", messstelle=test_ms, zeitraum="1h")
        await call("grenzwert_check")
        await call("verlauf", messstelle="gibt-es-nicht")


if __name__ == "__main__":
    asyncio.run(main())
