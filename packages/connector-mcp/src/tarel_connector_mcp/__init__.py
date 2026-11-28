"""Optional read-only MCP source connector for TAREL Hub."""

from tarel_connector_mcp.client import DefaultMcpToolCaller, McpToolCaller
from tarel_connector_mcp.config import (
    McpConnectorConfig,
    McpMappingConfig,
    McpToolSpec,
    load_mcp_connector_config,
    parse_mcp_connector_config,
)
from tarel_connector_mcp.connector import (
    McpConnector,
    build_provenance,
    create_connector,
    normalize_catalog_payload,
)

__all__ = [
    "DefaultMcpToolCaller",
    "McpConnector",
    "McpConnectorConfig",
    "McpMappingConfig",
    "McpToolCaller",
    "McpToolSpec",
    "build_provenance",
    "create_connector",
    "load_mcp_connector_config",
    "normalize_catalog_payload",
    "parse_mcp_connector_config",
]
