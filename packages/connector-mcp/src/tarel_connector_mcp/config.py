"""Configuration loading and strict allowlist validation for ``tarel-connector-mcp``."""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

from tarel.connectors.contracts import ConnectorFailure

_VALID_TRANSPORTS = frozenset({"stdio", "streamable-http"})
_DEFAULT_TIMEOUT_SECONDS = 30.0
_MAX_TIMEOUT_SECONDS = 300.0


@dataclass(frozen=True, slots=True)
class McpToolSpec:
    """One allowlisted MCP tool call specification."""

    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class McpMappingConfig:
    """Deterministic field-extraction rules for normalizing MCP JSON payloads."""

    objects_path: str = "objects"
    relationships_path: str = "relationships"
    namespace_field: str = "namespace"
    default_namespace: str = "default"
    name_field: str = "name"
    kind_field: str = "kind"
    default_kind: str = "table"
    description_field: str = "description"
    fields_field: str = "fields"
    column_name_field: str = "name"
    column_type_field: str = "data_type"
    nullable_field: str = "nullable"
    primary_key_field: str = "primary_key"
    column_pk_field: str = "is_primary_key"
    column_description_field: str = "description"
    catalog_field: str = "catalog"
    server_name_field: str = "server_name"
    version_field: str = "version"


@dataclass(frozen=True, slots=True)
class McpConnectorConfig:
    """Validated read-only MCP source connector configuration."""

    server_name: str
    transport: str
    allowed_tools: frozenset[str]
    discover_tool: McpToolSpec
    probe_tool: McpToolSpec | None = None
    sample_tool: McpToolSpec | None = None
    profile_tool: McpToolSpec | None = None
    allow_sample: bool = False
    allow_profile: bool = False
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    endpoint_url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    catalog: str | None = None
    dialect: str | None = None
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS
    mapping: McpMappingConfig = field(default_factory=McpMappingConfig)

    def require_allowed_tool(self, tool_name: str) -> None:
        if tool_name not in self.allowed_tools:
            raise ConnectorFailure(
                "tool_not_allowlisted",
                f"MCP tool `{tool_name}` is not in the configured `allowed_tools` allowlist.",
                hint=(
                    "Add the read-only tool explicitly to `allowed_tools` in the "
                    "MCP connector config."
                ),
            )


def load_mcp_connector_config(url_or_path: str) -> McpConnectorConfig:
    """Load and validate an MCP source config from a JSON, YAML, or TOML file path/URI."""
    path = _resolve_config_path(url_or_path)
    raw_data = _read_structured_file(path)
    return parse_mcp_connector_config(raw_data)


def parse_mcp_connector_config(raw_data: dict[str, Any]) -> McpConnectorConfig:
    """Parse and strictly validate an in-memory MCP source config dictionary."""
    if not isinstance(raw_data, dict):
        raise ConnectorFailure("invalid_config", "MCP connector config must be a mapping.")

    server_name = _req_str(raw_data, "server_name")
    transport = _req_str(raw_data, "transport").lower()
    if transport not in _VALID_TRANSPORTS:
        raise ConnectorFailure(
            "invalid_config",
            f"Unsupported MCP transport `{transport}`. Use `stdio` or `streamable-http`.",
        )

    raw_allowed = raw_data.get("allowed_tools")
    if (
        not isinstance(raw_allowed, list)
        or not raw_allowed
        or not all(isinstance(item, str) and item.strip() for item in raw_allowed)
    ):
        raise ConnectorFailure(
            "missing_allowlist",
            "MCP connector requires a non-empty `allowed_tools` list of read-only tool names.",
        )
    allowed_tools = frozenset(item.strip() for item in raw_allowed)

    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] = {}
    endpoint_url: str | None = None
    headers: dict[str, str] = {}

    if transport == "stdio":
        command = _req_str(raw_data, "command")
        raw_args = raw_data.get("args", [])
        if not isinstance(raw_args, list) or not all(isinstance(a, str) for a in raw_args):
            raise ConnectorFailure("invalid_config", "`args` must be a list of strings.")
        args = tuple(raw_args)
        raw_env = raw_data.get("env", {})
        if not isinstance(raw_env, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw_env.items()
        ):
            raise ConnectorFailure("invalid_config", "`env` must be a string-to-string mapping.")
        env = dict(raw_env)
    else:
        endpoint_url = _req_str(raw_data, "url")
        if not (endpoint_url.startswith("http://") or endpoint_url.startswith("https://")):
            raise ConnectorFailure(
                "invalid_config",
                "Streamable HTTP `url` must start with http:// or https://.",
            )
        raw_headers = raw_data.get("headers", {})
        if not isinstance(raw_headers, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw_headers.items()
        ):
            raise ConnectorFailure(
                "invalid_config",
                "`headers` must be a string-to-string mapping.",
            )
        headers = dict(raw_headers)

    timeout_raw = raw_data.get("timeout_seconds", _DEFAULT_TIMEOUT_SECONDS)
    if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float)):
        raise ConnectorFailure("invalid_config", "`timeout_seconds` must be a number.")
    timeout_seconds = float(timeout_raw)
    if not 0.5 <= timeout_seconds <= _MAX_TIMEOUT_SECONDS:
        raise ConnectorFailure(
            "invalid_config",
            f"`timeout_seconds` must be between 0.5 and {_MAX_TIMEOUT_SECONDS}.",
        )

    tools_section = raw_data.get("tools")
    if not isinstance(tools_section, dict):
        raise ConnectorFailure("invalid_config", "MCP connector config requires a `tools` mapping.")

    discover_tool = _parse_tool_spec(
        tools_section.get("discover_catalog"), "tools.discover_catalog"
    )
    if discover_tool is None:
        raise ConnectorFailure(
            "invalid_config",
            "MCP connector config requires `tools.discover_catalog`.",
        )
    probe_tool = _parse_tool_spec(tools_section.get("probe"), "tools.probe")
    sample_tool = _parse_tool_spec(tools_section.get("sample_rows"), "tools.sample_rows")
    profile_tool = _parse_tool_spec(tools_section.get("profile_object"), "tools.profile_object")

    allow_sample = _opt_bool(raw_data.get("allow_sample"), "allow_sample", default=False)
    allow_profile = _opt_bool(raw_data.get("allow_profile"), "allow_profile", default=False)

    # Validate every configured tool against the explicit allowlist up front (fail-closed).
    for spec in (discover_tool, probe_tool, sample_tool, profile_tool):
        if spec is not None and spec.tool not in allowed_tools:
            raise ConnectorFailure(
                "tool_not_allowlisted",
                f"Configured MCP tool `{spec.tool}` is not listed in `allowed_tools`.",
            )

    mapping_raw = raw_data.get("mapping", {})
    if not isinstance(mapping_raw, dict):
        raise ConnectorFailure("invalid_config", "`mapping` must be a mapping.")
    mapping = _parse_mapping(mapping_raw)

    return McpConnectorConfig(
        server_name=server_name,
        transport=transport,
        allowed_tools=allowed_tools,
        discover_tool=discover_tool,
        probe_tool=probe_tool,
        sample_tool=sample_tool,
        profile_tool=profile_tool,
        allow_sample=allow_sample,
        allow_profile=allow_profile,
        command=command,
        args=args,
        env=env,
        endpoint_url=endpoint_url,
        headers=headers,
        catalog=_opt_str(raw_data.get("catalog")),
        dialect=_opt_str(raw_data.get("dialect")),
        timeout_seconds=timeout_seconds,
        mapping=mapping,
    )


def _resolve_config_path(url_or_path: str) -> Path:
    value = url_or_path.strip()
    if not value:
        raise ConnectorFailure("invalid_target", "MCP connector requires a config file path.")
    if value.startswith(("mcp-config:", "file:")):
        parsed = urlsplit(value)
        value = url2pathname(parsed.path)
    path = Path(value).expanduser()
    if not path.is_file():
        raise ConnectorFailure(
            "config_not_found",
            f"MCP connector config file not found: {path}",
        )
    return path.resolve()


def _read_structured_file(path: Path) -> dict[str, Any]:
    suffix = path.suffix.lower()
    try:
        if suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8"))
        elif suffix == ".toml":
            with path.open("rb") as handle:
                data = tomllib.load(handle)
        elif suffix in {".yaml", ".yml"}:
            try:
                import yaml
            except ImportError as exc:
                raise ConnectorFailure(
                    "missing_dependency",
                    "PyYAML is required to load YAML MCP connector configs.",
                    hint="Install with `pip install 'tarel-connector-mcp[yaml]'` or use JSON/TOML.",
                ) from exc
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        else:
            raise ConnectorFailure(
                "invalid_config",
                f"Unsupported MCP connector config format `{suffix}` (use .json, .toml, .yaml).",
            )
    except ConnectorFailure:
        raise
    except Exception as exc:
        raise ConnectorFailure(
            "invalid_config",
            f"Could not parse MCP connector config `{path}`: {exc}",
        ) from exc
    if not isinstance(data, dict):
        raise ConnectorFailure("invalid_config", "MCP connector config root must be an object.")
    return data


def _parse_tool_spec(raw: Any, label: str) -> McpToolSpec | None:
    if raw is None:
        return None
    if isinstance(raw, str) and raw.strip():
        return McpToolSpec(tool=raw.strip())
    if isinstance(raw, dict):
        tool = _req_str(raw, "tool")
        arguments = raw.get("arguments", {})
        if not isinstance(arguments, dict):
            raise ConnectorFailure("invalid_config", f"`{label}.arguments` must be a mapping.")
        return McpToolSpec(tool=tool, arguments=dict(arguments))
    raise ConnectorFailure("invalid_config", f"`{label}` must be a tool name or mapping.")


def _parse_mapping(raw: dict[str, Any]) -> McpMappingConfig:
    defaults = McpMappingConfig()
    return McpMappingConfig(
        objects_path=_opt_str(raw.get("objects_path")) or defaults.objects_path,
        relationships_path=_opt_str(raw.get("relationships_path")) or defaults.relationships_path,
        namespace_field=_opt_str(raw.get("namespace_field")) or defaults.namespace_field,
        default_namespace=_opt_str(raw.get("default_namespace")) or defaults.default_namespace,
        name_field=_opt_str(raw.get("name_field")) or defaults.name_field,
        kind_field=_opt_str(raw.get("kind_field")) or defaults.kind_field,
        default_kind=_opt_str(raw.get("default_kind")) or defaults.default_kind,
        description_field=_opt_str(raw.get("description_field")) or defaults.description_field,
        fields_field=_opt_str(raw.get("fields_field")) or defaults.fields_field,
        column_name_field=_opt_str(raw.get("column_name_field")) or defaults.column_name_field,
        column_type_field=_opt_str(raw.get("column_type_field")) or defaults.column_type_field,
        nullable_field=_opt_str(raw.get("nullable_field")) or defaults.nullable_field,
        primary_key_field=_opt_str(raw.get("primary_key_field")) or defaults.primary_key_field,
        column_pk_field=_opt_str(raw.get("column_pk_field")) or defaults.column_pk_field,
        column_description_field=(
            _opt_str(raw.get("column_description_field")) or defaults.column_description_field
        ),
        catalog_field=_opt_str(raw.get("catalog_field")) or defaults.catalog_field,
        server_name_field=_opt_str(raw.get("server_name_field")) or defaults.server_name_field,
        version_field=_opt_str(raw.get("version_field")) or defaults.version_field,
    )


def _req_str(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConnectorFailure(
            "invalid_config",
            f"MCP config field `{key}` must be a non-empty string.",
        )
    return value.strip()


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConnectorFailure("invalid_config", "Optional string field must be a string.")
    return value.strip() or None


def _opt_bool(value: Any, field_name: str, *, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ConnectorFailure(
            "invalid_config",
            f"MCP config field `{field_name}` must be a boolean (true or false).",
        )
    return value
