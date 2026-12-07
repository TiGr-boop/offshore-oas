"""
Abfragen auf die Prozessdaten in InfluxDB (von Telegraf aus OPC UA geschrieben).

Datenmodell (siehe telegraf/telegraf.d/opcua_listener.conf):
  Measurement  prozessdaten (PROZESSDATEN_MEASUREMENT)
  Tags         messstelle, id (NodeId), datentyp, ggf. einheit, beschreibung
  Felder       <BrowseName> = Wert, Quality = OPC-UA-Status als Text, DataType
Telegraf schreibt nur bei Änderungen: zwischen zwei Punkten gilt der vorherige Wert.

Stammdaten aus der Zuordnungsdatei (PROZESSDATEN_ZUORDNUNG, Standard data/opcua/zuordnung.csv),
Semikolon-getrennt, Dezimalkomma erlaubt; leere Felder werden ignoriert:
  Messstelle;Name;Einheit;Beschreibung;NodeId;Normal_min;Normal_max
Dieselbe Datei versteht auch mock_opcua_server.py (--zuordnung). Sie wird bei jeder Abfrage neu
gelesen, wenn sie sich geändert hat. Eine Vorlage aus den vorhandenen Daten erzeugt:
  python src/helpers/opcua/prozess_queries.py --vorlage [--zeitraum 24h]

Verbindung: INFLUXDB_URL, INFLUXDB_TOKEN, INFLUXDB_ORG, INFLUXDB_BUCKET.
"""

import argparse
import csv
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from influxdb_client import InfluxDBClient

project_root = Path(__file__).resolve().parents[3]
ZUORDNUNG_PFAD = Path(
    os.environ.get(
        "PROZESSDATEN_ZUORDNUNG", project_root / "data" / "opcua" / "zuordnung.csv"
    )
)
MEASUREMENT = os.environ.get("PROZESSDATEN_MEASUREMENT", "prozessdaten")
ZEITZONE = ZoneInfo(os.environ.get("PROZESSDATEN_ZEITZONE", "Europe/Berlin"))
SUCHFENSTER = "-30d"  # so weit zurück wird nach dem letzten bekannten Wert gesucht
MAX_PUNKTE = 200  # Obergrenze für Punkte im Verlauf (Kontext des Sprachmodells)
STATISTIK_FENSTER = 500  # Fenster, auf die die Statistik vorverdichtet wird
KATALOG_CACHE_S = 30

RASTER_STUFEN_S = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200,
                   10800, 21600, 43200, 86400, 172800, 604800]  # fmt: skip


### Verbindung und Hilfsfunktionen

_client: InfluxDBClient | None = None


def _query(flux: str):
    global _client
    if _client is None:
        fehlend = [
            v for v in ("INFLUXDB_URL", "INFLUXDB_TOKEN", "INFLUXDB_ORG") if not os.environ.get(v)
        ]
        if fehlend:
            raise RuntimeError(f"Umgebungsvariablen fehlen: {', '.join(fehlend)}")
        _client = InfluxDBClient(
            url=os.environ["INFLUXDB_URL"],
            token=os.environ["INFLUXDB_TOKEN"],
            org=os.environ["INFLUXDB_ORG"],
            timeout=30_000,
        )
    return [rec for tab in _client.query_api().query(flux) for rec in tab.records]


def _bucket() -> str:
    return os.environ.get("INFLUXDB_BUCKET", "prozessdaten")


def _flux_str(s) -> str:
    s = str(s).replace("\\", "\\\\").replace('"', '\\"').replace("${", "\\${")
    return f'"{s}"'


def _flux_zeit(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _quelle(start, stop: datetime | None, messstellen, mit_qualitaet=False) -> str:
    """from |> range |> filter für Wertfelder (optional plus Quality) bestimmter Messstellen."""
    start_s = start if isinstance(start, str) else _flux_zeit(start)
    rng = f"start: {start_s}" + (f", stop: {_flux_zeit(stop)}" if stop else "")
    felder = 'r._field != "DataType"' if mit_qualitaet else (
        'r._field != "Quality" and r._field != "DataType"'
    )
    filt = f"r._measurement == {_flux_str(MEASUREMENT)} and {felder}"
    if messstellen:
        filt += " and (" + " or ".join(f"r.messstelle == {_flux_str(m)}" for m in messstellen) + ")"
    return f"from(bucket: {_flux_str(_bucket())})\n  |> range({rng})\n  |> filter(fn: (r) => {filt})"


def _zeit_text(t: datetime | None) -> str | None:
    return t.astimezone(ZEITZONE).isoformat(timespec="seconds") if t else None


def _rund(v):
    if isinstance(v, float):
        return None if math.isnan(v) else float(f"{v:.6g}")
    return v


def _zahl(s) -> float | None:
    s = (s or "").strip().replace(",", ".")
    try:
        return float(s) if s else None
    except ValueError:
        return None


def _qualitaet(q) -> str | None:
    """'The operation succeeded. StatusGood (0x0)' -> 'Good'."""
    if not q:
        return None
    m = re.search(r"Status(\w+)", str(q))
    return m.group(1) if m else str(q)


def _alter_text(sek: float) -> str:
    if sek < 120:
        return f"{sek:.0f} s"
    if sek < 7200:
        return f"{sek / 60:.0f} min"
    if sek < 172800:
        return f"{sek / 3600:.1f} h"
    return f"{sek / 86400:.1f} d"


### Zeitangaben

def dauer(text: str) -> timedelta:
    """'90s', '15 min', '2h', '1,5 Std', '3 Tage', '1w' -> timedelta."""
    m = re.fullmatch(r"\s*-?\s*(\d+(?:[.,]\d+)?)\s*([a-zA-Zäöü]+)\s*", str(text))
    if not m:
        raise ValueError(f"Dauer '{text}' nicht verstanden (Beispiele: 30s, 15min, 2h, 7d).")
    zahl, e = float(m.group(1).replace(",", ".")), m.group(2).lower()
    if e.startswith("st"):
        f = 3600
    elif e == "m" or e.startswith("min"):
        f = 60
    elif e.startswith("s"):
        f = 1
    elif e.startswith("h"):
        f = 3600
    elif e.startswith(("d", "t")):
        f = 86400
    elif e.startswith("w"):
        f = 604800
    else:
        raise ValueError(f"Zeiteinheit '{e}' nicht verstanden (s, min, h, d, w).")
    return timedelta(seconds=zahl * f)


def zeitpunkt(text: str | None, jetzt: datetime) -> datetime:
    """'jetzt', '-2h' / '2h' (vor jetzt), '14:30', '2026-11-18 12:00' (lokale Zeit) oder ISO mit Zone."""
    t = (text or "").strip()
    if t.lower() in ("", "jetzt", "now"):
        return jetzt
    if re.fullmatch(r"-?\s*\d+(?:[.,]\d+)?\s*[a-zA-Zäöü]+", t):
        return jetzt - dauer(t)
    if re.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?", t):
        lokal = jetzt.astimezone(ZEITZONE)
        h, mi, *s = (int(x) for x in t.split(":"))
        return lokal.replace(hour=h, minute=mi, second=s[0] if s else 0, microsecond=0)
    try:
        d = datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(
            f"Zeitpunkt '{t}' nicht verstanden (Beispiele: jetzt, -2h, 14:30, 2026-11-18 12:00)."
        ) from None
    return d.replace(tzinfo=ZEITZONE) if d.tzinfo is None else d


def _raster_runden(sek: float) -> int:
    return next((s for s in RASTER_STUFEN_S if s >= sek), RASTER_STUFEN_S[-1])


def _raster_text(sek: int) -> str:
    for einheit, f in (("d", 86400), ("h", 3600), ("min", 60)):
        if sek % f == 0:
            return f"{sek // f} {einheit}"
    return f"{sek} s"


### Stammdaten

_zuordnung = {"mtime": None, "daten": {}}


def lade_zuordnung() -> dict:
    if not ZUORDNUNG_PFAD.exists():
        _zuordnung.update(mtime=None, daten={})
        return {}
    mtime = ZUORDNUNG_PFAD.stat().st_mtime
    if _zuordnung["mtime"] != mtime:
        daten = {}
        with ZUORDNUNG_PFAD.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f, delimiter=";"):
                ms = (r.get("Messstelle") or "").strip()
                if ms:
                    daten[ms] = {
                        "name": (r.get("Name") or "").strip(),
                        "einheit": (r.get("Einheit") or "").strip(),
                        "beschreibung": (r.get("Beschreibung") or "").strip(),
                        "normal_min": _zahl(r.get("Normal_min")),
                        "normal_max": _zahl(r.get("Normal_max")),
                    }
        _zuordnung.update(mtime=mtime, daten=daten)
    return _zuordnung["daten"]


_katalog_cache = {"zeit": 0.0, "mtime": None, "daten": {}}


def katalog() -> dict[str, dict]:
    """Alle Messstellen mit Daten in InfluxDB, ergänzt um die Zuordnungsdatei."""
    zuo = lade_zuordnung()
    if (
        time.monotonic() - _katalog_cache["zeit"] < KATALOG_CACHE_S
        and _katalog_cache["mtime"] == _zuordnung["mtime"]
    ):
        return _katalog_cache["daten"]

    eintraege: dict[str, dict] = {}
    for rec in _query(_quelle(SUCHFENSTER, None, None) + "\n  |> last()"):
        v = rec.values
        ms = v.get("messstelle") or v["_field"]
        alt = eintraege.get(ms)
        if alt and alt["_zeit"] >= rec.get_time():
            continue  # bei mehreren Serien einer Messstelle die jüngste nehmen
        eintraege[ms] = {
            "messstelle": ms,
            "_feld": v["_field"],
            "_zeit": rec.get_time(),
            "datentyp": v.get("datentyp"),
            "einheit": v.get("einheit"),
            "beschreibung": v.get("beschreibung"),
        }
    for ms in zuo:
        eintraege.setdefault(ms, {"messstelle": ms, "_feld": None, "_zeit": None, "datentyp": None})

    for ms, e in eintraege.items():
        z = zuo.get(ms, {})
        e["name"] = z.get("name") or e.get("_feld") or ms
        e["einheit"] = z.get("einheit") or e.get("einheit") or None
        e["beschreibung"] = z.get("beschreibung") or e.get("beschreibung") or None
        e["normal_min"] = z.get("normal_min")
        e["normal_max"] = z.get("normal_max")
        e["hat_daten"] = e["_zeit"] is not None
    _katalog_cache.update(zeit=time.monotonic(), mtime=_zuordnung["mtime"], daten=eintraege)
    return eintraege


def aufloesen(eingabe: str) -> dict:
    """Messstelle über ID oder Name finden (exakt, sonst eindeutige Teilübereinstimmung)."""
    kat = katalog()
    s = str(eingabe).strip().lower()
    if not s:
        raise ValueError("Keine Messstelle angegeben.")
    for e in kat.values():
        if s in (e["messstelle"].lower(), (e["name"] or "").lower()):
            return e
    treffer = [
        e for e in kat.values()
        if any(s in (e.get(k) or "").lower() for k in ("messstelle", "name", "beschreibung"))
    ]
    if len(treffer) == 1:
        return treffer[0]
    if treffer:
        vorschlaege = ", ".join(f"{e['messstelle']} ({e['name']})" for e in treffer[:10])
        raise ValueError(f"Messstelle '{eingabe}' ist nicht eindeutig. Treffer: {vorschlaege}")
    raise ValueError(
        f"Messstelle '{eingabe}' nicht gefunden. Mit liste_messstellen nach dem richtigen Namen suchen."
    )


def _normalbereich(e: dict):
    if e.get("normal_min") is None and e.get("normal_max") is None:
        return None
    return {"min": e.get("normal_min"), "max": e.get("normal_max")}


def _ist_bool(e: dict) -> bool:
    return (e.get("datentyp") or "").lower() == "boolean"


def _letzte(messstellen: list[str], vor: datetime | None = None) -> dict[str, dict]:
    """Letzter Wert (und Qualität) je Messstelle, optional vor einem Zeitpunkt."""
    flux = _quelle(SUCHFENSTER if vor is None else vor - timedelta(days=30), vor,
                   messstellen, mit_qualitaet=True) + "\n  |> last()"  # fmt: skip
    werte: dict[str, dict] = {}
    for rec in _query(flux):
        v = rec.values
        ms = v.get("messstelle") or v["_field"]
        art = "qualitaet" if v["_field"] == "Quality" else "wert"
        e = werte.setdefault(ms, {})
        if art not in e or e[art][1] < rec.get_time():
            e[art] = (rec.get_value(), rec.get_time())
    return werte


### Tools

def liste_messstellen(suche: str = "") -> dict:
    kat = katalog()
    s = (suche or "").strip().lower()
    eintraege = [
        e for e in kat.values()
        if not s or any(s in (e.get(k) or "").lower() for k in ("messstelle", "name", "beschreibung"))
    ]
    eintraege.sort(key=lambda e: (e["name"] or "").lower())
    ergebnis = {
        "anzahl": len(eintraege),
        "messstellen": [
            {
                "messstelle": e["messstelle"],
                "name": e["name"],
                "einheit": e["einheit"],
                "beschreibung": e["beschreibung"],
                "datentyp": e["datentyp"],
                "normalbereich": _normalbereich(e),
                **({} if e["hat_daten"] else {"hinweis": "keine Daten in den letzten 30 Tagen"}),
            }
            for e in eintraege
        ],
    }
    if not lade_zuordnung():
        ergebnis["hinweis"] = (
            "Keine Zuordnungsdatei vorhanden: Namen sind technische IDs, Einheiten, "
            "Beschreibungen und Normalbereiche fehlen."
        )
    return ergebnis


def aktuelle_werte(messstellen: list[str] | None = None) -> dict:
    kat = katalog()
    auswahl = [aufloesen(m) for m in messstellen] if messstellen else list(kat.values())
    jetzt = datetime.now(timezone.utc)
    letzte = _letzte([e["messstelle"] for e in auswahl])
    ergebnis = []
    for e in auswahl:
        w = letzte.get(e["messstelle"], {})
        if "wert" not in w:
            ergebnis.append({"messstelle": e["messstelle"], "name": e["name"],
                             "hinweis": "kein Wert in den letzten 30 Tagen"})  # fmt: skip
            continue
        wert, t = w["wert"]
        eintrag = {
            "messstelle": e["messstelle"],
            "name": e["name"],
            "wert": _rund(wert),
            "einheit": e["einheit"],
            "zeitstempel": _zeit_text(t),
            "alter": _alter_text((jetzt - t).total_seconds()),
            "qualitaet": _qualitaet(w.get("qualitaet", (None,))[0]),
        }
        nb = _normalbereich(e)
        if nb and isinstance(wert, (int, float)):
            eintrag["normalbereich"] = nb
            eintrag["im_normalbereich"] = not (
                (nb["min"] is not None and wert < nb["min"])
                or (nb["max"] is not None and wert > nb["max"])
            )
        ergebnis.append(eintrag)
    return {
        "abfragezeit": _zeit_text(jetzt),
        "hinweis": "Werte werden nur bei Änderung gespeichert; 'alter' = Zeit seit der letzten Änderung.",
        "werte": ergebnis,
    }


def _fenster(e: dict, t0: datetime, t1: datetime, raster_s: int, mit_anzahl=False) -> list[dict]:
    """Auf Fenster verdichtete Werte: Zahl -> mittel/min/max(/anzahl), Boolean -> letzter."""
    basis = _quelle(t0, t1, [e["messstelle"]]) + '\n  |> group(columns: ["messstelle"])'
    every = f"{raster_s}s"
    if _ist_bool(e):
        flux = (basis + f'\n  |> aggregateWindow(every: {every}, fn: last, createEmpty: false, timeSrc: "_start")')
        return [{"zeit": r.get_time(), "wert": r.get_value()} for r in _query(flux)]
    aggs = [("mittel", "mean"), ("min", "min"), ("max", "max")] + ([("anzahl", "count")] if mit_anzahl else [])
    teile = "\n".join(
        f"{n} = daten |> aggregateWindow(every: {every}, fn: {fn}, createEmpty: false, "
        f'timeSrc: "_start") |> toFloat() |> set(key: "_field", value: "{n}")'
        for n, fn in aggs
    )
    flux = (
        f"daten = {basis}\n{teile}\n"
        f"union(tables: [{', '.join(n for n, _ in aggs)}])\n"
        '  |> group()\n  |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")\n'
        '  |> sort(columns: ["_time"])'
    )
    return [{"zeit": r.get_time(), **{n: r.values.get(n) for n, _ in aggs}} for r in _query(flux)]


def verlauf(messstelle: str, von: str = "-1h", bis: str = "jetzt", raster: str = "") -> dict:
    e = aufloesen(messstelle)
    jetzt = datetime.now(timezone.utc)
    t0, t1 = zeitpunkt(von, jetzt), zeitpunkt(bis, jetzt)
    if t1 <= t0:
        raise ValueError(f"'bis' ({_zeit_text(t1)}) liegt nicht nach 'von' ({_zeit_text(t0)}).")
    spanne = (t1 - t0).total_seconds()
    hinweise = []
    if raster:
        raster_s = max(1, int(dauer(raster).total_seconds()))
        if spanne / raster_s > MAX_PUNKTE:
            neu = _raster_runden(spanne / MAX_PUNKTE)
            hinweise.append(f"Raster {raster} ergäbe zu viele Punkte, vergröbert auf {_raster_text(neu)}.")
            raster_s = neu
    else:
        raster_s = _raster_runden(spanne / 60)

    punkte = _fenster(e, t0, t1, raster_s)
    vorher = _letzte([e["messstelle"]], vor=t0).get(e["messstelle"], {}).get("wert")
    if _ist_bool(e):
        spalten = ["zeit", "wert"]
        zeilen = [[_zeit_text(p["zeit"]), p["wert"]] for p in punkte]
        hinweise.append("Boolean: letzter Zustand je Rasterfenster.")
    else:
        spalten = ["zeit", "mittel", "min", "max"]
        zeilen = [[_zeit_text(p["zeit"])] + [_rund(p[k]) for k in spalten[1:]] for p in punkte]
    hinweise.append(
        "Fenster ohne Eintrag: keine Änderung, es galt der vorherige Wert. Zeit = Fensterbeginn."
    )
    return {
        "messstelle": e["messstelle"],
        "name": e["name"],
        "einheit": e["einheit"],
        "von": _zeit_text(t0),
        "bis": _zeit_text(t1),
        "raster": _raster_text(raster_s),
        "wert_vor_beginn": (
            {"wert": _rund(vorher[0]), "zeit": _zeit_text(vorher[1])} if vorher else None
        ),
        "spalten": spalten,
        "werte": zeilen,
        "hinweise": hinweise,
    }


def statistik(messstelle: str, zeitraum: str = "24h") -> dict:
    e = aufloesen(messstelle)
    t1 = datetime.now(timezone.utc)
    t0 = t1 - dauer(zeitraum)
    kopf = {
        "messstelle": e["messstelle"],
        "name": e["name"],
        "einheit": e["einheit"],
        "von": _zeit_text(t0),
        "bis": _zeit_text(t1),
    }
    vorher = _letzte([e["messstelle"]], vor=t0).get(e["messstelle"], {}).get("wert")

    if _ist_bool(e):
        roh = _query(_quelle(t0, t1, [e["messstelle"]]) + '\n  |> group(columns: ["messstelle"])'
                     '\n  |> sort(columns: ["_time"])\n  |> limit(n: 100000)')  # fmt: skip
        punkte = [(r.get_time(), bool(r.get_value())) for r in roh]
        zustand = vorher[0] if vorher else (punkte[0][1] if punkte else None)
        if zustand is None:
            return {**kopf, "hinweis": "Keine Daten im Zeitraum und davor."}
        t_true, t_letzt, wechsel = 0.0, t0, 0
        for t, w in punkte:
            if zustand:
                t_true += (t - t_letzt).total_seconds()
            if w != zustand:
                wechsel += 1
            zustand, t_letzt = w, t
        if zustand:
            t_true += (t1 - t_letzt).total_seconds()
        return {
            **kopf,
            "anteil_zeit_true": round(t_true / (t1 - t0).total_seconds(), 3),
            "anzahl_wechsel": wechsel,
            "letzter_zustand": zustand,
        }

    raster_s = max(1, math.ceil((t1 - t0).total_seconds() / STATISTIK_FENSTER))
    f = [p for p in _fenster(e, t0, t1, raster_s, mit_anzahl=True) if p.get("anzahl")]
    if not f:
        konst = (
            {"hinweis": "Keine Änderung im Zeitraum, Wert konstant.", "wert": _rund(vorher[0]),
             "seit": _zeit_text(vorher[1])}  # fmt: skip
            if vorher else {"hinweis": "Keine Daten im Zeitraum und davor."}
        )
        return {**kopf, **konst}

    anzahl = np.array([p["anzahl"] for p in f], dtype=float)
    mittel = np.array([p["mittel"] for p in f], dtype=float)
    i_min = int(np.argmin([p["min"] for p in f]))
    i_max = int(np.argmax([p["max"] for p in f]))
    gesamt_mittel = float(np.average(mittel, weights=anzahl))
    stunden = np.array([(p["zeit"] - t0).total_seconds() / 3600 for p in f])

    trend = {"bewertung": "zu wenige Daten"}
    if len(f) >= 3 and np.ptp(stunden) > 0:
        steigung, achse = np.polyfit(stunden, mittel, 1)
        modell = steigung * stunden + achse
        ss_tot = float(np.sum((mittel - mittel.mean()) ** 2))
        r2 = 1 - float(np.sum((mittel - modell) ** 2)) / ss_tot if ss_tot > 0 else 0.0
        aenderung = float(steigung * (t1 - t0).total_seconds() / 3600)
        spanne = f[i_max]["max"] - f[i_min]["min"]
        if spanne == 0 or abs(aenderung) < 0.1 * spanne:
            bewertung = "stabil"
        else:
            bewertung = "steigend" if aenderung > 0 else "fallend"
        trend = {
            "bewertung": bewertung,
            "steigung_pro_stunde": _rund(float(steigung)),
            "aenderung_ueber_zeitraum": _rund(aenderung),
            "r2": round(r2, 2),
            "erklaerung": "lineare Regression über die Fenstermittelwerte; r2 nahe 1 = gleichmäßiger Trend, "
            "nahe 0 = schwankend ohne klare Richtung; 'stabil' = Änderung < 10 % der Spannweite",
        }
    letzter = _letzte([e["messstelle"]]).get(e["messstelle"], {}).get("wert")
    return {
        **kopf,
        "min": {"wert": _rund(f[i_min]["min"]), "zeit_ca": _zeit_text(f[i_min]["zeit"])},
        "max": {"wert": _rund(f[i_max]["max"]), "zeit_ca": _zeit_text(f[i_max]["zeit"])},
        "mittel": _rund(gesamt_mittel),
        "anzahl_werte": int(anzahl.sum()),
        "erster_fenstermittelwert": _rund(float(mittel[0])),
        "letzter_wert": _rund(letzter[0]) if letzter else None,
        "trend": trend,
        "normalbereich": _normalbereich(e),
    }


def grenzwert_check() -> dict:
    kat = katalog()
    mit_grenzen = [e for e in kat.values() if _normalbereich(e)]
    if not mit_grenzen:
        return {
            "geprueft": 0,
            "hinweis": f"Für keine Messstelle ist ein Normalbereich hinterlegt "
            f"(Spalten Normal_min/Normal_max in {ZUORDNUNG_PFAD.relative_to(project_root)}). "
            "Eine Grenzwertprüfung ist daher nicht möglich.",
        }
    jetzt = datetime.now(timezone.utc)
    letzte = _letzte([e["messstelle"] for e in mit_grenzen])
    verletzt, ohne_wert, qualitaet = [], [], []
    for e in mit_grenzen:
        w = letzte.get(e["messstelle"], {})
        if "wert" not in w:
            ohne_wert.append(e["name"])
            continue
        wert, t = w["wert"]
        q = _qualitaet(w.get("qualitaet", (None,))[0])
        if q and q != "Good":
            qualitaet.append({"name": e["name"], "qualitaet": q})
        lo, hi = e["normal_min"], e["normal_max"]
        abw = (wert - lo) if lo is not None and wert < lo else (wert - hi) if hi is not None and wert > hi else 0
        if abw:
            verletzt.append({
                "messstelle": e["messstelle"],
                "name": e["name"],
                "wert": _rund(wert),
                "einheit": e["einheit"],
                "normalbereich": _normalbereich(e),
                "abweichung": _rund(float(abw)),
                "richtung": "unter Minimum" if abw < 0 else "über Maximum",
                "zeitstempel": _zeit_text(t),
                "alter": _alter_text((jetzt - t).total_seconds()),
                "qualitaet": q,
            })  # fmt: skip
    return {
        "abfragezeit": _zeit_text(jetzt),
        "geprueft": len(mit_grenzen) - len(ohne_wert),
        "ohne_normalbereich": len(kat) - len(mit_grenzen),
        "anzahl_verletzt": len(verletzt),
        "verletzt": verletzt,
        **({"ohne_aktuellen_wert": ohne_wert} if ohne_wert else {}),
        **({"qualitaet_nicht_good": qualitaet} if qualitaet else {}),
    }


### Vorlage für die Zuordnungsdatei

def schreibe_vorlage(pfad: Path, zeitraum: str, ueberschreiben: bool):
    if pfad.exists() and not ueberschreiben:
        sys.exit(f"{pfad} existiert bereits (mit --ueberschreiben ersetzen).")
    kat = katalog()
    flux = (
        f"daten = {_quelle(f'-{int(dauer(zeitraum).total_seconds())}s', None, None)}"
        '\n  |> filter(fn: (r) => r.datentyp != "Boolean")'
        '\n  |> group(columns: ["messstelle"]) |> toFloat()\n'
        'union(tables: [daten |> min() |> set(key: "_field", value: "min"),\n'
        '               daten |> max() |> set(key: "_field", value: "max"),\n'
        '               daten |> mean() |> set(key: "_field", value: "mittel")])'
    )
    beob: dict[str, dict] = {}
    for r in _query(flux):
        beob.setdefault(r.values["messstelle"], {})[r.values["_field"]] = r.get_value()

    def zahl(v):
        return "" if v is None else f"{v:.6g}".replace(".", ",")

    pfad.parent.mkdir(parents=True, exist_ok=True)
    with pfad.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["Messstelle", "Name", "Einheit", "Beschreibung", "NodeId", "Normal_min",
                    "Normal_max", "Typ", "Beob_min", "Beob_max", "Beob_mittel"])  # fmt: skip
        for ms, e in sorted(kat.items()):
            b = beob.get(ms, {})
            w.writerow([ms, "", "", "", "", "", "", e.get("datentyp") or "",
                        zahl(b.get("min")), zahl(b.get("max")), zahl(b.get("mittel"))])  # fmt: skip
    print(
        f"Vorlage geschrieben: {pfad} ({len(kat)} Messstellen). Name, Einheit, Beschreibung und "
        "Normal_min/Normal_max ausfüllen; Typ und Beob_* (beobachtet) dienen nur zur Orientierung."
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vorlage", action="store_true", help="Vorlage der Zuordnungsdatei schreiben")
    ap.add_argument("--ausgabe", type=Path, default=ZUORDNUNG_PFAD)
    ap.add_argument("--zeitraum", default="24h", help="Zeitraum für die beobachteten Min/Max/Mittel")
    ap.add_argument("--ueberschreiben", action="store_true")
    args = ap.parse_args()
    if args.vorlage:
        schreibe_vorlage(args.ausgabe, args.zeitraum, args.ueberschreiben)
    else:
        ap.print_help()
