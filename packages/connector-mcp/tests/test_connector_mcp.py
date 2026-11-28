"""Tests for ``tarel-connector-mcp``: allowlist, fail-closed, normalization, and stdio mock MCP."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from tarel.connectors.contracts import (
    CatalogRequest,
    ConnectorFailure,
    ObjectProfileRequest,
    ProbeRequest,
    SampleRequest,
)
from tarel.connectors.host import check_connector, load_connector, load_manifest
from tarel.sdk import Tarel
from tarel_connector_mcp.config import McpConnectorConfig, parse_mcp_connector_config
from tarel_connector_mcp.connector import McpConnector, create_connector


class _FakeToolCaller:
    def __init__(self, responses: dict[str, Any]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call_tool(
        self,
        config: McpConnectorConfig,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        config.require_allowed_tool(tool_name)
        self.calls.append((tool_name, dict(arguments)))
        outcome = self._responses[tool_name]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _write_json_config(path: Path, payload: dict[str, Any]) -> str:
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return str(path)


def test_entry_point_discovery_and_check() -> None:
    check = check_connector("mcp")
    assert check.name == "mcp"
    assert check.available is True
    assert "probe" in check.capabilities
    assert "discover_catalog" in check.capabilities
    assert check.permissions == ("read",)

    connector = load_connector("mcp")
    assert isinstance(connector, McpConnector)


def test_allowlist_enforcement_fail_closed() -> None:
    # Missing allowlist -> rejected
    with pytest.raises(ConnectorFailure) as exc_info:
        parse_mcp_connector_config(
            {
                "server_name": "test-mcp",
                "transport": "stdio",
                "command": "echo",
                "allowed_tools": [],
                "tools": {"discover_catalog": "list_tables"},
            }
        )
    assert exc_info.value.code == "missing_allowlist"

    # Discover tool not in allowlist -> rejected
    with pytest.raises(ConnectorFailure) as exc_info2:
        parse_mcp_connector_config(
            {
                "server_name": "test-mcp",
                "transport": "stdio",
                "command": "echo",
                "allowed_tools": ["health_check"],
                "tools": {"discover_catalog": "drop_everything"},
            }
        )
    assert exc_info2.value.code == "tool_not_allowlisted"

    # Non-boolean allow_sample / allow_profile (e.g. string "false") -> rejected
    for flag_name in ("allow_sample", "allow_profile"):
        with pytest.raises(ConnectorFailure) as exc_bool:
            parse_mcp_connector_config(
                {
                    "server_name": "test-mcp",
                    "transport": "stdio",
                    "command": "echo",
                    "allowed_tools": ["list_tables"],
                    "tools": {"discover_catalog": "list_tables"},
                    flag_name: "false",
                }
            )
        assert exc_bool.value.code == "invalid_config"


def test_streamable_http_kwargs_adaptation() -> None:
    import asyncio
    from contextlib import AsyncExitStack

    from tarel_connector_mcp.client import _build_streamable_http_kwargs

    cfg_no_headers = parse_mcp_connector_config(
        {
            "server_name": "http-mcp",
            "transport": "streamable-http",
            "url": "http://127.0.0.1:8770/mcp",
            "allowed_tools": ["discover"],
            "tools": {"discover_catalog": "discover"},
        }
    )

    def _modern_fn(url: str, *, http_client: Any = None) -> Any:
        del url, http_client

    def _legacy_fn(url: str, *, headers: dict[str, str] | None = None) -> Any:
        del url, headers

    async def _check() -> tuple[dict[str, Any], dict[str, Any]]:
        async with AsyncExitStack() as stack:
            modern = await _build_streamable_http_kwargs(_modern_fn, cfg_no_headers, stack)
            legacy = await _build_streamable_http_kwargs(_legacy_fn, cfg_no_headers, stack)
            return modern, legacy

    modern_kw, legacy_kw = asyncio.run(_check())
    assert modern_kw == {}
    assert legacy_kw == {"headers": None}


def test_composite_pk_order_relationship_scoping_and_structured_error(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from tarel_connector_mcp.client import _extract_json_payload

    # 1. Structured error payload must fail closed identically to text JSON
    err_result = SimpleNamespace(
        isError=False,
        structuredContent={"status": "error", "code": "partial", "objects": [{"name": "x"}]},
        content=[],
    )
    with pytest.raises(ConnectorFailure) as exc_err:
        _extract_json_payload(err_result, "srv", "discover")
    assert exc_err.value.code == "mcp_tool_error"

    # 2. Composite PK order preserved & out-of-scope relationships filtered out
    cfg_path = _write_json_config(
        tmp_path / "scope.json",
        {
            "server_name": "scoped-mcp",
            "transport": "stdio",
            "command": "mock",
            "allowed_tools": ["discover"],
            "tools": {"discover_catalog": "discover"},
        },
    )
    caller = _FakeToolCaller(
        {
            "discover": {
                "objects": [
                    {
                        "namespace": "one",
                        "name": "t_one",
                        "primary_key": ["z_col", "a_col"],
                        "fields": [
                            {"name": "a_col", "data_type": "INT", "nullable": False},
                            {"name": "z_col", "data_type": "INT", "nullable": False},
                        ],
                    },
                    {
                        "namespace": "two",
                        "name": "t_two",
                        "fields": [{"name": "id", "data_type": "INT", "nullable": False}],
                    },
                ],
                "relationships": [
                    {
                        "name": "rel_out_of_scope",
                        "from_namespace": "two",
                        "from_object": "t_two",
                        "from_fields": ["id"],
                        "to_namespace": "two",
                        "to_object": "t_two",
                        "to_fields": ["id"],
                    }
                ],
            }
        }
    )
    connector = McpConnector(load_manifest("mcp"), caller=caller)
    catalog = connector.discover_catalog(CatalogRequest(url=cfg_path, namespace="one"))
    assert len(catalog.objects) == 1
    assert catalog.objects[0].primary_key == ("z_col", "a_col")
    assert catalog.relationships == ()


def test_deterministic_normalization_and_provenance(tmp_path: Path) -> None:
    cfg_path = _write_json_config(
        tmp_path / "mcp-source.json",
        {
            "server_name": "cloud-dwh-mcp",
            "transport": "stdio",
            "command": "mock",
            "catalog": "ANALYTICS",
            "dialect": "snowflake",
            "allowed_tools": ["health", "discover"],
            "tools": {
                "probe": "health",
                "discover_catalog": {"tool": "discover", "arguments": {"env": "prod"}},
            },
        },
    )
    caller = _FakeToolCaller(
        {
            "health": {"server_name": "cloud-dwh-mcp", "catalog": "ANALYTICS", "version": "1.2.3"},
            "discover": {
                "catalog": "ANALYTICS",
                "objects": [
                    {
                        "namespace": "mart",
                        "name": "fact_orders",
                        "kind": "table",
                        "description": "Order facts",
                        "primary_key": ["order_id"],
                        "fields": [
                            {"name": "order_id", "data_type": "BIGINT", "nullable": False},
                            {"name": "customer_id", "data_type": "BIGINT", "nullable": False},
                            {"name": "net_amount", "data_type": "NUMERIC", "nullable": True},
                        ],
                    },
                    {
                        "namespace": "mart",
                        "name": "dim_customer",
                        "kind": "table",
                        "description": "Customer dimension",
                        "primary_key": ["customer_id"],
                        "fields": [
                            {"name": "customer_id", "data_type": "BIGINT", "nullable": False},
                            {"name": "segment", "data_type": "VARCHAR", "nullable": True},
                        ],
                    },
                ],
                "relationships": [
                    {
                        "name": "fk_orders_customer",
                        "from_namespace": "mart",
                        "from_object": "fact_orders",
                        "from_fields": ["customer_id"],
                        "to_namespace": "mart",
                        "to_object": "dim_customer",
                        "to_fields": ["customer_id"],
                    }
                ],
            },
        }
    )

    connector = McpConnector(load_manifest("mcp"), caller=caller)
    probe = connector.probe(ProbeRequest(url=cfg_path))
    assert probe.connector == "mcp"
    assert probe.database_name == "ANALYTICS"
    assert probe.product_version == "1.2.3"
    assert probe.read_only is True

    catalog = connector.discover_catalog(CatalogRequest(url=cfg_path))
    assert catalog.connector == "mcp"
    assert catalog.dialect == "snowflake"
    # Deterministic alphabetical ordering: dim_customer before fact_orders
    assert [obj.name for obj in catalog.objects] == ["dim_customer", "fact_orders"]
    assert len(catalog.relationships) == 1

    # Provenance recorded on objects
    desc = catalog.objects[0].description or ""
    assert "connector=mcp" in desc
    assert "mcp_server=cloud-dwh-mcp" in desc
    assert "mcp_tool=discover" in desc
    assert "captured_at=" in desc

    # Can be imported cleanly into TAREL SDK graph store
    tarel = Tarel(tmp_path / ".tarel")
    built = tarel.graph.import_catalog("cloud_mart", catalog)
    assert built.graph.name == "cloud_mart"
    assert tarel.graph.header("cloud_mart").object_count == 2


def test_fail_closed_on_incomplete_or_unreachable_payloads(tmp_path: Path) -> None:
    cfg_path = _write_json_config(
        tmp_path / "mcp-fail.json",
        {
            "server_name": "flaky-mcp",
            "transport": "stdio",
            "command": "mock",
            "allowed_tools": ["discover"],
            "tools": {"discover_catalog": "discover"},
        },
    )

    # Empty objects array -> fail-closed (never write empty graph)
    empty_connector = McpConnector(
        load_manifest("mcp"),
        caller=_FakeToolCaller({"discover": {"objects": []}}),
    )
    with pytest.raises(ConnectorFailure) as exc_empty:
        empty_connector.discover_catalog(CatalogRequest(url=cfg_path))
    assert exc_empty.value.code == "incomplete_payload"

    # Object missing fields -> fail-closed
    no_fields_connector = McpConnector(
        load_manifest("mcp"),
        caller=_FakeToolCaller(
            {"discover": {"objects": [{"namespace": "dbo", "name": "broken_tbl", "fields": []}]}}
        ),
    )
    with pytest.raises(ConnectorFailure) as exc_fields:
        no_fields_connector.discover_catalog(CatalogRequest(url=cfg_path))
    assert exc_fields.value.code == "incomplete_payload"

    # Sample & profile disabled unless explicitly opted in
    with pytest.raises(ConnectorFailure) as exc_sample:
        empty_connector.sample_rows(
            SampleRequest(url=cfg_path, database=None, namespace="dbo", object_name="t1", limit=3)
        )
    assert exc_sample.value.code == "unsupported_capability"

    with pytest.raises(ConnectorFailure) as exc_profile:
        empty_connector.profile_object(
            ObjectProfileRequest(url=cfg_path, database=None, namespace="dbo", object_name="t1")
        )
    assert exc_profile.value.code == "unsupported_capability"


def test_real_stdio_mock_mcp_server_end_to_end(tmp_path: Path) -> None:
    """Spawn a real local stdio MCP server subprocess and run probe + discover_catalog."""
    mock_server_script = tmp_path / "mock_mcp_server.py"
    mock_server_script.write_text(
        """\
import json
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("mock-cloud-dwh")

@mcp.tool()
def ping_catalog() -> str:
    return json.dumps({
        "server_name": "mock-cloud-dwh",
        "catalog": "DEMO_CLOUD",
        "version": "2026.1",
    })

@mcp.tool()
def export_schema() -> str:
    return json.dumps({
        "catalog": "DEMO_CLOUD",
        "objects": [
            {
                "namespace": "sales",
                "name": "orders",
                "kind": "table",
                "description": "Cloud order table",
                "primary_key": ["id"],
                "fields": [
                    {"name": "id", "data_type": "INT", "nullable": False, "is_primary_key": True},
                    {"name": "total", "data_type": "DECIMAL", "nullable": False},
                ],
            }
        ],
    })

if __name__ == "__main__":
    mcp.run(transport="stdio")
""",
        encoding="utf-8",
    )

    cfg_path = _write_json_config(
        tmp_path / "stdio-mock.json",
        {
            "server_name": "mock-cloud-dwh",
            "transport": "stdio",
            "command": sys.executable,
            "args": [str(mock_server_script)],
            "timeout_seconds": 20,
            "allowed_tools": ["ping_catalog", "export_schema"],
            "tools": {
                "probe": "ping_catalog",
                "discover_catalog": "export_schema",
            },
        },
    )

    connector = create_connector(load_manifest("mcp"))
    probe = connector.probe(ProbeRequest(url=cfg_path))
    assert probe.server_name == "mock-cloud-dwh"
    assert probe.database_name == "DEMO_CLOUD"
    assert probe.product_version == "2026.1"

    catalog = connector.discover_catalog(CatalogRequest(url=cfg_path))
    assert catalog.catalog == "DEMO_CLOUD"
    assert len(catalog.objects) == 1
    assert catalog.objects[0].namespace == "sales"
    assert catalog.objects[0].name == "orders"
    assert catalog.objects[0].primary_key == ("id",)
