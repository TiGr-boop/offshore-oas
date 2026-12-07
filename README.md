# Creating the requirements file
You can create the README.md with:
$ ./build_dependencies.sh 

Docker Container starten:
$ docker compose up -d

Im Docker Terminal nutzen:
$ docker compose exec offshore-oas bash
# Prozessdaten: OPC UA → Telegraf → InfluxDB

```
OPC-UA-Server (opcua-mock oder echte Anlage) → Telegraf (opcua_listener) → InfluxDB 2 (Bucket "prozessdaten")
```

1. `.env.example` nach `.env` kopieren und Passwort/Token setzen (`.env` wird nicht eingecheckt).
2. Knotenliste für Telegraf aus dem Adressraum erzeugen (nach jeder Änderung am Adressraum wiederholen):
   ```bash
   docker compose exec offshore-oas python src/helpers/opcua/telegraf_config.py --wurzel 2:Prozessdaten
   ```
   Schreibt `telegraf/telegraf.d/opcua_listener.conf`. `--wurzel` ist der Startknoten (NodeId oder Browse-Pfad ab Objects).
3. Starten: `docker compose up -d opcua-mock influxdb telegraf`
4. InfluxDB-Oberfläche: http://localhost:8086 (Benutzer/Passwort aus `.env`)

Datenmodell: Measurement `prozessdaten`, ein Feld pro Messstelle (Feldname = BrowseName) plus
`Quality` und `DataType`; Tags `id` (NodeId), `messstelle`, `datentyp` und – falls der Server sie
liefert – `einheit` und `beschreibung`.

Umstellen auf den echten Server: `OPCUA_URL` (und ggf. `OPCUA_SECURITY_*`, `OPCUA_AUTH_METHOD`,
Benutzer/Passwort) in `.env` setzen, Schritt 2 mit passender `--wurzel` wiederholen,
`docker compose up -d telegraf offshore-oas`.

# Prozessdaten für Chainlit (MCP-Server `prozessdaten`)

[src/helpers/opcua/prozess_server.py](src/helpers/opcua/prozess_server.py) stellt die Daten aus InfluxDB als MCP-Tools bereit; die Chainlit-App startet ihn zusammen mit dem MTP-Server (`MCP_SERVERS` in `src/helpers/app/agent.py`).

| Tool | Ergebnis |
|---|---|
| `liste_messstellen(suche)` | Messstellen mit Name, Einheit, Beschreibung, Datentyp, Normalbereich |
| `aktuelle_werte(messstellen)` | letzter Wert, Zeitstempel, Alter, Qualität (leere Liste = alle) |
| `verlauf(messstelle, von, bis, raster)` | Mittel/Min/Max je Rasterfenster, max. 200 Punkte |
| `statistik(messstelle, zeitraum)` | Min, Max, Mittel, Anzahl, linearer Trend (Boolean: Zeitanteil true, Wechsel) |
| `grenzwert_check()` | Messstellen außerhalb ihres Normalbereichs |

Messstellen können über ID oder Name angegeben werden. Zeiten: `jetzt`, `-2h`, `14:30`, `2026-11-18 12:00` (lokale Zeit).

**Zuordnungsdatei** `data/opcua/zuordnung.csv` (Semikolon, Dezimalkomma): `Messstelle;Name;Einheit;Beschreibung;NodeId;Normal_min;Normal_max`.
Ohne sie sind die Namen technische IDs und `grenzwert_check` kann nichts prüfen. Vorlage mit beobachteten Min/Max/Mittelwerten erzeugen:
```bash
docker compose exec offshore-oas python src/helpers/opcua/prozess_queries.py --vorlage --zeitraum 24h
```
Änderungen an der Datei wirken ohne Neustart. Testen ohne Chainlit: `python src/helpers/opcua/prozess_client_test.py`.
