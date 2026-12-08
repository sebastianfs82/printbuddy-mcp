"""The ASGI application: ``/mcp`` and a health check."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from printbuddy_mcp.catalog import Catalog, load_catalog
from printbuddy_mcp.config import Settings
from printbuddy_mcp.endpoint import MCPEndpoint

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings,
    catalog: Catalog | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Starlette:
    """Build the app. ``transport`` replaces the network in tests."""
    catalog = catalog or load_catalog(settings.catalog_path)
    client = httpx.AsyncClient(
        base_url=settings.printbuddy_url,
        timeout=httpx.Timeout(settings.call_timeout, connect=10.0),
        verify=settings.verify_tls,
        transport=transport,
        headers={"User-Agent": f"printbuddy-mcp/{settings.version}"},
    )
    endpoint = MCPEndpoint(settings, catalog, client)

    async def healthz(request: Request) -> JSONResponse:
        """Liveness, and with ``?ready=1`` whether Printbuddy answers."""
        body = {
            "status": "ok",
            "version": settings.version,
            "catalog": {"printbuddy_version": catalog.printbuddy_version, "tools": len(catalog.tools)},
        }
        if request.query_params.get("ready"):
            try:
                response = await client.get("/health", timeout=5.0)
                body["printbuddy"] = "ok" if response.status_code < 400 else f"HTTP {response.status_code}"
            except httpx.HTTPError as exc:
                body["printbuddy"] = f"unreachable: {exc.__class__.__name__}"
            if body["printbuddy"] != "ok":
                body["status"] = "degraded"
                return JSONResponse(body, status_code=503)
        return JSONResponse(body)

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        logger.info(
            "printbuddy-mcp %s: %d route tools for Printbuddy %s, serving %s, upstream %s",
            settings.version,
            len(catalog.tools),
            catalog.printbuddy_version,
            settings.mcp_path,
            settings.printbuddy_url,
        )
        try:
            yield
        finally:
            await client.aclose()

    app = Starlette(
        routes=[
            Route(settings.mcp_path, endpoint=endpoint, methods=["GET", "POST", "DELETE"]),
            Route("/healthz", endpoint=healthz, methods=["GET"]),
        ],
        lifespan=lifespan,
    )
    app.state.mcp_endpoint = endpoint
    return app
