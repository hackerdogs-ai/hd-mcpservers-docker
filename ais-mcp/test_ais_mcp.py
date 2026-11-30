"""Offline tests for ais-mcp: a local websocket server plays AISStream.

Run: pip install -r requirements.txt pytest && pytest -q test_ais_mcp.py
"""

import asyncio
import json
import os

import pytest
import websockets

import mcp_server as srv

POS = {"MessageType": "PositionReport",
       "MetaData": {"MMSI": 538007130, "ShipName": "FRONT ALTAIR  ", "latitude": 25.9, "longitude": 56.6,
                    "time_utc": "2026-11-30 10:00:00.0 +0000 UTC"},
       "Message": {"PositionReport": {"UserID": 538007130, "Latitude": 25.91, "Longitude": 56.61, "Sog": 0.1,
                                      "Cog": 12.0, "TrueHeading": 511, "NavigationalStatus": 1}}}
STATIC = {"MessageType": "ShipStaticData",
          "MetaData": {"MMSI": 538007130, "ShipName": "FRONT ALTAIR", "time_utc": "2026-11-30 10:00:05 +0000 UTC"},
          "Message": {"ShipStaticData": {"UserID": 538007130, "ImoNumber": 9744001, "CallSign": "V7A1234",
                                         "Name": "FRONT ALTAIR@@@@", "Type": 80, "Destination": "FUJAIRAH",
                                         "MaximumStaticDraught": 11.2, "Dimension": {"A": 200, "B": 50, "C": 22, "D": 22},
                                         "Eta": {"Month": 12, "Day": 2, "Hour": 6, "Minute": 0}}}}
OTHER = {**POS, "MetaData": {**POS["MetaData"], "MMSI": 111111111, "ShipName": "OTHER"},
         "Message": {"PositionReport": {**POS["Message"]["PositionReport"], "UserID": 111111111}}}


@pytest.fixture
async def fake_stream(monkeypatch):
    received = []

    async def handler(ws):
        received.append(json.loads(await ws.recv()))
        for m in (OTHER, POS, STATIC):
            await ws.send(json.dumps(m))
        await asyncio.sleep(10)

    async with websockets.serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(srv, "AISSTREAM_URL", f"ws://127.0.0.1:{port}")
        monkeypatch.setenv("AISSTREAM_API_KEY", "test-key")
        yield received


def test_parsing():
    p = srv.parse_message(POS)
    assert p["kind"] == "position" and p["heading_deg"] is None and p["nav_status"] == "at anchor"
    s = srv.parse_message(STATIC)
    assert s["imo"] == "9744001" and s["name"] == "FRONT ALTAIR" and s["ship_type"] == "tanker"
    assert s["length_m"] == 250 and s["eta"] == "12-02 06:00"
    assert srv.classify_vessel_query("IMO 9744001") == ("imo", "9744001")
    assert srv.classify_vessel_query("538007130") == ("mmsi", "538007130")
    assert srv.classify_vessel_query(" front  altair ") == ("name", "FRONT ALTAIR")
    assert srv.parse_area("56.0,25.5,57.0,26.5", 10) == [[[25.5, 56.0], [26.5, 57.0]]]
    assert srv.parse_area("25.9,56.6", 111)[0][0][0] == pytest.approx(24.9, abs=0.01)
    assert srv.parse_area("nowhere", 10) is None


async def test_vessel_position_by_mmsi(fake_stream):
    fn = getattr(srv.vessel_position, "fn", srv.vessel_position)
    out = json.loads(await fn("538007130", listen_s=5))
    assert fake_stream[0]["FiltersShipMMSI"] == ["538007130"] and fake_stream[0]["APIKey"] == "test-key"
    assert out["position"]["lat"] == 25.91
    assert out["facts"]["links"][0]["value"] == "25.9100,56.6100"


async def test_vessel_static_by_name(fake_stream):
    fn = getattr(srv.vessel_static, "fn", srv.vessel_static)
    out = json.loads(await fn("Front Altair", listen_s=5))
    assert out["mmsi"] == "538007130" and out["static"]["imo"] == "9744001"
    assert out["facts"]["attributes"]["destination"] == "FUJAIRAH"


async def test_area_snapshot(fake_stream):
    fn = getattr(srv.area_snapshot, "fn", srv.area_snapshot)
    out = json.loads(await fn("25.9,56.6", radius_km=20, listen_s=5))
    assert out["facts"]["attributes"]["vessels_heard"] == 2
    tanker = next(v for v in out["vessels"] if v["mmsi"] == "538007130")
    assert tanker["ship_type"] == "tanker" and tanker["name"] == "FRONT ALTAIR"


async def test_missing_key(monkeypatch):
    monkeypatch.delenv("AISSTREAM_API_KEY", raising=False)
    fn = getattr(srv.vessel_position, "fn", srv.vessel_position)
    assert "AISSTREAM_API_KEY" in json.loads(await fn("538007130"))["error"]
