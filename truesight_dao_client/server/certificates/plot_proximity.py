# VENDORED - DO NOT EDIT HERE.
# Canonical source: TrueSightDAO/truesight_autopilot  app/tools/plot_proximity.py
#   (synced at 83f8149). Vendored into dao_protocol (2026-12-25) for the certificate's
#   farm line (tree_certificate.py). Keep byte-identical apart from this header.
"""Resolve a tree's plot by GPS proximity, then its farm display name.

A tree row carries Latitude/Longitude but no Plot ID, and the QR tab's
'Linked Plot ID' is left blank by the link writer. Rather than leaving the
certificate unable to name where the tree actually is, derive the plot from
the coordinates: nearest plot by great-circle distance, with a polygon centroid
fallback for plots that carry boundaries but no point.

Distance alone is not enough to call an answer safe -- two plots can straddle a
tree -- so the resolver always reports the runner-up and the margin, and refuses
to claim a match when the nearest two plots are effectively equidistant.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from typing import Any

EARTH_RADIUS_M = 6371000.0

#: Farm slugs that must NOT be auto-prettified. Title-casing 'paulo-la-do-sitio-para'
#: yields 'Paulo La Do Sitio Para', which is not the farm's name. Names here are the
#: ones the DAO uses in partner-facing copy.
FARM_DISPLAY = {
    "paulo-la-do-sitio-para": "La do Sitio (Paulo)",
    "oscar-bahia": "Oscar's Farm",
    "santa-anna-fazenda": "Santa Ana Fazenda",
    "fazenda-cleide": "Fazenda Cleide",
    "fazenda-bom-sucesso": "Fazenda Bom Sucesso",
    "fazenda-dona-rosa": "Fazenda Dona Rosa",
    "fazenda-santa-rosa": "Fazenda Santa Rosa",
    "fazenda-sao-jorge-ba": "Fazenda São Jorge",
    "fazenda-clara-bahia": "Fazenda Clara",
    "fazenda-santa-ana-ba": "Fazenda Santa Ana",
    "raimundo-geniza-para": "Sítio Raimundo & Geniza",
    "cacau-na-veia-pacaje": "Sítio Cacau na Veia",
    "sitio-torres-pacaja-": "Sítio Torres (Pacajá)",
    "sitio-catarinense-pa": "Sítio Catarinense",
    "cristo-rei-pacaje-pa": "Sítio Cristo Rei",
    "rancho-maranta": "Rancho Maranta",
}

#: If the two nearest plots are within this many metres of each other in distance
#: from the tree, the assignment is not defensible and the caller must confirm.
AMBIGUITY_MARGIN_M = 25.0


def _num(text: Any) -> float | None:
    """Pull the first float out of a cell.

    Cells get prose appended by hand ('-52.572044 Registered owner per CEPOTX: ...'),
    so a strict float() raises and a whole column silently drops out.
    """
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    m = re.search(r"-?\d+(?:\.\d+)?", str(text))
    return float(m.group()) if m else None


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, a)))


def _centroid(coords_cell: str) -> tuple[float, float] | None:
    """Average a '[[lon, lat], [lon, lat], ...]' boundary to a single point."""
    pairs = re.findall(
        r"\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]", coords_cell or ""
    )
    if not pairs:
        return None
    lons = [float(a) for a, _ in pairs]
    lats = [float(b) for _, b in pairs]
    return sum(lats) / len(lats), sum(lons) / len(lons)


def load_plots(rows: Iterable[list[str]]) -> list[dict]:
    """Normalise 'SunMint Plots' rows into plot dicts, skipping invalidated plots."""
    out = []
    for r in rows:
        if not r or not str(r[0]).strip():
            continue
        status = (r[4] if len(r) > 4 else "").strip()
        if "invalid" in status.lower():
            continue
        lat = _num(r[13] if len(r) > 13 else "")
        lon = _num(r[14] if len(r) > 14 else "")
        if lat is None or lon is None:
            c = _centroid(r[12] if len(r) > 12 else "")
            if c:
                lat, lon = c
        out.append(
            {
                "plot_id": str(r[0]).strip(),
                "farm_id": (r[1] if len(r) > 1 else "").strip(),
                "plot_name": (r[2] if len(r) > 2 else "").strip(),
                "status": status,
                "lat": lat,
                "lon": lon,
            }
        )
    return out


def farm_display_name(farm_id: str) -> tuple[str, str]:
    """Return (display_name, source) so callers can tell curated from guessed."""
    fid = (farm_id or "").strip()
    if not fid:
        return "", "none"
    if fid in FARM_DISPLAY:
        return FARM_DISPLAY[fid], "curated"
    return " ".join(
        w.capitalize() for w in fid.replace("_", "-").split("-") if w
    ), "derived-from-slug"


def nearest_plot(lat: float, lon: float, plots: list[dict]) -> dict:
    """Find the closest plot and say how confident that is."""
    scored = []
    for p in plots:
        if p["lat"] is None or p["lon"] is None:
            continue
        scored.append((haversine_m(lat, lon, p["lat"], p["lon"]), p))
    scored.sort(key=lambda x: x[0])
    if not scored:
        return {"ok": False, "reason": "no plot carries usable coordinates"}

    dist, best = scored[0]
    runner_up_m = scored[1][0] if len(scored) > 1 else None
    margin = (runner_up_m - dist) if runner_up_m is not None else None
    display, source = farm_display_name(best["farm_id"])
    ambiguous = margin is not None and margin < AMBIGUITY_MARGIN_M

    return {
        "ok": not ambiguous,
        "ambiguous": ambiguous,
        "plot_id": best["plot_id"],
        "plot_name": best["plot_name"],
        "farm_id": best["farm_id"],
        "farm_display": display,
        "farm_display_source": source,
        "distance_m": round(dist, 2),
        "runner_up_plot_id": scored[1][1]["plot_id"] if len(scored) > 1 else None,
        "runner_up_distance_m": round(runner_up_m, 2)
        if runner_up_m is not None
        else None,
        "margin_m": round(margin, 2) if margin is not None else None,
        "reason": (
            f"nearest two plots are within {AMBIGUITY_MARGIN_M:.0f} m of equal distance; "
            "confirm which plot this tree belongs to"
            if ambiguous
            else "nearest plot is clearly closer than the runner-up"
        ),
    }
