"""The route tools, as ``catalog/build_catalog.py`` wrote them at build time.

Each tool is one Printbuddy REST route. Which routes are tools, their input
schemas, annotations and the permissions that list them were decided inside
the Printbuddy image the sidecar was built for; here they are only loaded and
checked against.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

import mcp_types as types
from jsonschema import Draft202012Validator

SUPPORTED_FORMAT = 1


class InvalidArguments(Exception):
    """The arguments do not fit the tool; the message is for the caller."""


def check_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> None:
    """Raise ``InvalidArguments`` unless ``arguments`` fit the tool's input schema.

    The SDK does not check them.
    """
    errors = sorted(Draft202012Validator(schema).iter_errors(arguments), key=lambda e: [str(p) for p in e.path])
    if errors:
        where = ".".join(str(part) for part in errors[0].path)
        raise InvalidArguments(f"{where}: {errors[0].message}" if where else errors[0].message)


@dataclass(frozen=True)
class RouteTool:
    """One REST route exposed as an MCP tool."""

    name: str
    title: str
    description: str
    method: str
    path: str  # "{name}" placeholders
    input_schema: dict[str, Any]
    annotations: types.ToolAnnotations
    permissions: frozenset[str]
    endpoint: str
    path_params: tuple[str, ...] = ()
    # Path parameters declared as "{name:path}", whose value may hold "/".
    slash_params: tuple[str, ...] = ()
    query_params: tuple[str, ...] = ()
    body_arg: str | None = None
    body_required: bool = False

    def visible_to(self, permissions: frozenset[str] | None) -> bool:
        """Whether a caller holding ``permissions`` gets this tool listed.

        Listing only hides tools a key cannot use; the route still checks
        every call.
        """
        return permissions is None or bool(self.permissions & permissions)

    @property
    def operation(self) -> tuple[str, str]:
        return self.method, self.path


@dataclass(frozen=True)
class RouteEntry:
    regex: re.Pattern[str]
    methods: frozenset[str] | None
    endpoint: str


@dataclass
class Catalog:
    printbuddy_version: str
    api_prefix: str
    generated_at: str
    tools: dict[str, RouteTool]
    routes: list[RouteEntry] = field(default_factory=list)

    def route_endpoint(self, method: str, path: str) -> str | None:
        """The endpoint Printbuddy would send ``method path`` (decoded) to.

        Mirrors Starlette's matching: the first route whose path matches and
        that takes the method wins.
        """
        for route in self.routes:
            if route.regex.match(path) and (route.methods is None or method in route.methods):
                return route.endpoint
        return None

    def routes_to_itself(self, tool: RouteTool, path: str) -> bool:
        """Whether ``path`` (decoded) is served by the tool's own route.

        A path argument could otherwise spell a neighbouring route, whose
        annotations and exclusions are not this tool's.
        """
        return self.route_endpoint(tool.method, path) == tool.endpoint


def _tool(raw: dict[str, Any]) -> RouteTool:
    return RouteTool(
        name=raw["name"],
        title=raw["title"],
        description=raw["description"],
        method=raw["method"],
        path=raw["path"],
        input_schema=raw["input_schema"],
        annotations=types.ToolAnnotations(**raw["annotations"]),
        permissions=frozenset(raw["permissions"]),
        endpoint=raw["endpoint"],
        path_params=tuple(raw.get("path_params") or ()),
        slash_params=tuple(raw.get("slash_params") or ()),
        query_params=tuple(raw.get("query_params") or ()),
        body_arg=raw.get("body_arg"),
        body_required=bool(raw.get("body_required")),
    )


def parse_catalog(data: dict[str, Any]) -> Catalog:
    if data.get("format") != SUPPORTED_FORMAT:
        raise ValueError(f"unsupported catalog format {data.get('format')!r} (expected {SUPPORTED_FORMAT})")
    tools = [_tool(raw) for raw in data["tools"]]
    routes = [
        RouteEntry(
            regex=re.compile(raw["regex"]),
            methods=frozenset(raw["methods"]) if raw.get("methods") else None,
            endpoint=raw["endpoint"],
        )
        for raw in data.get("routes", [])
    ]
    return Catalog(
        printbuddy_version=str(data.get("printbuddy_version", "unknown")),
        api_prefix=data.get("api_prefix", "/api/v1"),
        generated_at=str(data.get("generated_at", "")),
        tools={tool.name: tool for tool in tools},
        routes=routes,
    )


def load_catalog(path: str) -> Catalog:
    with open(path, encoding="utf-8") as fh:
        return parse_catalog(json.load(fh))
