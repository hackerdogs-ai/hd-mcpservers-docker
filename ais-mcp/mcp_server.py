#!/usr/bin/env python3
"""AIS MCP Server — live ship positions from AISStream.io.

AISStream is a free websocket feed of terrestrial AIS messages. It has no
REST "look up a ship" endpoint, so every tool here opens a short
subscription, listens for up to ``listen_s`` seconds, and returns what it
heard. Requires AISSTREAM_API_KEY (free at https://aisstream.io).

Tools:
  vessel_position  latest position, speed and course of a vessel (MMSI best)
  vessel_static    name, IMO, call sign, type, size, destination of a vessel
  area_snapshot    vessels broadcasting inside an area right now

Every result also carries a ``facts`` block ({attributes, links}) so OSINT
engines such as SLOSINT can ingest it without a custom parser.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import sys
import time
from typing import Any

from fastmcp import FastMCP

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s", stream=sys.stderr)
logger = logging.getLogger("ais-mcp")

MCP_TRANSPORT = os.environ.get("MCP_TRANSPORT", "stdio")
MCP_PORT = int(os.environ.get("MCP_PORT", "8713"))
AISSTREAM_URL = os.environ.get("AISSTREAM_URL", "wss://stream.aisstream.io/v0/stream")
MAX_LISTEN_S = int(os.environ.get("AIS_MAX_LISTEN_S", "90"))
# Global name/IMO searches read the whole worldwide stream; cap how many
# messages one call may process so a busy stream cannot pin the CPU.
MAX_MESSAGES = int(os.environ.get("AIS_MAX_MESSAGES", "200000"))

mcp = FastMCP(
    "AIS MCP Server",
    instructions=(
        "Live AIS ship positions and static data from AISStream.io. Pass an MMSI (9 digits) for fast, "
        "reliable answers; an IMO number or ship name requires listening to the global stream and only "
        "finds ships that broadcast static data during the listening window. Requires AISSTREAM_API_KEY."
    ),
)

NAV_STATUS = {
    0: "under way using engine", 1: "at anchor", 2: "not under command", 3: "restricted manoeuvrability",
    4: "constrained by draught", 5: "moored", 6: "aground", 7: "engaged in fishing", 8: "under way sailing",
    14: "AIS-SART active", 15: "undefined",
}


def ship_type_label(code: Any) -> str | None:
    """ITU-R M.1371 ship type code -> coarse label."""
    try:
        c = int(code)
    except (TypeError, ValueError):
        return None
    if c == 30:
        return "fishing"
    if c in (31, 32):
        return "towing"
    if c == 35:
        return "military operations"
    if c == 36:
        return "sailing"
    if c == 37:
        return "pleasure craft"
    if c == 51:
        return "search and rescue"
    if c == 55:
        return "law enforcement"
    ranges = [(20, 29, "wing in ground"), (40, 49, "high-speed craft"), (50, 59, "special craft"),
              (60, 69, "passenger"), (70, 79, "cargo"), (80, 89, "tanker"), (90, 99, "other")]
    return next((label for lo, hi, label in ranges if lo <= c <= hi), None)


# ---------------------------------------------------------------- parsing
_MMSI_RE = re.compile(r"^\d{9}$")
_IMO_RE = re.compile(r"^(?:IMO\s*)?(\d{7})$", re.I)
_NUM = r"[-+]?\d+(?:\.\d+)?"


def classify_vessel_query(vessel: str) -> tuple[str, str]:
    """-> ("mmsi" | "imo" | "name", normalized value)."""
    v = (vessel or "").strip()
    if _MMSI_RE.match(v):
        return "mmsi", v
    m = _IMO_RE.match(v)
    if m:
        return "imo", m.group(1)
    return "name", re.sub(r"\s+", " ", v).upper()


def parse_area(area: str, radius_km: float) -> list[list[list[float]]] | None:
    """'lat,lon' (+radius) or 'west,south,east,north' -> AISStream BoundingBoxes
    ([[[lat1, lon1], [lat2, lon2]]])."""
    nums = re.findall(_NUM, area or "")
    if len(nums) == 4:
        w, s, e, n = (float(x) for x in nums)
        if -90 <= s < n <= 90:
            return [[[s, w], [n, e]]]
        return None
    if len(nums) >= 2:
        lat, lon = float(nums[0]), float(nums[1])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return None
        r = max(1.0, min(float(radius_km), 200.0))
        dlat = r / 111.0
        dlon = r / (111.0 * max(0.05, math.cos(math.radians(lat))))
        return [[[max(-90, lat - dlat), max(-180, lon - dlon)], [min(90, lat + dlat), min(180, lon + dlon)]]]
    return None


def _clean(s: Any) -> str | None:
    if s is None:
        return None
    s = str(s).replace("@", " ").strip()
    return re.sub(r"\s+", " ", s) or None


def parse_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """One AISStream message -> flat record, or None if not position/static."""
    mtype = msg.get("MessageType")
    meta = msg.get("MetaData") or msg.get("Metadata") or {}
    body = (msg.get("Message") or {}).get(mtype) or {}
    mmsi = str(meta.get("MMSI") or body.get("UserID") or "").strip()
    if not mmsi:
        return None
    rec: dict[str, Any] = {"mmsi": mmsi, "ship_name": _clean(meta.get("ShipName")),
                           "time_utc": _clean(meta.get("time_utc")), "message_type": mtype}
    if mtype in ("PositionReport", "StandardClassBPositionReport", "ExtendedClassBPositionReport"):
        lat = body.get("Latitude", meta.get("latitude"))
        lon = body.get("Longitude", meta.get("longitude"))
        if lat is None or lon is None or abs(float(lat)) > 90 or abs(float(lon)) > 180:
            return None
        heading = body.get("TrueHeading")
        rec.update({"kind": "position", "lat": round(float(lat), 5), "lon": round(float(lon), 5),
                    "sog_knots": body.get("Sog"), "cog_deg": body.get("Cog"),
                    "heading_deg": heading if heading not in (None, 511) else None,
                    "nav_status": NAV_STATUS.get(body.get("NavigationalStatus"))})
        return rec
    if mtype == "ShipStaticData":
        dim = body.get("Dimension") or {}
        length = (dim.get("A") or 0) + (dim.get("B") or 0)
        beam = (dim.get("C") or 0) + (dim.get("D") or 0)
        eta = body.get("Eta") or {}
        rec.update({"kind": "static", "imo": str(body.get("ImoNumber") or "") or None,
                    "call_sign": _clean(body.get("CallSign")), "name": _clean(body.get("Name")) or rec["ship_name"],
                    "ship_type_code": body.get("Type"), "ship_type": ship_type_label(body.get("Type")),
                    "destination": _clean(body.get("Destination")),
                    "draught_m": body.get("MaximumStaticDraught"),
                    "length_m": length or None, "beam_m": beam or None,
                    "eta": (f"{eta.get('Month'):02d}-{eta.get('Day'):02d} {eta.get('Hour'):02d}:{eta.get('Minute'):02d}"
                            if all(isinstance(eta.get(k), int) for k in ("Month", "Day", "Hour", "Minute")) else None)})
        if rec["imo"] == "0":
            rec["imo"] = None
        return rec
    return None


def matches(rec: dict[str, Any], kind: str, value: str) -> bool:
    if kind == "mmsi":
        return rec["mmsi"] == value
    if kind == "imo":
        return rec.get("imo") == value
    names = {(rec.get("name") or "").upper(), (rec.get("ship_name") or "").upper()}
    return value in names


# ---------------------------------------------------------------- stream
async def listen(subscription: dict[str, Any], listen_s: float, stop=None) -> tuple[list[dict[str, Any]], int]:
    """Open the AISStream websocket, send the subscription, collect parsed
    records until ``listen_s`` elapses or ``stop(records)`` returns True."""
    import websockets

    records: list[dict[str, Any]] = []
    seen = 0
    deadline = time.monotonic() + listen_s
    async with websockets.connect(AISSTREAM_URL, open_timeout=15, max_size=2 ** 22) as ws:
        await ws.send(json.dumps(subscription))  # must arrive within 3 s of connecting
        while time.monotonic() < deadline and seen < MAX_MESSAGES:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(0.1, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                break
            seen += 1
            try:
                msg = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if isinstance(msg, dict) and msg.get("error"):
                raise RuntimeError(f"AISStream: {msg['error']}")
            rec = parse_message(msg) if isinstance(msg, dict) else None
            if rec:
                records.append(rec)
                if stop and stop(records):
                    break
    return records, seen


def _sub(boxes, msg_types, mmsi: list[str] | None = None) -> dict[str, Any]:
    sub: dict[str, Any] = {"APIKey": os.environ.get("AISSTREAM_API_KEY", ""), "BoundingBoxes": boxes,
                           "FilterMessageTypes": msg_types}
    if mmsi:
        sub["FiltersShipMMSI"] = mmsi
    return sub


GLOBAL = [[[-90.0, -180.0], [90.0, 180.0]]]
POSITION_TYPES = ["PositionReport", "StandardClassBPositionReport", "ExtendedClassBPositionReport"]


def _err(msg: str, **extra: Any) -> str:
    return json.dumps({"error": msg, **extra})


def _listen_s(v: float) -> float:
    return max(5.0, min(float(v or 45), float(MAX_LISTEN_S)))


def _vessel_facts(pos: dict[str, Any] | None, static: dict[str, Any] | None) -> dict[str, Any]:
    attrs: dict[str, Any] = {}
    links: list[dict[str, Any]] = []
    if static:
        attrs.update({k: static.get(k) for k in ("mmsi", "imo", "name", "call_sign", "ship_type", "destination",
                                                  "draught_m", "length_m", "beam_m", "eta")})
    if pos:
        attrs.update({"mmsi": pos["mmsi"], "last_position_utc": pos.get("time_utc"), "sog_knots": pos.get("sog_knots"),
                      "cog_deg": pos.get("cog_deg"), "nav_status": pos.get("nav_status")})
        attrs.setdefault("name", pos.get("ship_name"))
        links.append({"type": "coordinates", "value": f"{pos['lat']:.4f},{pos['lon']:.4f}", "rel": "observed_at",
                      "attributes": {"lat": pos["lat"], "lon": pos["lon"], "at": pos.get("time_utc"), "source": "AIS"}})
    if static and static.get("destination"):
        links.append({"type": "location", "value": static["destination"], "rel": "declared_destination",
                      "attributes": {"eta": static.get("eta"), "source": "AIS"}})
    return {"attributes": {k: v for k, v in attrs.items() if v not in (None, "")}, "links": links}


async def _find(vessel: str, msg_types: list[str], listen_s: float, want: str) -> dict[str, Any]:
    kind, value = classify_vessel_query(vessel)
    if not value:
        return {"error": "vessel is required (MMSI, IMO or ship name)"}
    if kind == "mmsi":
        sub = _sub(GLOBAL, msg_types, [value])
    else:
        # IMO or name only appear in static data: listen to the whole stream.
        sub = _sub(GLOBAL, sorted(set(msg_types) | {"ShipStaticData"}))
    hits: dict[str, dict[str, Any]] = {}
    target: dict[str, str | None] = {"mmsi": value if kind == "mmsi" else None}

    def stop(records: list[dict[str, Any]]) -> bool:
        r = records[-1]
        if target["mmsi"] is None and r["kind"] == "static" and matches(r, kind, value):
            target["mmsi"] = r["mmsi"]
        if target["mmsi"] and r["mmsi"] == target["mmsi"]:
            hits[r["kind"]] = r
        return want in hits and ("static" in hits or want == "static" or kind == "mmsi")

    records, seen = await listen(sub, listen_s, stop)
    return {"query": vessel, "query_type": kind, "mmsi": target["mmsi"], "messages_read": seen,
            "position": hits.get("position"), "static": hits.get("static")}


# ---------------------------------------------------------------- tools
@mcp.tool()
async def vessel_position(vessel: str, listen_s: float = 45) -> str:
    """Latest AIS position of a vessel. `vessel` is an MMSI (9 digits, best),
    an IMO number or an exact ship name. Listens up to `listen_s` seconds
    (max AIS_MAX_LISTEN_S); ships outside terrestrial AIS range, or moored
    ships reporting every few minutes, may not be heard. "Not heard" is not
    evidence that a ship switched its transponder off."""
    if not os.environ.get("AISSTREAM_API_KEY"):
        return _err("AISSTREAM_API_KEY is not set")
    try:
        r = await _find(vessel, POSITION_TYPES, _listen_s(listen_s), "position")
    except Exception as e:
        logger.exception("vessel_position failed")
        return _err(str(e)[:300])
    if r.get("error"):
        return json.dumps(r)
    if not r["position"]:
        r["note"] = (f"No position heard in {int(_listen_s(listen_s))} s. "
                     + ("Give the MMSI for a reliable lookup." if r["query_type"] != "mmsi" else
                        "The ship may be out of terrestrial AIS range, moored (slow reporting) or silent."))
        return json.dumps(r)
    r["facts"] = _vessel_facts(r["position"], r["static"])
    return json.dumps(r)


@mcp.tool()
async def vessel_static(vessel: str, listen_s: float = 60) -> str:
    """Identity data a vessel broadcasts over AIS: name, IMO, call sign, ship
    type, length and beam, draught, destination and ETA. Ships send this every
    6 minutes, so listen at least that long for a reliable answer, or accept
    a partial result."""
    if not os.environ.get("AISSTREAM_API_KEY"):
        return _err("AISSTREAM_API_KEY is not set")
    try:
        r = await _find(vessel, ["ShipStaticData"], _listen_s(listen_s), "static")
    except Exception as e:
        logger.exception("vessel_static failed")
        return _err(str(e)[:300])
    if r.get("error"):
        return json.dumps(r)
    if not r["static"]:
        r["note"] = f"No static data heard in {int(_listen_s(listen_s))} s (ships send it every 6 minutes)."
        return json.dumps(r)
    r["facts"] = _vessel_facts(r.get("position"), r["static"])
    return json.dumps(r)


@mcp.tool()
async def area_snapshot(area: str, radius_km: float = 25, listen_s: float = 30, max_vessels: int = 100) -> str:
    """Vessels broadcasting AIS inside an area now. `area` is 'lat,lon' (with
    `radius_km`, max 200) or 'west,south,east,north'. Returns each vessel's
    latest position, speed and, when heard, name and type."""
    if not os.environ.get("AISSTREAM_API_KEY"):
        return _err("AISSTREAM_API_KEY is not set")
    boxes = parse_area(area, radius_km)
    if not boxes:
        return _err("area must be 'lat,lon' or 'west,south,east,north'")
    try:
        records, seen = await listen(_sub(boxes, POSITION_TYPES + ["ShipStaticData"]), _listen_s(listen_s))
    except Exception as e:
        logger.exception("area_snapshot failed")
        return _err(str(e)[:300])
    vessels: dict[str, dict[str, Any]] = {}
    for r in records:
        v = vessels.setdefault(r["mmsi"], {"mmsi": r["mmsi"]})
        if r["kind"] == "position":
            v.update({k: r.get(k) for k in ("lat", "lon", "sog_knots", "cog_deg", "nav_status", "time_utc")})
            v.setdefault("name", r.get("ship_name"))
        else:
            v.update({k: r.get(k) for k in ("name", "imo", "call_sign", "ship_type", "destination") if r.get(k)})
    rows = [v for v in vessels.values() if v.get("lat") is not None][: max(1, min(int(max_vessels), 500))]
    by_type: dict[str, int] = {}
    for v in rows:
        by_type[v.get("ship_type") or "unknown"] = by_type.get(v.get("ship_type") or "unknown", 0) + 1
    links = [{"type": "vessel", "value": f"{v.get('name') or 'MMSI'} (MMSI {v['mmsi']})", "rel": "present_in_area",
              "attributes": {k: v.get(k) for k in ("mmsi", "imo", "lat", "lon", "sog_knots", "nav_status", "ship_type",
                                                    "destination", "time_utc") if v.get(k) is not None}}
             for v in rows]
    out = {"area": area, "bounding_box": boxes[0], "listen_s": int(_listen_s(listen_s)), "messages_read": seen,
           "vessels": rows,
           "facts": {"attributes": {"vessels_heard": len(rows), "vessels_by_type": by_type,
                                    "stopped_or_anchored": sum(1 for v in rows if (v.get("sog_knots") or 0) < 0.5)},
                     "links": links}}
    return json.dumps(out)


if __name__ == "__main__":
    logger.info("Starting ais-mcp (transport=%s, port=%s)", MCP_TRANSPORT, MCP_PORT)
    if MCP_TRANSPORT == "stdio":
        mcp.run(transport="stdio", show_banner=False)
    else:
        mcp.run(transport="streamable-http", host="0.0.0.0", port=MCP_PORT)
