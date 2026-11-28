"""Fail-closed, allowlist-enforced MCP client wrapper for ``tarel-connector-mcp``."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
from contextlib import AsyncExitStack
from typing import Any, Protocol

from tarel.connectors.contracts import ConnectorFailure

from tarel_connector_mcp.config import McpConnectorConfig


class McpToolCaller(Protocol):
    """Protocol for calling one allowlisted tool on an external MCP server."""

    def call_tool(
        self,
        config: McpConnectorConfig,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]: ...


class DefaultMcpToolCaller:
    """Real MCP SDK client supporting ``stdio`` and ``streamable-http`` transports."""

    def call_tool(
        self,
        config: McpConnectorConfig,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        config.require_allowed_tool(tool_name)
        try:
            return asyncio.run(
                asyncio.wait_for(
                    self._call_async(config, tool_name, arguments),
                    timeout=config.timeout_seconds,
                )
            )
        except ConnectorFailure:
            raise
        except TimeoutError as exc:
            raise ConnectorFailure(
                "mcp_timeout",
                f"MCP server `{config.server_name}` timed out after {config.timeout_seconds}s "
                f"calling `{tool_name}`.",
            ) from exc
        except Exception as exc:
            raise ConnectorFailure(
                "source_failed",
                f"MCP server `{config.server_name}` call `{tool_name}` failed: {exc}",
            ) from exc

    async def _call_async(
        self,
        config: McpConnectorConfig,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        if config.transport == "stdio":
            assert config.command is not None
            params = StdioServerParameters(
                command=config.command,
                args=list(config.args),
                env=config.env or None,
            )
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool_name, arguments)
                return _extract_json_payload(result, config.server_name, tool_name)

        # streamable-http transport (adapts to mcp 1.x `headers` and 1.20+/2.x `http_client`)
        http_mod = importlib.import_module("mcp.client.streamable_http")
        http_client_fn = getattr(http_mod, "streamable_http_client", None) or getattr(
            http_mod, "streamablehttp_client", None
        )
        if http_client_fn is None:
            raise ConnectorFailure(
                "missing_dependency",
                "Installed `mcp` package does not provide a streamable-http client.",
            )

        assert config.endpoint_url is not None
        async with AsyncExitStack() as stack:
            transport_kwargs = await _build_streamable_http_kwargs(
                http_client_fn, config, stack
            )
            transport_tuple = await stack.enter_async_context(
                http_client_fn(config.endpoint_url, **transport_kwargs)
            )
            read, write = transport_tuple[0], transport_tuple[1]
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            result = await session.call_tool(tool_name, arguments)
            return _extract_json_payload(result, config.server_name, tool_name)


async def _build_streamable_http_kwargs(
    http_client_fn: Any,
    config: McpConnectorConfig,
    stack: AsyncExitStack,
) -> dict[str, Any]:
    """Adapt keyword arguments to the installed MCP SDK's streamable-HTTP signature."""
    params = inspect.signature(http_client_fn).parameters
    if "headers" in params:
        return {"headers": config.headers or None}
    if "http_client" in params and config.headers:
        httpx_mod = importlib.import_module("httpx")
        async_client = httpx_mod.AsyncClient(
            headers=config.headers,
            timeout=config.timeout_seconds,
        )
        await stack.enter_async_context(async_client)
        return {"http_client": async_client}
    return {}


def _extract_json_payload(result: Any, server_name: str, tool_name: str) -> dict[str, Any]:
    """Fail-closed extraction of a JSON object from an MCP CallToolResult."""
    if getattr(result, "isError", False):
        raise ConnectorFailure(
            "mcp_tool_error",
            f"MCP server `{server_name}` returned an error for tool `{tool_name}`.",
        )

    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        parsed = structured
    else:
        content = getattr(result, "content", None) or []
        text_chunks = [
            text
            for item in content
            if isinstance((text := getattr(item, "text", None)), str) and text.strip()
        ]
        if not text_chunks:
            raise ConnectorFailure(
                "invalid_payload",
                f"MCP server `{server_name}` tool `{tool_name}` returned empty content.",
            )
        joined = "\n".join(text_chunks)
        try:
            parsed = json.loads(joined)
        except json.JSONDecodeError as exc:
            raise ConnectorFailure(
                "invalid_payload",
                f"MCP server `{server_name}` tool `{tool_name}` returned non-JSON payload.",
            ) from exc
        if not isinstance(parsed, dict):
            raise ConnectorFailure(
                "invalid_payload",
                f"MCP server `{server_name}` tool `{tool_name}` must return a JSON object.",
            )
    if parsed.get("status") == "error":
        raise ConnectorFailure(
            "mcp_tool_error",
            f"MCP server `{server_name}` tool `{tool_name}` reported error: "
            f"{parsed.get('message') or parsed.get('code') or 'unknown'}",
        )
    return parsed
