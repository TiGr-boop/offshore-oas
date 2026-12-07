"""
Mock-OPC-UA-Server: spielt aufgezeichnete Prozessdaten (Export von phcorelog_export.py) als
Live-Datenstrom ab, z. B. um ein Bedienerassistenzsystem ohne Zugriff auf die echte Anlage zu testen.

Voraussetzung:  pip install asyncua pandas

Eingabe:  werte_long.csv aus phcorelog_export.py (Semikolon, Dezimalkomma).
          Werte mit unsicherem Zeitstempel (Spalte Zeit_unsicher) und verworfene Werte werden
          standardmäßig nicht abgespielt.

Adressraum (Namespace "urn:h2mare:mock"):
  Objects/
    Prozessdaten/                 eine Variable pro Messstelle
      <Name oder Messstelle>      NodeId ns=<ns>;s=<Messstelle>  (oder NodeId aus der Zuordnungsdatei)
        Eigenschaften: Messstelle, Einheit, Beschreibung (falls in der Zuordnungsdatei angegeben)
    Wiedergabe/
      Aufnahmezeit   DateTime   aktuelle Position in der Aufzeichnung (Originalzeit)
      Geschwindigkeit Double    schreibbar, 1.0 = Echtzeit, 10.0 = zehnfach
      Pausiert       Boolean    schreibbar
      Durchlauf      UInt32     Anzahl abgeschlossener Durchläufe (bei Endlosschleife)

Zeitstempel der Werte (--zeitstempel):
  jetzt     SourceTimestamp = aktuelle Uhrzeit (Standard; sieht für Clients wie Live-Daten aus)
  original  SourceTimestamp = Zeitpunkt aus der Aufzeichnung

Qualität: Werte mit Qualitätscode, dessen unteres Byte 0xC0 ist (z. B. 12480), werden als Good
übertragen, alle anderen als Uncertain.

Zuordnungsdatei (optional, --zuordnung), Semikolon-getrennt, Spalten:
  Messstelle;Name;Einheit;Beschreibung;NodeId
  Leere Felder werden ignoriert. Eine Vorlage mit allen Messstellen erzeugt --zuordnung-vorlage.

Beispiele:
  python mock_opcua_server.py werte_long_2026-11-18_gesamt.csv
  python mock_opcua_server.py werte_long.csv --geschwindigkeit 5 --start "12:45:00"
  python mock_opcua_server.py werte_long.csv --zuordnung zuordnung.csv --endpoint opc.tcp://0.0.0.0:4841/mock/
  python mock_opcua_server.py werte_long.csv --zuordnung-vorlage zuordnung.csv   (nur Vorlage schreiben)
"""

import argparse
import asyncio
import datetime as dt
import logging
import sys

import numpy as np
import pandas as pd
from asyncua import Server, ua

NAMESPACE = "urn:h2mare:mock"

TYP_ZU_UA = {
    "Float": ua.VariantType.Float,
    "Double": ua.VariantType.Double,
    "Boolean": ua.VariantType.Boolean,
    "Int32": ua.VariantType.Int32,
    "Byte": ua.VariantType.Byte,
    "Text": ua.VariantType.String,
}

ZURODNUNG = ""


def lade_daten(pfad, mit_unsicheren, mit_verworfenen):
    df = pd.read_csv(
        pfad,
        sep=";",
        decimal=",",
        dtype={"Messstelle": str, "Wert_roh": str},
        keep_default_na=False,
        na_values=[""],
    )
    pflicht = {"Zeitstempel", "Messstelle", "Wert", "Typ"}
    if not pflicht <= set(df.columns):
        sys.exit(
            f"{pfad}: Spalten {pflicht - set(df.columns)} fehlen – ist das eine werte_long.csv?"
        )

    def bool_spalte(name):
        if name not in df.columns:
            return pd.Series(False, index=df.index)
        return df[name].astype(str).str.lower().isin(["true", "1", "wahr"])

    if not mit_unsicheren:
        df = df[~bool_spalte("Zeit_unsicher")]
    if not mit_verworfenen:
        df = df[~bool_spalte("Verworfen")]

    df["ts"] = pd.to_datetime(df["Zeitstempel"], utc=True, format="mixed").dt.as_unit(
        "ns"
    )
    df = df.sort_values(["ts", "Messstelle"]).reset_index(drop=True)

    def wert(row_typ, wert_num, wert_roh):
        if row_typ == "Boolean":
            return bool(wert_num) if pd.notna(wert_num) else False
        if row_typ in ("Int32", "Byte"):
            return int(wert_num) if pd.notna(wert_num) else 0
        if row_typ == "Text":
            return "" if pd.isna(wert_roh) else str(wert_roh)
        return float(wert_num) if pd.notna(wert_num) else float("nan")

    roh = df["Wert_roh"] if "Wert_roh" in df.columns else pd.Series([None] * len(df))
    df["v"] = [wert(t, w, r) for t, w, r in zip(df["Typ"], df["Wert"], roh)]
    q = (
        pd.to_numeric(df["Qualitaet"], errors="coerce")
        if "Qualitaet" in df.columns
        else pd.Series(0xC0, index=df.index)
    )
    df["good"] = (q.fillna(0xC0).astype(int) & 0xFF) == 0xC0
    return df


def lade_zuordnung(pfad):
    if not pfad:
        return {}
    z = pd.read_csv(pfad, sep=";", dtype=str, keep_default_na=False)
    if "Messstelle" not in z.columns:
        sys.exit(f"{pfad}: Spalte 'Messstelle' fehlt.")
    return {
        r["Messstelle"]: {
            k: r.get(k, "") for k in ("Name", "Einheit", "Beschreibung", "NodeId")
        }
        for _, r in z.iterrows()
    }


def schreibe_vorlage(df, pfad):
    ueb = (
        df.groupby("Messstelle")
        .agg(
            Typ=("Typ", "first"),
            Min=("Wert", "min"),
            Max=("Wert", "max"),
            Mittel=("Wert", "mean"),
        )
        .reset_index()
    )
    ueb.insert(1, "Name", "")
    ueb.insert(2, "Einheit", "")
    ueb.insert(3, "Beschreibung", "")
    ueb.insert(4, "NodeId", "")
    ueb.to_csv(pfad, sep=";", decimal=",", index=False)
    print(
        f"Vorlage geschrieben: {pfad} ({len(ueb)} Messstellen). Spalten Typ/Min/Max/Mittel dienen nur zur Orientierung."
    )


def startposition(df, start):
    t0 = df["ts"].iloc[0]
    if not start:
        return t0
    try:
        sek = float(start)
        return t0 + pd.Timedelta(seconds=sek)
    except ValueError:
        pass
    lokal = t0.tz_convert("Europe/Berlin")
    if len(start) <= 8:  # nur Uhrzeit
        ziel = pd.Timestamp(f"{lokal.date()} {start}", tz="Europe/Berlin")
    else:
        ziel = pd.Timestamp(start, tz="Europe/Berlin")
    return ziel.tz_convert("UTC")


async def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("daten", help="werte_long.csv aus phcorelog_export.py")
    ap.add_argument(
        "--endpoint",
        default="opc.tcp://0.0.0.0:4840/h2mare-mock/",
        help="OPC-UA-Endpunkt",
    )
    ap.add_argument(
        "--geschwindigkeit",
        type=float,
        default=1.0,
        help="Abspielgeschwindigkeit (1.0 = Echtzeit)",
    )
    ap.add_argument(
        "--start",
        help="Startposition: Sekunden ab Beginn, Uhrzeit 'HH:MM:SS' oder 'JJJJ-MM-TT HH:MM:SS'",
    )
    ap.add_argument(
        "--keine-schleife",
        action="store_true",
        help="nach dem Ende anhalten statt von vorn zu beginnen",
    )
    ap.add_argument("--zeitstempel", choices=["jetzt", "original"], default="jetzt")
    ap.add_argument(
        "--zuordnung", help="CSV mit Messstelle;Name;Einheit;Beschreibung;NodeId"
    )
    ap.add_argument(
        "--zuordnung-vorlage",
        help="nur eine Vorlage für die Zuordnungsdatei schreiben und beenden",
    )
    ap.add_argument(
        "--mit-unsicheren",
        action="store_true",
        help="auch Werte mit Zeit_unsicher=True abspielen",
    )
    ap.add_argument(
        "--mit-verworfenen", action="store_true", help="auch verworfene Werte abspielen"
    )
    ap.add_argument(
        "--takt",
        type=float,
        default=0.05,
        help="Aktualisierungstakt der Wiedergabe in Sekunden",
    )
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING)

    df = lade_daten(args.daten, args.mit_unsicheren, args.mit_verworfenen)
    if df.empty:
        sys.exit("Keine abspielbaren Werte gefunden.")
    if args.zuordnung_vorlage:
        schreibe_vorlage(df, args.zuordnung_vorlage)
        return
    zuordnung = lade_zuordnung(args.zuordnung)

    t_anfang, t_ende = df["ts"].iloc[0], df["ts"].iloc[-1]
    print(
        f"{len(df)} Werte, {df['Messstelle'].nunique()} Messstellen, "
        f"{t_anfang.tz_convert('Europe/Berlin')} bis {t_ende.tz_convert('Europe/Berlin')} "
        f"({(t_ende - t_anfang).total_seconds() / 60:.1f} min)"
    )

    # ---------------------------------------------------------------- Server und Adressraum
    server = Server()
    await server.init()
    server.set_endpoint(args.endpoint)
    server.set_server_name("H2mare Mock (Wiedergabe aufgezeichneter Prozessdaten)")
    server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
    ns = await server.register_namespace(NAMESPACE)
    objekte = server.nodes.objects
    ordner = await objekte.add_folder(
        ua.NodeId("Prozessdaten", ns), ua.QualifiedName("Prozessdaten", ns)
    )
    wiedergabe = await objekte.add_object(
        ua.NodeId("Wiedergabe", ns), ua.QualifiedName("Wiedergabe", ns)
    )

    erste = df.groupby("Messstelle").first()
    knoten = {}
    for ms, r in erste.iterrows():
        info = zuordnung.get(ms, {})
        name = info.get("Name") or ms
        nid_text = info.get("NodeId")
        nid = ua.NodeId.from_string(nid_text) if nid_text else ua.NodeId(ms, ns)
        vt = TYP_ZU_UA.get(r["Typ"], ua.VariantType.Float)
        var = await ordner.add_variable(
            nid, ua.QualifiedName(name, ns), ua.Variant(r["v"], vt)
        )
        await var.write_attribute(
            ua.AttributeIds.DisplayName, ua.DataValue(ua.LocalizedText(name))
        )
        await var.add_property(
            ua.NodeId(f"{ms}.Messstelle", ns), ua.QualifiedName("Messstelle", ns), ms
        )
        if info.get("Einheit"):
            await var.add_property(
                ua.NodeId(f"{ms}.Einheit", ns),
                ua.QualifiedName("Einheit", ns),
                info["Einheit"],
            )
        if info.get("Beschreibung"):
            await var.write_attribute(
                ua.AttributeIds.Description,
                ua.DataValue(ua.LocalizedText(info["Beschreibung"])),
            )
        knoten[ms] = (var, vt)

    n_aufnahmezeit = await wiedergabe.add_variable(
        ua.NodeId("Wiedergabe.Aufnahmezeit", ns),
        ua.QualifiedName("Aufnahmezeit", ns),
        t_anfang.to_pydatetime(),
        ua.VariantType.DateTime,
    )
    n_geschw = await wiedergabe.add_variable(
        ua.NodeId("Wiedergabe.Geschwindigkeit", ns),
        ua.QualifiedName("Geschwindigkeit", ns),
        float(args.geschwindigkeit),
        ua.VariantType.Double,
    )
    n_pause = await wiedergabe.add_variable(
        ua.NodeId("Wiedergabe.Pausiert", ns),
        ua.QualifiedName("Pausiert", ns),
        False,
        ua.VariantType.Boolean,
    )
    n_durchlauf = await wiedergabe.add_variable(
        ua.NodeId("Wiedergabe.Durchlauf", ns),
        ua.QualifiedName("Durchlauf", ns),
        0,
        ua.VariantType.UInt32,
    )
    await n_geschw.set_writable()
    await n_pause.set_writable()

    # Ereignisse als Arrays für schnelle Wiedergabe
    ts_ns = df["ts"].astype("int64").to_numpy()
    ms_arr = df["Messstelle"].to_numpy()
    v_arr = df["v"].to_numpy()
    good_arr = df["good"].to_numpy()

    start = startposition(df, args.start)
    idx = int(np.searchsorted(ts_ns, start.value, side="left"))
    aufnahme_ns = float(start.value)
    durchlauf = 0

    async with server:
        print(
            f"Server läuft: {args.endpoint.replace('0.0.0.0', 'localhost')}  (Namespace '{NAMESPACE}', ns={ns})"
        )
        print(
            f"Start bei {pd.Timestamp(int(aufnahme_ns), tz='UTC').tz_convert('Europe/Berlin')}, "
            f"Geschwindigkeit {args.geschwindigkeit}x, Schleife {'aus' if args.keine_schleife else 'an'}. "
            f"Beenden mit Strg+C."
        )
        letzte_wand = asyncio.get_running_loop().time()
        letzte_anzeige = 0.0
        while True:
            await asyncio.sleep(args.takt)
            jetzt_wand = asyncio.get_running_loop().time()
            dt_wand = jetzt_wand - letzte_wand
            letzte_wand = jetzt_wand
            if await n_pause.read_value():
                continue
            geschw = max(0.0, float(await n_geschw.read_value()))
            aufnahme_ns += dt_wand * geschw * 1e9

            ende_idx = int(np.searchsorted(ts_ns, aufnahme_ns, side="right"))
            if ende_idx > idx:
                jetzt = dt.datetime.now(dt.UTC)
                # pro Messstelle nur den jeweils letzten fälligen Wert schreiben, wenn der Takt mehrere enthält
                # (bei hoher Geschwindigkeit); bei Echtzeit ist das ohnehin meist genau ein Wert.
                letzte = {}
                for i in range(idx, ende_idx):
                    letzte[ms_arr[i]] = i
                for ms, i in letzte.items():
                    var, vt = knoten[ms]
                    quelle = (
                        jetzt
                        if args.zeitstempel == "jetzt"
                        else pd.Timestamp(int(ts_ns[i]), tz="UTC").to_pydatetime()
                    )
                    status = ua.StatusCode(
                        ua.StatusCodes.Good if good_arr[i] else ua.StatusCodes.Uncertain
                    )
                    await var.write_value(
                        ua.DataValue(
                            ua.Variant(v_arr[i], vt),
                            StatusCode=status,
                            SourceTimestamp=quelle,
                            ServerTimestamp=jetzt,
                        )
                    )
                idx = ende_idx
                await n_aufnahmezeit.write_value(
                    pd.Timestamp(int(ts_ns[idx - 1]), tz="UTC").to_pydatetime(),
                    ua.VariantType.DateTime,
                )

            if idx >= len(ts_ns):
                if args.keine_schleife:
                    print(
                        "Ende der Aufzeichnung erreicht, Server läuft mit den letzten Werten weiter."
                    )
                    while True:
                        await asyncio.sleep(3600)
                durchlauf += 1
                await n_durchlauf.write_value(durchlauf, ua.VariantType.UInt32)
                idx = 0
                aufnahme_ns = float(ts_ns[0])

            if jetzt_wand - letzte_anzeige > 30:
                letzte_anzeige = jetzt_wand
                pos = pd.Timestamp(int(aufnahme_ns), tz="UTC").tz_convert(
                    "Europe/Berlin"
                )
                print(
                    f"  Position {pos:%H:%M:%S}  ({idx}/{len(ts_ns)} Werte, Durchlauf {durchlauf})"
                )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("beendet")
