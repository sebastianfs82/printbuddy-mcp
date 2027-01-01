# Changelog

## v0.2.1

Replaces v0.2.0, whose image was never published (lint failure in CI).

- Tool catalog generated from Printbuddy v0.2.5.7: 484 route tools (v0.1.0: 475).
  No tool was removed or renamed.
- New tools:
  - Home Assistant select entities: `list_ha_selects`, `get_ha_select`,
    `list_bindable_select_entities`, `get_printer_select_states`,
    `get_select_states_by_printers`, `choose_ha_select_option`.
  - Prusa Connect Local: `get_prusa_connect_local_controls`,
    `send_prusa_connect_local_command`.
  - Print queue: `duplicate_item`.
- `printer_overview` can filter by the new provider `prusaconnectlocal`.
- `ha-selects` routes are marked `openWorldHint`, like `ha-sensors`.

## v0.1.0

First release.

- MCP server sidecar for Printbuddy, ported from Bambuddy's built-in MCP
  endpoint (#3818). It has the same tool names, generation rules, annotations
  and gate, and uses the same MCP SDK (2.3).
- Tool catalog generated at build time from the pinned Printbuddy image
  (v0.2.5.6): 475 route tools, one per REST route an API key may use.
- Printbuddy summary tools: `fleet_overview` (printer fleet groups) and
  `project_overview` (project job plans). `printer_overview` also reports the
  provider, fleet groups, Klipper multi-tool slots, the plate-clear prompt and
  the chamber light, and filters by provider and fleet group.
- Optional default API key (`PRINTBUDDY_API_KEY`), browser origin allowlist,
  `/healthz` with Docker HEALTHCHECK, and detection of drift between the
  catalog and the running Printbuddy.
- Licensed under AGPL-3.0, like Bambuddy and Printbuddy.
