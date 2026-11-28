# `tarel-connector-mcp`

Optional TAREL Hub source connector (`tarel.connectors` entry point: `mcp`) for ingesting structural metadata from external **read-only** MCP servers (for example cloud DWH or SaaS MCP servers such as Snowflake, Databricks, dbt Cloud, or catalog MCPs).

> **Note:** This complements — never replaces — TAREL's native deterministic Python connectors (SQLite, DuckDB, Postgres, SQL Server, Oracle, MySQL, ClickHouse, Power BI).

## Safety Guarantees

- **Explicit Tool Allowlist**: Every config MUST declare a non-empty `allowed_tools` list. Any tool not listed is rejected before execution (`tool_not_allowlisted`).
- **Read-Only Opt-In Sampling/Profiling**: `sample_rows` and `profile_object` are disabled by default and require both `allow_sample = true` / `allow_profile = true` and an allowlisted tool.
- **Deterministic Normalization & Provenance**: Normalizes external MCP JSON responses into TAREL's canonical `CatalogResult` with provenance (`connector=mcp`, `mcp_server`, `mcp_tool`, `captured_at`).
- **Fail-Closed**: Unreachable servers, timeouts, non-JSON/malformed responses, or empty object arrays raise `ConnectorFailure` immediately so existing annotated graphs are never wiped or overwritten.

## Example Connector Config (`mcp-source.yaml` or `.json` / `.toml`)

```yaml
server_name: snowflake-readonly-mcp
transport: stdio
command: /path/to/external-mcp-server
args: ["--read-only"]
timeout_seconds: 30
catalog: ANALYTICS_PROD
dialect: snowflake
allowed_tools:
  - catalog_health
  - list_catalog_objects
tools:
  probe:
    tool: catalog_health
  discover_catalog:
    tool: list_catalog_objects
    arguments:
      include_columns: true
mapping:
  objects_path: objects
  relationships_path: relationships
```

Then configure TAREL's source TOML (`sources.toml`):

```toml
[mcp]
url = "/abs/path/to/mcp-source.yaml"
```

And run:

```bash
tarel connector check mcp
tarel connector probe mcp --config sources.toml
tarel graph build cloud_dwh --connector mcp --config sources.toml
```
