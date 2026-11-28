"""Read-only MCP source connector normalizing external MCP metadata into TAREL catalogs."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from tarel.connectors.contracts import (
    CatalogField,
    CatalogObject,
    CatalogRelationship,
    CatalogRequest,
    CatalogResult,
    ColumnProfile,
    ConnectorFailure,
    ConnectorManifest,
    ObjectProfileRequest,
    ObjectProfileResult,
    ProbeRequest,
    ProbeResult,
    SampleRequest,
    SampleResult,
)

from tarel_connector_mcp.client import DefaultMcpToolCaller, McpToolCaller
from tarel_connector_mcp.config import (
    McpConnectorConfig,
    McpMappingConfig,
    load_mcp_connector_config,
)


def build_provenance(
    *,
    server_name: str,
    tool_name: str,
    captured_at: str | None = None,
) -> dict[str, str]:
    """Build canonical TAREL provenance metadata for an MCP-sourced observation."""
    return {
        "connector": "mcp",
        "mcp_server": server_name,
        "mcp_tool": tool_name,
        "captured_at": captured_at or datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }


def _provenance_suffix(provenance: dict[str, str]) -> str:
    return (
        f"[provenance: connector={provenance['connector']} "
        f"mcp_server={provenance['mcp_server']} "
        f"mcp_tool={provenance['mcp_tool']} "
        f"captured_at={provenance['captured_at']}]"
    )


def _lookup_path(payload: dict[str, Any], dotted_path: str) -> Any:
    current: Any = payload
    for segment in dotted_path.split("."):
        if not isinstance(current, dict) or segment not in current:
            return None
        current = current[segment]
    return current


class McpConnector:
    """TAREL Hub connector reading metadata from allowlisted read-only external MCP servers."""

    def __init__(
        self,
        manifest: ConnectorManifest,
        *,
        caller: McpToolCaller | None = None,
    ) -> None:
        self.manifest = manifest
        self._caller: McpToolCaller = caller if caller is not None else DefaultMcpToolCaller()

    def probe(self, request: ProbeRequest) -> ProbeResult:
        config = load_mcp_connector_config(request.url)
        spec = config.probe_tool or config.discover_tool
        config.require_allowed_tool(spec.tool)

        args = dict(spec.arguments)
        if request.database is not None:
            args.setdefault("database", request.database)
        payload = self._caller.call_tool(config, spec.tool, args)

        mapping = config.mapping
        catalog_name = (
            request.database
            or _opt_str(payload.get(mapping.catalog_field))
            or config.catalog
            or config.server_name
        )
        server_name = _opt_str(payload.get(mapping.server_name_field)) or config.server_name
        version = _opt_str(payload.get(mapping.version_field))

        enabled_caps: list[str] = ["probe", "discover_catalog"]
        if config.allow_sample and config.sample_tool is not None:
            enabled_caps.append("sample_rows")
        if config.allow_profile and config.profile_tool is not None:
            enabled_caps.append("profile_object")

        return ProbeResult(
            connector="mcp",
            source_type="mcp",
            server_name=server_name,
            database_name=catalog_name,
            product_version=version,
            product_level=config.transport,
            edition=spec.tool,
            capabilities=tuple(enabled_caps),
            read_only=True,
        )

    def discover_catalog(self, request: CatalogRequest) -> CatalogResult:
        config = load_mcp_connector_config(request.url)
        spec = config.discover_tool
        config.require_allowed_tool(spec.tool)

        args = dict(spec.arguments)
        if request.database is not None:
            args.setdefault("database", request.database)
        if request.namespace is not None:
            args.setdefault("namespace", request.namespace)

        payload = self._caller.call_tool(config, spec.tool, args)
        provenance = build_provenance(server_name=config.server_name, tool_name=spec.tool)
        return normalize_catalog_payload(
            payload,
            config=config,
            provenance=provenance,
            requested_database=request.database,
            requested_namespace=request.namespace,
        )

    def sample_rows(self, request: SampleRequest) -> SampleResult:
        config = load_mcp_connector_config(request.url)
        if not config.allow_sample or config.sample_tool is None:
            raise ConnectorFailure(
                "unsupported_capability",
                "Sampling is disabled for this MCP connector configuration.",
                hint="Set `allow_sample = true` and configure an allowlisted `tools.sample_rows`.",
            )
        spec = config.sample_tool
        config.require_allowed_tool(spec.tool)
        args = dict(spec.arguments)
        args.update(
            {
                "namespace": request.namespace,
                "object_name": request.object_name,
                "limit": max(1, min(request.limit, 20)),
            }
        )
        if request.database is not None:
            args.setdefault("database", request.database)
        payload = self._caller.call_tool(config, spec.tool, args)

        raw_rows = payload.get("rows")
        if not isinstance(raw_rows, list) or not all(isinstance(r, dict) for r in raw_rows):
            raise ConnectorFailure(
                "invalid_payload",
                "MCP sample_rows tool must return a `rows` list of JSON objects.",
            )
        raw_selected = payload.get("selected_fields") or (
            raw_rows[0].keys() if raw_rows else ()
        )
        selected_fields = tuple(str(c) for c in raw_selected)
        return SampleResult(
            connector="mcp",
            catalog=request.database or config.catalog or config.server_name,
            namespace=request.namespace,
            object_name=request.object_name,
            selected_fields=selected_fields,
            omitted_fields=tuple(str(c) for c in payload.get("omitted_fields", ())),
            ordered_by=tuple(str(c) for c in payload.get("ordered_by", ())),
            rows=tuple(raw_rows[: max(1, min(request.limit, 20))]),
            truncated_values=bool(payload.get("truncated_values", False)),
        )

    def profile_object(self, request: ObjectProfileRequest) -> ObjectProfileResult:
        config = load_mcp_connector_config(request.url)
        if not config.allow_profile or config.profile_tool is None:
            raise ConnectorFailure(
                "unsupported_capability",
                "Object profiling is disabled for this MCP connector configuration.",
                hint=(
                    "Set `allow_profile = true` and configure an allowlisted "
                    "`tools.profile_object`."
                ),
            )
        spec = config.profile_tool
        config.require_allowed_tool(spec.tool)
        args = dict(spec.arguments)
        args.update(
            {
                "namespace": request.namespace,
                "object_name": request.object_name,
                "row_limit": request.row_limit,
                "include_values": request.include_values,
            }
        )
        if request.database is not None:
            args.setdefault("database", request.database)
        payload = self._caller.call_tool(config, spec.tool, args)

        raw_cols = payload.get("columns")
        if not isinstance(raw_cols, list) or not raw_cols:
            raise ConnectorFailure(
                "invalid_payload",
                "MCP profile_object tool must return a non-empty `columns` list.",
            )
        columns = tuple(
            ColumnProfile(
                name=_req_field_str(col, "name", "profile column"),
                data_type=_opt_str(col.get("data_type")) or "unknown",
                status=_opt_str(col.get("status")) or "ok",
                reason=_opt_str(col.get("reason")),
                non_null_count=_opt_int(col.get("non_null_count")),
                null_count=_opt_int(col.get("null_count")),
                distinct_count=_opt_int(col.get("distinct_count")),
                min_value=col.get("min_value"),
                max_value=col.get("max_value"),
                min_length=_opt_int(col.get("min_length")),
                max_length=_opt_int(col.get("max_length")),
            )
            for col in raw_cols
            if isinstance(col, dict)
        )
        if len(columns) != len(raw_cols):
            raise ConnectorFailure(
                "invalid_payload",
                "Every profile column entry must be a JSON object.",
            )
        return ObjectProfileResult(
            connector="mcp",
            catalog=request.database or config.catalog or config.server_name,
            namespace=request.namespace,
            object_name=request.object_name,
            row_limit=request.row_limit,
            rows_profiled=int(payload.get("rows_profiled", 0)),
            complete=bool(payload.get("complete", False)),
            ordered_by=tuple(str(c) for c in payload.get("ordered_by", ())),
            columns=columns,
            includes_values=bool(payload.get("includes_values", False)),
        )


def normalize_catalog_payload(
    payload: dict[str, Any],
    *,
    config: McpConnectorConfig,
    provenance: dict[str, str],
    requested_database: str | None = None,
    requested_namespace: str | None = None,
) -> CatalogResult:
    """Deterministically normalize an MCP JSON response into TAREL's canonical CatalogResult.

    Fail-closed: raises ``ConnectorFailure`` if the objects array is missing, empty, or malformed
    so existing annotated TAREL graphs are never overwritten with empty or partial results.
    """
    mapping: McpMappingConfig = config.mapping
    raw_objects = _lookup_path(payload, mapping.objects_path)
    if not isinstance(raw_objects, list) or not raw_objects:
        raise ConnectorFailure(
            "incomplete_payload",
            f"MCP server `{config.server_name}` returned no objects at `{mapping.objects_path}`.",
            hint=(
                "Fail-closed: refusing to produce an empty catalog from an "
                "incomplete MCP payload."
            ),
        )

    suffix = _provenance_suffix(provenance)
    normalized_objects: list[CatalogObject] = []
    for index, raw_obj in enumerate(raw_objects):
        if not isinstance(raw_obj, dict):
            raise ConnectorFailure(
                "invalid_payload",
                f"MCP object entry at index {index} must be a JSON object.",
            )
        namespace = _opt_str(raw_obj.get(mapping.namespace_field)) or mapping.default_namespace
        if requested_namespace is not None and namespace != requested_namespace:
            continue
        name = _req_field_str(raw_obj, mapping.name_field, f"object[{index}]")
        kind = (_opt_str(raw_obj.get(mapping.kind_field)) or mapping.default_kind).lower()
        raw_pk = raw_obj.get(mapping.primary_key_field, [])
        if raw_pk is None:
            raw_pk = []
        if not isinstance(raw_pk, list) or not all(
            isinstance(k, str) and k.strip() for k in raw_pk
        ):
            raise ConnectorFailure(
                "invalid_payload",
                f"MCP object `{namespace}.{name}` has invalid `{mapping.primary_key_field}`.",
            )
        pk_order = list(dict.fromkeys(k.strip() for k in raw_pk))
        pk_set = set(pk_order)

        raw_fields = raw_obj.get(mapping.fields_field)
        if not isinstance(raw_fields, list) or not raw_fields:
            raise ConnectorFailure(
                "incomplete_payload",
                f"MCP object `{namespace}.{name}` is missing a non-empty "
                f"`{mapping.fields_field}` list.",
            )
        fields: list[CatalogField] = []
        for pos, raw_field in enumerate(raw_fields, start=1):
            if not isinstance(raw_field, dict):
                raise ConnectorFailure(
                    "invalid_payload",
                    f"Field {pos} on `{namespace}.{name}` must be a JSON object.",
                )
            col_name = _req_field_str(
                raw_field,
                mapping.column_name_field,
                f"{namespace}.{name}.field[{pos}]",
            )
            col_type = _opt_str(raw_field.get(mapping.column_type_field)) or "unknown"
            nullable = bool(raw_field.get(mapping.nullable_field, True))
            is_pk = bool(raw_field.get(mapping.column_pk_field, False)) or col_name in pk_set
            if is_pk and col_name not in pk_set:
                pk_set.add(col_name)
                pk_order.append(col_name)
            col_desc = _opt_str(raw_field.get(mapping.column_description_field))
            fields.append(
                CatalogField(
                    name=col_name,
                    position=pos,
                    data_type=col_type,
                    nullable=nullable,
                    description=col_desc,
                    is_primary_key=is_pk,
                )
            )

        base_desc = _opt_str(raw_obj.get(mapping.description_field))
        full_desc = f"{base_desc} {suffix}" if base_desc else suffix
        normalized_objects.append(
            CatalogObject(
                namespace=namespace,
                name=name,
                kind=kind,
                fields=tuple(fields),
                description=full_desc,
                primary_key=tuple(pk_order),
            )
        )

    if not normalized_objects:
        raise ConnectorFailure(
            "incomplete_payload",
            f"No objects matched namespace `{requested_namespace}` in MCP response.",
        )

    # Deterministic sort by (namespace, name)
    normalized_objects.sort(key=lambda obj: (obj.namespace, obj.name))
    retained_objects = {(obj.namespace, obj.name) for obj in normalized_objects}

    raw_rels = _lookup_path(payload, mapping.relationships_path) or []
    if not isinstance(raw_rels, list):
        raise ConnectorFailure(
            "invalid_payload",
            f"MCP relationships at `{mapping.relationships_path}` must be a list.",
        )
    relationships: list[CatalogRelationship] = []
    for idx, rel in enumerate(raw_rels):
        if not isinstance(rel, dict):
            raise ConnectorFailure(
                "invalid_payload",
                f"MCP relationship at index {idx} must be a JSON object.",
            )
        from_ns = _opt_str(rel.get("from_namespace")) or mapping.default_namespace
        from_obj = _req_field_str(rel, "from_object", f"relationship[{idx}]")
        to_ns = _opt_str(rel.get("to_namespace")) or mapping.default_namespace
        to_obj = _req_field_str(rel, "to_object", f"relationship[{idx}]")
        if (from_ns, from_obj) not in retained_objects or (to_ns, to_obj) not in retained_objects:
            continue
        relationships.append(
            CatalogRelationship(
                name=_opt_str(rel.get("name")) or f"mcp_rel_{idx + 1}",
                from_namespace=from_ns,
                from_object=from_obj,
                from_fields=_req_str_tuple(rel, "from_fields", f"relationship[{idx}]"),
                to_namespace=to_ns,
                to_object=to_obj,
                to_fields=_req_str_tuple(rel, "to_fields", f"relationship[{idx}]"),
                kind=_opt_str(rel.get("kind")) or "foreign_key",
            )
        )

    catalog_name = (
        requested_database
        or _opt_str(payload.get(mapping.catalog_field))
        or config.catalog
        or config.server_name
    )
    return CatalogResult(
        connector="mcp",
        source_type="mcp",
        catalog=catalog_name,
        dialect=config.dialect or "mcp",
        objects=tuple(normalized_objects),
        relationships=tuple(relationships),
    )


def create_connector(manifest: ConnectorManifest) -> McpConnector:
    """Entry-point factory registered under ``tarel.connectors`` as ``mcp``."""
    return McpConnector(manifest)


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _opt_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _req_field_str(data: dict[str, Any], key: str, context: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConnectorFailure(
            "invalid_payload",
            f"Missing or invalid required string `{key}` on {context}.",
        )
    return value.strip()


def _req_str_tuple(data: dict[str, Any], key: str, context: str) -> tuple[str, ...]:
    value = data.get(key)
    if isinstance(value, str) and value.strip():
        return (value.strip(),)
    if not isinstance(value, list) or not value or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise ConnectorFailure(
            "invalid_payload",
            f"Missing or invalid string list `{key}` on {context}.",
        )
    return tuple(item.strip() for item in value)
