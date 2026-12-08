# Changelog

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
