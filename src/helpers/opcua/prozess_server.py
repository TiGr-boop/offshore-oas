import functools
import json

import prozess_queries
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

mcp = MCPServer("prozessdaten")


def antwort(fn):
    """Ergebnis als kompaktes JSON (spart Kontext); erwartbare Fehler als ToolError, damit die
    Meldung (z. B. 'nicht gefunden, mit liste_messstellen suchen') beim Sprachmodell ankommt."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return json.dumps(fn(*args, **kwargs), ensure_ascii=False, separators=(",", ":"))
        except (ValueError, RuntimeError) as error:
            raise ToolError(str(error)) from error

    return wrapper


@mcp.tool()
@antwort
def liste_messstellen(suche: str = ""):
    """List the measuring points (Messstellen) of the plant with name, unit, description, data type
    and normal range. Optional 'suche' filters by ID, name or description (substring).
    Call this first to find the right measuring point for a question."""
    return prozess_queries.liste_messstellen(suche)


@mcp.tool()
@antwort
def aktuelle_werte(messstellen: list[str] = []):  # noqa: B006 (wird nicht verändert)
    """Current (latest) value of measuring points with timestamp, age and OPC UA quality.
    'messstellen': list of IDs or names; empty list = all measuring points."""
    return prozess_queries.aktuelle_werte(messstellen)


@mcp.tool()
@antwort
def verlauf(messstelle: str, von: str = "-1h", bis: str = "jetzt", raster: str = ""):
    """Time series of one measuring point, reduced to a coarse grid (mean/min/max per window).
    'von'/'bis': 'jetzt', relative like '-2h' or '-30min', a time '14:30' or a date
    '2026-11-18 12:00' (local time). 'raster': window size like '1min', '15min', '1h';
    empty = automatic (about 60 points)."""
    return prozess_queries.verlauf(messstelle, von, bis, raster)


@mcp.tool()
@antwort
def statistik(messstelle: str, zeitraum: str = "24h"):
    """Statistics of one measuring point over the last 'zeitraum' (e.g. '1h', '24h', '7d'):
    min, max (with approximate time), mean, number of values and linear trend.
    For Boolean points: share of time true and number of changes."""
    return prozess_queries.statistik(messstelle, zeitraum)


@mcp.tool()
@antwort
def grenzwert_check():
    """Check all measuring points with a defined normal range and return those whose current
    value is outside of it (with deviation, timestamp and quality)."""
    return prozess_queries.grenzwert_check()


if __name__ == "__main__":
    mcp.run()
