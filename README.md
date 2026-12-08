# printbuddy-mcp

An [MCP](https://modelcontextprotocol.io) server for [Printbuddy](https://github.com/vmhomelab/Printbuddy),
run as a sidecar container next to it.

Printbuddy is a fork of Bambuddy, which has a built-in MCP endpoint (beta, `/mcp`, Bambuddy #3818).
Printbuddy does not. This image ports that endpoint to run outside Printbuddy. It keeps the same language
(Python, MCP SDK 2.3), the same tool names and the same rules, and adds tools for what Printbuddy has
that Bambuddy lacks.

## How it works

- **One tool per REST route.** The tools are generated from Printbuddy's own FastAPI routes **at image
  build time**: the `catalog` stage of the [Dockerfile](Dockerfile) imports the app inside the pinned
  Printbuddy image and classifies every route with Bambuddy's logic. That logic decides which routes an
  API key may use, which are admin-only, which return files and which are destructive. The result is
  baked into the image as `catalog.json`.
- **Every call goes to Printbuddy with the caller's API key.** Printbuddy's permission checks, printer
  scope and ownership rules apply exactly as for any other API client. The key's permissions (from
  `GET /api/v1/auth/me`) only decide which tools are *listed*.
- **Stateless streamable HTTP**, JSON responses, at `POST /mcp`.

### Tools

Hand-written summary tools are listed first:

| Tool | From | What |
|---|---|---|
| `printer_overview` | Bambuddy, extended | Every printer in one list: state, job, progress, temperatures, errors, filament. Printbuddy adds: **provider** (Bambu, Klipper, PrusaLink, OctoPrint, Elegoo), **fleet groups**, Klipper **multi-tool** slots, **plate-clear** prompt, chamber light. Filters: `printer_id`, `provider`, `fleet_group_id` |
| `queue_overview` | Bambuddy | The print queue: counts by status and items in dispatch order |
| `fleet_overview` | Printbuddy | The fleet by **fleet group**: state counts, what is printing, which printers need attention |
| `project_overview` | Printbuddy | Projects with **job plan** progress (plates done, printing, queued, left, time and filament left). With `project_id`, the plan row by row |

Then about 475 route tools for Printbuddy 0.2.5.6, named like Bambuddy's (`list_printers`,
`get_printer_status`, `pause_print`, `add_to_queue`, …). Printbuddy's own routes are included too:
`list_printer_fleet_groups`, `enqueue_plan`, `get_plan_summary`, `list_scheduled_dryings`, GyroidVault,
the Open Filament Database, custom failure reports, and others.

Annotations tell clients what a tool does. Reads are `readOnlyHint`. Anything that reaches a printer
(print control, motion, heating, G-code, lights, drying, queueing) is `destructiveHint`.

### What stays out

These are the same exclusions as Bambuddy, plus Printbuddy's `mfa`, `vp-host` and `vp-device`:

- Admin-only routes
- Sign-in, users, groups and API keys
- Webhooks and device protocols
- Backups and updates
- Streams, token links, file uploads and downloads
- Any route that takes a password, token or key

## Configuration

| Variable | Default | |
|---|---|---|
| `PRINTBUDDY_URL` | `http://printbuddy:8000` | Printbuddy as seen from this container |
| `PRINTBUDDY_API_KEY` | — | Key used when a client sends none. Without it, every client must send its own (`X-API-Key` or `Authorization: Bearer bb_…`) |
| `MCP_ALLOWED_ORIGINS` | — | Comma-separated browser origins allowed to call `/mcp`. Clients that send no `Origin` (gateways, desktop apps) are not affected |
| `PORT` / `HOST` / `MCP_PATH` | `3000` / `0.0.0.0` / `/mcp` | |
| `MCP_CALL_TIMEOUT` | `120` | Seconds one tool call may take |
| `AUTH_CACHE_SECONDS` | `30` | How long a key's permissions and Printbuddy's auth status are reused |
| `PRINTBUDDY_VERIFY_TLS` | `true` | For an `https` `PRINTBUDDY_URL` |
| `LOG_LEVEL` | `INFO` | |

The endpoint refuses to work while Printbuddy's authentication is off (`403`), as Bambuddy's does.
Otherwise the REST routes would hand printer access codes and camera URLs to a model provider.

`GET /healthz` reports liveness. `GET /healthz?ready=1` also checks that Printbuddy answers.

## Usage

Create an API key in Printbuddy under **Settings → API Keys**. Its permissions limit what the
assistant can do: a read-only key gives read-only tools.

```yaml
services:
  printbuddy-mcp:
    image: ghcr.io/sebastianfs82/printbuddy-mcp:0.1.0
    restart: always
    environment:
      - PRINTBUDDY_URL=http://printbuddy:8000
      # Optional: otherwise clients send their own key
      - PRINTBUDDY_API_KEY=${PRINTBUDDY_MCP_TOKEN}
    labels:
      - metamcp.enabled=true   # mcpwatcher: port 3000 and /mcp are its defaults
```

## Printbuddy versions

The catalog belongs to the Printbuddy release named in the Dockerfile's first `FROM`. When the
sidecar meets a different Printbuddy, it does two things:

- It logs a warning naming both versions.
- It hides any tool whose route the running Printbuddy no longer has. It checks this against the live
  `/openapi.json`.

Routes added since the pinned release only appear after a rebuild. To follow a Printbuddy upgrade,
bump that tag and release.

## Development

The Docker daemon is all you need:

```sh
make test      # ruff + pytest in the image's test stage, against the generated catalog
make build     # the runtime image
make catalog   # copy catalog.json out for inspection
```

The tests drive the real MCP endpoint over JSON-RPC against a fake Printbuddy. `tests/test_catalog.py`
also checks the generated catalog: expected tools present, exclusions held, printer actions
destructive, and every tool's path reaching its own route.

To release, push a `v*` tag. CI runs the tests, then pushes `ghcr.io/<repo>` for amd64 and arm64.

## Origin

Ported from Bambuddy's `backend/app/mcp_server/` (`endpoint.py`, `tools.py`, `summaries.py`) as shipped
in `ghcr.io/maziggy/bambuddy:daily` of 2026-12-05. Like Bambuddy and Printbuddy, it is licensed
under the [GNU Affero General Public License v3.0](LICENSE).
