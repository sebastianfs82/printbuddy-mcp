from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from printbuddy_mcp.app import create_app
from printbuddy_mcp.catalog import parse_catalog
from printbuddy_mcp.config import Settings

API = "/api/v1"
GOOD_KEY = "bb_good"
READONLY_KEY = "bb_readonly"


def _annotations(title: str, read_only: bool) -> dict[str, Any]:
    if read_only:
        return {"title": title, "read_only_hint": True, "destructive_hint": False, "open_world_hint": False}
    return {
        "title": title,
        "read_only_hint": False,
        "destructive_hint": True,
        "idempotent_hint": False,
        "open_world_hint": False,
    }


def _tool(name: str, method: str, path: str, permission: str, **extra: Any) -> dict[str, Any]:
    path_params = extra.pop("path_params", [])
    query_params = extra.pop("query_params", [])
    body_arg = extra.pop("body_arg", None)
    properties: dict[str, Any] = {p: {"type": "integer"} for p in path_params}
    properties.update({q: {"type": "string"} for q in query_params})
    if body_arg:
        properties[body_arg] = {"type": "object"}
    schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    required = [*path_params, *([body_arg] if extra.get("body_required") else [])]
    if required:
        schema["required"] = required
    return {
        "name": name,
        "title": name.replace("_", " ").capitalize(),
        "description": f"{method} {path}",
        "method": method,
        "path": path,
        "input_schema": schema,
        "annotations": _annotations(name, method == "GET"),
        "permissions": [permission],
        "endpoint": f"routes.{name}",
        "path_params": path_params,
        "slash_params": [],
        "query_params": query_params,
        "body_arg": body_arg,
        "body_required": bool(extra.get("body_required")),
    }


CATALOG_DATA: dict[str, Any] = {
    "format": 1,
    "printbuddy_version": "0.2.5.6",
    "api_prefix": API,
    "generated_at": "2026-12-08T00:00:00+00:00",
    "permissions": ["printers:read", "printers:control", "queue:read_all", "projects:read"],
    "tools": [
        _tool("list_printers", "GET", f"{API}/printers/", "printers:read"),
        _tool(
            "get_printer_status",
            "GET",
            f"{API}/printers/{{printer_id}}/status",
            "printers:read",
            path_params=["printer_id"],
        ),
        _tool(
            "stop_print",
            "POST",
            f"{API}/printers/{{printer_id}}/print/stop",
            "printers:control",
            path_params=["printer_id"],
        ),
        _tool("list_queue", "GET", f"{API}/queue/", "queue:read_all", query_params=["status"]),
        _tool(
            "update_printer_fleet_group",
            "PUT",
            f"{API}/printer-fleet-groups/{{group_id}}",
            "printers:control",
            path_params=["group_id"],
            body_arg="body",
            body_required=True,
        ),
        _tool("gone_route", "GET", f"{API}/gone", "printers:read"),
    ],
    "routes": [
        {"regex": f"^{API}/printers/$", "methods": ["GET", "HEAD"], "endpoint": "routes.list_printers"},
        {
            "regex": f"^{API}/printers/(?P<printer_id>[^/]+)/status$",
            "methods": ["GET", "HEAD"],
            "endpoint": "routes.get_printer_status",
        },
        {
            "regex": f"^{API}/printers/(?P<printer_id>[^/]+)/print/stop$",
            "methods": ["POST"],
            "endpoint": "routes.stop_print",
        },
        {"regex": f"^{API}/queue/$", "methods": ["GET", "HEAD"], "endpoint": "routes.list_queue"},
        {
            "regex": f"^{API}/printer-fleet-groups/(?P<group_id>[^/]+)$",
            "methods": ["PUT"],
            "endpoint": "routes.update_printer_fleet_group",
        },
        {"regex": f"^{API}/gone$", "methods": ["GET"], "endpoint": "routes.gone_route"},
    ],
}

PRINTERS = [
    {"id": 1, "name": "X1C", "model": "X1C", "provider": "bambu", "is_active": True, "location": "Lab"},
    {"id": 2, "name": "Voron", "model": "Voron 2.4", "provider": "klipper", "is_active": True},
    {"id": 3, "name": "MK4", "model": "MK4", "provider": "prusalink", "is_active": True},
]

STATUSES = {
    1: {
        "connected": True,
        "state": "RUNNING",
        "subtask_name": "Benchy",
        "progress": 42,
        "remaining_time": 30,
        "layer_num": 10,
        "total_layers": 100,
        "temperatures": {"nozzle": 220, "bed": 60, "unused": 1},
        "ams": [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF", "remain": 80}, {"id": 1}]}],
        "hms_errors": [],
    },
    2: {
        "connected": True,
        "state": "IDLE",
        "awaiting_plate_clear": True,
        "chamber_light_supported": True,
        "chamber_light": False,
        "tool_slots": [
            {"id": 0, "extruder": "extruder", "nozzle_diameter": "0.4", "active": True, "filament_present": True},
            {"id": 1, "extruder": "extruder1", "nozzle_diameter": "0.6", "active": False, "filament_present": False},
        ],
    },
    3: {"connected": False, "state": None},
}

FLEET_GROUPS = [{"id": 7, "name": "Farm A", "sort_order": 0, "printer_ids": [1, 2]}]

PROJECTS = [
    {"id": 11, "name": "Chess set", "status": "active", "priority": "high", "plan_total_plates": 4},
    {"id": 12, "name": "Spare parts", "status": "active", "priority": "normal", "plan_total_plates": 0},
]

PLAN_SUMMARY = {
    "total_plates": 4,
    "completed_plates": 1,
    "printing_plates": 1,
    "queued_plates": 0,
    "failed_plates": 0,
    "remaining_plates": 2,
    "progress_percent": 25.0,
    "remaining_print_time_seconds": 7200,
    "remaining_filament_grams": 120.0,
    "unestimated_items": 0,
    "materials": [{"type": "PLA", "color": "#000000", "color_name": "Black", "remaining_grams": 120.0}],
}


class FakePrintbuddy:
    """Enough of Printbuddy's REST API for the sidecar."""

    def __init__(self) -> None:
        self.auth_enabled = True
        self.requests: list[httpx.Request] = []
        self.openapi_paths = {
            f"{API}/printers/": {"get": {}},
            f"{API}/printers/{{printer_id}}/status": {"get": {}},
            f"{API}/printers/{{printer_id}}/print/stop": {"post": {}},
            f"{API}/queue/": {"get": {}},
            f"{API}/printer-fleet-groups/{{group_id}}": {"put": {}},
        }
        self.keys = {
            GOOD_KEY: ["printers:read", "printers:control", "queue:read_all", "projects:read"],
            READONLY_KEY: ["printers:read"],
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        key = request.headers.get("x-api-key")
        if path == f"{API}/auth/status":
            return httpx.Response(200, json={"auth_enabled": self.auth_enabled, "requires_setup": False})
        if path == "/openapi.json":
            return httpx.Response(200, json={"info": {"version": "0.2.5.6"}, "paths": self.openapi_paths})
        if path == "/health":
            return httpx.Response(200, json={"status": "healthy"})
        if key not in self.keys:
            return httpx.Response(401, json={"detail": "Invalid API key"})
        if path == f"{API}/auth/me":
            return httpx.Response(200, json={"id": 1, "username": "me", "permissions": self.keys[key]})
        if path == f"{API}/printers/":
            return httpx.Response(200, json=PRINTERS)
        if path.startswith(f"{API}/printers/") and path.endswith("/status"):
            printer_id = int(path.split("/")[4])
            return httpx.Response(200, json={"id": printer_id, **STATUSES[printer_id]})
        if path.endswith("/print/stop") and request.method == "POST":
            if "printers:control" not in self.keys[key]:
                return httpx.Response(403, json={"detail": "Missing permission printers:control"})
            return httpx.Response(200, json={"success": True})
        if path == f"{API}/printer-fleet-groups/":
            return httpx.Response(200, json=FLEET_GROUPS)
        if path.startswith(f"{API}/printer-fleet-groups/") and request.method == "PUT":
            return httpx.Response(200, json={"id": 7, **json.loads(request.content)})
        if path == f"{API}/queue/":
            items = [
                {"id": 1, "status": "pending", "archive_name": "Benchy", "printer_id": 1, "position": 1},
                {"id": 2, "status": "printing", "library_file_name": "Cube", "printer_id": 2, "position": 2},
            ]
            return httpx.Response(200, json=items)
        if path == f"{API}/projects/":
            return httpx.Response(200, json=PROJECTS)
        if path == f"{API}/projects/11":
            return httpx.Response(200, json=PROJECTS[0])
        if path == f"{API}/projects/11/plan/summary":
            return httpx.Response(200, json=PLAN_SUMMARY)
        if path == f"{API}/projects/11/plan":
            item = {
                "id": 5,
                "name": "King",
                "quantity": 2,
                "library_file_name": "king.3mf",
                "is_sliced": True,
                "printer_name": "X1C",
                "progress": {"completed": 1, "printing": 1, "queued": 0, "failed": 0, "remaining": 0},
            }
            return httpx.Response(200, json=[item])
        return httpx.Response(404, json={"detail": "Not Found"})


@pytest.fixture
def fake() -> FakePrintbuddy:
    return FakePrintbuddy()


@pytest.fixture
def settings() -> Settings:
    return Settings(printbuddy_url="http://printbuddy:8000", allowed_origins=("https://printbuddy.example.com",))


@pytest.fixture
def make_client(fake: FakePrintbuddy, settings: Settings) -> Callable[..., httpx.AsyncClient]:
    def make(settings_override: Settings | None = None) -> httpx.AsyncClient:
        app = create_app(
            settings_override or settings,
            catalog=parse_catalog(CATALOG_DATA),
            transport=httpx.MockTransport(fake.handler),
        )
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mcp")

    return make


class MCP:
    """A minimal JSON-RPC client for the stateless JSON endpoint."""

    def __init__(self, client: httpx.AsyncClient, key: str | None = GOOD_KEY, headers: dict[str, str] | None = None):
        self.client = client
        self.headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        if key:
            self.headers["X-API-Key"] = key
        self.headers.update(headers or {})
        self._id = 0

    async def post(self, method: str, params: dict[str, Any] | None = None) -> httpx.Response:
        self._id += 1
        message = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}}
        return await self.client.post("/mcp", json=message, headers=self.headers)

    async def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        response = await self.post(method, params)
        assert response.status_code == 200, response.text
        payload = response.json()
        assert "error" not in payload, payload
        return payload["result"]

    async def tools(self) -> dict[str, dict[str, Any]]:
        result = await self.rpc("tools/list")
        return {tool["name"]: tool for tool in result["tools"]}

    async def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self.rpc("tools/call", {"name": name, "arguments": arguments or {}})


def text_of(result: dict[str, Any]) -> str:
    return result["content"][0]["text"]
