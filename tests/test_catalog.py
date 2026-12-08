"""Checks on the catalog generated from the real Printbuddy image.

Skipped unless ``CATALOG_PATH`` names a generated catalog (``make catalog``).
"""

from __future__ import annotations

import os

import pytest

from printbuddy_mcp.catalog import load_catalog
from printbuddy_mcp.summaries import SUMMARY_TOOLS

CATALOG_PATH = os.environ.get("CATALOG_PATH", "")

pytestmark = pytest.mark.skipif(not os.path.isfile(CATALOG_PATH), reason="no generated catalog")


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(CATALOG_PATH)


def test_core_tools_present_with_bambuddy_names(catalog):
    for name in (
        "list_printers",
        "get_printer_status",
        "pause_print",
        "resume_print",
        "stop_print",
        "list_queue",
        "add_to_queue",
        "start_queue_item",
        "list_archives",
        "list_spools",
        "list_projects",
    ):
        assert name in catalog.tools, name


def test_printbuddy_tools_present(catalog):
    for name in ("list_printer_fleet_groups", "get_plan_summary", "enqueue_plan", "list_scheduled_dryings"):
        assert name in catalog.tools, name


def test_summary_names_not_taken(catalog):
    assert not {tool.name for tool in SUMMARY_TOOLS} & set(catalog.tools)


def test_excluded_areas(catalog):
    for tool in catalog.tools.values():
        segment = tool.path.removeprefix(catalog.api_prefix).strip("/").split("/", 1)[0]
        assert segment not in {"auth", "api-keys", "users", "groups", "mfa", "system", "webhook", "vp-host"}, tool.name


def test_printer_actions_are_destructive(catalog):
    for name in ("stop_print", "pause_print", "set_chamber_light", "enqueue_plan", "add_to_queue"):
        assert catalog.tools[name].annotations.destructive_hint is True, name
    assert catalog.tools["get_printer_status"].annotations.read_only_hint is True


def test_every_tool_routes_to_itself(catalog):
    for tool in catalog.tools.values():
        path = tool.path
        for name in tool.path_params:
            path = path.replace("{" + name + "}", "1")
        assert catalog.routes_to_itself(tool, path), tool.name
