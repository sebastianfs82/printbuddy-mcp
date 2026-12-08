from __future__ import annotations

import json

import pytest

from .conftest import MCP, text_of

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def _call(make_client, name, arguments=None):
    async with make_client() as client:
        result = await MCP(client).call(name, arguments)
    assert not result.get("isError"), result
    assert result["structuredContent"] == json.loads(text_of(result))
    return result["structuredContent"]


async def test_printer_overview(make_client):
    data = await _call(make_client, "printer_overview")
    assert data["printer_count"] == 3
    assert data["providers"] == {"bambu": 1, "klipper": 1, "prusalink": 1}
    x1c, voron, mk4 = data["printers"]
    assert x1c["fleet_groups"] == ["Farm A"]
    assert x1c["job"] == "Benchy" and x1c["layer"] == "10/100"
    assert x1c["temperatures"] == {"nozzle": 220, "bed": 60}
    assert x1c["filament"] == [{"ams": 0, "slot": 0, "type": "PLA", "color": "FF0000FF", "remain_percent": 80}]
    assert voron["provider"] == "klipper"
    assert voron["awaiting_plate_clear"] is True
    assert voron["chamber_light"] is False
    assert voron["tools"][0] == {"tool": 0, "active": True, "nozzle_diameter": "0.4", "filament_present": True}
    assert mk4["connected"] is False and "fleet_groups" not in mk4


async def test_printer_overview_filters(make_client):
    by_provider = await _call(make_client, "printer_overview", {"provider": "klipper"})
    assert [p["name"] for p in by_provider["printers"]] == ["Voron"]
    by_group = await _call(make_client, "printer_overview", {"fleet_group_id": 7})
    assert [p["name"] for p in by_group["printers"]] == ["X1C", "Voron"]
    one = await _call(make_client, "printer_overview", {"printer_id": 3})
    assert one["printer_count"] == 1


async def test_fleet_overview(make_client):
    data = await _call(make_client, "fleet_overview")
    farm, rest = data["groups"]
    assert farm["name"] == "Farm A" and farm["printer_count"] == 2
    assert farm["printing"] == [
        {"printer_id": 1, "printer": "X1C", "job": "Benchy", "progress_percent": 42, "remaining_minutes": 30}
    ]
    assert farm["needs_attention"] == [{"printer_id": 2, "printer": "Voron", "awaiting_plate_clear": True}]
    assert rest["name"] == "(no fleet group)"
    assert rest["needs_attention"] == [{"printer_id": 3, "printer": "MK4", "offline": True}]


async def test_queue_overview(make_client):
    data = await _call(make_client, "queue_overview", {"limit": 1})
    assert data["total"] == 2
    assert data["by_status"] == {"pending": 1, "printing": 1}
    assert data["items"] == [{"id": 1, "name": "Benchy", "status": "pending", "printer_id": 1, "position": 1}]
    assert data["truncated"] is True


async def test_project_overview_list(make_client):
    data = await _call(make_client, "project_overview")
    chess, spares = data["projects"]
    assert chess["priority"] == "high"
    assert chess["plan"]["remaining_plates"] == 2
    assert chess["plan"]["materials_remaining"] == [{"type": "PLA", "color": "Black", "remaining_grams": 120.0}]
    assert "plan" not in spares and "priority" not in spares


async def test_project_overview_one(make_client):
    data = await _call(make_client, "project_overview", {"project_id": 11})
    assert data["name"] == "Chess set"
    assert data["plan"]["progress_percent"] == 25.0
    assert data["plan_items"] == [
        {
            "id": 5,
            "name": "King",
            "file": "king.3mf",
            "sliced": True,
            "quantity": 2,
            "printer": "X1C",
            "completed": 1,
            "printing": 1,
            "remaining": 0,
        }
    ]


async def test_summary_rejects_bad_arguments(make_client):
    async with make_client() as client:
        result = await MCP(client).call("queue_overview", {"status": ["bogus"]})
    assert result["isError"] is True
