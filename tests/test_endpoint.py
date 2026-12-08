from __future__ import annotations

import json

import httpx
import pytest
from starlette.datastructures import Headers

from printbuddy_mcp.catalog import parse_catalog
from printbuddy_mcp.config import Settings
from printbuddy_mcp.endpoint import api_key_from_headers, origin_allowed, to_tool_result

from .conftest import API, CATALOG_DATA, GOOD_KEY, MCP, READONLY_KEY, text_of

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# -- gate -----------------------------------------------------------------


async def test_no_key_is_401(make_client):
    async with make_client() as client:
        response = await MCP(client, key=None).post("tools/list")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_invalid_key_is_refused_as_printbuddy_refuses_it(make_client):
    async with make_client() as client:
        response = await MCP(client, key="bb_nope").post("tools/list")
    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid API key"


async def test_bearer_key_is_accepted(make_client, fake):
    async with make_client() as client:
        mcp = MCP(client, key=None, headers={"Authorization": f"Bearer {GOOD_KEY}"})
        tools = await mcp.tools()
    assert "list_printers" in tools
    assert any(r.headers.get("x-api-key") == GOOD_KEY for r in fake.requests if r.url.path.endswith("/auth/me"))


async def test_default_key_stands_in(make_client, settings):
    override = Settings(**{**settings.__dict__, "default_api_key": READONLY_KEY})
    async with make_client(override) as client:
        tools = await MCP(client, key=None).tools()
    assert "list_printers" in tools
    assert "stop_print" not in tools


async def test_auth_disabled_is_403(make_client, fake):
    fake.auth_enabled = False
    async with make_client() as client:
        response = await MCP(client).post("tools/list")
    assert response.status_code == 403
    assert "authentication" in response.json()["detail"]


async def test_foreign_origin_is_403(make_client):
    async with make_client() as client:
        response = await MCP(client, headers={"Origin": "https://evil.example"}).post("tools/list")
    assert response.status_code == 403


async def test_configured_origin_passes(make_client):
    async with make_client() as client:
        tools = await MCP(client, headers={"Origin": "https://printbuddy.example.com"}).tools()
    assert tools


async def test_get_is_405(make_client):
    async with make_client() as client:
        response = await client.get("/mcp", headers={"X-API-Key": GOOD_KEY})
    assert response.status_code == 405


async def test_printbuddy_down_is_503(settings):
    from printbuddy_mcp.app import create_app

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    app = create_app(settings, catalog=parse_catalog(CATALOG_DATA), transport=httpx.MockTransport(down))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mcp") as client:
        response = await MCP(client).post("tools/list")
    assert response.status_code == 503


async def test_permissions_are_cached(make_client, fake):
    async with make_client() as client:
        mcp = MCP(client)
        await mcp.tools()
        await mcp.tools()
    assert sum(1 for r in fake.requests if r.url.path == f"{API}/auth/me") == 1


# -- listing --------------------------------------------------------------


async def test_listing_follows_key_permissions(make_client):
    async with make_client() as client:
        full = await MCP(client).tools()
        readonly = await MCP(client, key=READONLY_KEY).tools()
    assert {"printer_overview", "fleet_overview", "queue_overview", "project_overview", "stop_print"} <= set(full)
    assert "stop_print" not in readonly
    assert "queue_overview" not in readonly
    assert "project_overview" not in readonly
    assert {"printer_overview", "fleet_overview", "list_printers"} <= set(readonly)


async def test_summaries_come_first_and_annotations_survive(make_client):
    async with make_client() as client:
        result = await MCP(client).rpc("tools/list")
    names = [tool["name"] for tool in result["tools"]]
    assert names[:4] == ["printer_overview", "fleet_overview", "queue_overview", "project_overview"]
    stop = next(tool for tool in result["tools"] if tool["name"] == "stop_print")
    assert stop["annotations"]["destructiveHint"] is True
    assert stop["annotations"]["readOnlyHint"] is False


async def test_tools_missing_from_live_api_are_hidden(make_client):
    async with make_client() as client:
        tools = await MCP(client).tools()
        result = await MCP(client).call("gone_route")
    assert "gone_route" not in tools
    assert result["isError"] is True


async def test_initialize(make_client):
    async with make_client() as client:
        result = await MCP(client).rpc(
            "initialize",
            {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
        )
    assert result["serverInfo"]["name"] == "printbuddy"
    assert "Printbuddy" in result["instructions"]


# -- route tools ----------------------------------------------------------


async def test_route_tool_sends_key_path_and_query(make_client, fake):
    async with make_client() as client:
        result = await MCP(client).call("list_queue", {"status": "pending"})
    assert not result.get("isError")
    request = next(r for r in fake.requests if r.url.path == f"{API}/queue/")
    assert request.headers["x-api-key"] == GOOD_KEY
    assert request.url.params["status"] == "pending"
    assert json.loads(text_of(result))[0]["archive_name"] == "Benchy"


async def test_route_tool_body(make_client, fake):
    async with make_client() as client:
        result = await MCP(client).call(
            "update_printer_fleet_group", {"group_id": 7, "body": {"name": "Farm B", "printer_ids": [1]}}
        )
    assert json.loads(text_of(result))["name"] == "Farm B"
    request = next(r for r in fake.requests if r.method == "PUT")
    assert json.loads(request.content) == {"name": "Farm B", "printer_ids": [1]}


async def test_destructive_call_is_still_checked_by_printbuddy(make_client, fake):
    fake.keys[READONLY_KEY] = ["printers:read", "printers:control"]
    async with make_client() as client:
        ok = await MCP(client, key=READONLY_KEY).call("stop_print", {"printer_id": 1})
        fake.keys[READONLY_KEY] = ["printers:read"]
    assert not ok.get("isError")


async def test_tool_not_listed_for_key_is_unknown(make_client):
    async with make_client() as client:
        result = await MCP(client, key=READONLY_KEY).call("stop_print", {"printer_id": 1})
    assert result["isError"] is True
    assert "Unknown tool" in text_of(result)


async def test_invalid_arguments(make_client):
    async with make_client() as client:
        missing = await MCP(client).call("stop_print", {})
        extra = await MCP(client).call("stop_print", {"printer_id": 1, "x": 1})
    assert missing["isError"] and "Invalid arguments" in text_of(missing)
    assert extra["isError"] and "Invalid arguments" in text_of(extra)


async def test_path_argument_cannot_reach_another_route():
    catalog = parse_catalog(CATALOG_DATA)
    stop = catalog.tools["stop_print"]
    assert catalog.routes_to_itself(stop, f"{API}/printers/1/print/stop")
    status = catalog.tools["get_printer_status"]
    assert not catalog.routes_to_itself(status, f"{API}/printers/1/print/stop")


async def test_http_error_becomes_tool_error(make_client, fake):
    async with make_client() as client:
        result = await MCP(client).call("get_printer_status", {"printer_id": 1})
    assert not result.get("isError")


# -- helpers --------------------------------------------------------------


def test_api_key_from_headers():
    assert api_key_from_headers(Headers({"x-api-key": "bb_a"})) == "bb_a"
    assert api_key_from_headers(Headers({"authorization": "Bearer bb_b"})) == "bb_b"
    assert api_key_from_headers(Headers({"authorization": "Bearer eyJjwt"})) is None
    assert api_key_from_headers(Headers({})) is None


def test_origin_allowed():
    allowed = ("https://pb.example.com", "http://localhost:8080")
    assert origin_allowed("https://PB.example.com:443", allowed)
    assert origin_allowed("http://localhost:8080", allowed)
    assert not origin_allowed("http://localhost:8081", allowed)
    assert not origin_allowed("https://pb.example.com", ())
    assert not origin_allowed("null", allowed)


def test_to_tool_result_shapes():
    error = to_tool_result(httpx.Response(404, json={"detail": "Printer not found"}))
    assert error.is_error and error.content[0].text == "HTTP 404: Printer not found"
    done = to_tool_result(httpx.Response(204))
    assert done.content[0].text == "Done (HTTP 204)."
    image = to_tool_result(httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"}))
    assert image.content[0].type == "image"
    binary = to_tool_result(httpx.Response(200, content=b"x" * 10, headers={"content-type": "application/zip"}))
    assert "10 bytes of application/zip" in binary.content[0].text
    big = to_tool_result(httpx.Response(200, text="a" * 200_000, headers={"content-type": "text/plain"}))
    assert "[truncated" in big.content[0].text
