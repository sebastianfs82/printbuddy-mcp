"""Settings, read once from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _list(value: str | None) -> tuple[str, ...]:
    return tuple(part.strip() for part in (value or "").split(",") if part.strip())


@dataclass(frozen=True)
class Settings:
    # Where Printbuddy answers, as seen from this container.
    printbuddy_url: str = "http://printbuddy:8000"
    # Optional API key used when an MCP client presents none. Without it every
    # client must send its own key (X-API-Key or Authorization: Bearer bb_...).
    default_api_key: str | None = None
    verify_tls: bool = True
    host: str = "0.0.0.0"
    port: int = 3000
    mcp_path: str = "/mcp"
    # Browser origins allowed to call the endpoint. Servers (MCP gateways,
    # desktop clients) send no Origin and are not affected.
    allowed_origins: tuple[str, ...] = field(default_factory=tuple)
    catalog_path: str = "/app/catalog.json"
    call_timeout: float = 120.0
    # How long a key's permissions and Printbuddy's auth status are reused.
    auth_cache_seconds: float = 30.0
    log_level: str = "INFO"
    version: str = "dev"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        env = dict(os.environ if env is None else env)
        default = cls()
        path = env.get("MCP_PATH") or default.mcp_path
        return cls(
            printbuddy_url=(env.get("PRINTBUDDY_URL") or default.printbuddy_url).rstrip("/"),
            default_api_key=(env.get("PRINTBUDDY_API_KEY") or "").strip() or None,
            verify_tls=_bool(env.get("PRINTBUDDY_VERIFY_TLS"), default.verify_tls),
            host=env.get("HOST") or default.host,
            port=int(env.get("PORT") or default.port),
            mcp_path=path if path.startswith("/") else "/" + path,
            allowed_origins=_list(env.get("MCP_ALLOWED_ORIGINS")),
            catalog_path=env.get("CATALOG_PATH") or default.catalog_path,
            call_timeout=float(env.get("MCP_CALL_TIMEOUT") or default.call_timeout),
            auth_cache_seconds=float(env.get("AUTH_CACHE_SECONDS") or default.auth_cache_seconds),
            log_level=(env.get("LOG_LEVEL") or default.log_level).upper(),
            version=env.get("PRINTBUDDY_MCP_VERSION") or default.version,
        )
