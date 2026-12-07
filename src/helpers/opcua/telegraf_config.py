"""
Erzeugt die Telegraf-Konfiguration (inputs.opcua_listener) aus dem Adressraum eines OPC-UA-Servers.

Telegraf durchsucht den Server nicht selbst, sondern braucht eine feste Liste der zu abonnierenden
Knoten. Dieses Skript durchläuft den Adressraum ab einem Startknoten, sammelt alle Variablen
(ohne Properties) und schreibt sie als [[inputs.opcua_listener.nodes]] in eine Konfigurationsdatei.

Pro Knoten werden als Tags mitgeschrieben (sofern vorhanden):
  messstelle    Property "Messstelle" oder sonst der BrowseName
  einheit       Property "Einheit" oder EngineeringUnits (EUInformation.DisplayName)
  beschreibung  Description-Attribut
  datentyp      OPC-UA-Datentyp (z. B. Float, Boolean)

Endpunkt, Security und Anmeldung stehen nicht in der erzeugten Datei, sondern werden von Telegraf
aus Umgebungsvariablen gelesen (OPCUA_URL, OPCUA_SECURITY_POLICY, ...; siehe docker-compose.yml).
Nach einer Änderung am Adressraum das Skript erneut ausführen und Telegraf neu starten.

Aufruf (im Dev-Container):
  python src/helpers/opcua/telegraf_config.py --wurzel 2:Prozessdaten
  python src/helpers/opcua/telegraf_config.py --wurzel "ns=3;s=Anlage" --ausgabe telegraf/telegraf.d/opcua_listener.conf
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

from asyncua import Client, Node, ua

ID_TYP = {
    ua.NodeIdType.String: "s",
    ua.NodeIdType.Numeric: "i",
    ua.NodeIdType.TwoByte: "i",
    ua.NodeIdType.FourByte: "i",
    ua.NodeIdType.Guid: "g",
    ua.NodeIdType.ByteString: "b",
}
PROPERTY_TYPE = ua.NodeId(ua.ObjectIds.PropertyType)


def toml_str(s: str) -> str:
    """String als TOML-Basic-String mit Escaping."""
    s = str(s).replace("\\", "\\\\").replace('"', '\\"')
    s = s.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return f'"{s}"'


async def finde_wurzel(client: Client, wurzel: str) -> Node:
    """NodeId ('ns=2;s=X', 'i=85') oder Browse-Pfad ab Objects ('2:Prozessdaten/2:Unterordner')."""
    if not wurzel:
        return client.nodes.objects
    if "=" in wurzel:
        return client.get_node(wurzel)
    return await client.nodes.objects.get_child(wurzel.split("/"))


async def lies_properties(var: Node) -> dict:
    """Properties eines Variablenknotens als {BrowseName: Wert}."""
    werte = {}
    for p in await var.get_properties():
        try:
            werte[(await p.read_browse_name()).Name] = await p.read_value()
        except ua.UaError:
            pass
    return werte


async def sammle_variablen(knoten: Node, ergebnis: list, besucht: set, ohne_ns0: bool):
    for kind in await knoten.get_children(refs=ua.ObjectIds.HierarchicalReferences):
        if kind.nodeid in besucht:
            continue
        besucht.add(kind.nodeid)
        if ohne_ns0 and kind.nodeid.NamespaceIndex == 0:
            continue
        klasse = await kind.read_node_class()
        if klasse == ua.NodeClass.Variable:
            if await kind.read_type_definition() == PROPERTY_TYPE:
                continue
            ergebnis.append(kind)
        # auch unter Variablen/Objekten weitersuchen (Variablen können Untervariablen haben)
        if klasse in (ua.NodeClass.Object, ua.NodeClass.Variable):
            await sammle_variablen(kind, ergebnis, besucht, ohne_ns0)


async def beschreibe(client: Client, var: Node) -> dict:
    name = (await var.read_browse_name()).Name
    props = await lies_properties(var)
    einheit = props.get("Einheit")
    eu = props.get("EngineeringUnits")
    if not einheit and isinstance(eu, ua.EUInformation):
        einheit = eu.DisplayName.Text
    try:
        beschreibung = (await var.read_description()).Text
        if beschreibung == name:  # manche Server (z. B. asyncua) setzen Description = Name
            beschreibung = None
    except ua.UaError:
        beschreibung = None
    try:
        dtyp = await client.get_node(await var.read_data_type()).read_browse_name()
        datentyp = dtyp.Name
    except ua.UaError:
        datentyp = None
    nid = var.nodeid
    return {
        "name": name,
        "namespace": str(nid.NamespaceIndex),
        "identifier_type": ID_TYP[nid.NodeIdType],
        "identifier": str(nid.Identifier),
        "tags": {
            k: v
            for k, v in {
                "messstelle": props.get("Messstelle") or name,
                "einheit": einheit,
                "beschreibung": beschreibung,
                "datentyp": datentyp,
            }.items()
            if v not in (None, "")
        },
    }


def schreibe_konfig(knoten: list, args, pfad: Path):
    z = [
        "# Automatisch erzeugt von src/helpers/opcua/telegraf_config.py – nicht von Hand bearbeiten.",
        f"# Quelle: {args.url}  Wurzel: {args.wurzel or 'Objects'}  Knoten: {len(knoten)}",
        "",
        "[[inputs.opcua_listener]]",
        f"  name = {toml_str(args.measurement)}",
        '  endpoint = "${OPCUA_URL}"',
        '  security_policy = "${OPCUA_SECURITY_POLICY}"',
        '  security_mode = "${OPCUA_SECURITY_MODE}"',
        '  auth_method = "${OPCUA_AUTH_METHOD}"',
        '  username = "${OPCUA_USERNAME}"',
        '  password = "${OPCUA_PASSWORD}"',
        "  ## beim Start nicht abbrechen, wenn der Server (noch) nicht erreichbar ist",
        '  connect_fail_behavior = "retry"',
        '  subscription_interval = "1s"',
        "  ## Zeitstempel der Datenquelle (SourceTimestamp) verwenden",
        '  timestamp = "source"',
        '  optional_fields = ["DataType"]',
        "",
        "  [inputs.opcua_listener.workarounds]",
        "    ## Uncertain-Werte (0x40000000) ebenfalls übernehmen; die Qualität steht im Feld 'Quality'",
        '    additional_valid_status_codes = ["0x40000000"]',
        "",
        "  [[inputs.opcua_listener.group]]",
        f"    name = {toml_str(args.measurement)}",
        f'    sampling_interval = "{args.sampling}"',
    ]
    for k in knoten:
        z += [
            "",
            "    [[inputs.opcua_listener.group.nodes]]",
            f"      name = {toml_str(k['name'])}",
            f"      namespace = {toml_str(k['namespace'])}",
            f"      identifier_type = {toml_str(k['identifier_type'])}",
            f"      identifier = {toml_str(k['identifier'])}",
        ]
        if k["tags"]:
            tags = ", ".join(f"{t} = {toml_str(v)}" for t, v in k["tags"].items())
            z.append(f"      default_tags = {{ {tags} }}")
        z += [
            "      [inputs.opcua_listener.group.nodes.monitoring_params]",
            f"        queue_size = {args.queue}",
            "        [inputs.opcua_listener.group.nodes.monitoring_params.data_change_filter]",
            "          ## Standard wäre 'Status' (nur Statuswechsel) – wir wollen jede Wertänderung",
            '          trigger = "StatusValue"',
            '          deadband_type = "Absolute"',
            f"          deadband_value = {args.deadband}",
        ]
    pfad.parent.mkdir(parents=True, exist_ok=True)
    pfad.write_text("\n".join(z) + "\n", encoding="utf-8")


async def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--url",
        default=os.environ.get("OPCUA_URL", "opc.tcp://localhost:4840/h2mare-mock/"),
        help="OPC-UA-Endpunkt zum Durchsuchen (Standard: $OPCUA_URL)",
    )
    ap.add_argument(
        "--wurzel",
        default="",
        help="Startknoten: NodeId ('ns=2;s=Ordner') oder Browse-Pfad ab Objects ('2:Prozessdaten'); "
        "leer = ganz Objects ohne Namespace 0",
    )
    ap.add_argument(
        "--ausgabe",
        default="telegraf/telegraf.d/opcua_listener.conf",
        help="Zieldatei",
    )
    ap.add_argument(
        "--measurement", default="prozessdaten", help="Measurement-Name in InfluxDB"
    )
    ap.add_argument(
        "--sampling",
        default="0s",
        help="Abtastintervall auf dem Server (0s = so schnell wie der Server kann)",
    )
    ap.add_argument(
        "--deadband",
        type=float,
        default=0.0,
        help="absolute Totzone: Änderungen kleiner als dieser Wert werden nicht gemeldet (0 = jede Änderung)",
    )
    ap.add_argument("--queue", type=int, default=10, help="Queue-Größe pro Knoten")
    ap.add_argument("--user", default=os.environ.get("OPCUA_USERNAME") or None)
    ap.add_argument("--password", default=os.environ.get("OPCUA_PASSWORD") or None)
    args = ap.parse_args()

    client = Client(args.url)
    if args.user:
        client.set_user(args.user)
        client.set_password(args.password or "")
    async with client:
        wurzel = await finde_wurzel(client, args.wurzel)
        variablen: list[Node] = []
        await sammle_variablen(wurzel, variablen, set(), ohne_ns0=True)
        if not variablen:
            sys.exit(f"Keine Variablen unter {args.wurzel or 'Objects'} gefunden.")
        knoten = [await beschreibe(client, v) for v in variablen]

    namen = [k["name"] for k in knoten]
    doppelt = {n for n in namen if namen.count(n) > 1}
    if doppelt:
        print(
            f"Warnung: doppelte Namen {sorted(doppelt)} – in InfluxDB über den Tag 'id' unterscheidbar."
        )
    schreibe_konfig(knoten, args, Path(args.ausgabe))
    print(f"{len(knoten)} Knoten nach {args.ausgabe} geschrieben.")


if __name__ == "__main__":
    asyncio.run(main())
