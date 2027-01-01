"""Build the MCP tool catalog from Printbuddy's REST routes.

Runs at image build time *inside the Printbuddy image* (see the Dockerfile's
``catalog`` stage), where ``backend.app.main`` can be imported. The logic is
Bambuddy's in-process MCP tool generation (``backend/app/mcp_server/tools.py``,
#3818), unchanged where it decides things:

* which routes become tools: only those guarded by at least one permission an
  API key can hold. Administrative routes, sign-in (to Printbuddy or to another
  service) and key management, the webhook and device protocols, token links,
  streams, file uploads, routes that return files, routes that take a password
  or token, and GET aliases of write routes stay out.
* the MCP annotations every tool carries, so a client can tell a status read
  from a print cancel: reads are ``readOnlyHint``; anything that moves, heats
  or starts the printer, or that may dispatch a print, is destructive. A POST
  named like a create counts as additive only when it neither reaches a
  printer nor changes rows that already exist.
* tool names: the route's function name, as Bambuddy names them.

What differs: the sidecar runs out of process, so everything it needs at run
time is written to a JSON file: the tools, and every API route's path pattern
and endpoint, so that a call can still be checked to reach the tool's own
route. Printbuddy's extra routers (fleet groups, GyroidVault, the Open Filament
Database, custom failure reports, ...) are classified like the others.

Usage (inside the Printbuddy image, from /app):

    python /catalog/build_catalog.py /out/catalog.json
"""

from __future__ import annotations

import inspect
import json
import re
import sys
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.responses import FileResponse, StreamingResponse
from starlette.routing import Mount, Route

from backend.app.core.auth import _required_apikey_scopes
from backend.app.core.config import APP_VERSION
from backend.app.core.config import settings as app_settings
from backend.app.core.permissions import Permission

CATALOG_FORMAT = 1

_PERMISSION_VALUES = frozenset(p.value for p in Permission)

# First path segment after the API prefix that never becomes a tool. These are
# sign-in, identity and key management, machine-to-machine protocols (webhook,
# SpoolBuddy devices, virtual printer device/host links, connected-app OAuth),
# and instance administration. Most are admin-only already; listing them keeps
# them out even when auth is off.
EXCLUDED_SEGMENTS = frozenset(
    {
        "api-keys",
        "auth",
        "bug-report",
        "camwall",
        "connect",
        "connected-apps",
        "discovery",
        "github-backup",
        "groups",
        "local-backup",
        "metrics",
        "mfa",
        "overlay-branding",
        "sponsor-prompt",
        "spoolbuddy",
        "support",
        "system",
        "updates",
        "users",
        "virtual-printers",
        "vp-device",
        "vp-host",
        "webhook",
        "ws",
    }
)

# Routes whose work happens on a service outside Printbuddy (Bambu Cloud,
# MakerWorld, GyroidVault, Spoolman, Home Assistant, notification providers, ...).
OPEN_WORLD_SEGMENTS = frozenset(
    {
        "cloud",
        "firmware",
        "gyroidvault",
        "ha-selects",
        "ha-sensors",
        "location-ha-sensors",
        "makerworld",
        "manyfold",
        "notifications",
        "obico",
        "octoeverywhere",
        "open-filament-database",
        "orca-cloud",
        "spoolman",
        "threedfp",
    }
)

# Signing in to and out of a service outside Printbuddy: Bambu Cloud takes the
# password and the 2FA code, Orca Cloud and 3DFP have device sign-in flows,
# GyroidVault is connected with a server URL and key.
_SIGN_IN_PATH = re.compile(
    r"^(cloud/(login|verify|logout)|orca-cloud/(device/.+|logout)|threedfp/(device/.+|disconnect)"
    r"|gyroidvault/(connect|disconnect|login|logout))$"
)

# A body field or parameter that holds a credential. Connection tests take one.
_CREDENTIAL_FIELD = re.compile(r"(^|_)(password|token|secret|api_key)$")

# Routes that check their permission in the handler, so that no dependency
# shows it: the permissions any one of which lets a key use them.
_PERMISSIONS_IN_HANDLER = {
    "finance/cost-centers/mine": frozenset({Permission.QUEUE_CREATE.value}),
    "makerworld/resolve": frozenset({Permission.MAKERWORLD_VIEW.value, Permission.MANYFOLD_VIEW.value}),
    "makerworld/import": frozenset({Permission.MAKERWORLD_IMPORT.value, Permission.MANYFOLD_IMPORT.value}),
}

# Permissions whose use has an effect on a physical printer or what it prints:
# every ``can_control_printer`` permission, plus queueing and reprinting, since a
# job queued "as soon as possible" is dispatched to the printer straight away.
_PRINTER_EFFECT_PERMISSION_NAMES = (
    "PRINTERS_CONTROL",
    "PRINTERS_FILES",
    "PRINTERS_AMS_RFID",
    "PRINTERS_CLEAR_PLATE",
    "SMART_PLUGS_CONTROL",
    "QUEUE_CREATE",
    "QUEUE_START_UNREVIEWED",
    "ARCHIVES_REPRINT_OWN",
    "ARCHIVES_REPRINT_ALL",
    "PIPELINES_RUN",
)
_PRINTER_EFFECT_PERMISSIONS = frozenset(
    getattr(Permission, name).value for name in _PRINTER_EFFECT_PERMISSION_NAMES if hasattr(Permission, name)
)

# A non-GET route whose path names one of these is a printer action even when
# its permission says otherwise (firmware upload, G-code, print control, motion,
# and the Printbuddy provider controls: chamber light, part fan, CFS, drying).
_PRINTER_ACTION_PATH = re.compile(
    r"/(firmware|gcode|print|reprint|start|stop|pause|resume|cancel|abort|skip-objects|home|jog|"
    r"temperature|fan|part-fan|chamber-light|light|cfs|dry|drying|calibrat\w*|reboot|restart|enqueue)(/|$)",
    re.IGNORECASE,
)

# POST routes named like this only add something new (or compute a preview)
# and change nothing that exists, so they are not destructive.
_ADDITIVE_NAME = re.compile(
    r"^(create|add|upload|import|duplicate|preview|render|calculate|check|test|resolve|diagnose)_"
)

# POST routes named like an add that still change rows which already exist.
_CHANGES_EXISTING_ROWS = frozenset(
    {
        "add_archives_to_project",
        "add_queue_items_to_project",
        "add_variant_group_member",
        "create_variant_group",
        "import_project",
    }
)

# Code that talks to a printer goes through the connection manager. Reading
# its cached state (get_status, get_model, is_...) does not reach the printer;
# anything else, get_client (the client that sends commands) above all, may.
_PRINTER_CALL = re.compile(
    r"\bprinter_manager\.(?!(?:get_status|get_all_statuses|get_model|get_printer|get_current_print_user"
    r"|get_drying_targets|get_logs|get_ca_certificate_info|is_\w+|ACTIVE_PRINT_STATES)\b)\w+"
)

# A file in the response: FileResponse / StreamingResponse (also as an alias
# such as FastAPIFileResponse), or a plain Response built with a media type.
_FILE_RESPONSE = re.compile(
    r"\b\w*(?:FileResponse|StreamingResponse)\(|\bResponse\((?:[^()]|\([^()]*\))*?media_type\s*=",
    re.DOTALL,
)

# Routes that return files whose code does not show it.
_FILE_ROUTE_NAME = re.compile(r"^(download|export)_")

# A path segment that hands out a token or a signed link: never something to
# give a model.
_TOKEN_SEGMENT = re.compile(r"^(token|.+-token|\{token\})$")

_MAX_DESCRIPTION = 1200


@dataclass
class CatalogTool:
    """One REST route exposed as an MCP tool, as the sidecar loads it."""

    name: str
    title: str
    description: str
    method: str
    path: str  # route.path_format: "{name}" placeholders, converters removed
    input_schema: dict[str, Any]
    annotations: dict[str, Any]
    permissions: list[str]
    endpoint: str
    path_params: list[str] = field(default_factory=list)
    slash_params: list[str] = field(default_factory=list)
    query_params: list[str] = field(default_factory=list)
    body_arg: str | None = None
    body_required: bool = False


def route_permissions(route: APIRoute) -> tuple[frozenset[str], bool]:
    """The permissions a route's dependencies check, and whether one is admin-only.

    The permission dependencies in ``core.auth`` are closures over the
    permissions they were made with, so the values are read from the closure
    cells of every dependency (and of the functions those close over).
    """
    found: set[str] = set()
    admin = False
    seen: set[int] = set()

    def visit(fn: Any, depth: int) -> None:
        nonlocal admin
        if fn is None or depth > 4 or id(fn) in seen:
            return
        seen.add(id(fn))
        if getattr(fn, "__qualname__", "").startswith("require_admin_if_auth_enabled."):
            admin = True
        for cell in getattr(fn, "__closure__", None) or ():
            try:
                value = cell.cell_contents
            except ValueError:
                continue
            items = value if isinstance(value, list | tuple | set | frozenset) else (value,)
            for item in items:
                if isinstance(item, str):
                    if item in _PERMISSION_VALUES:
                        found.add(str(item))
                elif inspect.isfunction(item):
                    visit(item, depth + 1)

    stack = [route.dependant]
    while stack:
        dependant = stack.pop()
        visit(dependant.call, 0)
        stack.extend(dependant.dependencies)
    return frozenset(found), admin


def _api_key_usable(permissions: Iterable[str]) -> frozenset[str]:
    """The subset of ``permissions`` an API key can be granted at all."""
    return frozenset(p for p in permissions if _required_apikey_scopes(p))


def annotate(
    route: APIRoute,
    method: str,
    permissions: frozenset[str],
    title: str,
    arguments: Iterable[str] = (),
    body_fields: Iterable[str] = (),
) -> dict[str, Any]:
    """MCP annotations for one route (``mcp_types.ToolAnnotations`` fields)."""
    segment = _segment(route.path)
    open_world = segment in OPEN_WORLD_SEGMENTS or "filamentcolors" in route.path
    if method == "GET":
        return {"title": title, "read_only_hint": True, "destructive_hint": False, "open_world_hint": open_world}
    printer_effect = bool(permissions & _PRINTER_EFFECT_PERMISSIONS) or bool(_PRINTER_ACTION_PATH.search(route.path))
    if printer_effect:
        destructive, idempotent = True, False
    elif method in ("DELETE", "PUT"):
        destructive, idempotent = True, True
    elif (
        method == "POST"
        and _ADDITIVE_NAME.match(route.name)
        and not _reaches_printer(route, [*arguments, *body_fields])
        and not _changes_existing_rows(route, body_fields)
    ):
        destructive, idempotent = False, False
    else:
        destructive, idempotent = True, False
    return {
        "title": title,
        "read_only_hint": False,
        "destructive_hint": destructive,
        "idempotent_hint": idempotent,
        "open_world_hint": open_world,
    }


def _reaches_printer(route: APIRoute, fields: Iterable[str]) -> bool:
    """Whether a route may act on a printer: it names one, or its code calls one."""
    if "printer_id" in fields or "printer_ids" in fields:
        return True
    return any(_PRINTER_CALL.search(source) for source in _sources(route.endpoint))


def _changes_existing_rows(route: APIRoute, body_fields: Iterable[str]) -> bool:
    """Whether an add changes rows that exist already rather than only adding."""
    return route.name in _CHANGES_EXISTING_ROWS or any(f.endswith("_ids") for f in body_fields)


def _sources(fn: Any, depth: int = 0, seen: set[int] | None = None) -> Iterable[str]:
    """The source of ``fn`` and of the Printbuddy functions it calls, two levels deep."""
    seen = set() if seen is None else seen
    fn = inspect.unwrap(fn)
    if depth > 2 or id(fn) in seen or not inspect.isfunction(fn):
        return
    seen.add(id(fn))
    try:
        source = inspect.getsource(fn)
    except (OSError, TypeError):
        return
    yield source
    namespace = fn.__globals__
    for name in sorted(set(re.findall(r"\b([A-Za-z_]\w*)\(", source))):
        callee = namespace.get(name)
        if inspect.isfunction(callee) and (
            callee.__module__ == fn.__module__ or callee.__module__.startswith("backend.app.")
        ):
            yield from _sources(callee, depth + 1, seen)


def _returns_file(route: APIRoute, operation: dict[str, Any]) -> bool:
    """Whether a route answers with a file (a download, an export, an image)."""
    response_class = getattr(route.response_class, "value", route.response_class)
    if inspect.isclass(response_class) and issubclass(response_class, FileResponse | StreamingResponse):
        return True
    for code, response in operation.get("responses", {}).items():
        if str(code).startswith("2") and set(response.get("content", {})) - {"application/json"}:
            return True
    if _FILE_ROUTE_NAME.match(route.name):
        return True
    return any(_FILE_RESPONSE.search(source) for source in _sources(route.endpoint))


def _is_write_alias(route: APIRoute, app: FastAPI) -> bool:
    """Whether a GET route is the same endpoint as a write on the same path."""
    return any(
        isinstance(other, APIRoute)
        and other.endpoint is route.endpoint
        and other.path_format == route.path_format
        and bool(other.methods - {"GET", "HEAD", "OPTIONS"})
        for other in app.routes
    )


def _relative(path: str) -> str:
    return path.removeprefix(app_settings.api_prefix).strip("/")


def _segment(path: str) -> str:
    return _relative(path).split("/", 1)[0]


def _title(route: APIRoute) -> str:
    if route.summary:
        return route.summary
    return route.name.replace("_", " ").strip().capitalize()


def _description(route: APIRoute, method: str) -> str:
    """The first paragraph of the route's docstring, and the call it makes."""
    text = inspect.cleandoc(route.description or "")
    first = text.split("\n\n", 1)[0].replace("\n", " ").strip()
    if len(first) > _MAX_DESCRIPTION:
        first = first[: _MAX_DESCRIPTION - 3].rstrip() + "..."
    call = f"{method} {route.path}"
    return f"{first}\n\n{call}" if first else call


def _rewrite_refs(node: Any, refs: set[str]) -> Any:
    """Point ``#/components/schemas/X`` refs at ``#/$defs/X``, noting each X."""
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str) and value.startswith("#/components/schemas/"):
                name = value.rsplit("/", 1)[1]
                refs.add(name)
                out[key] = f"#/$defs/{name}"
            else:
                out[key] = _rewrite_refs(value, refs)
        return out
    if isinstance(node, list):
        return [_rewrite_refs(item, refs) for item in node]
    return node


def _resolve(schema: dict[str, Any], components: dict[str, Any]) -> dict[str, Any]:
    """``schema`` itself, or the component schema its ``$ref`` points at."""
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
        return components.get(ref.rsplit("/", 1)[1], {})
    return schema


def _defs_for(refs: set[str], components: dict[str, Any]) -> dict[str, Any]:
    """Every component schema in ``refs``, and those they refer to in turn."""
    defs: dict[str, Any] = {}
    pending = sorted(refs)
    while pending:
        name = pending.pop()
        if name in defs or name not in components:
            continue
        more: set[str] = set()
        defs[name] = _rewrite_refs(components[name], more)
        pending.extend(sorted(more - defs.keys()))
    return defs


def endpoint_id(endpoint: Any) -> str:
    """A stable name for a route's endpoint function (aliases share it)."""
    fn = inspect.unwrap(endpoint) if endpoint is not None else None
    if fn is None:
        return ""
    return f"{getattr(fn, '__module__', '?')}.{getattr(fn, '__qualname__', repr(fn))}"


def _build_tool(
    app: FastAPI, route: APIRoute, method: str, operation: dict[str, Any], components: dict[str, Any], name: str
) -> CatalogTool | None:
    permissions, admin = route_permissions(route)
    permissions |= _PERMISSIONS_IN_HANDLER.get(_relative(route.path), frozenset())
    usable = _api_key_usable(permissions)
    if admin or not usable:
        return None

    if _returns_file(route, operation):
        return None
    if method == "GET" and _is_write_alias(route, app):
        return None

    refs: set[str] = set()
    properties: dict[str, Any] = {}
    required: list[str] = []
    path_params: list[str] = []
    query_params: list[str] = []
    for param in operation.get("parameters", []):
        where = param.get("in")
        if where not in ("path", "query"):
            continue  # headers (X-API-Key) and cookies come from the caller
        schema = _rewrite_refs(dict(param.get("schema", {})), refs)
        if param.get("description") and "description" not in schema:
            schema["description"] = param["description"]
        properties[param["name"]] = schema
        if where == "path" or param.get("required"):
            required.append(param["name"])
        (path_params if where == "path" else query_params).append(param["name"])

    body_arg: str | None = None
    body_required = False
    body_fields: list[str] = []
    request_body = operation.get("requestBody")
    if request_body:
        content = request_body.get("content", {})
        if "application/json" not in content:
            return None  # file uploads and forms cannot be passed as tool arguments
        body_arg = "body" if "body" not in properties else "request_body"
        raw_body_schema = content["application/json"].get("schema", {})
        body_fields = list(_resolve(raw_body_schema, components).get("properties", {}))
        body_schema = _rewrite_refs(dict(raw_body_schema), refs)
        body_schema.setdefault("description", "JSON request body")
        properties[body_arg] = body_schema
        body_required = bool(request_body.get("required"))
        if body_required:
            required.append(body_arg)

    if any(_CREDENTIAL_FIELD.search(n) for n in [*path_params, *query_params, *body_fields]):
        return None

    input_schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        input_schema["required"] = required
    defs = _defs_for(refs, components)
    if defs:
        input_schema["$defs"] = defs

    title = _title(route)
    return CatalogTool(
        name=name,
        title=title,
        description=_description(route, method),
        method=method,
        path=route.path_format,
        input_schema=input_schema,
        annotations=annotate(route, method, permissions, title, [*path_params, *query_params], body_fields),
        permissions=sorted(usable),
        endpoint=endpoint_id(route.endpoint),
        path_params=path_params,
        slash_params=re.findall(r"\{(\w+):path\}", route.path),
        query_params=query_params,
        body_arg=body_arg,
        body_required=body_required,
    )


def _exposable(route: APIRoute) -> bool:
    if not route.path.startswith(app_settings.api_prefix + "/"):
        return False
    if _segment(route.path) in EXCLUDED_SEGMENTS:
        return False
    if _SIGN_IN_PATH.match(_relative(route.path)):
        return False
    if "/stream" in route.path or "/dl/" in route.path or "token" in route.name:
        return False
    # A download job carries the token of its unauthenticated /dl/ link.
    if "/download-job" in route.path:
        return False
    return not any(_TOKEN_SEGMENT.match(part) for part in route.path.split("/"))


def _tool_name(route: APIRoute, method: str, taken: set[str]) -> str:
    base = re.sub(r"[^A-Za-z0-9_]", "_", route.name)[:60] or "call"
    candidates = [base, f"{_segment(route.path).replace('-', '_')}_{base}", f"{base}_{method.lower()}"]
    for candidate in candidates:
        if candidate not in taken:
            return candidate
    n = 2
    while f"{base}_{n}" in taken:
        n += 1
    return f"{base}_{n}"


def build_route_tools(app: FastAPI, reserved: Iterable[str] = ()) -> list[CatalogTool]:
    """One tool per exposable route and method of ``app``, in route order."""
    spec = app.openapi()
    components = spec.get("components", {}).get("schemas", {})
    taken = set(reserved)
    seen: set[tuple[str, str]] = set()
    tools: list[CatalogTool] = []
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.include_in_schema or not _exposable(route):
            continue
        operations = spec.get("paths", {}).get(route.path_format, {})
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            operation = operations.get(method.lower())
            # Some routes are registered with and without a trailing slash.
            key = (method, route.path_format.rstrip("/"))
            if operation is None or key in seen:
                continue
            seen.add(key)
            tool = _build_tool(app, route, method, operation, components, _tool_name(route, method, taken))
            if tool is not None:
                taken.add(tool.name)
                tools.append(tool)
    return tools


def route_table(app: FastAPI) -> list[dict[str, Any]]:
    """Every HTTP route in match order: its path regex, methods and endpoint.

    The sidecar matches a filled-in tool path against this table the way
    Starlette would, to refuse a path argument that spells a neighbouring route.
    """
    table: list[dict[str, Any]] = []
    for route in app.routes:
        if isinstance(route, Route):
            methods = sorted(route.methods) if route.methods else None
            table.append({"regex": route.path_regex.pattern, "methods": methods, "endpoint": endpoint_id(route.endpoint)})
        elif isinstance(route, Mount):
            table.append({"regex": route.path_regex.pattern, "methods": None, "endpoint": f"mount:{route.path}"})
    return table


def build_catalog(app: FastAPI, reserved: Iterable[str] = ()) -> dict[str, Any]:
    tools = build_route_tools(app, reserved)
    return {
        "format": CATALOG_FORMAT,
        "printbuddy_version": APP_VERSION,
        "api_prefix": app_settings.api_prefix,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "permissions": sorted(_PERMISSION_VALUES),
        "tools": [asdict(tool) for tool in tools],
        "routes": route_table(app),
    }


# Names of the hand-written summary tools in the sidecar; route tools never take them.
RESERVED_NAMES = ("printer_overview", "queue_overview", "fleet_overview", "project_overview")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(f"usage: {argv[0]} OUTPUT.json", file=sys.stderr)
        return 2
    from backend.app.main import app

    catalog = build_catalog(app, RESERVED_NAMES)
    with open(argv[1], "w", encoding="utf-8") as fh:
        json.dump(catalog, fh, ensure_ascii=False, indent=1, sort_keys=False)
    tools = catalog["tools"]
    destructive = sum(1 for t in tools if t["annotations"].get("destructive_hint"))
    read_only = sum(1 for t in tools if t["annotations"].get("read_only_hint"))
    print(
        f"Printbuddy {catalog['printbuddy_version']}: {len(tools)} tools "
        f"({read_only} read-only, {destructive} destructive), {len(catalog['routes'])} routes -> {argv[1]}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
