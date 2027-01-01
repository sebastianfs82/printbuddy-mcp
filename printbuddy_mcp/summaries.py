"""Hand-written MCP tools that sum up what the generated ones return in full.

A model answers "what are my printers doing?" better from one compact list
than from a printer list plus one large status document per printer. These
tools read through the same REST routes as the generated tools, with the
caller's credentials, so they see exactly the printers, queue items and
projects the caller's key may see.

``printer_overview`` and ``queue_overview`` are Bambuddy's, extended with what
Printbuddy adds: printer providers (Bambu Lab, Klipper/Moonraker, PrusaLink,
OctoPrint, Elegoo SDCP), fleet groups, Klipper multi-tool slots and the
plate-clear prompt. ``fleet_overview`` and ``project_overview`` are
Printbuddy's own: printer fleet groups and project job plans.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import mcp_types as types

from printbuddy_mcp.catalog import check_arguments

if TYPE_CHECKING:
    from printbuddy_mcp.endpoint import RestCaller

API = "/api/v1"
_CONCURRENCY = 8

PRINTERS_READ = "printers:read"
QUEUE_READ_OWN = "queue:read_own"
QUEUE_READ_ALL = "queue:read_all"
PROJECTS_READ = "projects:read"


@dataclass(frozen=True)
class SummaryTool:
    name: str
    title: str
    description: str
    input_schema: dict[str, Any]
    permissions: frozenset[str]
    handler: Callable[[RestCaller, dict[str, Any]], Awaitable[Any]]

    @property
    def annotations(self) -> types.ToolAnnotations:
        return types.ToolAnnotations(
            title=self.title, read_only_hint=True, destructive_hint=False, open_world_hint=False
        )

    def visible_to(self, permissions: frozenset[str] | None) -> bool:
        return permissions is None or bool(self.permissions & permissions)

    async def run(self, caller: RestCaller, arguments: dict[str, Any]) -> types.CallToolResult:
        arguments = {name: value for name, value in arguments.items() if value is not None}
        check_arguments(self.input_schema, arguments)
        result = await self.handler(caller, arguments)
        text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        return types.CallToolResult(content=[types.TextContent(text=text)], structured_content=result)


def _compact(summary: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in summary.items() if value not in (None, [], {})}


async def _gather_limited(items: list[Any], fn: Callable[[Any], Awaitable[Any]]) -> list[Any]:
    limit = asyncio.Semaphore(_CONCURRENCY)

    async def one(item: Any) -> Any:
        async with limit:
            return await fn(item)

    return list(await asyncio.gather(*(one(item) for item in items)))


# -- printers -------------------------------------------------------------


def _temperatures(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not raw:
        return {}
    keep = ("nozzle", "nozzle_target", "nozzle_2", "nozzle_2_target", "bed", "bed_target", "chamber", "chamber_target")
    return {key: raw[key] for key in keep if raw.get(key) is not None}


def _filament(status: dict[str, Any]) -> list[dict[str, Any]]:
    slots = []
    for unit in status.get("ams") or []:
        for tray in unit.get("tray") or []:
            if not tray.get("tray_type"):
                continue
            slots.append(
                {
                    "ams": unit.get("id"),
                    "slot": tray.get("id"),
                    "type": tray.get("tray_sub_brands") or tray.get("tray_type"),
                    "color": tray.get("tray_color"),
                    "remain_percent": tray.get("remain"),
                }
            )
    for tray in status.get("vt_tray") or []:
        if tray.get("tray_type"):
            slots.append(
                {
                    "external": True,
                    "type": tray.get("tray_sub_brands") or tray.get("tray_type"),
                    "color": tray.get("tray_color"),
                }
            )
    return slots


def _tool_slots(status: dict[str, Any]) -> list[dict[str, Any]]:
    """Klipper multi-tool heads (one extruder per tool), as Printbuddy reports them."""
    slots = []
    for slot in status.get("tool_slots") or []:
        if not isinstance(slot, dict):
            continue
        slots.append(
            _compact(
                {
                    "tool": slot.get("id"),
                    "active": slot.get("active") or None,
                    "nozzle_diameter": slot.get("nozzle_diameter") or None,
                    "filament_present": slot.get("filament_present"),
                    "docked": slot.get("docked"),
                }
            )
        )
    return slots


def _printer_summary(
    printer: dict[str, Any],
    status: dict[str, Any] | None,
    error: str | None,
    groups: list[str] | None = None,
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "id": printer.get("id"),
        "name": printer.get("name"),
        "provider": printer.get("provider"),
        "model": printer.get("model"),
        "location": printer.get("location"),
        "fleet_groups": groups or None,
        "active": printer.get("is_active"),
    }
    if status is None:
        summary["status_error"] = error
        return _compact(summary)
    summary.update(
        {
            "connected": status.get("connected"),
            "state": status.get("state"),
            "job": status.get("subtask_name") or status.get("current_print"),
            "progress_percent": status.get("progress"),
            "remaining_minutes": status.get("remaining_time"),
            "layer": (
                f"{status.get('layer_num')}/{status.get('total_layers')}" if status.get("total_layers") else None
            ),
            "temperatures": _temperatures(status.get("temperatures")),
            "errors": [{"code": e.get("code"), "severity": e.get("severity")} for e in status.get("hms_errors") or []],
            "door_open": status.get("door_open") or None,
            "awaiting_plate_clear": status.get("awaiting_plate_clear") or None,
            "chamber_light": status.get("chamber_light")
            if status.get("chamber_light_supported") is not False
            else None,
            "filament": _filament(status),
            "tools": _tool_slots(status),
        }
    )
    return _compact(summary)


async def _fleet_groups(caller: RestCaller) -> list[dict[str, Any]] | None:
    """Printbuddy's printer fleet groups, or None when they cannot be read."""
    response = await caller.request("GET", f"{API}/printer-fleet-groups/")
    if response.status_code >= 400:
        return None
    data = response.json()
    return data if isinstance(data, list) else None


def _groups_by_printer(groups: list[dict[str, Any]] | None) -> dict[int, list[str]]:
    by_printer: dict[int, list[str]] = {}
    for group in sorted(groups or [], key=lambda g: (g.get("sort_order") or 0, g.get("name") or "")):
        for printer_id in group.get("printer_ids") or []:
            by_printer.setdefault(printer_id, []).append(group.get("name"))
    return by_printer


async def _printer_summaries(
    caller: RestCaller, printers: list[dict[str, Any]], groups: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    by_printer = _groups_by_printer(groups)

    async def one(printer: dict[str, Any]) -> dict[str, Any]:
        response = await caller.request("GET", f"{API}/printers/{printer['id']}/status")
        names = by_printer.get(printer["id"])
        if response.status_code >= 400:
            return _printer_summary(printer, None, f"HTTP {response.status_code}", names)
        return _printer_summary(printer, response.json(), None, names)

    return await _gather_limited(printers, one)


def _state_counts(summaries: list[dict[str, Any]]) -> dict[str, int]:
    return dict(Counter(s.get("state") or ("offline" if s.get("connected") is False else "unknown") for s in summaries))


async def _printer_overview(caller: RestCaller, arguments: dict[str, Any]) -> dict[str, Any]:
    printers = await caller.get_json(f"{API}/printers/")
    groups = await _fleet_groups(caller)
    if arguments.get("printer_id") is not None:
        printers = [p for p in printers if p.get("id") == arguments["printer_id"]]
    if arguments.get("provider"):
        printers = [p for p in printers if (p.get("provider") or "bambu") == arguments["provider"]]
    if arguments.get("fleet_group_id") is not None:
        group = next((g for g in groups or [] if g.get("id") == arguments["fleet_group_id"]), None)
        members = set(group.get("printer_ids") or []) if group else set()
        printers = [p for p in printers if p.get("id") in members]
    summaries = await _printer_summaries(caller, printers, groups)
    return {
        "printer_count": len(summaries),
        "states": _state_counts(summaries),
        "providers": dict(Counter(s.get("provider") or "bambu" for s in summaries)),
        "printers": summaries,
    }


async def _fleet_overview(caller: RestCaller, arguments: dict[str, Any]) -> dict[str, Any]:
    printers = await caller.get_json(f"{API}/printers/")
    groups = await _fleet_groups(caller) or []
    summaries = {s["id"]: s for s in await _printer_summaries(caller, printers, groups)}

    def group_summary(name: str, printer_ids: list[int], extra: dict[str, Any]) -> dict[str, Any]:
        members = [summaries[pid] for pid in printer_ids if pid in summaries]
        jobs = [
            _compact(
                {
                    "printer_id": s.get("id"),
                    "printer": s.get("name"),
                    "job": s.get("job"),
                    "progress_percent": s.get("progress_percent"),
                    "remaining_minutes": s.get("remaining_minutes"),
                }
            )
            for s in members
            if s.get("job") and (s.get("state") or "").upper() in ("RUNNING", "PRINTING", "PAUSE", "PAUSED", "PREPARE")
        ]
        attention = [
            _compact(
                {
                    "printer_id": s.get("id"),
                    "printer": s.get("name"),
                    "errors": s.get("errors"),
                    "awaiting_plate_clear": s.get("awaiting_plate_clear"),
                    "offline": True if s.get("connected") is False else None,
                    "status_error": s.get("status_error"),
                }
            )
            for s in members
            if s.get("errors") or s.get("awaiting_plate_clear") or s.get("connected") is False or s.get("status_error")
        ]
        return _compact(
            {
                **extra,
                "name": name,
                "printer_count": len(members),
                "states": _state_counts(members),
                "printing": jobs,
                "needs_attention": attention,
            }
        )

    grouped: set[int] = set()
    result_groups = []
    for group in sorted(groups, key=lambda g: (g.get("sort_order") or 0, g.get("name") or "")):
        ids = [pid for pid in group.get("printer_ids") or [] if pid in summaries]
        grouped.update(ids)
        result_groups.append(group_summary(group.get("name") or "", ids, {"id": group.get("id")}))
    ungrouped = [pid for pid in summaries if pid not in grouped]
    if ungrouped:
        result_groups.append(group_summary("(no fleet group)", ungrouped, {}))
    return {
        "printer_count": len(summaries),
        "states": _state_counts(list(summaries.values())),
        "groups": result_groups,
    }


# -- queue ----------------------------------------------------------------

_QUEUE_STATUSES = ("pending", "printing", "completed", "failed", "skipped", "cancelled")


def _queue_item(item: dict[str, Any]) -> dict[str, Any]:
    summary = {
        "id": item.get("id"),
        "name": item.get("archive_name") or item.get("library_file_name"),
        "status": item.get("status"),
        "printer_id": item.get("printer_id"),
        "printer_name": item.get("printer_name"),
        "target_model": item.get("target_model"),
        "position": item.get("position"),
        "scheduled_time": item.get("scheduled_time"),
        "manual_start": item.get("manual_start") or None,
        "waiting_reason": item.get("waiting_reason"),
        "project_id": item.get("project_id"),
        "started_at": item.get("started_at"),
        "completed_at": item.get("completed_at"),
        "error": item.get("error_message"),
    }
    return {key: value for key, value in summary.items() if value is not None}


async def _queue_overview(caller: RestCaller, arguments: dict[str, Any]) -> dict[str, Any]:
    statuses = arguments.get("status") or ["pending", "printing"]
    params: dict[str, Any] = {"status": ",".join(statuses)}
    if arguments.get("printer_id") is not None:
        params["printer_id"] = int(arguments["printer_id"])
    items = await caller.get_json(f"{API}/queue/", params=params)
    limit = int(arguments.get("limit") or 50)  # the schema allows 3.0 as an integer
    return {
        "total": len(items),
        "by_status": dict(Counter(item.get("status") for item in items)),
        "items": [_queue_item(item) for item in items[:limit]],
        "truncated": len(items) > limit,
    }


# -- projects -------------------------------------------------------------

_PLAN_SUMMARY_KEYS = (
    "total_plates",
    "completed_plates",
    "printing_plates",
    "queued_plates",
    "failed_plates",
    "remaining_plates",
    "progress_percent",
    "remaining_print_time_seconds",
    "remaining_filament_grams",
    "unestimated_items",
)


def _plan_summary(raw: dict[str, Any]) -> dict[str, Any]:
    summary = {key: raw.get(key) for key in _PLAN_SUMMARY_KEYS}
    materials = [
        _compact(
            {
                "type": m.get("type"),
                "color": m.get("color_name") or m.get("color"),
                "remaining_grams": m.get("remaining_grams"),
            }
        )
        for m in raw.get("materials") or []
        if m.get("remaining_grams")
    ]
    summary["materials_remaining"] = materials
    return _compact(summary)


def _plan_item(item: dict[str, Any]) -> dict[str, Any]:
    progress = item.get("progress") or {}
    return _compact(
        {
            "id": item.get("id"),
            "name": item.get("name"),
            "group": item.get("group_label"),
            "file": item.get("library_file_name"),
            "file_missing": item.get("library_file_missing") or None,
            "sliced": item.get("is_sliced"),
            "quantity": item.get("quantity"),
            "printer": item.get("printer_name"),
            "target_model": item.get("target_model"),
            "completed": progress.get("completed"),
            "printing": progress.get("printing") or None,
            "queued": progress.get("queued") or None,
            "failed": progress.get("failed") or None,
            "remaining": progress.get("remaining"),
        }
    )


def _project_head(project: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": project.get("id"),
        "name": project.get("name"),
        "status": project.get("status"),
        "priority": project.get("priority") if project.get("priority") != "normal" else None,
        "due_date": project.get("due_date"),
    }


async def _project_overview(caller: RestCaller, arguments: dict[str, Any]) -> dict[str, Any]:
    project_id = arguments.get("project_id")
    if project_id is not None:
        project = await caller.get_json(f"{API}/projects/{int(project_id)}")
        summary = await caller.get_json(f"{API}/projects/{int(project_id)}/plan/summary")
        items = await caller.get_json(f"{API}/projects/{int(project_id)}/plan")
        return _compact(
            {
                **_project_head(project),
                "plan": _plan_summary(summary),
                "plan_items": [_plan_item(item) for item in items],
            }
        )

    status = arguments.get("status") or "active"
    params = {} if status == "all" else {"status": status}
    projects = await caller.get_json(f"{API}/projects/", params=params)
    projects = [p for p in projects if not p.get("is_template")]
    limit = int(arguments.get("limit") or 25)
    shown = projects[:limit]

    async def one(project: dict[str, Any]) -> dict[str, Any]:
        head = _project_head(project)
        if not project.get("plan_total_plates"):
            return _compact({**head, "plan": None, "completed_prints": project.get("completed_count")})
        response = await caller.request("GET", f"{API}/projects/{project['id']}/plan/summary")
        plan = (
            _plan_summary(response.json()) if response.status_code < 400 else {"error": f"HTTP {response.status_code}"}
        )
        return _compact({**head, "plan": plan})

    return {
        "total": len(projects),
        "projects": await _gather_limited(shown, one),
        "truncated": len(projects) > limit,
    }


SUMMARY_TOOLS: tuple[SummaryTool, ...] = (
    SummaryTool(
        name="printer_overview",
        title="Printer overview",
        description=(
            "Every printer you may see, in one list: provider (Bambu Lab, Klipper, PrusaLink, Prusa Connect, "
            "OctoPrint, Elegoo), fleet groups, connection, state, current job, progress, minutes left, layer, "
            "temperatures, errors, plate-clear prompt and loaded filament or tools. "
            "Start here for any question about the printers."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "printer_id": {"type": "integer", "minimum": 1, "description": "Only this printer"},
                "provider": {
                    "type": "string",
                    "enum": [
                        "bambu",
                        "klipper",
                        "mainsail",
                        "fluidd",
                        "prusalink",
                        "prusaconnect",
                        "prusaconnectlocal",
                        "octoprint",
                        "elegoo_sdcp",
                    ],
                    "description": "Only printers of this provider",
                },
                "fleet_group_id": {"type": "integer", "minimum": 1, "description": "Only printers in this fleet group"},
            },
            "additionalProperties": False,
        },
        permissions=frozenset({PRINTERS_READ}),
        handler=_printer_overview,
    ),
    SummaryTool(
        name="fleet_overview",
        title="Printer fleet overview",
        description=(
            "The printer fleet by fleet group: per group the state counts, what is printing with progress and "
            "time left, and which printers need attention (errors, plate to clear, offline). Printers in no "
            "group are listed last."
        ),
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        permissions=frozenset({PRINTERS_READ}),
        handler=_fleet_overview,
    ),
    SummaryTool(
        name="queue_overview",
        title="Print queue overview",
        description=(
            "The print queue in short: counts by status and the items in dispatch order, with the printer or "
            "model each waits for, when it is scheduled and why it has not started. Defaults to pending and "
            "printing items."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "status": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(_QUEUE_STATUSES)},
                    "description": "Statuses to include (default: pending, printing)",
                },
                "printer_id": {"type": "integer", "description": "Only items for this printer (-1: unassigned)"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Most items to list"},
            },
            "additionalProperties": False,
        },
        permissions=frozenset({QUEUE_READ_OWN, QUEUE_READ_ALL}),
        handler=_queue_overview,
    ),
    SummaryTool(
        name="project_overview",
        title="Project and job plan overview",
        description=(
            "Projects with their job plan progress: plates completed, printing, queued, failed and still to "
            "queue, print time and filament left by material. With project_id: that project's plan row by row "
            "(file, quantity, printer, progress). Defaults to active projects."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "project_id": {"type": "integer", "minimum": 1, "description": "One project, with its plan rows"},
                "status": {
                    "type": "string",
                    "enum": ["active", "completed", "archived", "all"],
                    "description": "Projects to list (default: active)",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "Most projects to list"},
            },
            "additionalProperties": False,
        },
        permissions=frozenset({PROJECTS_READ}),
        handler=_project_overview,
    ),
)
