"""The ``/mcp`` streamable HTTP endpoint.

Ported from Bambuddy's built-in MCP endpoint (#3818) to run beside Printbuddy
instead of inside it. The rules are the same:

* A request that carries an ``Origin`` header is refused unless it is one of
  ``MCP_ALLOWED_ORIGINS`` (the MCP transport rules).
* Printbuddy's authentication must be enabled: with it off every request is
  refused, since the REST routes would then hand any caller secrets (printer
  access codes, camera and plug URLs) that must not reach a model provider.
* The caller must present a Printbuddy API key, as ``X-API-Key`` or
  ``Authorization: Bearer bb_...``. ``PRINTBUDDY_API_KEY`` stands in for a
  client that sends none.

A tool call is not run in here: it becomes a request to the matching REST
route, sent to Printbuddy with the caller's own key. The route's permission
checks, printer scope and ownership rules apply exactly as they would to the
same request sent by any other client. The key's permissions (from
``/auth/me``) only decide which tools are listed.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import time
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import anyio
import httpx
import mcp_types as types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from printbuddy_mcp.catalog import Catalog, InvalidArguments, RouteTool, check_arguments
from printbuddy_mcp.config import Settings
from printbuddy_mcp.summaries import SUMMARY_TOOLS, SummaryTool

logger = logging.getLogger(__name__)

# Where the caller's key and permissions travel from the HTTP gate to the tool handlers.
_STATE_KEY = "printbuddy_mcp_caller"
# Request headers passed on to the REST route a tool calls.
_FORWARDED_HEADERS = ("accept-language", "x-forwarded-proto", "x-forwarded-host")

_MAX_TEXT = 100_000
_MAX_IMAGE = 5 * 1024 * 1024

INSTRUCTIONS = (
    "Printbuddy manages a fleet of 3D printers from several ecosystems (Bambu Lab, Klipper/Moonraker, "
    "PrusaLink, OctoPrint, Elegoo): live status, the print queue, projects with job plans, the print "
    "archive, the file library and filament inventory. Start with printer_overview, fleet_overview, "
    "queue_overview and project_overview. The other tools are Printbuddy's REST API routes, one tool per "
    "route; the API key in use decides which ones are listed and the routes check it again on every call. "
    "Tools marked destructive act on a physical printer (start, stop, pause, heat, move, G-code, lights, "
    "drying) or change or delete data: confirm with the user before calling them."
)

_INTERNAL_ERROR = "Internal server error. The details are in the printbuddy-mcp log."


class _Unavailable(Exception):
    """The REST call could not be made at all."""


class Caller:
    """Who is calling: their Printbuddy API key and its permissions."""

    def __init__(self, api_key: str, permissions: frozenset[str]):
        self.api_key = api_key
        self.permissions = permissions


class MCPEndpoint:
    """ASGI app serving the MCP endpoint in front of one Printbuddy instance."""

    def __init__(self, settings: Settings, catalog: Catalog, client: httpx.AsyncClient):
        self._settings = settings
        self._catalog = catalog
        self._client = client
        self._summaries: dict[str, SummaryTool] = {tool.name: tool for tool in SUMMARY_TOOLS}
        clash = set(self._summaries) & set(catalog.tools)
        if clash:
            raise ValueError(f"route tools take summary tool names: {sorted(clash)}")
        # Route tools whose route the running Printbuddy no longer has.
        self._missing: frozenset[str] = frozenset()
        self._checked_live_api = False
        self._auth_enabled: tuple[float, bool] | None = None
        self._permissions: dict[str, tuple[float, frozenset[str]]] = {}
        self._server = Server(
            "printbuddy",
            version=settings.version,
            title="Printbuddy",
            instructions=INSTRUCTIONS,
            on_list_tools=self._list_tools,
            on_call_tool=self._call_tool,
        )

    # -- HTTP gate ---------------------------------------------------------

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":  # pragma: no cover - the route is HTTP-only
            return
        try:
            caller = await self._authorize(Headers(scope=scope))
        except HTTPException as exc:
            response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
            await response(scope, receive, send)
            return
        if scope["method"] == "GET":
            # Stateless JSON mode has no server-to-client stream to offer; the
            # transport rules say so with a 405 rather than an idle SSE stream.
            response = JSONResponse(
                {"detail": "Method Not Allowed"}, status_code=405, headers={"Allow": "POST, DELETE"}
            )
            await response(scope, receive, send)
            return
        await self._check_live_api()
        scope.setdefault("state", {})[_STATE_KEY] = caller
        # Stateless and JSON-only: each request is complete in itself, so there
        # is no session to keep and nothing has to run between requests.
        manager = StreamableHTTPSessionManager(self._server, json_response=True, stateless=True)
        async with manager.run():
            await manager.handle_request(scope, receive, send)

    async def _authorize(self, headers: Headers) -> Caller:
        """The caller's key and permissions.

        Raises 403 for a foreign Origin or while Printbuddy's auth is off,
        401/403 as Printbuddy does for a missing, invalid or unusable key, and
        503 when Printbuddy cannot be reached.
        """
        try:
            return await self._check(headers)
        except HTTPException:
            raise
        except Exception as exc:  # the gate could not run -> 503, request refused
            logger.error("MCP request refused: the gate could not be checked: %s", exc, exc_info=exc)
            raise HTTPException(status_code=503, detail="Service temporarily unavailable") from exc

    async def _check(self, headers: Headers) -> Caller:
        origin = headers.get("origin")
        if origin is not None and not origin_allowed(origin, self._settings.allowed_origins):
            raise HTTPException(status_code=403, detail="Origin not allowed")
        if not await self._is_auth_enabled():
            # With auth off the REST routes hand every caller secrets (printer
            # access codes, camera and plug URLs) that must not reach a model
            # provider, and nothing would limit what an assistant may do.
            raise HTTPException(
                status_code=403, detail="The MCP endpoint needs Printbuddy authentication to be enabled"
            )
        api_key = api_key_from_headers(headers) or self._settings.default_api_key
        if not api_key:
            raise HTTPException(
                status_code=401,
                detail="API key required. Provide 'X-API-Key' header or 'Authorization: Bearer <key>'",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return Caller(api_key, await self._key_permissions(api_key))

    async def _is_auth_enabled(self) -> bool:
        now = time.monotonic()
        if self._auth_enabled and now - self._auth_enabled[0] < self._settings.auth_cache_seconds:
            return self._auth_enabled[1]
        response = await self._client.get("/api/v1/auth/status")
        response.raise_for_status()
        enabled = bool(response.json().get("auth_enabled"))
        self._auth_enabled = (now, enabled)
        return enabled

    async def _key_permissions(self, api_key: str) -> frozenset[str]:
        """The permissions Printbuddy says ``api_key`` can exercise."""
        cache_key = hashlib.sha256(api_key.encode()).hexdigest()
        now = time.monotonic()
        cached = self._permissions.get(cache_key)
        if cached and now - cached[0] < self._settings.auth_cache_seconds:
            return cached[1]
        response = await self._client.get("/api/v1/auth/me", headers={"X-API-Key": api_key})
        if response.status_code in (401, 403):
            raise HTTPException(
                status_code=response.status_code, detail=_detail(response), headers={"WWW-Authenticate": "Bearer"}
            )
        response.raise_for_status()
        permissions = frozenset(response.json().get("permissions") or ())
        # Expired entries go when the cache is written; it holds one per key in use.
        self._permissions = {
            k: v for k, v in self._permissions.items() if now - v[0] < self._settings.auth_cache_seconds
        }
        self._permissions[cache_key] = (now, permissions)
        return permissions

    async def _check_live_api(self) -> None:
        """Hide tools whose route the running Printbuddy does not have.

        The catalog belongs to the Printbuddy release the image was built for.
        Checked once, against the live OpenAPI document; a failure to read it
        leaves every tool listed and is retried on the next request.
        """
        if self._checked_live_api:
            return
        try:
            response = await self._client.get("/openapi.json")
            response.raise_for_status()
            spec = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Could not read Printbuddy's OpenAPI document to check the tool catalog: %s", exc)
            return
        self._checked_live_api = True
        live = {
            (method.upper(), path) for path, operations in (spec.get("paths") or {}).items() for method in operations
        }
        missing = frozenset(name for name, tool in self._catalog.tools.items() if tool.operation not in live)
        self._missing = missing
        live_version = (spec.get("info") or {}).get("version")
        if live_version and live_version != self._catalog.printbuddy_version:
            logger.warning(
                "Printbuddy %s is running; the tool catalog was built for %s. Rebuild printbuddy-mcp for it.",
                live_version,
                self._catalog.printbuddy_version,
            )
        if missing:
            logger.warning(
                "%d tool(s) hidden: their routes are not in the running Printbuddy: %s",
                len(missing),
                ", ".join(sorted(missing)[:20]) + (" ..." if len(missing) > 20 else ""),
            )

    # -- MCP handlers ------------------------------------------------------

    def route_tools(self) -> dict[str, RouteTool]:
        return {name: tool for name, tool in self._catalog.tools.items() if name not in self._missing}

    def tools_for(self, permissions: frozenset[str] | None) -> list[types.Tool]:
        """Every tool a caller with ``permissions`` gets listed, summaries first."""
        tools: list[SummaryTool | RouteTool] = [*self._summaries.values(), *self.route_tools().values()]
        return [
            types.Tool(
                name=tool.name,
                title=tool.title,
                description=tool.description,
                input_schema=tool.input_schema,
                annotations=tool.annotations,
            )
            for tool in tools
            if tool.visible_to(permissions)
        ]

    async def _list_tools(
        self, ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        caller = _caller(ctx)
        return types.ListToolsResult(tools=self.tools_for(caller.permissions if caller else frozenset()))

    async def _call_tool(
        self, ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        caller = _caller(ctx)
        if caller is None:
            # Every request passes the gate first; a handler reached any other
            # way gets nothing rather than everything.
            return _error(f"Unknown tool: {params.name}")
        arguments = params.arguments or {}
        rest = RestCaller(self._client, self._catalog, caller.api_key, _forwarded_headers(ctx))
        try:
            with anyio.fail_after(self._settings.call_timeout):
                summary = self._summaries.get(params.name)
                if summary is not None and summary.visible_to(caller.permissions):
                    return await summary.run(rest, arguments)
                tool = self.route_tools().get(params.name)
                if tool is None or not tool.visible_to(caller.permissions):
                    return _error(f"Unknown tool: {params.name}")
                return await rest.call_tool(tool, arguments)
        except _Unavailable as exc:
            return _error(str(exc))
        except InvalidArguments as exc:
            return _error(f"Invalid arguments: {exc}")
        except TimeoutError:
            logger.warning("MCP tool %s stopped after %s seconds", params.name, self._settings.call_timeout)
            return _error(f"The call did not finish within {self._settings.call_timeout:g} seconds and was stopped.")
        except Exception:
            logger.exception("MCP tool %s failed", params.name)
            return _error(_INTERNAL_ERROR)


def api_key_from_headers(headers: Headers) -> str | None:
    """The API key a request carries, as ``X-API-Key`` or ``Authorization: Bearer bb_...``."""
    x_api_key = (headers.get("x-api-key") or "").strip()
    if x_api_key:
        return x_api_key
    scheme, _, token = headers.get("authorization", "").partition(" ")
    token = token.strip()
    if scheme.lower() == "bearer" and token.startswith("bb_"):
        return token
    return None


def _request_scope(ctx: ServerRequestContext[Any]) -> Scope:
    request = ctx.request
    return getattr(request, "scope", None) or {}


def _caller(ctx: ServerRequestContext[Any]) -> Caller | None:
    state = _request_scope(ctx).get("state") or {}
    return state.get(_STATE_KEY)


def _forwarded_headers(ctx: ServerRequestContext[Any]) -> dict[str, str]:
    scope = _request_scope(ctx)
    headers = Headers(scope=scope) if scope else Headers()
    return {name: headers[name] for name in _FORWARDED_HEADERS if name in headers}


def origin_allowed(origin: str, allowed_origins: tuple[str, ...]) -> bool:
    """Whether a request's ``Origin`` is one of the configured origins.

    Without any configured origin no browser origin is trusted. Requests made
    by servers (an MCP gateway, a desktop client) send no Origin and are not
    checked here.
    """
    wanted = _origin_of(origin)
    return wanted is not None and any(_origin_of(allowed) == wanted for allowed in allowed_origins)


def _origin_of(url: str) -> str | None:
    """``scheme://host[:port]`` of ``url``, lower-cased, default port left out."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    host = parts.hostname if ":" not in parts.hostname else f"[{parts.hostname}]"
    if port is not None and port != {"http": 80, "https": 443}[parts.scheme]:
        host = f"{host}:{port}"
    return f"{parts.scheme}://{host}"


def _error(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(text=message)], is_error=True)


class RestCaller:
    """Sends requests to Printbuddy's REST API, as the MCP caller."""

    def __init__(self, client: httpx.AsyncClient, catalog: Catalog, api_key: str, headers: dict[str, str]):
        self._client = client
        self._catalog = catalog
        self._headers = {**headers, "X-API-Key": api_key}

    async def request(self, method: str, path: str, *, params: Any = None, json_body: Any = None) -> httpx.Response:
        try:
            kwargs: dict[str, Any] = {"params": params, "headers": self._headers}
            if json_body is not None:
                kwargs["json"] = json_body
            return await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise _Unavailable(f"Request to {method} {path} failed: {exc}") from exc

    async def get_json(self, path: str, params: Any = None) -> Any:
        """GET ``path`` and return its JSON, raising ``_Unavailable`` on an error status."""
        response = await self.request("GET", path, params=params)
        if response.status_code >= 400:
            raise _Unavailable(f"GET {path} returned HTTP {response.status_code}: {_detail(response)}")
        return response.json()

    async def call_tool(self, tool: RouteTool, arguments: dict[str, Any]) -> types.CallToolResult:
        # Clients send null for an argument they leave out.
        arguments = {name: value for name, value in arguments.items() if value is not None}
        check_arguments(tool.input_schema, arguments)
        path = tool.path
        for name in tool.path_params:
            value = str(arguments[name])
            if "/" in value and name not in tool.slash_params:
                raise InvalidArguments(f"path parameter '{name}' may not contain '/'")
            # "." and ".." segments would be resolved away by the URL and so
            # reach a different route than the tool's own.
            if any(part in (".", "..") for part in value.split("/")):
                raise InvalidArguments(f"path parameter '{name}' may not contain '.' or '..' segments")
            safe = "/" if name in tool.slash_params else ""
            path = path.replace("{" + name + "}", quote(value, safe=safe))
        if not self._catalog.routes_to_itself(tool, unquote(path)):
            raise InvalidArguments("the path parameters do not fit this tool's route")
        params = []
        for name in tool.query_params:
            value = arguments.get(name)
            if value is None:
                continue
            values = value if isinstance(value, list) else [value]
            params.extend((name, _query_value(v)) for v in values)
        body = arguments.get(tool.body_arg) if tool.body_arg else None
        response = await self.request(tool.method, path, params=params, json_body=body)
        return to_tool_result(response)


def _query_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict | list):
        return json.dumps(value)
    return str(value)


def _detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:500]
    if isinstance(payload, dict) and "detail" in payload:
        detail = payload["detail"]
        return detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
    return json.dumps(payload, ensure_ascii=False)[:500]


def to_tool_result(response: httpx.Response) -> types.CallToolResult:
    """A REST response as an MCP tool result."""
    if response.status_code >= 400:
        return _error(f"HTTP {response.status_code}: {_detail(response)}")
    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if response.status_code == 204 or not response.content:
        return types.CallToolResult(content=[types.TextContent(text=f"Done (HTTP {response.status_code}).")])
    if content_type.startswith("image/") and len(response.content) <= _MAX_IMAGE:
        data = base64.b64encode(response.content).decode("ascii")
        return types.CallToolResult(content=[types.ImageContent(data=data, mime_type=content_type)])
    if content_type == "application/json" or content_type.endswith("+json"):
        try:
            text = json.dumps(response.json(), ensure_ascii=False, separators=(",", ":"))
        except ValueError:
            text = response.text
    elif content_type.startswith("text/"):
        text = response.text
    else:
        size = len(response.content)
        return types.CallToolResult(
            content=[types.TextContent(text=f"The route returned {size} bytes of {content_type or 'binary data'}.")]
        )
    if len(text) > _MAX_TEXT:
        text = text[:_MAX_TEXT] + f"\n[truncated: {len(text)} characters in all; use the route's filters or paging]"
    return types.CallToolResult(content=[types.TextContent(text=text)])
