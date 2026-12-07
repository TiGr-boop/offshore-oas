"""
Kleiner Test-Client für mock_opcua_server.py: listet die Variablen unter Prozessdaten auf und
abonniert sie (Subscription), so wie es auch das Bedienerassistenzsystem tun würde.

Aufruf:  python mock_client_test.py [URL]  (Standard: $OPCUA_URL, sonst opc.tcp://localhost:4840/h2mare-mock/) [--dauer 20] [--max 5]
"""

import argparse
import asyncio
import os

from asyncua import Client


class Handler:
    def datachange_notification(self, node, val, data):
        dv = data.monitored_item.Value
        print(
            f"{dv.SourceTimestamp:%H:%M:%S.%f}  {node.nodeid.to_string():40s} {val!r:>14}  {dv.StatusCode.name}"
        )


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "url",
        nargs="?",
        default=os.environ.get("OPCUA_URL", "opc.tcp://localhost:4840/h2mare-mock/"),
    )
    ap.add_argument("--dauer", type=float, default=20, help="Sekunden zuhören")
    ap.add_argument(
        "--max", type=int, default=5, help="so viele Variablen abonnieren (0 = alle)"
    )
    args = ap.parse_args()

    async with Client(args.url) as c:
        ns = await c.get_namespace_index("urn:h2mare:mock")
        ordner = await c.nodes.objects.get_child([f"{ns}:Prozessdaten"])
        variablen = await ordner.get_children()
        print(f"{len(variablen)} Variablen unter Prozessdaten")
        auswahl = variablen if args.max == 0 else variablen[: args.max]
        sub = await c.create_subscription(500, Handler())
        await sub.subscribe_data_change(auswahl)
        pos = await c.nodes.objects.get_child(
            [f"{ns}:Wiedergabe", f"{ns}:Aufnahmezeit"]
        )
        for _ in range(int(args.dauer)):
            await asyncio.sleep(1)
        print("Aufnahmezeit (Originalzeit der Wiedergabe):", await pos.read_value())


if __name__ == "__main__":
    asyncio.run(main())
